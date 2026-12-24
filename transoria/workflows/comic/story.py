from __future__ import annotations

import asyncio
import hashlib
import json
import re
import unicodedata
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher

from PIL import Image, ImageDraw, ImageFont

from transoria.workflows.comic.at_once import Overlap
from transoria.workflows.comic.canvas import STRIP, Box, Canvas, PageReader, shift
from transoria.workflows.comic.lines import on_one_line
from transoria.workflows.comic.project import Character, ComicProject, Region, Story, is_storable
from transoria.workflows.comic.stages import (
    ComicStageError,
    SceneRead,
    SceneRefused,
    SceneView,
    StoryNotes,
    StoryReader,
    TextLine,
    checked_string,
)
from transoria.workflows.comic.writing import stays_as_it_is
from transoria.workflows.translation.rules import Glossary, GlossaryEntry


VIEW_MAX_HEIGHT_PX = 1600
VIEW_MARGIN_PX = 240
VIEW_MAX_SIDE_PX = 800
VIEWS_PER_SCENE = 6
TEXTS_PER_SCENE = 30
EARLIER_SCENES = 4
# Read one after the other, so that the scenes read side by side know who is who.
SCENES_TO_MEET = 3
SHORT_ABOUT = 24
LINES_PER_REVIEW = 400
MIN_OWNER_LETTERS, OWNER_LIKENESS = 3, 0.8
MIN_LIKENESS = 0.5
_LATIN_NAME = re.compile(r"[A-Za-z][A-Za-z .'’-]*")
_ENOUGH_WORDS = re.compile(r".{6,}?(?=[,.;，。；])")
_CHARACTER_ID = re.compile(r"c[1-9][0-9]{0,3}")
_MARK_PX = 22


# Step, how many of its items are done, how many there are.
Report = Callable[[str, int, int], None]


@dataclass(frozen=True)
class _View:
    canvas: Canvas
    box: Box
    regions: tuple[Region, ...]


@dataclass(frozen=True)
class Scene:
    views: tuple[_View, ...]

    @property
    def items(self) -> tuple[tuple[str, Region], ...]:
        return tuple((view.canvas.id, region) for view in self.views for region in view.regions if not region.removed)

    @property
    def key(self) -> str:
        # Boxes a person added or deleted leave the scene what it was, so the rest is not read again.
        members = [
            (view.canvas.id, region.id) for view in self.views for region in view.regions if not region.added
        ]
        return hashlib.sha256(json.dumps(members).encode()).hexdigest()[:16]


async def read_story(
    project: ComicProject,
    reader: PageReader,
    story_reader: StoryReader,
    novel: str,
    should_stop: Callable[[], bool],
    report: Report,
    at_once: int = 1,
    by: str = "",
    trial: tuple[Scene, ...] | None = None,
) -> bool:
    """Read the whole comic once, so that names and voices are settled before the first line is translated.

    `by` names the model: what one refused is only worth asking another. `trial` are the only scenes to read now.
    """
    story = project.story()
    found = tuple(
        scene
        for scene in (scenes(project) if trial is None else trial)
        if scene.key in story.scenes or is_worth_reading(project, scene)
    )
    cast = await _novel_cast(project, story_reader, novel)
    waiting = [index for index, scene in enumerate(found) if not _is_settled(story, scene, by)]
    met = sum(scene.key in story.scenes for scene in found)
    alone = waiting[: max(0, SCENES_TO_MEET - met)] if at_once > 1 else []
    slots, overlap = asyncio.Semaphore(at_once), Overlap(should_stop)
    done = len(found) - len(waiting)

    def look_at(index: int) -> Awaitable[None]:
        return _read_scene(project, reader, story_reader, found[index], _earlier(project, found[:index]), cast, by)

    async def read(index: int) -> None:
        nonlocal done
        await overlap.do(slots, lambda: look_at(index))
        done += 1
        report("story", done, len(found))

    async def read_all() -> None:
        for index in alone:
            await read(index)
        await overlap.all(read(index) for index in waiting[len(alone) :])

    if waiting:
        report("story", done, len(found))
    if not await overlap.is_finished(read_all()):
        return False
    return trial is not None or await _review(project, story_reader, found, cast, should_stop)


def is_worth_reading(project: ComicProject, scene: Scene) -> bool:
    """Nobody has to know who speaks where nothing is translated."""
    texts = [region for _, region in scene.items if region.source_text]
    return not texts or any(has_work(project, region) for region in texts)


def has_work(project: ComicProject, region: Region) -> bool:
    return bool(region.source_text) and not region.keep_original and not stays_as_it_is(region, project.settings)


