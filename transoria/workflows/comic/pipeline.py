from __future__ import annotations

import asyncio
import hashlib
import os
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from PIL import Image

from transoria.domain import Language
from transoria.workflows.comic.asked import Only, is_meant, needs
from transoria.workflows.comic.at_once import Halted, Overlap
from transoria.workflows.comic.canvas import Box, Canvas, PageReader, overlap, shift, slot_box
from transoria.workflows.comic.local_models import NoLocalReader
from transoria.workflows.comic.polish import check_translation, shorten_translation
from transoria.workflows.comic.project import ComicProject, Region
from transoria.workflows.comic.reading import read_comic
from transoria.workflows.comic.render import can_be_lettered, put_on, region_issues
from transoria.workflows.comic.stages import (
    Checker,
    ComicStageError,
    Detector,
    Eraser,
    Filler,
    Painter,
    PainterBusy,
    PainterUnavailable,
    PainterUnfit,
    Painting,
    PictureNotAccepted,
    PictureReader,
    PictureUnwelcome,
    Recognizer,
    Shortener,
    StoryReader,
    TermReader,
    TranslationStopped,
    Translator,
    checked_string,
    painted_patch,
    with_strokes,
)
from transoria.workflows.comic.story import Report, StoryIndex, read_story
from transoria.workflows.comic.terms import mentions, settle_terms


PAINTED_MIN_PX = 420
PAINTED_SHARE = 1.8
PAINTED_MAX_RATIO = 2.0
BUSY_WAITS_SECONDS = (5, 10, 20)
ASKED_AGAIN_SECONDS = 0.2
UNFIT_AFTER = 3
TRANSLATION_BATCH = 30
CONTEXT_LINES = 10


@dataclass(frozen=True)
class ComicStages:
    detector: Detector
    recognizer: Recognizer
    translator: Translator
    eraser: Eraser
    picture_reader: PictureReader | None = None
    filler: Filler | None = None
    painter: Painter | None = None
    story_reader: StoryReader | None = None
    term_reader: TermReader | None = None
    checker: Checker | None = None
    shortener: Shortener | None = None
    # Which model reads the story, so that another one is asked for what this one refused.
    story_by: str = ""
    # Passages of the translated novel this comic belongs to; its names are used.
    novel: str = ""
    # Decides whether a translation can be drawn at all before its background is paid for.
    font_path: Path | None = None
    # How many pictures each of them takes side by side.
    find_at_once: int = 1
    read_at_once: int = 1
    look_at_once: int = 6
    story_at_once: int = 1
    check_at_once: int = 1
    paint_at_once: int = 1

    def __post_init__(self) -> None:
        if self.painter is not None and self.font_path is None:
            raise ValueError("A painter needs the font that will be used")
        if self.shortener is not None and self.font_path is None:
            raise ValueError("To shorten what does not fit, the font has to be known")
        if isinstance(self.recognizer, NoLocalReader) and self.picture_reader is None:
            raise ValueError("Without a local model, a picture reader is needed")


# A run may end after each of these, so that a person can look at what was found and change it.
STOPS = ("read", "story", "terms", "translate")


async def run_comic(
    project: ComicProject,
    stages: ComicStages,
    should_stop: Callable[[], bool] = lambda: False,
    report: Report = lambda step, done, total: None,
    until: str = "",
    only: frozenset[tuple[str, str]] = frozenset(),
    again: str = "",
    enter: Callable[[str], None] = lambda book: None,
    waiting: deque[tuple[str, str]] | None = None,
) -> bool:
    """Run every unfinished step up to `until`; False when stopped early. Safe to call again at any time.

    `only` names the texts a person asked for; nothing else is touched, not even to find out more about them.
    `again` is the result to make once more for them. Until it is there, the old one stays.
    `waiting` are the pictures to paint again, when more may be asked for in the middle of the run.
    `enter` hears which book is being translated, for those are finished one after the other.
    """
    if until and until not in STOPS:
        raise ValueError(f"A run cannot end after {until}")
    reader = PageReader(project.folder)
    asked = Only(only, again)
    steps: tuple[tuple[str, Callable[[], Awaitable[bool]]], ...] = (
        ("read", lambda: read_comic(project, stages, reader, should_stop, report, asked)),
        ("story", lambda: _read_story(project, stages, reader, should_stop, report, asked)),
        ("terms", lambda: _settle_terms(project, stages, should_stop, report, asked)),
    )
    for name, step in steps:
        if not await step():
            return False
        if name == until:
            return True
    unfit: PainterUnfit | None = None
    for book in project.by_book():
        enter(next((book.book_of(canvas.id) for canvas in book.canvases), ""))
        if not await finish_translation(book, stages, should_stop, report, asked):
            return False
        if until == "translate" or waiting is not None:
            continue
        try:
            if not await clean_pictures(book, stages, reader, should_stop, report, asked):
                return False
        except PainterUnfit as exc:
            # The other books are finished without it.
            unfit, stages = exc, replace(stages, painter=None)
    if waiting is not None:
        enter("")
        return await clean_pictures(project, stages, reader, should_stop, report, asked, waiting)
    if unfit is not None:
        raise unfit
    return True


