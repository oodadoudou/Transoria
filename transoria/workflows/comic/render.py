from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from statistics import median

from PIL import Image, ImageChops, ImageStat

from transoria.formats.comic_folder import StripSlot, export_comic_folder
from transoria.workflows.comic.canvas import Box, Canvas, PageReader, area, overlap, shift, slot_box, union
from transoria.workflows.comic.lettering import (
    MIN_FONT_PX,
    Lettering,
    draw_lettering,
    fit_beside,
    fit_text,
    letters_box,
    missing_glyphs,
)
from transoria.workflows.comic.lines import on_one_line
from transoria.workflows.comic.project import (
    CHINESE,
    SURE_CONFIDENCE,
    VERTICAL,
    ComicProject,
    ComicProjectError,
    ComicSettings,
    Region,
)
from transoria.workflows.comic.stages import split_surroundings
from transoria.workflows.comic.typeface import (
    HAN_LANGUAGES,
    Face,
    choose_face,
    ink_colours,
    inside_of,
    is_one_column,
    is_patterned,
    read_look,
    removed_strokes,
    starts_even,
    without_dots,
)
from transoria.workflows.comic.writing import is_left_over, stays_as_it_is


MAX_FONT_PX = 160
HEAVY_STEM = 0.12
_MUCH_MORE_ROOM = 1.1
_KEEPS_ORIGINAL = frozenset(
    {"no_text_found", "page_read_only", "unsure_reading", "missing_glyphs", "does_not_fit", "not_erased", "not_repainted"}
)
_STILL_THERE = frozenset({"not_erased", "not_repainted"})


def region_issues(project: ComicProject, canvas: Canvas, region: Region, font_path: Path) -> tuple[str, ...]:
    """Why a region is not finished; empty means it is done or deliberately kept as it was."""
    if region.keep_original or stays_as_it_is(region, project.settings):
        return ()
    typed = "translation" in region.locked
    # Not knowing who speaks is no fault of the finished text.
    issues = [f"failed: {message}" for result, message in region.errors.items() if result != "speaker"]
    if any(not slot.page.editable for slot in canvas.slots_in(union(region.box, region.area))):
        issues.append("page_read_only")
    if region.source_text == "" and not typed:
        return (*issues, "unsure_reading" if region.confidence < SURE_CONFIDENCE else "no_text_found")
    if not region.translation:
        if region.source_text is None:
            return (*issues, "not_recognized" if "source_text" in region.errors else "not_read")
        return (*issues, "not_translated")
    if typed:
        if region.translated_from is not None and region.translated_from != region.source_text:
            issues.append("source_changed")
    elif not region.is_current("translation") or not (
        "source_text" in region.locked or region.is_current("source_text")
    ):
        issues.append("outdated")
    if is_left_over(region.source_text or "", region.translation, project.settings):
        issues.append("source_residue")
    if region.confidence < SURE_CONFIDENCE and not typed:
        issues.append("unsure_reading")
    if missing_glyphs(region.translation, Face(font_path)):
        issues.append("missing_glyphs")
    if not fits(region, region.translation, font_path, project.settings):
        issues.append("does_not_fit")
    if project.patch_path(region) is None:
        issues.append("not_repainted" if region.painted_basis == region.basis("patch") else "not_erased")
    return tuple(issues)


def fits(region: Region, text: str, font_path: Path, settings: ComicSettings) -> bool:
    """In the direction a person chose, else in either one the original may have."""
    may_run_down = settings.target_language in CHINESE and (_may_be_vertical(settings) or bool(region.direction))
    chosen = (may_run_down and region.direction == VERTICAL,) if region.direction else (False, may_run_down)
    return any(fit_text(text, _area_size(region), Face(font_path), MIN_FONT_PX, (), down).fits for down in set(chosen))


def _may_be_vertical(settings: ComicSettings) -> bool:
    return settings.source_language in HAN_LANGUAGES


def usual_shape(project: ComicProject) -> float:
    """Above zero where most texts of the comic are taller than wide."""
    if not _may_be_vertical(project.settings):
        return 0.0
    regions = (region for canvas in project.canvases for region in project.state(canvas.id).regions)
    return median([_tallness(region) for region in regions if region.source_text] or [0.0])


def runs_down(region: Region, settings: ComicSettings, usual: float) -> bool:
    """Whether the original is written in columns: by its shape, and in doubt like the rest of the comic."""
    text = region.source_text or ""
    is_latin = 2 * sum(char.isascii() and char.isalpha() for char in text) > len(text)
    lines = region.source_lines.splitlines()
    # Written across, more lines than letters in each would be taller than wide.
    has_short_columns = len(lines) > max(map(len, lines), default=0)
    return _may_be_vertical(settings) and not is_latin and (has_short_columns or _tallness(region) + usual / 2 > 0)


def _tallness(region: Region) -> float:
    left, top, right, bottom = region.box
    return math.log((bottom - top) / (right - left))


