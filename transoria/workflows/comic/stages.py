from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageStat

from transoria.domain import Language
from transoria.workflows.comic.canvas import Box, overlap, shift, union
from transoria.workflows.comic.project import REGION_KINDS, Character, Term, is_storable


FLAT_BACKGROUND_TOLERANCE = 12
MIN_FLAT_EDGE = 0.6
REDRAWN_DIFFERENCE = 24
TAKEN_DIFFERENCE = 8
MAX_REDRAWN_AROUND = 0.02
MIN_REDRAWN_INSIDE = 0.02
CLIPPED_LEVELS = 5
_BORDER_PX = 2
_OUTSIDE = 128


class PainterUnavailable(RuntimeError):
    """The painting service turned the call away without charging: bad key, no quota, no connection."""


class ComicStageError(RuntimeError):
    """A failure on one item; the run records it and carries on.

    Adapters use this only for trouble with that item. A rejected key or a dead network must be raised
    as something else: it stops the run, which can be resumed, instead of failing every item in turn.
    """


class TranslationStopped(RuntimeError):
    """What stops the run came after some lines of the batch were answered, and those are paid for."""

    def __init__(self, answers: dict[str, str], cause: Exception) -> None:
        super().__init__(str(cause))
        self.answers = answers
        self.cause = cause


class SceneRefused(ComicStageError):
    """The model will not look at this scene, and would not the next time either."""


class PainterBusy(PainterUnavailable):
    """Too many pictures at once for the service; nothing was charged."""


class PainterUnfit(RuntimeError):
    """One painting after the other was no use, so this model is not asked, and paid, any further."""


class PictureUnwelcome(ComicStageError):
    """What the picture shows is against the service's rules; this says nothing about the painter."""


class PictureNotAccepted(ComicStageError):
    """The painting service rejected the request before doing any work, so nothing was charged."""


@dataclass(frozen=True)
class DetectedText:
    box: Box
    area: Box
    kind: str = "dialogue"


@dataclass(frozen=True)
class Recognized:
    text: str
    confidence: float = 1.0
    kind: str = ""


@dataclass(frozen=True)
class TextLine:
    id: str
    kind: str
    text: str
    translation: str = ""
    speaker: str = ""
    wish: str = ""


@dataclass(frozen=True)
class SceneView:
    """A part of the comic with its texts numbered on the picture."""

    picture: Image.Image
    lines: tuple[TextLine, ...]


@dataclass(frozen=True)
class SceneRead:
    summary: str
    characters: tuple[Character, ...] = ()
    names: tuple[str, ...] = ()
    speakers: Mapping[str, str] = field(default_factory=dict)
    corrections: Mapping[str, str] = field(default_factory=dict)
    # Marks that others put on the page, and whose they are.
    outside: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class StoryReview:
    """What only shows once the whole comic is known. Only the lines that change are listed."""

    characters: tuple[Character, ...] = ()
    speakers: Mapping[str, str] = field(default_factory=dict)
    spelling: Mapping[str, Mapping[str, str]] = field(default_factory=dict)


@dataclass(frozen=True)
class StoryNotes:
    """What the translator should know about the lines it is given."""

    scenes: tuple[str, ...] = ()
    people: tuple[Character, ...] = ()
    names: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TightLine:
    """A translation that is too long, and how many characters there is room for."""

    id: str
    text: str
    translation: str
    most: int
    speaker: str = ""


class Stage(Protocol):
    def release(self) -> None:
        """Free the model; called as soon as its stage ends."""


class Detector(Stage, Protocol):
    def detect(self, image: Image.Image) -> list[DetectedText]: ...


class Recognizer(Stage, Protocol):
    def recognize(self, image: Image.Image, language: Language) -> Recognized: ...


class PictureReader(Stage, Protocol):
    async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
        """Answers by position; a picture without an answer stays unsure."""


