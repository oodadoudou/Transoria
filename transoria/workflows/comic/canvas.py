from __future__ import annotations

import threading
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass

from PIL import Image

from transoria.formats.comic_folder import ComicFolder, ComicPage, StripSlot, load_page, strip_layout


Box = tuple[int, int, int, int]

STRIP = "strip"
PAGED = "paged"
LAYOUTS = (STRIP, PAGED)
_CACHED_PAGES = 4


@dataclass(frozen=True)
class Canvas:
    """The surface text regions live on: a whole chapter for strips, one page otherwise."""

    id: str
    slots: tuple[StripSlot, ...]

    @property
    def width(self) -> int:
        return max(slot.x + slot.page.width for slot in self.slots)

    @property
    def height(self) -> int:
        return self.slots[-1].y + self.slots[-1].page.height

    def slots_in(self, box: Box) -> tuple[StripSlot, ...]:
        first = max(0, bisect_right(self.slots, box[1], key=lambda slot: slot.y) - 1)
        last = bisect_left(self.slots, box[3], key=lambda slot: slot.y)
        return tuple(slot for slot in self.slots[first:last] if overlap(box, slot_box(slot)) is not None)

    def printable_area(self, box: Box) -> Box | None:
        """Around `box`, the rectangle that lies on pages only; narrower pages leave gaps at the sides."""
        frames = [slot_box(slot) for slot in self.slots_in(box)]
        if not frames:
            return None
        left, right = max(frame[0] for frame in frames), min(frame[2] for frame in frames)
        return (left, frames[0][1], right, frames[-1][3])


class PageReader:
    def __init__(self, folder: ComicFolder) -> None:
        self._folder = folder
        self._pages: OrderedDict[str, Image.Image] = OrderedDict()
        self._lock = threading.Lock()

    def page(self, page: ComicPage) -> Image.Image:
        key = page.relative_path
        with self._lock:
            if key not in self._pages:
                self._pages[key] = to_colour(load_page(self._folder, page))
                if len(self._pages) > _CACHED_PAGES:
                    self._pages.popitem(last=False)
            self._pages.move_to_end(key)
            return self._pages[key]

    def crop(self, canvas: Canvas, box: Box) -> Image.Image:
        picture = Image.new("RGB", (box[2] - box[0], box[3] - box[1]), "white")
        for slot in canvas.slots_in(box):
            shared = overlap(box, slot_box(slot))
            assert shared is not None
            piece = self.page(slot.page).crop(shift(shared, -slot.x, -slot.y))
            mask = piece.getchannel("A") if piece.mode == "RGBA" else None
            picture.paste(piece, (shared[0] - box[0], shared[1] - box[1]), mask)
        return picture


def build_canvases(folder: ComicFolder, layout: str) -> tuple[Canvas, ...]:
    if layout == STRIP:
        return tuple(Canvas(chapter.relative_dir, strip_layout(chapter)) for chapter in folder.chapters)
    return tuple(
        Canvas(page.relative_path, (StripSlot(page=page, x=0, y=0, joins_previous=False),))
        for chapter in folder.chapters
        for page in chapter.pages
    )


def to_colour(image: Image.Image) -> Image.Image:
    has_alpha = "A" in image.getbands() or "transparency" in image.info
    return image.convert("RGBA" if has_alpha else "RGB")


def slot_box(slot: StripSlot) -> Box:
    return (slot.x, slot.y, slot.x + slot.page.width, slot.y + slot.page.height)


def page_of(canvas: Canvas, box: Box) -> ComicPage:
    """A text across a page cut belongs to the page that shows most of it."""

    def shown(slot: StripSlot) -> int:
        part = overlap(box, slot_box(slot))
        return part[3] - part[1] if part else 0

    return max(canvas.slots_in(box) or canvas.slots[:1], key=shown).page


def shift(box: Box, dx: int, dy: int) -> Box:
    return (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)


def overlap(a: Box, b: Box) -> Box | None:
    box = (max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3]))
    return box if box[0] < box[2] and box[1] < box[3] else None


def area(box: Box) -> int:
    return (box[2] - box[0]) * (box[3] - box[1])


def union(a: Box, b: Box) -> Box:
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3]))
