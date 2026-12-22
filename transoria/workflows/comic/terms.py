from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping

from transoria.domain import Language
from transoria.workflows.comic.asked import Only, is_meant
from transoria.workflows.comic.project import (
    ComicProject,
    Region,
    Story,
    Term,
    is_storable,
    without_word,
)
from transoria.workflows.comic.stages import ComicStageError, TermReader
from transoria.workflows.comic.story import Report, has_work, in_short, name_rules
from transoria.workflows.comic.writing import is_left_over


NAMES_PER_REQUEST = 60
LINES_PER_NAME = 6
LINES_PER_SEARCH = 120


async def settle_terms(
    project: ComicProject,
    term_reader: TermReader,
    novel: str,
    should_stop: Callable[[], bool],
    report: Report,
    only: Only = Only(),
) -> bool:
    """Decide once how names and other recurring words are written, before anything is translated."""
    if not await _choose_names(project, term_reader, novel, should_stop, report, only):
        return False
    return await _search(project, term_reader, novel, should_stop, report, only)


def mentions(names: Mapping[str, str]) -> Callable[[Region], dict[str, str]]:
    rules = name_rules(names)
    return lambda region: {entry.info: entry.dst for entry in rules.match(region.source_text or "")}


def _settled(story: Story) -> dict[str, str]:
    return {name: written for name, written in story.names.items() if name not in story.stale}


def _texts(project: ComicProject, only: Only, without_sounds: bool = False) -> list[str]:
    return [
        region.source_text or ""
        for canvas in project.canvases
        for region in project.state(canvas.id).regions
        if has_work(project, region) and is_meant(canvas.id, region, only)
        if not (without_sounds and region.kind == "sfx")
    ]


async def _choose_names(
    project: ComicProject, term_reader: TermReader, novel: str, should_stop: Callable[[], bool], report: Report, only: Only
) -> bool:
    story = project.story()
    texts = _texts(project, only)
    settled = _settled(story)
    wanted = {}
    for name in dict.fromkeys((*(person.name for person in story.characters), *story.found_names)):
        if name and name not in settled and name not in story.dropped:
            rule = name_rules({name: name})
            # Somebody is called in short lines, so those tell best whether it is a name.
            lines = sorted({text for text in texts if rule.match(text)}, key=lambda text: (len(text), text))
            if lines:
                wanted[name] = tuple(lines[:LINES_PER_NAME])
    names = list(wanted)
    languages = (project.settings.source_language, project.settings.target_language)
    for start in range(0, len(names), NAMES_PER_REQUEST):
        report("terms", start, len(names))
        if should_stop():
            return False
        asked = {name: wanted[name] for name in names[start : start + NAMES_PER_REQUEST]}
        try:
            words = await term_reader.ordinary_words(asked, languages[0])
            project.forget_names({word: _described(word, project) for word in words if word in asked})
            asked = {name: lines for name, lines in asked.items() if name not in words}
            people = project.story().characters
            chosen = await term_reader.choose_names(asked, people, novel, *languages) if asked else {}
        except ComicStageError:
            continue  # Asked again on the next run; until then each line carries its context alone.
        good = {name: chosen[name].strip() for name in asked if isinstance(chosen.get(name), str)}
        project.save_names({name: written for name, written in good.items() if _is_written(name, written, project)}, mentions)
    return True


async def _search(
    project: ComicProject, term_reader: TermReader, novel: str, should_stop: Callable[[], bool], report: Report, only: Only
) -> bool:
    """Go through every text once; one that is changed or added later is gone through on the next run."""
    # Given nothing but sounds, a model lists sounds.
    texts = list(dict.fromkeys(_texts(project, only, without_sounds=True)))
    done = set(project.story().searched)
    new = [text for text in texts if _mark(text) not in done]
    languages = (project.settings.source_language, project.settings.target_language)
    for start in range(0, len(new), LINES_PER_SEARCH):
        report("terms", start, len(new))
        if should_stop():
            return False
        batch = tuple(new[start : start + LINES_PER_SEARCH])
        known = {entry.info: entry.dst for entry in name_rules(_settled(project.story())).match_many(batch)}
        try:
            found = await term_reader.find_terms(batch, known, novel, *languages)
        except ComicStageError:
            continue
        said = "\n".join(batch)
        good = {
            name: Term(known.get(name, term.written), term.kind, term.note)
            for name, term in ((name.strip(), term) for name, term in found.items())
            if name and is_storable(f"{name}{term.written}{term.kind}{term.note}")
            and (name in known or (name_rules({name: name}).match(said) and _is_written(name, term.written, project)))
        }
        project.save_terms(good, [_mark(text) for text in batch], mentions)
    if not only:
        _drop_not_found_again(project, texts)
    return True


def _drop_not_found_again(project: ComicProject, texts: list[str]) -> None:
    """A text that could not be searched may still hold an old term, so that one stays."""
    story = project.story()
    searched = set(story.searched)
    unsearched = [text for text in texts if _mark(text) not in searched]
    held = {entry.info for entry in name_rules({name: name for name in story.stale}).match_many(unsearched)}
    gone = [name for name in story.stale if name not in held]
    if gone:
        project.drop_stale(gone, mentions)


def _mark(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:12]


def _described(word: str, project: ComicProject) -> str:
    """What to call the person who was noted under a word that is no name."""
    about = next((person.about for person in project.story().characters if person.name == word), "")
    return in_short(without_word(about, word, "").lstrip(" ,.;:，。；："))


def _is_written(name: str, written: str, project: ComicProject) -> bool:
    settings = project.settings
    if not written or (settings.target_language is not Language.ENGLISH and name.isascii() and written.casefold() == name.casefold()):
        return False
    # An English word may be part of a name; one half in Hangul or kana would be copied into every line.
    return settings.source_language is Language.ENGLISH or not is_left_over(name, written, settings)