async def _read_story(
    project: ComicProject,
    stages: ComicStages,
    reader: PageReader,
    should_stop: Callable[[], bool],
    report: Report,
    only: Only,
) -> bool:
    if only or stages.story_reader is None:
        return True
    try:
        return await read_story(
            project, reader, stages.story_reader, stages.novel, should_stop, report, stages.story_at_once, stages.story_by
        )
    finally:
        stages.story_reader.release()


async def _settle_terms(
    project: ComicProject, stages: ComicStages, should_stop: Callable[[], bool], report: Report, only: Only
) -> bool:
    if only or stages.term_reader is None:
        return True
    try:
        return await settle_terms(project, stages.term_reader, stages.novel, should_stop, report)
    finally:
        stages.term_reader.release()


async def finish_translation(
    project: ComicProject, stages: ComicStages, should_stop: Callable[[], bool], report: Report, only: Only
) -> bool:
    """Translated, read again in context, and short enough for its place."""
    try:
        if not await _translate(project, stages.translator, should_stop, report, only):
            return False
    finally:
        stages.translator.release()
    if stages.checker is not None and not await check_translation(
        project, stages.checker, should_stop, report, only, stages.check_at_once
    ):
        return False
    if stages.shortener is None or stages.font_path is None:
        return True
    return await shorten_translation(project, stages.shortener, stages.font_path, should_stop, report, only)


async def clean_pictures(
    project: ComicProject,
    stages: ComicStages,
    reader: PageReader,
    should_stop: Callable[[], bool],
    report: Report,
    only: Only,
    waiting: deque[tuple[str, str]] | None = None,
) -> bool:
    # The eraser gives the same picture every time; whoever asks for another one wants it painted.
    is_repainting = only.again == "patch" and stages.painter is not None
    try:
        for canvas, region in () if is_repainting else _counted(project, "patch", "erase", report, only):
            if should_stop():
                return False
            if stages.filler is not None or not _painting_failed(region):
                _erase(project, canvas, region, reader, stages.eraser, stages.filler)
    finally:
        stages.eraser.release()
        if stages.filler is not None:
            stages.filler.release()
    if stages.painter is None or stages.font_path is None:
        return True
    try:
        return await _paint_all(
            project,
            reader,
            stages.painter,
            stages.filler,
            stages.font_path,
            stages.paint_at_once,
            should_stop,
            report,
            only,
            waiting,
        )
    finally:
        stages.painter.release()
        if stages.filler is not None:
            stages.filler.release()


def _todo(project: ComicProject, result: str, only: Only) -> Iterable[tuple[Canvas, Region]]:
    for canvas in project.canvases:
        for region in project.state(canvas.id).regions:
            if is_meant(canvas.id, region, only) and needs(project, region, result, only):
                yield canvas, region


def _counted(
    project: ComicProject, result: str, step: str, report: Report, only: Only
) -> Iterable[tuple[Canvas, Region]]:
    total = sum(1 for _ in _todo(project, result, only))
    for index, (canvas, seen) in enumerate(_todo(project, result, only)):
        region = project.region(canvas.id, seen.id)  # changed or deleted meanwhile
        if not needs(project, region, result, only):
            continue
        report(step, index, total)
        yield canvas, region


