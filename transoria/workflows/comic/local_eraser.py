from __future__ import annotations

import re
from dataclasses import dataclass
from math import dist, inf

from PIL import Image, ImageChops, ImageFilter, ImageStat

from transoria.workflows.comic.stages import FLAT_BACKGROUND_TOLERANCE, ComicStageError, FlatFillEraser, reached_from_edge


MIN_INK_CONTRAST = 40
INK_SHARE = 0.35
THICKEST_STROKE_PX = 32
MARGINS_PX = (2, 4, 6, 8)
PROBE_PX = 4
MAX_MISS = 7
FAR_OFF = 24
MAX_FAR_OFF = 0.06
MAX_LEFT = 0.03
LINE_CONTRAST = 90
FAINT_LINE_CONTRAST = 60
MAX_CUT = 0.001
SMALLEST_FRAME_PX = 24
FRAME_THICKNESS = 0.04
SMALLEST_LETTER_PX = 10
LETTER_THICKNESS = 0.07
CUT_LETTER = 0.4
FEWEST_PIECES = 5
LONG_LINE = 0.6
SMALL_DOT_PX = 8
LARGEST_DOT_PX = 14
ROUND = 0.6
FEWEST_DOTS = 30
PX_PER_DOT = 400
WIDEST_GAP_PX = 20
REGULAR = 0.7
LEAST_SHADING = 4
_KNOWN = 96
_MIN_PROBE = 0.004
_RUN = re.compile(rb"\xff+")


class LocalEraser(FlatFillEraser):
    """Also erases text on soft backgrounds, such as a balloon the drawing shines through."""

    def erase(self, image: Image.Image) -> Image.Image:
        # Filled with one colour, a pattern would turn into a white block and a gradient into a visible one.
        if is_dotted(image):
            return _erase_softly(image.convert("RGB"))
        if _is_shaded(image):
            try:
                return _erase_softly(image.convert("RGB"))
            except ComicStageError:
                return super().erase(image)
        try:
            return super().erase(image)
        except ComicStageError:
            return _erase_softly(image.convert("RGB"))


def _is_dot(piece: Piece) -> bool:
    width, height = piece.right - piece.left, piece.bottom - piece.top
    # Small print has letters of the size of a coarse dot, but they are not round and full.
    is_round = abs(width - height) <= 2 and piece.area >= ROUND * width * height
    return max(width, height) <= (LARGEST_DOT_PX if is_round else SMALL_DOT_PX)


def _is_shaded(image: Image.Image) -> bool:
    """Whether the background is a little lighter or darker at one edge than at another."""
    rgb, (width, height) = image.convert("RGB"), image.size
    edges = ((0, 0, width, 2), (0, height - 2, width, height), (0, 0, 2, height), (width - 2, 0, width, height))
    levels = [ImageStat.Stat(rgb.crop(edge)).median for edge in edges]
    apart = max(max(band) - min(band) for band in zip(*levels, strict=True))
    return LEAST_SHADING <= apart <= 2 * FLAT_BACKGROUND_TOLERANCE


def is_dotted(image: Image.Image) -> bool:
    """Whether there is a pattern of dots behind the text, as printed comics use for shades."""
    least = max(FEWEST_DOTS, image.width * image.height / PX_PER_DOT)
    for ink in _inks(image.convert("RGB"), MIN_INK_CONTRAST):
        dots = [piece for piece in pieces(ink) if _is_dot(piece)]
        if len(dots) >= least and _is_regular(dots):
            return True
    return False


