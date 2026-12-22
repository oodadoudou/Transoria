from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, TypeVar

from transoria.workflows.comic.asked import Only, is_meant, needs
from transoria.workflows.comic.at_once import Overlap
from transoria.workflows.comic.canvas import PAGED, STRIP, Box, Canvas, PageReader, area, overlap, shift, union
from transoria.workflows.comic.project import SURE_CONFIDENCE, ComicProject, Region
from transoria.workflows.comic.stages import (
    ComicStageError,
    DetectedText,
    PictureReader,
    checked_detections,
    checked_recognition,
)
from transoria.workflows.comic.story import Report

if TYPE_CHECKING:
    from transoria.workflows.comic.pipeline import ComicStages


STRIP_WINDOW_PX = 2048
STRIP_WINDOW_OVERLAP_PX = 768
SAME_TEXT_OVERLAP = 0.5
MIN_KEPT_BY_CUT = 0.8
PICTURES_PER_LOOK = 5

_Placed = TypeVar("_Placed", DetectedText, Region)


async def read_comic(
    project: ComicProject,
    stages: ComicStages,
    reader: PageReader,
    should_stop: Callable[[], bool],
    report: Report,
    only: Only,
) -> bool:
    """Finding, reading and looking again overlap: one page is read while the next is still searched.

    A model on this computer is given back as soon as the last picture is through it.
    """
    try:
        return await _Reading(project, stages, reader, should_stop, report, only).run()
    finally:
        stages.detector.release()
        stages.recognizer.release()
        if stages.picture_reader is not None:
            stages.picture_reader.release()