async def _translate(
    project: ComicProject, translator: Translator, should_stop: Callable[[], bool], report: Report, only: Only
) -> bool:
    languages = (project.settings.source_language, project.settings.target_language)
    story = _lines(project)
    needed = [
        index
        for index, (canvas_id, region) in enumerate(story)
        if is_meant(canvas_id, region, only) and needs(project, region, "translation", only)
    ]
    asked = only.regions
    while needed:
        outdated = await _translate_lines(project, translator, story, needed, languages, should_stop, report, only)
        if outdated is None:
            return False
        # What a person typed since they asked is not replaced.
        seen = {(canvas_id, region.id): region.translation for canvas_id, region in story}
        again = frozenset(key for key in outdated if project.region(*key).translation == seen[key])
        # What a person changed meanwhile; a line that failed waits for the next run.
        only = replace(only, regions=again) if only.again and again else Only(asked)
        story = _lines(project)
        needed = [
            index
            for index, (canvas_id, region) in enumerate(story)
            if is_meant(canvas_id, region, only)
            and needs(project, region, "translation", only)
            and (only.again or "translation" not in region.errors)
        ]
    return True


def _lines(project: ComicProject) -> list[tuple[str, Region]]:
    return [
        (canvas.id, region)
        for canvas in project.canvases
        for region in project.state(canvas.id).regions
        if region.source_text and not region.keep_original
    ]


async def _translate_lines(
    project: ComicProject,
    translator: Translator,
    story: list[tuple[str, Region]],
    needed: list[int],
    languages: tuple[Language, Language],
    should_stop: Callable[[], bool],
    report: Report,
    only: Only,
) -> frozenset[tuple[str, str]] | None:
    """The lines whose terms changed before they were done, or None when stopped."""
    outdated: set[tuple[str, str]] = set()
    for start in range(0, len(needed), TRANSLATION_BATCH):
        report("translate", start, len(needed))
        if should_stop():
            return None
        first = needed[start]
        seen = [story[index] for index in needed[start : start + TRANSLATION_BATCH]]
        now = [(canvas_id, before, project.region(canvas_id, before.id)) for canvas_id, before in seen]
        batch = [
            (canvas_id, region)
            for canvas_id, before, region in now
            if needs(project, region, "translation", only)
            and only.replaces(region, "translation") in (None, before.translation)
        ]
        if not batch:
            continue
        earlier = story[max(0, first - CONTEXT_LINES) : first]
        index = StoryIndex(project)
        before = tuple(index.line("", project.region(*_key(item))) for item in earlier)
        lines = tuple(index.line(str(number), region) for number, (_, region) in enumerate(batch, 1))
        # A model that is shown the old translation keeps to it, so only a person's own request brings it along.
        lines = lines if only.again else tuple(replace(line, translation="") for line in lines)
        stopped: Exception | None = None
        try:
            answers = await translator.translate(lines, before, *languages, index.notes(batch))
            if not isinstance(answers, dict):
                raise ComicStageError("the translator returned no answers")
            failure = ""
        except ComicStageError as exc:
            answers, failure = {}, str(exc)
        except TranslationStopped as exc:
            answers, failure, stopped = exc.answers, "", exc.cause
        for line, (canvas_id, region) in zip(lines, batch, strict=True):
            if stopped and line.id not in answers:
                continue
            basis, instead_of = region.basis("translation"), only.replaces(region, "translation")
            try:
                answer = checked_string(answers.get(line.id), "the translator")
                if not answer:
                    raise ComicStageError("the translator returned an empty line")
            except ComicStageError as exc:
                project.save_failure(canvas_id, region.id, "translation", failure or str(exc), basis, instead_of)
            else:
                # What a person asked for by name is theirs to judge.
                is_wanted = only.again == "translation"
                if not project.save_translation(
                    canvas_id, region.id, answer, basis, index.names, mentions, instead_of, is_wanted
                ):
                    outdated.add((canvas_id, region.id))
        if stopped:
            raise stopped
    return frozenset(outdated)


def _key(item: tuple[str, Region]) -> tuple[str, str]:
    return (item[0], item[1].id)


def _erase(
    project: ComicProject, canvas: Canvas, region: Region, reader: PageReader, eraser: Eraser, filler: Filler | None
) -> None:
    basis = region.basis("patch")
    around = surroundings(canvas, region.box) or overlap(with_strokes(region.box), (0, 0, canvas.width, canvas.height))
    assert around is not None
    picture = reader.crop(canvas, around)
    box, others = _places(project, canvas, region, around)
    try:
        try:
            painting = _erased(picture, box, others, eraser, filler)
        except ComicStageError:
            if filler is None:
                raise
            painting = filler.fill(picture, box, others)
    except ComicStageError as exc:
        # What a painter did wrong tells more.
        if not _painting_failed(region):
            project.save_failure(canvas.id, region.id, "patch", str(exc), basis)
        return
    name = _save_picture(project, canvas, region, painting.picture, basis)
    project.save_erased(canvas.id, region.id, name, shift(painting.box, around[0], around[1]), basis)