def _is_settled(story: Story, scene: Scene, by: str) -> bool:
    # A text recognized later is still read, so its speaker is found.
    is_read = scene.key in story.scenes and all(item in story.read for item in _with_text(scene))
    return is_read or (scene.key in story.refused and story.refused[scene.key] == by)


def _earlier(project: ComicProject, found: Sequence[Scene]) -> tuple[str, ...]:
    known = project.story().scenes
    return tuple(summary for scene in found if (summary := known.get(scene.key)))[-EARLIER_SCENES:]


def _with_text(scene: Scene) -> tuple[tuple[str, str], ...]:
    return tuple((canvas_id, region.id) for canvas_id, region in scene.items if region.source_text)


async def _novel_cast(project: ComicProject, story_reader: StoryReader, novel: str) -> str:
    known = project.story().novel_cast
    if known or not novel:
        return known
    try:
        cast = checked_string(await story_reader.meet_cast(novel, project.settings.target_language), "the story reader")
    except ComicStageError:
        return ""
    project.save_novel_cast(cast)
    return cast


def scenes(project: ComicProject) -> tuple[Scene, ...]:
    """Grouped by where texts are, not by what they say, so an edit does not move the borders."""
    # Never across two books: which books are worked on can change, and nothing is read twice because of it.
    return tuple(scene for book in project.by_book() for scene in _scenes(book))


def _scenes(project: ComicProject) -> tuple[Scene, ...]:
    found: list[Scene] = []
    views: list[_View] = []
    for view in (view for canvas in project.canvases for view in _views(project, canvas)):
        full = sum(map(_found_in, views)) + _found_in(view) > TEXTS_PER_SCENE
        if any(map(_found_in, views)) and (full or sum(map(bool, map(_found_in, views))) == VIEWS_PER_SCENE):
            found.append(Scene(tuple(views)))
            views = []
        views.append(view)
    return (*found, Scene(tuple(views))) if views else tuple(found)


def _found_in(view: _View) -> int:
    return sum(not region.added for region in view.regions)


def _views(project: ComicProject, canvas: Canvas) -> list[_View]:
    regions = project.state(canvas.id, with_removed=True).regions
    if not regions:
        return []
    if project.settings.layout != STRIP:
        return [_View(canvas, (0, 0, canvas.width, canvas.height), regions)]
    groups: list[list[Region]] = []
    for region in regions:
        first = next((other for other in groups[-1] if region.added or not other.added), None) if groups else None
        if first and _first_box(region)[3] - _first_box(first)[1] <= VIEW_MAX_HEIGHT_PX:
            groups[-1].append(region)
        else:
            groups.append([region])
    return [_View(canvas, _around(canvas, group), tuple(group)) for group in groups]


def _first_box(region: Region) -> Box:
    return region.found or region.box


def _around(canvas: Canvas, group: Sequence[Region]) -> Box:
    top = min(region.box[1] for region in group) - VIEW_MARGIN_PX
    bottom = max(region.box[3] for region in group) + VIEW_MARGIN_PX
    return (0, max(0, top), canvas.width, min(canvas.height, bottom))


async def _read_scene(
    project: ComicProject,
    reader: PageReader,
    story_reader: StoryReader,
    scene: Scene,
    earlier: tuple[str, ...],
    cast: str,
    by: str,
) -> None:
    keys: dict[str, tuple[str, str]] = {}
    views = []
    for view in scene.views:
        lines, marks = [], []
        for region in view.regions:
            if not region.source_text or region.removed:
                continue
            number = str(len(keys) + 1)
            keys[number] = (view.canvas.id, region.id)
            lines.append(TextLine(number, region.kind, region.source_text))
            marks.append((number, shift(region.box, -view.box[0], -view.box[1])))
        views.append(SceneView(_numbered(reader.crop(view.canvas, view.box), marks), tuple(lines)))
    if not keys:
        project.save_scene(scene.key, "", (), (), {}, {})
        return
    story = project.story()
    known = story.characters
    # A scene is read again for a text that is new in it; what was settled for the others stays.
    new = {number: key for number, key in keys.items() if scene.key not in story.scenes or key not in story.read}
    languages = (project.settings.source_language, project.settings.target_language)
    try:
        read = await story_reader.read_scene(tuple(views), known, earlier, cast, *languages)
        summary, people, speakers = _checked_scene(read, known, set(keys))
    except ComicStageError as exc:
        project.save_scene_failure(new.values(), str(exc))
        if isinstance(exc, SceneRefused):
            project.save_refusal(scene.key, by)
        return
    texts = {line.id: line.text for view in views for line in view.lines}
    corrections = {
        number: text.strip()
        for number, text in read.corrections.items()
        if number in new and _is_misreading(texts[number], text)
    }
    said = "\n".join({**texts, **corrections}.values())
    names = tuple(name for name in read.names if name.strip() and name in said)
    project.save_scene(
        scene.key,
        summary,
        people,
        names,
        {keys[number]: who for number, who in speakers.items() if number in new},
        {keys[number]: text for number, text in corrections.items()},
        met=known,
        outside=[
            new[number]
            for number, whose in read.outside.items()
            if number in new and not speakers[number] and _is_named(whose, texts[number])
        ],
    )