class _Reading:
    def __init__(
        self,
        project: ComicProject,
        stages: ComicStages,
        reader: PageReader,
        should_stop: Callable[[], bool],
        report: Report,
        only: Only,
    ) -> None:
        self._project, self._stages, self._report, self._only = project, stages, report, only
        # Each is somewhere else in the comic, so each keeps its own pages.
        self._find_pages, self._read_pages, self._look_pages = reader, PageReader(project.folder), PageReader(project.folder)
        self._overlap = Overlap(should_stop)
        self._finding = asyncio.Semaphore(stages.find_at_once)
        self._reading = asyncio.Semaphore(stages.read_at_once)
        self._looking = asyncio.Semaphore(stages.look_at_once)
        self._canvases = self._canvases_done = self._texts_done = self._texts = 0
        self._searching = self._recognizing = 0
        self._unsure: list[tuple[Canvas, Region]] = []

    async def run(self) -> bool:
        return await self._overlap.is_finished(self._run())

    async def _run(self) -> None:
        asked = {canvas_id for canvas_id, _ in self._only.regions}
        canvases = [canvas for canvas in self._project.canvases if not self._only or canvas.id in asked]
        self._canvases = self._searching = self._recognizing = len(canvases)
        self._tell()
        await self._overlap.all(self._go_through(canvas) for canvas in canvases)
        await self._look_again(least=1)

    def _tell(self) -> None:
        if self._canvases_done < self._canvases and not self._only:
            self._report("find", self._canvases_done, self._canvases)
        elif self._texts_done < self._texts:
            self._report("read", self._texts_done, self._texts)

    async def _go_through(self, canvas: Canvas) -> None:
        if not self._only:
            await self._find(canvas)
        self._searching -= 1
        if not self._searching:
            await asyncio.to_thread(self._stages.detector.release)
        regions = [
            region
            for region in self._project.state(canvas.id).regions
            if is_meant(canvas.id, region, self._only)
        ]
        # Whoever asks for one text again wants another answer than the one the local model gives every time.
        is_read_here = not self._only or self._stages.picture_reader is None
        unread = [region for region in regions if is_read_here and needs(self._project, region, "source_text", self._only)]
        read_first = {region.id for region in unread}
        unsure = [region for region in regions if region.id not in read_first and self._is_for_looking(region)]
        self._canvases_done += 1
        self._texts += len(unread) + len(unsure)
        self._unsure += [(canvas, region) for region in unsure]
        self._tell()

        async def read(region: Region) -> None:
            await self._overlap.do(self._reading, lambda: asyncio.to_thread(self._recognize, canvas, region.id))
            now = self._project.region(canvas.id, region.id)
            if self._is_for_looking(now):
                self._unsure.append((canvas, now))
            else:
                self._texts_done += 1
                self._tell()

        await self._overlap.all(read(region) for region in unread)
        self._recognizing -= 1
        if not self._recognizing:
            await asyncio.to_thread(self._stages.recognizer.release)
        await self._look_again(least=PICTURES_PER_LOOK)

    async def _find(self, canvas: Canvas) -> None:
        project = self._project
        if project.state(canvas.id).detected:
            return
        done = project.detected_windows(canvas.id)
        windows = _windows(canvas, project.settings.layout)
        failures = await self._overlap.all(
            self._overlap.do(self._finding, lambda window=window: asyncio.to_thread(self._detect, canvas, window))
            for window in windows
            if _span(window) not in done
        )
        failure = next((failure for failure in failures if failure), "")
        if failure:
            project.save_canvas_error(canvas.id, failure)
            return
        done = project.detected_windows(canvas.id)
        found: list[DetectedText] = []
        for window in windows:
            for box, room, kind in done[_span(window)]:
                _merge(found, DetectedText(shift(tuple(box), 0, window[1]), shift(tuple(room), 0, window[1]), kind))
        texts = _separate([text for raw in found if (text := _on_pages(canvas, raw)) is not None])
        ordered = reading_order(texts, project.settings.layout, project.settings.right_to_left)
        project.save_detection(
            canvas.id,
            [Region(f"r{index:04d}", text.box, text.area, text.kind) for index, text in enumerate(ordered, 1)],
        )

    def _detect(self, canvas: Canvas, window: Box) -> str:
        """What went wrong, if anything."""
        try:
            picture = self._find_pages.crop(canvas, window)
            texts = checked_detections(self._stages.detector.detect(picture), picture.size)
        except ComicStageError as exc:
            return str(exc)
        self._project.save_window(canvas.id, _span(window), [[text.box, text.area, text.kind] for text in texts])
        return ""

    def _recognize(self, canvas: Canvas, region_id: str) -> None:
        project = self._project
        region = project.region(canvas.id, region_id)
        if not needs(project, region, "source_text", self._only):
            return  # changed or deleted meanwhile
        basis, instead_of = region.basis("source_text"), self._only.replaces(region, "source_text")
        try:
            answer = self._stages.recognizer.recognize(
                self._read_pages.crop(canvas, region.box), project.settings.source_language
            )
            read = checked_recognition(answer)
        except ComicStageError as exc:
            project.save_failure(canvas.id, region.id, "source_text", str(exc), basis, instead_of)
            return
        project.save_result(
            canvas.id, region.id, "source_text", read.text, basis, instead_of, confidence=read.confidence
        )

    def _is_for_looking(self, region: Region) -> bool:
        """What the recognizer was unsure of, mostly hand-drawn sounds, goes to a model that sees the picture."""
        if self._stages.picture_reader is None:
            return False
        if self._only:
            return needs(self._project, region, "source_text", self._only)
        is_settled = region.keep_original or region.removed or "source_text" in region.locked
        return region.confidence < SURE_CONFIDENCE and not is_settled

    async def _look_again(self, least: int) -> None:
        batches = []
        while len(self._unsure) >= least:
            batches.append(self._unsure[:PICTURES_PER_LOOK])
            self._unsure = self._unsure[PICTURES_PER_LOOK:]
        await self._overlap.all(self._overlap.do(self._looking, lambda batch=batch: self._look(batch)) for batch in batches)

    async def _look(self, seen: list[tuple[Canvas, Region]]) -> None:
        project, picture_reader = self._project, self._stages.picture_reader
        assert picture_reader is not None
        now = [(canvas, project.region(canvas.id, region.id)) for canvas, region in seen]
        batch = [(canvas, region) for canvas, region in now if self._is_for_looking(region)]
        if batch:
            await _look_at(project, self._look_pages, picture_reader, batch, self._only)
        self._texts_done += len(seen)
        self._tell()


def _span(window: Box) -> str:
    return f"{window[1]}-{window[3]}"


def _windows(canvas: Canvas, layout: str) -> list[Box]:
    if layout == PAGED or canvas.height <= STRIP_WINDOW_PX:
        return [(0, 0, canvas.width, canvas.height)]
    step = STRIP_WINDOW_PX - STRIP_WINDOW_OVERLAP_PX
    tops = range(0, canvas.height - STRIP_WINDOW_OVERLAP_PX, step)
    return [(0, top, canvas.width, min(top + STRIP_WINDOW_PX, canvas.height)) for top in tops]


def _merge(found: list[DetectedText], text: DetectedText) -> None:
    """Windows overlap, so a text near a cut is seen twice, once possibly in part."""
    for index, other in enumerate(found):
        shared = overlap(text.box, other.box)
        if shared is not None and area(shared) >= SAME_TEXT_OVERLAP * min(area(text.box), area(other.box)):
            kind = text.kind if area(text.box) > area(other.box) else other.kind
            found[index] = DetectedText(union(other.box, text.box), union(other.area, text.area), kind)
            return
    found.append(text)


def _on_pages(canvas: Canvas, text: DetectedText) -> DetectedText | None:
    frame = canvas.printable_area(text.box)
    box = overlap(text.box, frame) if frame else None
    if frame is None or box is None:
        return None
    return DetectedText(box, overlap(text.area, frame) or box, text.kind)