class StoryReader(Stage, Protocol):
    async def meet_cast(self, novel: str, target: Language) -> str:
        """Who is who in the novel, short enough to go along with every scene."""

    async def read_scene(
        self,
        views: tuple[SceneView, ...],
        known: tuple[Character, ...],
        earlier: tuple[str, ...],
        cast: str,
        source: Language,
        target: Language,
    ) -> SceneRead: ...

    async def review(
        self,
        lines: tuple[TextLine, ...],
        people: tuple[Character, ...],
        scenes: tuple[str, ...],
        cast: str,
        source: Language,
        target: Language,
    ) -> StoryReview:
        """`lines` carry the id of the person thought to speak."""


class TermReader(Stage, Protocol):
    async def ordinary_words(self, names: Mapping[str, tuple[str, ...]], source: Language) -> set[str]:
        """Which of these names, given with lines that use them, are no names there."""

    async def choose_names(
        self,
        names: Mapping[str, tuple[str, ...]],
        people: tuple[Character, ...],
        novel: str,
        source: Language,
        target: Language,
    ) -> dict[str, str]:
        """How each name (given with lines that use it) is written in the target language."""

    async def find_terms(
        self, lines: tuple[str, ...], known: Mapping[str, str], novel: str, source: Language, target: Language
    ) -> dict[str, Term]:
        """Recurring words in these lines, and what the known ones among them are."""


class Translator(Stage, Protocol):
    async def translate(
        self,
        lines: tuple[TextLine, ...],
        before: tuple[TextLine, ...],
        source: Language,
        target: Language,
        notes: StoryNotes,
    ) -> dict[str, str]: ...


class Checker(Stage, Protocol):
    async def check(
        self,
        lines: tuple[TextLine, ...],
        before: tuple[TextLine, ...],
        source: Language,
        target: Language,
        notes: StoryNotes,
    ) -> dict[str, str]:
        """Only the lines that have to change. Those without an id are there to be read along."""


class Shortener(Stage, Protocol):
    async def shorten(
        self, lines: tuple[TightLine, ...], source: Language, target: Language, notes: StoryNotes
    ) -> dict[str, tuple[str, ...]]:
        """Several shorter versions of each line, for a model does not know how long what it writes is."""


class Eraser(Stage, Protocol):
    def erase(self, image: Image.Image) -> Image.Image: ...


class Filler(Stage, Protocol):
    def fill(self, picture: Image.Image, box: Box, others: Iterable[Box] = ()) -> Painting:
        """Draws what the text in `box` covers; refused when part of the text would stay."""

    def is_left(self, before: Image.Image, after: Image.Image, box: Box, others: Iterable[Box] = ()) -> bool:
        """Whether there are still letters, or new ones."""

    def finished(self, picture: Image.Image, painting: Painting, box: Box, others: Iterable[Box] = ()) -> Painting:
        """The painting without single letters that stayed in it whole."""


class Painter(Stage, Protocol):
    async def remove_text(self, picture: Image.Image, text: str, box: Box) -> Image.Image:
        """The same picture without the lettering in `box`, redrawn by a paid model."""


def checked_detections(found: object, size: tuple[int, int]) -> list[DetectedText]:
    if not isinstance(found, list):
        raise ComicStageError("the detector returned no list")
    frame = (0, 0, *size)
    checked = []
    for text in found:
        if not isinstance(text, DetectedText) or text.kind not in REGION_KINDS:
            raise ComicStageError("the detector returned an unknown kind of text")
        box = overlap(_whole_pixels(text.box), frame)
        if box is not None:
            room = overlap(_whole_pixels(text.area), frame) or box
            checked.append(DetectedText(box=box, area=union(room, box), kind=text.kind))
    return checked


