"""The first scenes from start to end, so that a person can judge the translation before the rest is made."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from transoria.workflows.comic.asked import Only
from transoria.workflows.comic.canvas import STRIP, PageReader
from transoria.workflows.comic.pipeline import ComicStages, clean_pictures, finish_translation
from transoria.workflows.comic.project import ComicProject
from transoria.workflows.comic.reading import read_comic
from transoria.workflows.comic.story import VIEWS_PER_SCENE, Report, Scene, has_work, read_story, scenes
from transoria.workflows.comic.terms import settle_terms


TRIAL_LINES = 20


async def try_comic(
    project: ComicProject,
    stages: ComicStages,
    should_stop: Callable[[], bool] = lambda: False,
    report: Report = lambda step, done, total: None,
) -> bool:
    """False when stopped early. All of it is kept: the whole run goes on from here."""
    reader = PageReader(project.folder)
    chosen = await _choose(project, stages, reader, should_stop, report)
    if chosen is None:
        return False
    only = Only(frozenset((canvas_id, region.id) for scene in chosen for canvas_id, region in scene.items))
    if not only:
        return True
    if stages.story_reader is not None:
        try:
            if not await read_story(
                project, reader, stages.story_reader, stages.novel, should_stop, report, by=stages.story_by, trial=chosen
            ):
                return False
        finally:
            stages.story_reader.release()
    if stages.term_reader is not None:
        try:
            if not await settle_terms(project, stages.term_reader, stages.novel, should_stop, report, only):
                return False
        finally:
            stages.term_reader.release()
    return await finish_translation(project, stages, should_stop, report, only) and await clean_pictures(
        project, stages, reader, should_stop, report, only
    )


async def _choose(
    project: ComicProject, stages: ComicStages, reader: PageReader, should_stop: Callable[[], bool], report: Report
) -> tuple[Scene, ...] | None:
    """Reads on until there is enough to judge."""
    step = 1 if project.settings.layout == STRIP else VIEWS_PER_SCENE
    chosen: tuple[Scene, ...] = ()
    for book in project.by_book():
        before = chosen
        for end in range(step, len(book.canvases) + step, step):
            part = replace(book, canvases=book.canvases[:end])
            if not await read_comic(part, stages, reader, should_stop, report, Only()):
                return None
            found = scenes(part)
            # The last scene still grows with the next page, and would then be read again.
            chosen = (*before, *_with_work(project, found if end >= len(book.canvases) else found[:-1]))
            if (enough := _enough(project, chosen)) is not None:
                return enough
    return chosen


def _with_work(project: ComicProject, found: tuple[Scene, ...]) -> tuple[Scene, ...]:
    return tuple(scene for scene in found if _lines(project, scene) > 0)


def _enough(project: ComicProject, found: tuple[Scene, ...]) -> tuple[Scene, ...] | None:
    lines = 0
    for index, scene in enumerate(found, 1):
        lines += _lines(project, scene)
        if lines >= TRIAL_LINES:
            return found[:index]
    return None


def _lines(project: ComicProject, scene: Scene) -> int:
    return sum(has_work(project, region) for _, region in scene.items)