def _separate(texts: list[DetectedText]) -> list[DetectedText]:
    """Give neighbours their own space: texts sharing a balloon would be drawn over each other."""
    groups: _Groups = [(text,) for text in texts]
    while True:
        separated, groups = _separate_or_join(groups)
        if separated is not None:
            return separated


_Groups = list[tuple[DetectedText, ...]]


def _separate_or_join(groups: _Groups) -> tuple[list[DetectedText] | None, _Groups]:
    """Either every group in its own space, or two groups that cannot be parted joined into one."""
    groups = sorted(groups, key=lambda group: _joined(group).area[1])
    result = [_joined(group) for group in groups]
    tops = [text.area[1] for text in result]
    for first in range(len(result)):
        for second in range(first + 1, len(result)):
            if tops[second] >= result[first].area[3]:
                break
            if overlap(result[first].area, result[second].area) is None:
                continue
            result[first], result[second] = _split(result[first], result[second])
            if not all(_kept(text, result[index]) for index in (first, second) for text in groups[index]):
                rest = [group for index, group in enumerate(groups) if index not in (first, second)]
                return None, [groups[first] + groups[second], *rest]
    return result, groups


def _joined(group: tuple[DetectedText, ...]) -> DetectedText:
    box, room = group[0].box, group[0].area
    for text in group[1:]:
        box, room = union(box, text.box), union(room, text.area)
    return DetectedText(box, room, group[0].kind)


def _kept(text: DetectedText, after: DetectedText) -> bool:
    """A cut may only trim a thin edge; anything more would leave part of the text behind."""
    shared = overlap(text.box, after.box)
    return shared is not None and area(shared) >= MIN_KEPT_BY_CUT * area(text.box)


def _split(a: DetectedText, b: DetectedText) -> tuple[DetectedText, DetectedText]:
    """Cut both along the axis where their texts are furthest apart, halfway between the texts."""
    gaps = [max(a.box[axis], b.box[axis]) - min(a.box[axis + 2], b.box[axis + 2]) for axis in (0, 1)]
    axis = 0 if gaps[0] > gaps[1] else 1
    low, high = (a, b) if a.box[axis] + a.box[axis + 2] <= b.box[axis] + b.box[axis + 2] else (b, a)
    cut = (low.box[axis + 2] + high.box[axis]) // 2
    low_cut = DetectedText(_ending(low.box, axis, cut), _ending(low.area, axis, cut), low.kind)
    high_cut = DetectedText(_starting(high.box, axis, cut), _starting(high.area, axis, cut), high.kind)
    return (low_cut, high_cut) if low is a else (high_cut, low_cut)


def _ending(box: Box, axis: int, cut: int) -> Box:
    values = list(box)
    values[axis + 2] = min(values[axis + 2], cut)
    return (values[0], values[1], values[2], values[3])


def _starting(box: Box, axis: int, cut: int) -> Box:
    values = list(box)
    values[axis] = max(values[axis], cut)
    return (values[0], values[1], values[2], values[3])


def reading_order(texts: list[_Placed], layout: str, right_to_left: bool) -> list[_Placed]:
    by_top = sorted(texts, key=lambda text: (text.box[1], text.box[0]))
    if layout == STRIP:
        return by_top
    rows: list[list[_Placed]] = []
    for text in by_top:
        if rows and text.box[1] < (rows[-1][0].box[1] + rows[-1][0].box[3]) / 2:
            rows[-1].append(text)
        else:
            rows.append([text])
    return [text for row in rows for text in sorted(row, key=lambda text: text.box[0], reverse=right_to_left)]


async def _look_at(
    project: ComicProject,
    reader: PageReader,
    picture_reader: PictureReader,
    batch: list[tuple[Canvas, Region]],
    only: Only,
) -> None:
    pictures = tuple(reader.crop(canvas, region.box) for canvas, region in batch)
    failure = "the picture reader gave no answer"
    try:
        answers = await picture_reader.read(pictures, project.settings.source_language)
    except ComicStageError as exc:
        answers, failure = {}, str(exc)
    for index, (canvas, region) in enumerate(batch):
        basis, instead_of = region.basis("source_text"), only.replaces(region, "source_text")
        try:
            if index not in answers:
                raise ComicStageError(failure)
            read = checked_recognition(answers[index])
        except ComicStageError as exc:
            project.save_failure(canvas.id, region.id, "source_text", str(exc), basis, instead_of)
            continue
        # Letters that could not be read were not measured right either.
        details = {"confidence": read.confidence, "kind": read.kind or region.kind}
        project.save_result(canvas.id, region.id, "source_text", read.text, basis, instead_of, **details)
