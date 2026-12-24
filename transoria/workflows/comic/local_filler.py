from __future__ import annotations

import threading
from collections.abc import Iterable

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageStat

from transoria.workflows.comic.canvas import Box, overlap
from transoria.workflows.comic.local_eraser import MIN_INK_CONTRAST, SMALLEST_LETTER_PX, grown, ink_in, is_letter, pieces
from transoria.workflows.comic.local_models import Component, LocalModel
from transoria.workflows.comic.stages import ComicStageError, Painting, with_strokes


LONGEST_SIDE = 768
STROKES_STEP, FILL_STEP = 32, 64
SURE_STROKE = 107
SEEN_AROUND, SEEN_AROUND_PX = 0.8, (48, 80)
FILL_MARGIN, FILL_MARGIN_PX = 0.35, 64
STROKE_MARGIN, STROKE_MARGIN_PX = 0.025, (2, 6)
MAX_LEFT = 0.05
LETTER_LEFT = 0.5
UNTOUCHED = 8
AS_SURE = 0.9
MIN_FOUND = 0.01
TRIES = 2
_COARSE = 4
_OUTSIDE = 128


class LocalFiller:
    """Finds the strokes of a text and draws what they cover, on this computer."""

    def __init__(self, component: Component) -> None:
        self._strokes = LocalModel(component, "strokes", "strokes/model.onnx")
        self._fill = LocalModel(component, "fill", "fill/model.onnx")
        # Several paintings are looked over side by side.
        self._lock = threading.Lock()

    def fill(self, picture: Image.Image, box: Box, others: Iterable[Box] = ()) -> Painting:
        """`others` are texts beside it, which stay unless they reach into the box."""
        others = tuple(others)
        own = _own(picture.size, box, others)
        allowed = own.copy()
        allowed.paste(255, box)
        found = self._letters(picture, box)
        letters = _count(ImageChops.darker(found, own))
        if not letters:
            raise ComicStageError("the text cannot be told from the drawing")
        margin = self._margin(box)
        covered = Image.new("L", picture.size, 0)
        for _ in range(TRIES):
            covered = ImageChops.lighter(covered, grown(found, margin))
            covered = ImageChops.darker(_without_holes(covered), allowed)
            filled = self._filled(picture, covered)
            found = self._letters(filled, box)
            if _count(ImageChops.darker(found, own)) <= MAX_LEFT * letters:
                # Softened only outwards, or the rim of the letters would shine through.
                soft = ImageChops.lighter(covered, covered.filter(ImageFilter.GaussianBlur(1)))
                soft = ImageChops.darker(soft, allowed)
                whole = soft.getbbox() or box
                filled.putalpha(soft)
                return Painting(filled.crop(whole), whole)
        raise ComicStageError("part of the text would stay")

    def is_left(self, before: Image.Image, after: Image.Image, box: Box, others: Iterable[Box] = ()) -> bool:
        """Whether there are letters where the text was: the old ones, or some a painter made up."""
        own = _own(before.size, box, tuple(others))
        left = _count(ImageChops.darker(self._letters(after, box), own))
        if not left:
            return False
        letters = _count(ImageChops.darker(self._letters(before, box), own))
        width, height = _sides(box)
        # Where it did not see the text itself, what it sees now is something else.
        return letters >= MIN_FOUND * width * height and left > MAX_LEFT * letters

    def finished(self, picture: Image.Image, painting: Painting, box: Box, others: Iterable[Box] = ()) -> Painting:
        """The painting without the letters that stayed in it whole, such as one that touches the balloon's outline."""
        own = _own(picture.size, box, tuple(others))
        after = picture.convert("RGB")
        after.paste(painting.picture, painting.box[:2], painting.picture)
        left = self._whole_letters(picture, after, box, own)
        if left.getbbox() is None:
            return painting
        covered = ImageChops.darker(grown(left, self._margin(box)), own)
        soft = ImageChops.darker(ImageChops.lighter(covered, covered.filter(ImageFilter.GaussianBlur(1))), own)
        whole = Image.new("L", picture.size, 0)
        whole.paste(painting.picture.getchannel("A"), painting.box[:2])
        whole = ImageChops.lighter(whole, soft)
        result = Image.composite(self._filled(after, covered), after, soft)
        result.putalpha(whole)
        place = whole.getbbox()
        assert place is not None
        return Painting(result.crop(place), place)

    def _whole_letters(self, before: Image.Image, after: Image.Image, box: Box, own: Image.Image) -> Image.Image:
        likely = self._likely(before, box)
        letters = ImageChops.darker(_surely(likely), own)
        written, shown = (
            ImageChops.darker(letters, ink_in(image.convert("RGB"), MIN_INK_CONTRAST)) for image in (before, after)
        )
        sizes = sorted(piece.smaller_side for piece in pieces(written))
        # A letter alone at an outline is no longer seen as one, so what counts is whether its ink is still there.
        change = ImageChops.difference(before.convert("L"), after.convert("L"))
        stays = ImageChops.subtract(shown, change.point(lambda value: 255 if value > UNTOUCHED else 0))
        found = Image.new("L", before.size, 0)
        if not sizes:
            return found
        least = max(SMALLEST_LETTER_PX, LETTER_LEFT * sizes[len(sizes) // 2])
        usual = ImageStat.Stat(likely, written).mean[0]
        for piece in pieces(stays):
            part = (piece.left, piece.top, piece.right, piece.bottom)
            if overlap(part, box) is None:
                continue
            # A stretch of the outline itself is taken for a letter now and then, but never as surely.
            if is_letter(piece, least) and ImageStat.Stat(likely.crop(part), stays.crop(part)).mean[0] >= AS_SURE * usual:
                found.paste(letters.crop(part), part)
        return found

    def _margin(self, box: Box) -> int:
        return _within(round(min(_sides(box)) * STROKE_MARGIN), STROKE_MARGIN_PX)

    def try_out(self) -> None:
        blank = Image.new("RGB", (64, 64), "white")
        self._letters(blank, (16, 16, 48, 48))
        self._filled(blank, Image.new("L", blank.size, 255))

    def release(self) -> None:
        self._strokes.release()
        self._fill.release()

    def _letters(self, picture: Image.Image, box: Box) -> Image.Image:
        return _surely(self._likely(picture, box))

    def _likely(self, picture: Image.Image, box: Box) -> Image.Image:
        part = _around(box, _within(round(min(_sides(box)) * SEEN_AROUND), SEEN_AROUND_PX), picture.size)
        place = Image.new("L", picture.size, 0)
        place.paste(255, box)
        with self._lock:
            found = self._strokes.ask(*_fitted(picture.crop(part), place.crop(part), STROKES_STEP))
        assert isinstance(found, Image.Image)
        likely = Image.new("L", picture.size, 0)
        likely.paste(found.resize(_sides(part), Image.Resampling.BILINEAR), part)
        return likely

    def _filled(self, picture: Image.Image, holes: Image.Image) -> Image.Image:
        hole = holes.getbbox()
        assert hole is not None
        part = _around(hole, max(FILL_MARGIN_PX, round(max(_sides(hole)) * FILL_MARGIN)), picture.size)
        answer = self._fill.ask(*_fitted(picture.crop(part), holes.crop(part), FILL_STEP))
        assert isinstance(answer, Image.Image)
        original = picture.convert("RGB")
        filled = original.copy()
        filled.paste(answer.resize(_sides(part), Image.Resampling.BICUBIC), part)
        # The rim is mixed with the original later, so it needs the new drawing as well.
        return Image.composite(filled, original, grown(holes, 3))


def _surely(likely: Image.Image) -> Image.Image:
    return likely.point(lambda value: 255 if value >= SURE_STROKE else 0)


def _own(size: tuple[int, int], box: Box, others: tuple[Box, ...]) -> Image.Image:
    """Where only this text can be."""
    own = Image.new("L", size, 0)
    own.paste(255, with_strokes(box))
    for other in others:
        own.paste(0, other)
    if own.crop(box).getbbox() is None:
        own.paste(255, box)
    return own


def _fitted(picture: Image.Image, mask: Image.Image, step: int) -> tuple[Image.Image, Image.Image]:
    scale = min(1.0, LONGEST_SIDE / max(picture.size))
    width, height = (max(step, round(side * scale / step) * step) for side in picture.size)
    small = mask.resize((width, height), Image.Resampling.BILINEAR).point(lambda value: 255 if value else 0)
    return picture.convert("RGB").resize((width, height), Image.Resampling.LANCZOS), small


def _without_holes(mask: Image.Image) -> Image.Image:
    """The core of a thick stroke is often missed; left standing it would become a dark blot."""
    coarse = mask.reduce(_COARSE).point(lambda value: 255 if value else 0)
    framed = Image.new("L", (coarse.width + 2, coarse.height + 2), 0)
    framed.paste(coarse, (1, 1))
    ImageDraw.floodfill(framed, (0, 0), _OUTSIDE)
    holes = framed.crop((1, 1, coarse.width + 1, coarse.height + 1)).point(lambda value: 0 if value else 255)
    holes = holes.resize((coarse.width * _COARSE, coarse.height * _COARSE), Image.Resampling.NEAREST)
    return ImageChops.lighter(mask, grown(holes.crop((0, 0, *mask.size)), _COARSE))


def _around(box: Box, by: int, size: tuple[int, int]) -> Box:
    part = overlap((box[0] - by, box[1] - by, box[2] + by, box[3] + by), (0, 0, *size))
    assert part is not None
    return part


def _sides(box: Box) -> tuple[int, int]:
    return box[2] - box[0], box[3] - box[1]


def _within(value: int, limits: tuple[int, int]) -> int:
    return min(limits[1], max(limits[0], value))


def _count(mask: Image.Image) -> float:
    return ImageStat.Stat(mask).sum[0] / 255