def checked_string(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ComicStageError(f"{what} returned no text")
    if not is_storable(value):
        raise ComicStageError(f"{what} returned broken characters")
    return value.strip()


def checked_recognition(answer: object) -> Recognized:
    if not isinstance(answer, Recognized) or not isinstance(answer.confidence, (int, float)):
        raise ComicStageError("the recognizer returned no text")
    if answer.kind and answer.kind not in REGION_KINDS:
        raise ComicStageError("the recognizer returned an unknown kind of text")
    text = checked_string(answer.text, "the recognizer")
    return Recognized(text, float(answer.confidence), answer.kind)


def _whole_pixels(box: object) -> Box:
    try:
        left, top, right, bottom = (float(value) for value in box)  # type: ignore[attr-defined]
        return (math.floor(left), math.floor(top), math.ceil(right), math.ceil(bottom))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ComicStageError("the detector returned a malformed box") from exc


class FlatFillEraser:
    """Erases text on a flat background; anything busier is refused instead of smeared."""

    def erase(self, image: Image.Image) -> Image.Image:
        cleaned = split_surroundings(image)
        if cleaned is None:
            raise ComicStageError("background is not a flat colour")
        colour, outside = cleaned
        return Image.composite(image.convert("RGB"), Image.new("RGB", image.size, colour), outside)

    def release(self) -> None:
        return None


def split_surroundings(image: Image.Image) -> tuple[tuple[int, int, int], Image.Image] | None:
    """The flat colour behind the text, and a mask of what enters from the edge, such as a balloon's outline.

    None when the edge is not mostly one colour, or when something from the edge reaches the middle,
    where it can no longer be told from the text.
    """
    rgb = image.convert("RGB")
    width, height = rgb.size
    ring = Image.new("L", rgb.size, 255)
    if width > 2 * _BORDER_PX and height > 2 * _BORDER_PX:
        ring.paste(0, (_BORDER_PX, _BORDER_PX, width - _BORDER_PX, height - _BORDER_PX))
    red, green, blue = ImageStat.Stat(rgb, ring).median
    colour = (int(red), int(green), int(blue))
    bands = ImageChops.difference(rgb, Image.new("RGB", rgb.size, colour)).split()
    difference = ImageChops.lighter(ImageChops.lighter(bands[0], bands[1]), bands[2])
    marks = difference.point(lambda value: 255 if value > FLAT_BACKGROUND_TOLERANCE else 0)
    if ImageStat.Stat(marks, ring).mean[0] > 255 * (1 - MIN_FLAT_EDGE):
        return None
    outside = reached_from_edge(marks)
    # Specks in the drawing can link a letter to the edge; what only they connect is still text.
    strong = difference.getextrema()[1] // 2
    solid = difference.point(lambda value: 255 if value > max(strong, FLAT_BACKGROUND_TOLERANCE) else 0)
    solid = solid.filter(ImageFilter.MedianFilter(3))
    letters = ImageChops.subtract(solid, reached_from_edge(solid)).filter(ImageFilter.MaxFilter(5))
    outside = ImageChops.subtract(outside, letters)
    middle = (width // 4, height // 4, width - width // 4, height - height // 4)
    if outside.crop(middle).getbbox() is not None:
        return None
    # The soft rim of an outline is lighter than the tolerance and would leave a hard step.
    return colour, outside.filter(ImageFilter.MaxFilter(3))


def reached_from_edge(marks: Image.Image) -> Image.Image:
    width, height = marks.size
    edge = [(x, y) for x in range(width) for y in (0, height - 1)]
    return _reached(marks, edge + [(x, y) for y in range(height) for x in (0, width - 1)])


def _reached(marks: Image.Image, start: Iterable[tuple[int, int]]) -> Image.Image:
    filled = marks.copy()
    pixels = filled.load()
    for point in start:
        if pixels[point] == 255:
            ImageDraw.floodfill(filled, point, _OUTSIDE)
    return filled.point(lambda value: 255 if value == _OUTSIDE else 0)


@dataclass(frozen=True)
class Painting:
    """What a painter changed, see-through where nothing did, and where it goes."""

    picture: Image.Image
    box: Box
    problem: str = ""


def painted_patch(picture: Image.Image, painted: Image.Image, box: Box, others: Iterable[Box] = ()) -> Painting:
    """The painted background of the text in `box`, with the strokes that lead out of it.

    `others` are texts beside it: a painter often clears the same word there too, which does no harm.
    """
    original, others = picture.convert("RGB"), tuple(others)
    if painted.size != original.size:
        raise ComicStageError(f"the painter returned {painted.size}, expected {original.size}")
    beside = tuple(map(with_strokes, others))
    around = _all_but(original.size, (box, *beside))
    if around.getbbox() is None:
        around = _all_but(original.size, (box,))
    painted = _same_tone(painted.convert("RGB"), original, around)
    bands = ImageChops.difference(original, painted).split()
    difference = ImageChops.lighter(ImageChops.lighter(bands[0], bands[1]), bands[2])
    # Redrawn lines sit a hair off the old ones; only solid changes count.
    solid = difference.filter(ImageFilter.MedianFilter(5)).point(lambda value: 255 if value > REDRAWN_DIFFERENCE else 0)
    strokes = _leading_out(solid, box, others)
    inside = difference.crop(box).point(lambda value: 255 if value > REDRAWN_DIFFERENCE else 0)
    problem = ""
    if ImageStat.Stat(ImageChops.subtract(solid, strokes), around).mean[0] > 255 * MAX_REDRAWN_AROUND:
        problem = "the painter changed the picture around the text"
    elif ImageStat.Stat(inside).mean[0] < 255 * MIN_REDRAWN_INSIDE:
        problem = "the painter left the text in place"
    changed = difference.point(lambda value: 255 if value > TAKEN_DIFFERENCE else 0)
    soft = changed.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(1))
    taken = strokes.filter(ImageFilter.MaxFilter(9)).filter(ImageFilter.GaussianBlur(2))
    for other in others:
        taken.paste(0, other)
    taken.paste(255, box)
    whole = taken.getbbox() or box
    painted.putalpha(ImageChops.darker(soft, taken))
    return Painting(painted.crop(whole), whole, problem)


def _leading_out(solid: Image.Image, box: Box, others: Iterable[Box]) -> Image.Image:
    """The changes just outside `box` that go on from those inside it."""
    reach = overlap(with_strokes(box), (0, 0, *solid.size))
    assert reach is not None
    marks = solid.copy()
    for other in others:
        marks.paste(0, other)
    marks.paste(solid.crop(box), box)
    # Only the rim is needed to start from; filling the letters themselves takes long.
    marks.paste(0, (box[0] + 1, box[1] + 1, max(box[0] + 1, box[2] - 1), max(box[1] + 1, box[3] - 1)))
    left, top, right, bottom = shift(box, -reach[0], -reach[1])
    ring = marks.crop(reach)
    rim = [(x, y) for x in range(left, right) for y in (top, bottom - 1)]
    rim += [(x, y) for y in range(top, bottom) for x in (left, right - 1)]
    found = Image.new("L", solid.size, 0)
    found.paste(_reached(ring, rim), reach)
    found.paste(0, box)
    return found


def _all_but(size: tuple[int, int], boxes: Iterable[Box]) -> Image.Image:
    mask = Image.new("L", size, 255)
    for box in boxes:
        mask.paste(0, box)
    return mask


def with_strokes(box: Box) -> Box:
    """Drawn letters and their glow reach past the box around them."""
    more = min(box[2] - box[0], box[3] - box[1]) // 4
    return (box[0] - more, box[1] - more, box[2] + more, box[3] + more)


def _same_tone(painted: Image.Image, original: Image.Image, around: Image.Image) -> Image.Image:
    """A slight overall colour shift would show as a rectangle once the patch is back on the page."""
    return Image.merge(
        "RGB", [_same_level(new, old, around) for new, old in zip(painted.split(), original.split(), strict=True)]
    )


def _same_level(painted: Image.Image, original: Image.Image, around: Image.Image) -> Image.Image:
    # Pure white and black hit the end of the scale, so they say nothing about the shift and did not follow it.
    unclipped = painted.point(lambda value: 255 if CLIPPED_LEVELS < value < 255 - CLIPPED_LEVELS else 0)
    measured = ImageChops.darker(around, unclipped)
    if measured.getbbox() is None:
        return painted
    drift = round(ImageStat.Stat(painted, measured).mean[0] - ImageStat.Stat(original, measured).mean[0])
    if drift > 0:
        return painted.point(lambda value: value if value >= 255 - CLIPPED_LEVELS else value - drift)
    return painted.point(lambda value: value if value <= CLIPPED_LEVELS else value - drift)