def _is_named(whose: str, text: str) -> bool:
    """What the model takes for a mark has to say its owner's name, or a part of it, as whole words."""
    name, mark = (" ".join(re.findall(r"\w+", words.casefold())) for words in (whose, text))
    is_there = f" {name} " in f" {mark} " or f" {mark} " in f" {name} " or _likeness(name, mark) >= OWNER_LIKENESS
    return min(len(name), len(mark)) >= MIN_OWNER_LETTERS and is_there


def _is_misreading(before: str, after: str) -> bool:
    """A correction changes some letters; anything further away is another text, not this one."""
    if not after.strip() or after.strip() == before or not is_storable(after):
        return False
    return is_alike(before, after)


def is_alike(one: str, other: str) -> bool:
    return _likeness(one, other) >= MIN_LIKENESS


def _likeness(one: str, other: str) -> float:
    return SequenceMatcher(None, _letters(one), _letters(other)).ratio()


def _letters(text: str) -> str:
    # Hangul syllables fall apart into their letters, so one wrong vowel stays a small difference.
    return unicodedata.normalize("NFD", text)


async def _review(
    project: ComicProject,
    story_reader: StoryReader,
    found: tuple[Scene, ...],
    cast: str,
    should_stop: Callable[[], bool],
) -> bool:
    """With the whole comic known, put right what was guessed too early."""
    story = project.story()
    if any(scene.key not in story.scenes and scene.key not in story.refused for scene in found):
        return True
    found = tuple(scene for scene in found if scene.key in story.scenes)
    by_hand = {(canvas_id, region.id) for scene in found for canvas_id, region in scene.items if region.added}
    seen = json.dumps([[scene.key for scene in found], [list(item) for item in sorted(story.read) if item not in by_hand]])
    key = hashlib.sha256(seen.encode()).hexdigest()[:16]
    if story.reviewed == key or not story.characters:
        return True
    items = [
        (canvas_id, project.region(canvas_id, region.id)) for scene in found for canvas_id, region in scene.items
    ]
    items = [item for item in items if item[1].source_text]
    summaries = tuple(summary for scene in found if (summary := story.scenes[scene.key]))
    languages = (project.settings.source_language, project.settings.target_language)
    people = {person.id: person for person in story.characters}
    speakers: dict[tuple[str, str], str] = {}
    corrections: dict[tuple[str, str], str] = {}
    respelled: dict[str, str] = {}
    for start in range(0, len(items), LINES_PER_REVIEW):
        if should_stop():
            return False
        part = {str(number): item for number, item in enumerate(items[start : start + LINES_PER_REVIEW], 1)}
        lines = tuple(
            TextLine(number, region.kind, region.source_text or "", speaker=region.speaker)
            for number, (_, region) in part.items()
        )
        try:
            review = await story_reader.review(lines, tuple(people.values()), summaries, cast, *languages)
            _, changed, _ = _checked_scene(SceneRead("", review.characters), tuple(people.values()), set())
        except ComicStageError:
            return True  # The first reading stands, and the next run reviews it again.
        people = {**people, **{person.id: person for person in changed}}
        for number, who in review.speakers.items():
            if number in part and (who in people or not who):
                speakers[(part[number][0], part[number][1].id)] = who
        for number, spelling in review.spelling.items():
            if number not in part:
                continue
            canvas_id, region = part[number]
            text = region.source_text or ""
            for wrong, right in spelling.items():
                # A shortened name inside its full form is no mistake.
                if wrong in text and _is_misreading(wrong, right) and not (wrong in right and right in text):
                    text = text.replace(wrong, right)
                    respelled[wrong] = right
            if text != region.source_text:
                corrections[(canvas_id, region.id)] = text
    final = "\n".join(corrections.get((canvas_id, region.id), region.source_text or "") for canvas_id, region in items)
    # A spelling that is right somewhere else belongs to another person or is an ordinary word.
    gone = {wrong: right for wrong, right in respelled.items() if wrong not in final.replace(right, "")}
    project.save_review(key, people.values(), respelled.values(), speakers, corrections, gone, met=story.characters)
    return True


