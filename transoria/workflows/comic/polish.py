"""After the translation: read it again in its context, and shorten what does not fit where it has to go."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from transoria.workflows.comic.asked import Only, is_meant
from transoria.workflows.comic.at_once import Overlap
from transoria.workflows.comic.project import ComicProject, ComicSettings, Region, is_storable
from transoria.workflows.comic.render import fits
from transoria.workflows.comic.stages import Checker, ComicStageError, Shortener, TightLine
from transoria.workflows.comic.story import Report, StoryIndex, has_work, missing_names, name_rules
from transoria.workflows.comic.terms import mentions
from transoria.workflows.comic.writing import is_left_over
from transoria.workflows.translation.rules import Glossary


LINES_PER_CHECK = 40
CONTEXT_LINES = 10
LINES_TO_SHORTEN = 20
SHORTENING_ROUNDS = 2
# Why a line is no longer what the translator wrote.
CORRECTED = "corrected"
TOO_LONG = "too_long"

_Line = tuple[str, Region]


def translated_lines(project: ComicProject) -> list[_Line]:
    return [
        (canvas.id, region)
        for canvas in project.canvases
        for region in project.state(canvas.id).regions
        if region.source_text and region.translation and not region.keep_original
    ]


def is_unchecked(project: ComicProject, region: Region) -> bool:
    return _is_of_a_model(project, region) and not region.checked


def is_too_long(project: ComicProject, region: Region, font_path: Path) -> bool:
    """Nothing shorter was looked for yet, so another run may still make it fit."""
    is_open = _is_of_a_model(project, region) and region.too_small != region.area
    # Setting it the other way is no wish for other words.
    return is_open and not fits(replace(region, direction=""), region.translation or "", font_path, project.settings)


def _is_of_a_model(project: ComicProject, region: Region) -> bool:
    return (
        bool(region.translation)
        and "translation" not in region.locked
        and region.is_current("translation")
        and has_work(project, region)
    )


async def check_translation(
    project: ComicProject, checker: Checker, should_stop: Callable[[], bool], report: Report, only: Only, at_once: int
) -> bool:
    """Each line once. A part the model would not check stays unchecked, and the page says so."""
    if only.again:
        return True
    story = translated_lines(project)
    parts = _parts([is_unchecked(project, region) and is_meant(canvas_id, region, only) for canvas_id, region in story])
    slots, overlap = asyncio.Semaphore(at_once), Overlap(should_stop)
    total = sum(len(wanted) for _, _, wanted in parts)
    done = 0

    async def check(start: int, end: int, wanted: list[int]) -> None:
        nonlocal done
        await overlap.do(slots, lambda: _check(project, checker, story, range(start, end), wanted))
        done += len(wanted)
        report("check", done, total)

    async def check_all() -> None:
        await overlap.all(check(*part) for part in parts)

    if parts:
        report("check", 0, total)
    try:
        return await overlap.is_finished(check_all())
    finally:
        checker.release()


def _parts(is_wanted: list[bool]) -> list[tuple[int, int, list[int]]]:
    parts = []
    start = 0
    while start < len(is_wanted):
        if not is_wanted[start]:
            start += 1
            continue
        wanted = [index for index in range(start, min(start + LINES_PER_CHECK, len(is_wanted))) if is_wanted[index]]
        parts.append((start, wanted[-1] + 1, wanted))
        start += LINES_PER_CHECK
    return parts


async def _check(project: ComicProject, checker: Checker, story: list[_Line], part: range, wanted: list[int]) -> None:
    index = StoryIndex(project)
    asked = {str(number): story[place] for number, place in enumerate(wanted, 1)}
    numbers = dict(zip(wanted, asked, strict=True))
    # A line without a number is only there to be read along.
    lines = tuple(index.line(numbers.get(place, ""), story[place][1]) for place in part)
    before = tuple(index.line("", region) for _, region in story[max(0, part.start - CONTEXT_LINES) : part.start])
    settings = project.settings
    languages = (settings.source_language, settings.target_language)
    try:
        fixes = await checker.check(lines, before, *languages, index.notes([story[place] for place in part]))
    except ComicStageError:
        return
    rules = name_rules(index.names)
    for number, (canvas_id, region) in asked.items():
        better = replace(region, translation=fixes.get(number, region.translation or "").strip())
        if better.translation != region.translation and _is_no_worse(project, region, better, rules):
            project.save_translation(
                canvas_id, region.id, better.translation or "", region.basis("translation"), index.names, mentions,
                checked=True, note=CORRECTED, instead_of_made=region.translation,
            )  # fmt: skip
        else:
            project.save_checked(canvas_id, region.id, region.translation or "")


def _is_no_worse(project: ComicProject, before: Region, after: Region, rules: Glossary) -> bool:
    text, source = after.translation or "", before.source_text or ""
    if not text or not is_storable(text) or set(missing_names(after, rules)) - set(missing_names(before, rules)):
        return False
    return not is_left_over(source, text, project.settings) or is_left_over(source, before.translation or "", project.settings)


@dataclass
class _Tight:
    canvas_id: str
    region: Region
    text: str
    most: int


async def shorten_translation(
    project: ComicProject,
    shortener: Shortener,
    font_path: Path,
    should_stop: Callable[[], bool],
    report: Report,
    only: Only,
) -> bool:
    """What is too long for its place would leave the original in the picture."""
    if only.again == "patch":
        return True
    tight = [
        _Tight(canvas_id, region, region.translation or "", _most(region, font_path, project.settings))
        for canvas_id, region in translated_lines(project)
        if is_meant(canvas_id, region, only) and is_too_long(project, region, font_path)
    ]
    try:
        for start in range(0, len(tight), LINES_TO_SHORTEN):
            report("shorten", start, len(tight))
            if should_stop():
                return False
            await _shorten(project, shortener, font_path, tight[start : start + LINES_TO_SHORTEN])
    finally:
        shortener.release()
    return True


async def _shorten(project: ComicProject, shortener: Shortener, font_path: Path, batch: list[_Tight]) -> None:
    index = StoryIndex(project)
    settings = project.settings
    left = [line for line in batch if line.most > 0]
    for _ in range(SHORTENING_ROUNDS):
        if not left:
            break
        asked = {str(number): line for number, line in enumerate(left, 1)}
        lines = tuple(
            TightLine(number, line.region.source_text or "", line.text, line.most, index.speaker(line.region.speaker))
            for number, line in asked.items()
        )
        notes = index.notes([(line.canvas_id, line.region) for line in left])
        try:
            answers = await shortener.shorten(lines, settings.source_language, settings.target_language, notes)
        except ComicStageError:
            break
        left = []
        for number, line in asked.items():
            region, source = line.region, line.region.source_text or ""
            was_left_over = is_left_over(source, line.text, settings)
            shorter = [
                text
                for text in answers.get(number, ())
                if text and is_storable(text) and len(text) < len(line.text)
                if was_left_over or not is_left_over(source, text, settings)
            ]
            fitting = [text for text in shorter if fits(region, text, font_path, settings)]
            if fitting:
                project.save_translation(
                    line.canvas_id, region.id, max(fitting, key=len), region.basis("translation"), index.names, mentions,
                    checked=region.checked, note=TOO_LONG, instead_of_made=region.translation,
                )  # fmt: skip
            else:
                left.append(replace(line, text=min(shorter, key=len, default=line.text)))
    for line in (*left, *(line for line in batch if line.most == 0)):
        project.save_too_small(line.canvas_id, line.region.id, line.region.translation or "", line.region.area)


def _most(region: Region, font_path: Path, settings: ComicSettings) -> int:
    """How many characters of this translation would fit."""
    text = region.translation or ""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if fits(region, text[:middle], font_path, settings) else (low, middle - 1)
    return low