def can_be_lettered(project: ComicProject, canvas: Canvas, region: Region, font_path: Path) -> bool:
    """Whether the translation would be drawn once the original text is erased."""
    if region.keep_original or not region.translation or stays_as_it_is(region, project.settings):
        return False
    return _KEEPS_ORIGINAL.intersection(region_issues(project, canvas, region, font_path)) <= _STILL_THERE


def is_drawable(project: ComicProject, canvas: Canvas, region: Region, font_path: Path) -> bool:
    return can_be_lettered(project, canvas, region, font_path) and project.patch_path(region) is not None


def lines_reaching_in(picture: Image.Image) -> Image.Image | None:
    """What comes in from outside, such as the outline of a balloon; dots of a printed shade are none."""
    found = None if is_patterned(picture) else split_surroundings(picture)
    return without_dots(found[1]) if found is not None else None


class RenderedPages(Mapping[str, Image.Image]):
    """The changed pages, drawn only when asked for: a whole book does not fit in memory."""

    def __init__(self, project: ComicProject, font_path: Path, canvases: Iterable[Canvas] | None = None) -> None:
        self._project = project
        self._font_path = font_path
        self._names = tuple(name for name in project.story().names.values() if name)
        self._usual_shape = usual_shape(project)
        self._reader = PageReader(project.folder)
        self._work: dict[str, tuple[Canvas, StripSlot, list[Region]]] = {}
        for canvas in project.canvases if canvases is None else canvases:
            regions = [r for r in project.state(canvas.id).regions if is_drawable(project, canvas, r, font_path)]
            for region in regions:
                for slot in canvas.slots_in(union(_patch_box(region), region.area)):
                    if slot.page.relative_path in project.skipped or not slot.page.editable:
                        continue
                    self._work.setdefault(slot.page.relative_path, (canvas, slot, []))[2].append(region)

    def __contains__(self, relative: object) -> bool:
        return relative in self._work

    def __iter__(self) -> Iterator[str]:
        return iter(self._work)

    def __len__(self) -> int:
        return len(self._work)

    def __getitem__(self, relative: str) -> Image.Image:
        canvas, slot, regions = self._work[relative]
        left, top, _, _ = slot_box(slot)
        page = self._reader.page(slot.page).copy()
        patches = [self._patch(region) for region in regions]
        # Where two overlap, each also holds the text of the other; the one that changed more has erased it.
        depths = Image.new("L", page.size, 0)
        for region, patch in zip(regions, patches, strict=True):
            box = _patch_box(region)
            original = self._reader.crop(canvas, box)
            erased = put_on(original, box, patch, box)
            place = shift(box, -left, -top)
            depth = _depth(erased, original)
            deeper = ImageChops.subtract(depth, depths.crop(place)).point(lambda value: 255 if value else 0)
            page.paste(erased, place[:2], deeper)
            depths.paste(depth, place[:2], deeper)
        for region, patch in zip(regions, patches, strict=True):
            layer = self._letters(canvas, region, patch)
            x, y, _, _ = shift(region.area, -left, -top)
            page.paste(layer.convert("RGB"), (x, y), layer.getchannel("A"))
        return page

    def _letters(self, canvas: Canvas, region: Region, patch: Image.Image) -> Image.Image:
        """The translation in the manner of the original: as large, as heavy, as slanted and in its colours."""
        settings = self._project.settings
        original = self._reader.crop(canvas, region.box)
        erased = put_on(original, region.box, patch, _patch_box(region))
        strokes, around = removed_strokes(original, erased)
        was_vertical = runs_down(region, settings, self._usual_shape)
        written, text = region.source_lines or region.source_text or "", region.translation or ""
        if was_vertical and "\n" in written and is_one_column(strokes, written):
            written, text = on_one_line(written), text if "translation" in region.locked else on_one_line(text)
        rows = written.count("\n") + 1 if "\n" in written or region.kind == "sfx" else 0
        if "translation" in region.locked and "\n" in text:
            rows = max(rows, text.count("\n") + 1)
        look = read_look(strokes, written, settings.source_language, was_vertical)
        inside = inside_of(strokes, original, erased) if look.is_hollow and around is None else None
        if inside is not None:
            strokes, around = inside, strokes
            look = replace(look, stem=HEAVY_STEM, serif=False)
        usual = Face(self._font_path)
        face = choose_face(look, settings.source_language, settings.target_language, usual, region.face)
        size = _area_size(region)
        is_vertical = region.direction == VERTICAL if region.direction else was_vertical
        is_vertical = is_vertical and settings.target_language in CHINESE
        slant = 0.0 if is_vertical else look.slant
        room = (max(1, size[0] - round(slant * look.font_px)), size[1])
        limit = max(MIN_FONT_PX, min(look.font_px or MAX_FONT_PX, MAX_FONT_PX))
        whole = tuple(name for name in self._names if name in text)
        lettering = Lettering((), 0, False)
        if not missing_glyphs(text, face):
            lettering = fit_text(text, room, face, limit, whole, is_vertical, rows)
            lettering = lettering if lettering.fits else fit_text(text, room, face, limit, (), is_vertical, rows)
        lines = self._lines_around(canvas, region, patch)
        if lettering.fits and lines is not None:
            x, y = _way_back(region, strokes, letters_box(lettering, size, face), is_vertical)
            lines = lines.transform(size, Image.Transform.AFFINE, (1, 0, x, 0, 1, y))
        if lettering.fits and lines is not None:
            lettering = fit_beside(lines, lettering, text, room, face, whole, around is not None, rows)
        if not lettering.fits:
            face, lettering = usual, fit_text(text, size, usual, limit, (), is_vertical, rows)
        if not lettering.fits and not region.direction:
            lettering = fit_text(text, size, usual, limit, (), not is_vertical, rows)
        if region.size != 100 and lettering.fits:
            wanted = max(MIN_FONT_PX, round(lettering.font_px * region.size / 100))
            resized = fit_text(text, room, face, wanted, whole, lettering.is_vertical, rows)
            if resized.fits and lines is not None:
                # What a person asked for counts more than the outline.
                beside = fit_beside(lines, resized, text, room, face, whole, around is not None, rows)
                resized = beside if beside.font_px == resized.font_px else resized
            lettering = resized if resized.fits else lettering
        colours = ink_colours(original, strokes) if strokes.getbbox() else _readable_on(erased)
        border = None
        if around is not None:
            border = ink_colours(original, around).resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
        elif split_surroundings(erased) is None or is_patterned(erased):
            border = _readable_on(colours).getpixel((0, 0))
        if not lettering.is_vertical and len(lettering.lines) > 1 and starts_even(strokes):
            lettering = replace(lettering, starts_even=True)
        layer = draw_lettering(lettering, size, face, colours, border, slant)
        return ImageChops.offset(layer, *_way_back(region, strokes, layer.getchannel("A").getbbox(), lettering.is_vertical))

    def _lines_around(self, canvas: Canvas, region: Region, patch: Image.Image) -> Image.Image | None:
        room = region.area
        lines = lines_reaching_in(put_on(self._reader.crop(canvas, room), room, patch, _patch_box(region)))
        if lines is None:
            return None
        for other in self._project.state(canvas.id).regions:
            if other.id != region.id and other.source_text and overlap(other.box, room):
                lines.paste(0, shift(other.box, -room[0], -room[1]))
        return lines if lines.getbbox() else None

    def _patch(self, region: Region) -> Image.Image:
        path = self._project.patch_path(region)
        if path is None:
            raise ComicProjectError(f"The erased picture of {region.id} is missing; run the comic again")
        try:
            with Image.open(path) as patch:
                return patch.convert("RGBA")
        except OSError as exc:
            path.unlink(missing_ok=True)
            raise ComicProjectError(f"The erased picture of {region.id} is damaged; run the comic again") from exc