def _is_regular(dots: list[Piece]) -> bool:
    """Whether most dots are equally far from the next one; small print and the noise of a JPEG are not."""
    places: dict[tuple[int, int], list[tuple[float, float]]] = {}
    middles = [((dot.left + dot.right) / 2, (dot.top + dot.bottom) / 2) for dot in dots]
    for x, y in middles:
        places.setdefault((int(x // WIDEST_GAP_PX), int(y // WIDEST_GAP_PX)), []).append((x, y))
    gaps = []
    for x, y in middles:
        column, row = int(x // WIDEST_GAP_PX), int(y // WIDEST_GAP_PX)
        around = [places.get((column + right, row + down), []) for right in (-1, 0, 1) for down in (-1, 0, 1)]
        gaps.append(min((dist((x, y), other) for near in around for other in near if other != (x, y)), default=inf))
    usual = sorted(gaps)[len(gaps) // 2]
    return sum(abs(gap - usual) <= max(0.75, 0.12 * usual) for gap in gaps if gap < inf) > REGULAR * len(gaps)


def _erase_softly(image: Image.Image) -> Image.Image:
    reason = "the text cannot be told from the drawing"
    for letters, outside in _readings(image):
        lines = grown(outside, 2)
        for margin in MARGINS_PX:
            covered = ImageChops.subtract(grown(letters, margin), lines)
            if not _is_predictable(image, covered, lines):
                reason = "the background is too busy to fill"
                continue
            # The rim of a white border is fainter than the border; the pixels just outside were tested as well.
            covered = ImageChops.subtract(grown(covered, 1), lines)
            filled = _filled(image, ImageChops.lighter(covered, lines))
            erased = Image.composite(filled, image, _soft(covered, lines))
            left = [ImageChops.subtract(ink, lines) for ink in _inks(erased, MIN_INK_CONTRAST)]
            near = _count(ImageChops.multiply(ImageChops.lighter(*left), grown(covered, PROBE_PX)))
            words = max(sum(piece.area for piece in pieces(ink) if _is_word(piece, image.size)) for ink in left)
            missed = max(near, words)
            faint_cut = _cut(image, erased, covered, FAINT_LINE_CONTRAST) <= MAX_CUT * _count(letters)
            if missed <= MAX_LEFT * _count(letters) and faint_cut and _cut(image, erased, covered, LINE_CONTRAST) <= 1:
                return erased
            reason = "part of the text or of the drawing would be lost"
    raise ComicStageError(reason)


def _readings(image: Image.Image) -> list[tuple[Image.Image, Image.Image]]:
    """What may be the letters: thin strokes darker or lighter than their surroundings, without what enters from the edge.

    Of dark letters the light strokes are only the gaps between them, so the smaller find is tried first.
    """
    width, height = image.size
    middle = (width // 4, height // 4, width - width // 4, height - height // 4)
    found = []
    grey = image.convert("L")
    usual = ImageStat.Stat(grey).median[0]
    for strokes in _strokes(grey):
        threshold = max(MIN_INK_CONTRAST, round(strokes.getextrema()[1] * INK_SHARE))
        ink = _above(strokes, threshold)
        outside = reached_from_edge(ink)
        letters = ImageChops.subtract(ink, outside)
        if letters.getbbox() is None:
            continue
        parts = pieces(letters)
        if any(map(_is_frame, parts)) or _has_long_line(parts):
            if abs(ImageStat.Stat(grey, letters).mean[0] - usual) > MIN_INK_CONTRAST:
                # The other strokes are only what lies between these, and would take the drawing along.
                return []
            continue
        least = max(SMALLEST_LETTER_PX, CUT_LETTER * max(piece.smaller_side for piece in parts))
        cut_off = [piece for piece in pieces(outside) if is_letter(piece, least) and piece.edges(image.size) < 2]
        if not cut_off and outside.crop(middle).getbbox() is None:
            found.append((letters, outside))
    return sorted(found, key=lambda item: _count(item[0]))


@dataclass(frozen=True)
class Piece:
    left: int
    top: int
    right: int
    bottom: int
    area: int

    @property
    def smaller_side(self) -> int:
        return min(self.right - self.left, self.bottom - self.top)

    @property
    def thickness(self) -> float:
        """Of the stroke, as a part of the size, if it went once around."""
        return self.area / (2 * (self.right - self.left + self.bottom - self.top)) / self.smaller_side

    def edges(self, size: tuple[int, int]) -> int:
        """How many edges it touches; a balloon's outline shows in the corners, a line of text is cut by one edge."""
        return (self.left == 0) + (self.top == 0) + (self.right == size[0]) + (self.bottom == size[1])


def _is_frame(piece: Piece) -> bool:
    return piece.smaller_side >= SMALLEST_FRAME_PX and piece.thickness < FRAME_THICKNESS


def _has_long_line(parts: list[Piece]) -> bool:
    """One piece along most of the text while the rest is made of many: an underline, or a line through the letters."""
    width = max(piece.right for piece in parts) - min(piece.left for piece in parts)
    longest = max(piece.right - piece.left for piece in parts)
    return len(parts) >= FEWEST_PIECES and longest > LONG_LINE * width


def _is_word(piece: Piece, size: tuple[int, int]) -> bool:
    return is_letter(piece, SMALLEST_LETTER_PX) and not piece.edges(size)


def is_letter(piece: Piece, least_px: float) -> bool:
    return piece.smaller_side >= least_px and piece.thickness > LETTER_THICKNESS


def pieces(mask: Image.Image) -> list[Piece]:
    """The connected parts of a mask."""
    pixels, width = mask.tobytes(), mask.width
    parents: list[int] = []
    runs: list[tuple[int, int, int]] = []

    def root(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    above: list[int] = []
    for y in range(mask.height):
        here = []
        waiting = 0
        for run in _RUN.finditer(pixels, y * width, (y + 1) * width):
            left, right = run.start() - y * width, run.end() - y * width
            number = len(runs)
            runs.append((y, left, right))
            parents.append(number)
            here.append(number)
            while waiting < len(above) and runs[above[waiting]][2] < left:
                waiting += 1
            touching = waiting
            while touching < len(above) and runs[above[touching]][1] <= right:
                parents[root(above[touching])] = root(number)
                touching += 1
        above = here
    joined: dict[int, list[tuple[int, int, int]]] = {}
    for number, run in enumerate(runs):
        joined.setdefault(root(number), []).append(run)
    return [
        Piece(
            min(left for _, left, _ in part),
            part[0][0],
            max(right for _, _, right in part),
            part[-1][0] + 1,
            sum(right - left for _, left, right in part),
        )
        for part in joined.values()
    ]


def _strokes(image: Image.Image) -> tuple[Image.Image, Image.Image]:
    half = THICKEST_STROKE_PX // 2
    dark = ImageChops.subtract(_eroded(grown(image, half), half), image)
    light = ImageChops.subtract(image, grown(_eroded(image, half), half))
    return dark, light


def _cut(image: Image.Image, erased: Image.Image, covered: Image.Image, least: int) -> float:
    """How much of a line went missing right where the rest of it still stands."""
    stands = ImageChops.subtract(ink_in(erased, least), covered)
    gone = ImageChops.multiply(ink_in(image, least), covered)
    return _count(ImageChops.multiply(gone, grown(stands, 1)))


def ink_in(image: Image.Image, least: int) -> Image.Image:
    """Thin strokes darker or lighter than their surroundings."""
    return ImageChops.lighter(*_inks(image, least))


def _inks(image: Image.Image, least: int) -> list[Image.Image]:
    """Dark and light strokes in any colour: a red word on green can be as bright as what is behind it."""
    bands = [strokes.split() for strokes in _strokes(image)]
    return [_above(ImageChops.lighter(ImageChops.lighter(red, green), blue), least) for red, green, blue in bands]


def _above(image: Image.Image, least: int) -> Image.Image:
    return image.point(lambda value: 255 if value > least else 0)


def _count(mask: Image.Image) -> float:
    return ImageStat.Stat(mask).sum[0] / 255


def _is_predictable(image: Image.Image, covered: Image.Image, lines: Image.Image) -> bool:
    """Whether the pixels next to the letters can be told from those further away; then those under them can too."""
    wider = grown(covered, PROBE_PX)
    probe = ImageChops.subtract(ImageChops.subtract(wider, covered), lines)
    if ImageStat.Stat(probe).mean[0] < 255 * _MIN_PROBE:
        return False
    bands = ImageChops.difference(image, _filled(image, ImageChops.lighter(wider, lines))).split()
    miss = ImageChops.lighter(ImageChops.lighter(bands[0], bands[1]), bands[2])
    far = _above(miss, FAR_OFF)
    return ImageStat.Stat(miss, probe).mean[0] <= MAX_MISS and ImageStat.Stat(far, probe).mean[0] <= 255 * MAX_FAR_OFF


def _filled(image: Image.Image, holes: Image.Image) -> Image.Image:
    """Closes the holes from what surrounds them: coarse colours first, then finer ones nearer the rim."""
    levels = [image.copy()]
    levels[0].putalpha(ImageChops.invert(holes))
    while min(levels[-1].size) > 1 and levels[-1].getchannel("A").getextrema()[0] < 255:
        size = tuple((side + 1) // 2 for side in levels[-1].size)
        smaller = levels[-1].resize(size, Image.Resampling.BOX)
        smaller.putalpha(smaller.getchannel("A").point(lambda value: 255 if value >= _KNOWN else 0))
        levels.append(smaller)
    average = tuple(round(value) for value in ImageStat.Stat(image, ImageChops.invert(holes)).mean)
    filled = Image.new("RGB", levels[-1].size, average)
    for level in reversed(levels):
        coarse = filled.resize(level.size, Image.Resampling.BICUBIC)
        filled = Image.composite(level.convert("RGB"), coarse, level.getchannel("A"))
    for radius in (6, 3, 1.5):
        filled = Image.composite(filled.filter(ImageFilter.GaussianBlur(radius)), image, holes)
    return filled


def _soft(covered: Image.Image, lines: Image.Image) -> Image.Image:
    return ImageChops.subtract(ImageChops.lighter(covered, covered.filter(ImageFilter.GaussianBlur(1))), lines)


def grown(image: Image.Image, by: int) -> Image.Image:
    """The brightest within `by` pixels; doubling the window is far quicker than a filter of that size."""
    wide = (image.width + 2 * by, image.height + 2 * by)
    found = Image.new(image.mode, wide)
    found.paste(image, (0, 0))
    for right, down in ((1, 0), (0, 1)):
        window = 1
        while window < 2 * by + 1:
            step = min(window, 2 * by + 1 - window)
            found = ImageChops.lighter(found, ImageChops.offset(found, right * step, down * step))
            window += step
    return found.crop((by, by, by + image.width, by + image.height))


def _eroded(image: Image.Image, by: int) -> Image.Image:
    return ImageChops.invert(grown(ImageChops.invert(image), by))