def _erased(
    picture: Image.Image, box: Box, others: tuple[Box, ...], eraser: Eraser, filler: Filler | None
) -> Painting:
    text = picture.crop(box)
    patch = eraser.erase(text)
    if patch.size != text.size:
        raise ComicStageError(f"the eraser returned {patch.size}, expected {text.size}")
    painting = Painting(patch.convert("RGBA"), box)
    if filler is None:
        return painting
    if filler.is_left(picture, _with(picture, painting), box, others):
        raise ComicStageError("part of the text would stay")
    return filler.finished(picture, painting, box, others)


def _places(project: ComicProject, canvas: Canvas, region: Region, around: Box) -> tuple[Box, tuple[Box, ...]]:
    """Where the text and those beside it are in the picture of its surroundings."""
    beside = (other.box for other in project.state(canvas.id).regions if other.id != region.id)
    box, *others = (shift(text, -around[0], -around[1]) for text in (region.box, *beside) if overlap(text, around))
    return box, tuple(others)


def _with(picture: Image.Image, painting: Painting) -> Image.Image:
    return put_on(picture.convert("RGB"), (0, 0, *picture.size), painting.picture, painting.box)


async def _paint_all(
    project: ComicProject,
    reader: PageReader,
    painter: Painter,
    filler: Filler | None,
    font_path: Path,
    at_once: int,
    should_stop: Callable[[], bool],
    report: Report,
    only: Only,
    waiting: deque[tuple[str, str]] | None,
) -> bool:
    """`waiting` can grow while this goes on."""
    canvases = {canvas.id: canvas for canvas in project.canvases}
    if waiting is None:
        waiting = deque((canvas.id, region.id) for canvas, region in _todo(project, "patch", only))
    most = max(1, at_once)
    limit, working, held, done, useless = most, 0, 0, 0, 0
    is_proven = False
    slots, overlap = asyncio.Semaphore(most), Overlap(should_stop)
    told = (0, 0)

    def tell() -> None:
        nonlocal told
        now = (done, done + held + len(waiting))
        if now != told:
            told = now
            report("paint", *now)

    def room() -> int:
        """Until one is of use, no more are on their way than it takes to tell that the painter is unfit."""
        return limit if is_proven else min(limit, max(1, UNFIT_AFTER - useless))

    def judge(is_useful: bool | None) -> None:
        nonlocal is_proven, useless
        if is_useful is None:
            return
        useless = 0 if is_useful else useless + 1
        is_proven = is_proven or is_useful
        if useless >= UNFIT_AFTER and waiting:
            raise PainterUnfit("painter_unfit")

    async def attempt(canvas_id: str, region_id: str) -> bool:
        waits = iter(BUSY_WAITS_SECONDS)
        while True:
            try:
                judge(await _paint(project, canvases[canvas_id], region_id, reader, painter, filler, font_path, only))
                return True
            except PainterBusy:
                if working > 1:
                    return False
                seconds = next(waits, None)
                if seconds is None:
                    raise
            await asyncio.sleep(seconds)
            if should_stop():
                raise Halted

    async def work() -> None:
        """One picture after another. When the service is busy this one steps back, so fewer are asked for at once."""
        nonlocal done, held, limit, working
        try:
            while waiting and working <= room():
                place = waiting.popleft()
                held += 1
                try:
                    is_done = await overlap.do(slots, lambda: attempt(*place))
                finally:
                    held -= 1
                if not is_done:
                    waiting.appendleft(place)
                    limit = working - 1
                    return
                done += 1
                tell()
        finally:
            working -= 1

    async def work_together() -> None:
        nonlocal working
        begun: set[asyncio.Task[None]] = set()
        while True:
            tell()
            while working < room() and working - held < len(waiting):
                working += 1
                begun.add(asyncio.create_task(work()))
            if not begun:
                return
            ended, begun = await asyncio.wait(begun, timeout=ASKED_AGAIN_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            if any([task.exception() for task in ended]):
                await overlap.all(begun)
                raise Halted

    return await overlap.is_finished(work_together())


async def _paint(
    project: ComicProject,
    canvas: Canvas,
    region_id: str,
    reader: PageReader,
    painter: Painter,
    filler: Filler | None,
    font_path: Path,
    only: Only,
) -> bool | None:
    """Whether the painting was of use; None when that says nothing about the painter."""
    region = project.region(canvas.id, region_id)  # each picture takes a while; the person may have changed this one
    if not needs(project, region, "patch", only):
        return None
    if only.again == "patch":
        if "page_read_only" in region_issues(project, canvas, region, font_path):
            return None
    elif _painting_failed(region) or not can_be_lettered(project, canvas, region, font_path):
        return None
    basis = region.basis("patch")
    around = surroundings(canvas, region.box)
    if around is None:
        project.save_failure(canvas.id, region.id, "patch", "the text is too long and narrow to repaint", basis)
        return None
    picture = reader.crop(canvas, around)
    box, others = _places(project, canvas, region, around)
    project.start_painting(canvas.id, region.id, basis)
    try:
        painted = await painter.remove_text(picture, region.source_text or "", box)
        painting = await asyncio.to_thread(_checked, picture, painted, box, others, filler)
    except PainterUnavailable:
        project.cancel_painting(canvas.id, region.id, region.errors.get("patch", ""))
        raise
    except PictureNotAccepted as exc:
        if only.again == "patch":
            project.save_failure(canvas.id, region.id, "patch", str(exc), basis)
        else:
            project.cancel_painting(canvas.id, region.id, str(exc))
        return False
    except Exception as exc:
        project.save_failure(canvas.id, region.id, "patch", str(exc), basis)
        if not isinstance(exc, ComicStageError):
            raise
        return None if isinstance(exc, PictureUnwelcome) else False
    else:
        box = shift(painting.box, around[0], around[1])
        # The one before may still be in use.
        name = _save_picture(project, canvas, region, painting.picture, f"{basis}-{uuid.uuid4().hex[:8]}")
        if painting.problem:
            project.save_refused(canvas.id, region.id, name, box, painting.problem, basis)
        else:
            project.save_patch(canvas.id, region.id, name, box, basis)
        return not painting.problem


def _checked(
    picture: Image.Image, painted: Image.Image, box: Box, others: tuple[Box, ...], filler: Filler | None
) -> Painting:
    painting = painted_patch(picture, painted, box, others)
    if painting.problem or filler is None or not filler.is_left(picture, _with(picture, painting), box, others):
        return painting
    return replace(painting, problem="there are still letters in the painting")


def _painting_failed(region: Region) -> bool:
    """Paid for and refused; only a person asks again. A painted picture whose file was lost is not a failure."""
    return region.painted_basis == region.basis("patch") != region.patch_basis


def surroundings(canvas: Canvas, box: Box) -> Box | None:
    """The painter needs to see what the text covers, so the text goes in the middle of a square where it can."""
    frames = [slot_box(slot) for slot in canvas.slots_in(box)]
    left, right = min((box[0], *(frame[0] for frame in frames))), max((box[2], *(frame[2] for frame in frames)))
    # The empty space beside a narrow page is no drawing, but a tall text may need the width.
    return _square(canvas, box, left, right) or _square(canvas, box, 0, canvas.width)


def _square(canvas: Canvas, box: Box, start: int, end: int) -> Box | None:
    longest = max(box[2] - box[0], box[3] - box[1])
    side = max(PAINTED_MIN_PX, round(PAINTED_SHARE * longest))
    width, height = min(side, end - start), min(side, canvas.height)
    width, height = min(width, int(height * PAINTED_MAX_RATIO)), min(height, int(width * PAINTED_MAX_RATIO))
    if width < box[2] - box[0] or height < box[3] - box[1]:
        return None
    left = min(max(start, (box[0] + box[2] - width) // 2), end - width)
    top = min(max(0, (box[1] + box[3] - height) // 2), canvas.height - height)
    return (left, top, left + width, top + height)


def _save_picture(project: ComicProject, canvas: Canvas, region: Region, picture: Image.Image, version: str) -> str:
    canvas_key = hashlib.sha256(canvas.id.encode()).hexdigest()[:16]
    name = f"{canvas_key}-{region.id}-{version}.png"
    target = project.directory / "assets" / name
    partial = target.with_suffix(".partial")
    picture.save(partial, format="PNG")
    os.replace(partial, target)
    return name