def export_comic(project: ComicProject, destination: Path, font_path: Path) -> Path:
    return export_comic_folder(project.folder, RenderedPages(project, font_path), destination)


def put_on(picture: Image.Image, place: Box, patch: Image.Image, box: Box) -> Image.Image:
    """`picture` shows what is at `place`; the patch belongs at `box`."""
    changed = picture.copy()
    changed.paste(patch.convert("RGB"), (box[0] - place[0], box[1] - place[1]), patch.getchannel("A"))
    return changed


def _depth(changed: Image.Image, original: Image.Image) -> Image.Image:
    bands = ImageChops.difference(changed, original).split()
    return ImageChops.lighter(ImageChops.lighter(bands[0], bands[1]), bands[2])


def _way_back(region: Region, strokes: Image.Image, letters: Box | None, is_vertical: bool) -> tuple[int, int]:
    """From the middle of the room to where the original letters were, unless a balloon gives more room than they took."""
    size = _area_size(region)
    ink = strokes.point(lambda value: 255 if value > 127 else 0).getbbox()
    is_elsewhere = overlap(region.box, region.area) != region.box
    if ink is None or letters is None or is_elsewhere or area(region.area) > _MUCH_MORE_ROOM * area(region.box):
        return (0, 0)
    ink = shift(ink, region.box[0] - region.area[0], region.box[1] - region.area[1])
    across, down = ((ink[side] + ink[side + 2] - letters[side] - letters[side + 2]) // 2 for side in (0, 1))
    if is_vertical and region.area == region.box and letters[3] - letters[1] < ink[3] - ink[1]:
        down = ink[1] - letters[1]
    return (
        max(-letters[0], min(across, size[0] - letters[2])),
        max(-letters[1], min(down, size[1] - letters[3])),
    )


def _patch_box(region: Region) -> Box:
    return region.patch_box or region.box


def _area_size(region: Region) -> tuple[int, int]:
    return (region.area[2] - region.area[0], region.area[3] - region.area[1])


def _readable_on(picture: Image.Image) -> Image.Image:
    dark = ImageStat.Stat(picture.convert("L")).mean[0] < 128
    return Image.new("RGB", (1, 1), "white" if dark else "black")