def _checked_scene(
    read: SceneRead, known: tuple[Character, ...], numbers: set[str]
) -> tuple[str, tuple[Character, ...], dict[str, str]]:
    if not isinstance(read, SceneRead):
        raise ComicStageError("the story reader returned nothing")
    summary = checked_string(read.summary, "the story reader")
    people = {person.id: person for person in known}
    changed = {}
    for person in read.characters:
        name = checked_string(person.name, "the story reader")
        about = checked_string(person.about, "the story reader")
        before = people.get(person.id, Character(person.id, in_short(about)))
        if not _CHARACTER_ID.fullmatch(person.id) or not (name or before.name):
            continue
        changed[person.id] = people[person.id] = Character(person.id, name or before.name, about or before.about)
    speakers = {number: who if who in people else "" for number, who in read.speakers.items() if number in numbers}
    return summary, tuple(changed.values()), {**dict.fromkeys(numbers, ""), **speakers}


def in_short(about: str) -> str:
    """What to call someone whose name has not come up."""
    found = _ENOUGH_WORDS.match(about.strip())
    return found[0][:SHORT_ABOUT].strip() if found else about.strip()[:SHORT_ABOUT]


def _numbered(picture: Image.Image, marks: list[tuple[str, Box]]) -> Image.Image:
    scale = min(1.0, VIEW_MAX_SIDE_PX / max(picture.size))
    size = (max(1, round(picture.width * scale)), max(1, round(picture.height * scale)))
    small = picture.resize(size, Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(small)
    font = ImageFont.load_default(_MARK_PX - 6)
    for number, box in marks:
        width = 8 + 9 * len(number)
        left = max(0, min(round(box[0] * scale) - width, small.width - width))
        top = max(0, min(round(box[1] * scale), small.height - _MARK_PX))
        draw.rectangle((left, top, left + width, top + _MARK_PX), fill=(220, 0, 0))
        draw.text((left + width / 2, top + _MARK_PX / 2), number, fill="white", font=font, anchor="mm")
    return small


class StoryIndex:
    """The story as the translator needs it, line by line."""

    def __init__(self, project: ComicProject) -> None:
        self._story = project.story()
        self._people = {person.id: person for person in self._story.characters}
        self._scene_of = {
            (canvas_id, region.id): self._story.scenes.get(scene.key, "")
            for scene in scenes(project)
            for canvas_id, region in scene.items
        }
        self._names = name_rules(self._story.names)

    def line(self, line_id: str, region: Region) -> TextLine:
        texts = region.source_lines or region.source_text or "", region.translation or ""
        return TextLine(line_id, region.kind, *texts, self.speaker(region.speaker), region.wish)

    def speaker(self, person_id: str) -> str:
        person = self._people.get(person_id)
        return self._story.names.get(person.name, person.name) if person else ""

    @property
    def names(self) -> Mapping[str, str]:
        return self._story.names

    def notes(self, batch: Sequence[tuple[str, Region]]) -> StoryNotes:
        summaries = dict.fromkeys(self._scene_of.get((canvas_id, region.id), "") for canvas_id, region in batch)
        speaking = dict.fromkeys(region.speaker for _, region in batch)
        matched = self._names.match_many(region.source_text or "" for _, region in batch)
        mentioned = {entry.dst for entry in matched}
        people = [
            Character(person.id, self.speaker(person.id), person.about)
            for person in self._story.characters
            if person.id in speaking or self.speaker(person.id) in mentioned
        ]
        return StoryNotes(
            scenes=tuple(summary for summary in summaries if summary),
            people=tuple(people),
            names=tuple((entry.info, entry.dst) for entry in matched),
        )


def name_rules(names: Mapping[str, str]) -> Glossary:
    """Latin names match whole words only: "Al" is not in "ALSO"."""
    entries = []
    for name, written in names.items():
        latin = _LATIN_NAME.fullmatch(name) is not None
        pattern = rf"(?<![A-Za-z]){re.escape(name)}(?![A-Za-z])" if latin else name
        entries.append(GlossaryEntry(src=pattern, dst=written, info=name, regex=latin))
    return Glossary(tuple(entries))


def missing_names(region: Region, rules: Glossary) -> tuple[str, ...]:
    """Names in the original that the translation does not write the agreed way."""
    if not region.translation or not region.source_text:
        return ()
    said = on_one_line(region.translation).casefold()
    return tuple(entry.info for entry in rules.match(region.source_text) if entry.dst.casefold() not in said)
