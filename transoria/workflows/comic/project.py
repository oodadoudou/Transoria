from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from pathlib import Path
from typing import NamedTuple

from transoria.domain import Language
from transoria.formats.comic_books import error_code, join_books
from transoria.formats.comic_folder import ComicFolder, ComicFolderError, open_comic_folder
from transoria.runtime.cache import atomic_write_text
from transoria.utils.paths import long_path, real_path
from transoria.workflows.comic.canvas import LAYOUTS, STRIP, Box, Canvas, build_canvases, overlap, page_of
from transoria.workflows.comic.languages import READ, WRITTEN, Part, exchange
from transoria.workflows.comic.lines import broken_like, on_one_line, swapped


CHINESE = (Language.CHINESE_SIMPLIFIED, Language.CHINESE_TRADITIONAL)
SOURCE_LANGUAGES = (Language.KOREAN, Language.JAPANESE, *CHINESE, Language.ENGLISH)
TARGET_LANGUAGES = (*CHINESE, Language.ENGLISH)
REGION_KINDS = ("dialogue", "narration", "aside", "sfx", "sign")
_USER_FIELDS = {
    "source_text": str,
    "translation": str,
    "kind": str,
    "speaker": str,
    "keep_original": bool,
    "wish": str,
    "face": str,
    "size": int,
    "direction": str,
}
# How a text is set, and what is wanted of its next translation; no result is made out of date by these.
_STYLE_FIELDS = frozenset({"wish", "face", "size", "direction"})
VERTICAL, HORIZONTAL = "vertical", "horizontal"
SIZES = (30, 300)
KEPT_TRANSLATIONS = 20
MIN_BOX_PX = 8
_BASIS_FIELDS = {"source_text": "source_basis", "translation": "translation_basis", "patch": "patch_basis"}
_LOCK_TIMEOUT_SECONDS = 30
_SCHEMA = """
CREATE TABLE IF NOT EXISTS canvases (id TEXT PRIMARY KEY, detected INTEGER NOT NULL, error TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS windows (canvas TEXT, span TEXT, texts TEXT NOT NULL, PRIMARY KEY (canvas, span));
CREATE TABLE IF NOT EXISTS regions (
    canvas TEXT, position INTEGER, id TEXT, data TEXT NOT NULL, PRIMARY KEY (canvas, id)
);
CREATE TABLE IF NOT EXISTS story (key TEXT PRIMARY KEY, data TEXT NOT NULL);
"""


SURE_CONFIDENCE = 0.85
INTERRUPTED = "painting was interrupted and may have been charged"
LEFT_HALFWAY = "painting was left halfway and may have been charged"
# What belongs to a text and goes back with it.
_MADE_WITH = {
    "source_text": ("source_text", "source_lines", "source_basis", "confidence"),
    "translation": (
        "translation",
        "translation_basis",
        "translated_from",
        "translated_terms",
        "terms_differ",
        "history",
        "checked",
        "note",
        "too_small",
    ),
}
_NOT_REFUSED: dict[str, object] = {"refused": "", "refused_box": None, "refused_basis": ""}
_TYPED_DETAILS: dict[str, dict[str, float]] = {"source_text": {"confidence": 1.0}}


class ComicProjectError(ValueError):
    pass


@dataclass(frozen=True)
class Region:
    id: str
    box: Box
    area: Box
    kind: str = "dialogue"
    source_text: str | None = None
    # The same text broken into lines or columns as in the picture; empty if that is not known.
    source_lines: str = ""
    source_basis: str = ""
    confidence: float = 1.0
    speaker: str = ""
    translation: str | None = None
    translation_basis: str = ""
    translated_from: str | None = None
    # The terms in this line as they were written then, and whether one is written differently now.
    translated_terms: tuple[tuple[str, str], ...] = ()
    terms_differ: bool = False
    patch: str = ""
    patch_basis: str = ""
    # Older jobs do not have it: there the patch is as large as the box.
    patch_box: Box | None = None
    painted_basis: str = ""
    # A painting that was paid for but not taken; a person can still take it.
    refused: str = ""
    refused_box: Box | None = None
    refused_basis: str = ""
    keep_original: bool = False
    wish: str = ""
    face: str = ""
    size: int = 100
    direction: str = ""
    history: tuple[str, ...] = ()
    # Read again in its context after it was written, and why it was changed since.
    checked: bool = False
    note: str = ""
    # The room for which no shorter translation was found.
    too_small: Box | None = None
    found: Box | None = None
    # A person chose where the translation goes.
    placed: bool = False
    added: bool = False
    removed: bool = False
    locked: tuple[str, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict)

    def basis(self, result: str) -> str:
        """Fingerprint of what a result is made from; a different value means the result is out of date."""
        inputs = {
            "source_text": (self.box,),
            "translation": (self.source_text, self.kind, self.speaker),
            "patch": (self.box,),
        }[result]
        return hashlib.sha256(json.dumps(inputs).encode()).hexdigest()[:16]

    def is_current(self, result: str) -> bool:
        if result == "translation" and self.terms_differ:
            return False
        return getattr(self, _BASIS_FIELDS[result]) == self.basis(result)

    @property
    def is_blank(self) -> bool:
        """Looked at, surely no writing, and nobody has touched it."""
        by_hand = self.added or self.found is not None or self.locked or self.keep_original
        is_read = self.source_text == "" and self.is_current("source_text") and "source_text" not in self.errors
        return is_read and self.confidence >= SURE_CONFIDENCE and not by_hand and not self.translation

    def accepts(self, result: str, basis: str, instead_of: str | None = None) -> bool:
        """What a person typed is only replaced when they asked for that, and typed nothing else since."""
        # A background stays useful when the text is kept for now, and may have been paid for.
        wanted = result == "patch" or not self.keep_original
        is_open = result not in self.locked or (instead_of is not None and getattr(self, result) == instead_of)
        return wanted and is_open and self.basis(result) == basis

    def with_result(self, result: str, value: str, **details: object) -> Region:
        details = {name: detail for name, detail in details.items() if name not in self.locked}
        if result == "source_text":
            details["source_lines"] = broken_like(value, self.source_lines)
            value = on_one_line(value)
        changed = replace(self, **{result: value}, errors=_without(self.errors, result), **details)
        if result == "translation":
            changed = replace(
                changed,
                translated_from=changed.source_text,
                translated_terms=(),
                terms_differ=False,
                history=self._earlier(value),
                checked=False,
                note="",
                too_small=None,
            )
        return replace(changed, **{_BASIS_FIELDS[result]: changed.basis(result)})

    def typed(self, result: str, value: str) -> Region:
        locked = replace(self, locked=tuple(sorted({*self.locked, result})))
        return locked.with_result(result, value, **_TYPED_DETAILS.get(result, {}))

    def made(self, result: str, value: str, **details: object) -> Region:
        """A result of a model, which from now on may be made again."""
        changed = self.with_result(result, value, **details)
        return replace(changed, locked=tuple(name for name in self.locked if name != result))

    def _earlier(self, translation: str) -> tuple[str, ...]:
        """Newest first, and what is used now is not among them."""
        texts = dict.fromkeys((self.translation or "", *self.history))
        return tuple(text for text in texts if text and text != translation)[:KEPT_TRANSLATIONS]


class Replaced(NamedTuple):
    canvas_id: str
    before: Region
    after: Region


@dataclass(frozen=True)
class Character:
    id: str
    name: str
    about: str = ""
    by_hand: bool = False


@dataclass(frozen=True)
class Term:
    written: str
    kind: str = ""
    note: str = ""


# Builds, from names and how they are written, a search for those that a text mentions.
Mentions = Callable[[Mapping[str, str]], Callable[[Region], Mapping[str, str]]]


@dataclass(frozen=True)
class Story:
    """What a first read of the whole comic found out, before any line is translated."""

    characters: tuple[Character, ...] = ()
    names: Mapping[str, str] = field(default_factory=dict)
    scenes: Mapping[str, str] = field(default_factory=dict)
    found_names: tuple[str, ...] = ()
    reviewed: str = ""
    novel_cast: str = ""
    renamed: tuple[str, ...] = ()
    read: tuple[tuple[str, str], ...] = ()
    kinds: Mapping[str, str] = field(default_factory=dict)
    term_notes: Mapping[str, str] = field(default_factory=dict)
    dropped: tuple[str, ...] = ()
    searched: tuple[str, ...] = ()
    # Found by an earlier search; kept until a new one has gone through their texts without finding them again.
    stale: tuple[str, ...] = ()
    # Scenes a model would not read, and which one that was.
    refused: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CanvasState:
    id: str
    detected: bool = False
    error: str = ""
    regions: tuple[Region, ...] = ()


@dataclass(frozen=True)
class ComicSettings:
    source_language: Language
    layout: str
    right_to_left: bool = False
    target_language: Language = Language.CHINESE_SIMPLIFIED

    def __post_init__(self) -> None:
        if self.source_language not in SOURCE_LANGUAGES:
            raise ComicProjectError(f"Unsupported comic source language: {self.source_language.value}")
        if self.target_language not in TARGET_LANGUAGES:
            raise ComicProjectError(f"Unsupported comic target language: {self.target_language.value}")
        if self.source_language is self.target_language:
            raise ComicProjectError("The comic is already in that language")
        if self.layout not in LAYOUTS:
            raise ComicProjectError(f"Unknown comic layout: {self.layout}")


@dataclass(frozen=True)
class ComicProject:
    """One comic job in its own task folder. Every write goes through this class."""

    directory: Path
    settings: ComicSettings
    folder: ComicFolder
    canvases: tuple[Canvas, ...]
    # The books of a job that has several, and what is wrong with those that cannot be used now.
    books: Mapping[str, ComicFolder] = field(default_factory=dict)
    broken: Mapping[str, str] = field(default_factory=dict)
    # Pages a person wants left as they are.
    skipped: frozenset[str] = frozenset()

    @classmethod
    def create(cls, directory: Path, source: Path, settings: ComicSettings, has_books: bool = False) -> ComicProject:
        """With `has_books` it starts empty and is filled by `add_book`."""
        if (directory / "project.json").exists():
            raise ComicProjectError(f"Comic project already exists: {directory}")
        folder = join_books(real_path(source), {}) if has_books else open_comic_folder(real_path(source))
        target = directory.resolve()
        root = long_path(folder.root)
        is_inside = any(path.exists() and os.path.samefile(path, root) for path in (target, *target.parents))
        if is_inside and not has_books:
            raise ComicProjectError("The task folder must be outside the comic folder")
        manifest = {
            "source": str(folder.root),
            "source_language": settings.source_language.value,
            "target_language": settings.target_language.value,
            "layout": settings.layout,
            "right_to_left": settings.right_to_left,
            "pages": _page_hashes(folder),
            **({"books": {}} if has_books else {}),
        }
        (directory / "assets").mkdir(parents=True, exist_ok=True)
        project = cls(directory, settings, folder, build_canvases(folder, settings.layout))
        with project._transaction() as db:
            for statement in _SCHEMA.split(";"):
                db.execute(statement)
        atomic_write_text(directory / "project.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        return project

    @staticmethod
    def add_book(directory: Path, book_id: str, folder: ComicFolder) -> None:
        manifest = json.loads((directory / "project.json").read_text(encoding="utf-8"))
        book = {"root": str(folder.root), "is_flat": folder.is_flat, "pages": _page_hashes(folder)}
        books = {**manifest["books"], book_id: book}
        atomic_write_text(directory / "project.json", json.dumps({**manifest, "books": books}, ensure_ascii=False, indent=1))

    @classmethod
    def open(cls, directory: Path, chosen: Sequence[str] = (), skipped: Iterable[str] = ()) -> ComicProject:
        """`chosen` are the books to work on, in reading order; the results of others are kept but not shown."""
        left_out = frozenset(skipped)
        try:
            manifest = json.loads((directory / "project.json").read_text(encoding="utf-8"))
            settings = ComicSettings(
                source_language=Language(manifest["source_language"]),
                layout=manifest["layout"],
                right_to_left=bool(manifest["right_to_left"]),
                target_language=Language(manifest["target_language"]),
            )
            source, pages, books = Path(manifest["source"]), manifest["pages"], manifest.get("books")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ComicProjectError(f"Comic project is damaged: {directory}") from exc
        if books is not None:
            opened, broken = _open_books(books, chosen)
            folder = join_books(source, opened)
            return cls(directory, settings, folder, build_canvases(folder, settings.layout), opened, broken, left_out)
        folder = open_comic_folder(source)
        if _page_hashes(folder) != pages:
            raise ComicFolderError(f"The comic changed since this project was created: {source}")
        return cls(directory, settings, folder, build_canvases(folder, settings.layout), skipped=left_out)

    def change_settings(self, wanted: ComicSettings, order: Callable[[list[Region]], list[Region]]) -> None:
        """Nothing is lost: what was made for the languages before comes back when they are chosen again.

        `order` puts the texts of a canvas in the reading order of the new settings.
        """
        before = self.settings
        languages, others = ((one.source_language.value, one.target_language.value) for one in (before, wanted))
        with self._transaction() as db:
            db.execute("CREATE TABLE IF NOT EXISTS kept (key TEXT PRIMARY KEY, data TEXT NOT NULL)")
            if languages[0] != others[0]:
                _exchange(db, READ, languages[0], others[0])
            if languages != others:
                _exchange(db, WRITTEN, ">".join(languages), ">".join(others))
            if (before.layout, before.right_to_left) != (wanted.layout, wanted.right_to_left):
                _put_in_order(db, order)
            path = self.directory / "project.json"
            manifest = {
                **json.loads(path.read_text(encoding="utf-8")),
                "source_language": others[0],
                "target_language": others[1],
                "layout": wanted.layout,
                "right_to_left": wanted.right_to_left,
            }
            atomic_write_text(path, json.dumps(manifest, ensure_ascii=False, indent=1))

    def book_of(self, canvas_id: str) -> str:
        """The innermost, for a folder of pictures can lie inside another."""
        inside = (book for book in self.books if canvas_id == book or canvas_id.startswith(f"{book}/"))
        return max(inside, key=len, default="")

    def by_book(self) -> tuple[ComicProject, ...]:
        """The same project, once for each book with only its pages."""
        if not self.books:
            return (self,)
        groups: dict[str, list[Canvas]] = {book: [] for book in self.books}
        for canvas in self.canvases:
            groups[self.book_of(canvas.id)].append(canvas)
        return tuple(replace(self, canvases=tuple(canvases)) for canvases in groups.values())

    def state(self, canvas_id: str, with_removed: bool = False) -> CanvasState:
        """Boxes a person deleted, and those that turned out to hold no text, are left out."""
        with self._transaction() as db:
            row = db.execute("SELECT detected, error FROM canvases WHERE id = ?", (canvas_id,)).fetchone()
            rows = db.execute("SELECT data FROM regions WHERE canvas = ? ORDER BY position", (canvas_id,)).fetchall()
            detected, error = row or (0, "")
            regions = self._without_skipped(canvas_id, tuple(_region_from_json(data) for (data,) in rows))
            shown = tuple(region for region in regions if with_removed or not (region.removed or region.is_blank))
            return CanvasState(canvas_id, bool(detected), error, shown)

    def _without_skipped(self, canvas_id: str, regions: tuple[Region, ...]) -> tuple[Region, ...]:
        """As if a person had deleted them: scenes keep their borders, so nothing is read again once the page is back."""
        if not self.skipped or not regions:
            return regions
        if self.settings.layout != STRIP:
            return tuple(replace(region, removed=True) for region in regions) if canvas_id in self.skipped else regions
        canvas = next(canvas for canvas in self.canvases if canvas.id == canvas_id)
        return tuple(
            replace(region, removed=True) if page_of(canvas, region.box).relative_path in self.skipped else region
            for region in regions
        )

    def region(self, canvas_id: str, region_id: str) -> Region:
        with self._transaction() as db:
            return _load_region(db, canvas_id, region_id)

    def detected_windows(self, canvas_id: str) -> dict[str, list[object]]:
        with self._transaction() as db:
            rows = db.execute("SELECT span, texts FROM windows WHERE canvas = ?", (canvas_id,)).fetchall()
            return {span: json.loads(texts) for span, texts in rows}

    def save_window(self, canvas_id: str, span: str, texts: list[object]) -> None:
        with self._transaction() as db:
            db.execute("INSERT OR REPLACE INTO windows VALUES (?, ?, ?)", (canvas_id, span, json.dumps(texts)))

    def save_detection(self, canvas_id: str, regions: Iterable[Region]) -> None:
        with self._transaction() as db:
            if db.execute("SELECT 1 FROM canvases WHERE id = ? AND detected", (canvas_id,)).fetchone():
                return
            db.execute("INSERT OR REPLACE INTO canvases VALUES (?, 1, '')", (canvas_id,))
            db.executemany(
                "INSERT INTO regions VALUES (?, ?, ?, ?)",
                [(canvas_id, index, region.id, _region_to_json(region)) for index, region in enumerate(regions)],
            )
            db.execute("DELETE FROM windows WHERE canvas = ?", (canvas_id,))

    def save_canvas_error(self, canvas_id: str, message: str) -> None:
        with self._transaction() as db:
            db.execute(
                "INSERT INTO canvases VALUES (?, 0, ?) ON CONFLICT (id) DO UPDATE SET error = excluded.error",
                (canvas_id, message),
            )

    def edit(self, canvas_id: str, region_id: str, **changes: object) -> Region:
        """A person's edit: always applied, and later runs leave the edited fields alone."""
        for name, value in changes.items():
            if name not in _USER_FIELDS or not isinstance(value, _USER_FIELDS[name]):
                raise ComicProjectError(f"Cannot edit: {name}")
            if isinstance(value, str) and not is_storable(value):
                raise ComicProjectError(f"Cannot save broken characters in: {name}")
        if changes.get("kind", REGION_KINDS[0]) not in REGION_KINDS:
            raise ComicProjectError(f"Unknown region kind: {changes['kind']}")
        if changes.get("direction", "") not in ("", VERTICAL, HORIZONTAL):
            raise ComicProjectError(f"Unknown writing direction: {changes['direction']}")
        if isinstance(changes.get("size", 100), bool) or not SIZES[0] <= int(changes.get("size", 100)) <= SIZES[1]:
            raise ComicProjectError(f"Unusable text size: {changes['size']}")

        def apply(region: Region) -> Region:
            plain = {name: value for name, value in changes.items() if name not in _BASIS_FIELDS}
            edited = replace(region, **plain, locked=tuple(sorted({*region.locked, *changes} - _STYLE_FIELDS)))
            for result in ("source_text", "translation"):
                if result in changes:
                    edited = edited.with_result(result, str(changes[result]), **_TYPED_DETAILS.get(result, {}))
            return edited

        return self._change(canvas_id, region_id, apply)

    def replace_in(self, keys: Iterable[tuple[str, str]], result: str, old: str, new: str) -> list[Replaced]:
        """The same wording in many texts, all or none. One that would be left empty stays."""
        if not old or not is_storable(old + new):
            raise ComicProjectError("There is nothing usable to replace")
        done = []
        with self._transaction() as db:
            for canvas_id, region_id in keys:
                before = _load_region(db, canvas_id, region_id)
                text = getattr(before, result) or ""
                written = swapped(text, old, new)
                if written == text or not written.strip():
                    continue
                after = before.typed(result, written)
                _save_region(db, canvas_id, after)
                done.append(Replaced(canvas_id, before, after))
        return done

    def put_back(self, replaced: Iterable[Replaced], result: str) -> None:
        """As it was, unless it was changed once more since."""
        with self._transaction() as db:
            for canvas_id, before, after in replaced:
                now = _load_region(db, canvas_id, before.id)
                if getattr(now, result) != getattr(after, result) or result not in now.locked:
                    continue
                locked = set(now.locked) - ({result} - set(before.locked))
                errors = {**_without(now.errors, result), **{k: v for k, v in before.errors.items() if k == result}}
                made = {name: getattr(before, name) for name in _MADE_WITH[result]}
                _save_region(db, canvas_id, replace(now, **made, locked=tuple(sorted(locked)), errors=errors))

    def move(self, canvas_id: str, region_id: str, box: Box | None = None, area: Box | None = None) -> Region:
        """`box` is where the original text is read and erased, `area` where the translation goes."""

        def apply(region: Region) -> Region:
            if box is None or box == region.box:
                placed = region.placed or area is not None
                return replace(region, area=self._usable(canvas_id, area or region.area), placed=placed)
            wanted = self._usable(canvas_id, box)
            is_inside = overlap(wanted, region.area) == wanted
            room = region.area if is_inside else wanted
            room = self._usable(canvas_id, area) if area else room
            placed = area is not None or (region.placed and is_inside)
            return replace(region, box=wanted, area=room, found=region.found or region.box, placed=placed)

        return self._change(canvas_id, region_id, apply)

    def add_region(self, canvas_id: str, box: Box, order: Callable[[list[Region]], list[Region]]) -> Region:
        """A text nobody found. `order` puts all texts of the canvas in reading order."""
        box = self._usable(canvas_id, box)
        with self._transaction() as db:
            rows = db.execute("SELECT data FROM regions WHERE canvas = ? ORDER BY position", (canvas_id,)).fetchall()
            regions = [_region_from_json(data) for (data,) in rows]
            number = 1 + sum(region.added for region in regions)
            region = Region(f"u{number:04d}", box, box, added=True)
            db.execute(
                "INSERT INTO regions VALUES (?, ?, ?, ?)", (canvas_id, len(regions), region.id, _region_to_json(region))
            )
            # Only the new one is put in its place: where the others stand decides which scene they belong to.
            sorted_ids = [member.id for member in order([replace(other, box=other.found or other.box) for other in [*regions, region]])]
            before = sorted_ids[: sorted_ids.index(region.id)][-1:]
            place = next((index for index, other in enumerate(regions, 1) if [other.id] == before), 0)
            for position, member in enumerate([*regions[:place], region, *regions[place:]]):
                db.execute(
                    "UPDATE regions SET position = ? WHERE canvas = ? AND id = ?", (position, canvas_id, member.id)
                )
            return region

    def set_removed(self, canvas_id: str, region_id: str, removed: bool) -> Region:
        return self._change(canvas_id, region_id, lambda region: replace(region, removed=removed))

    def _usable(self, canvas_id: str, box: Box) -> Box:
        canvas = next((canvas for canvas in self.canvases if canvas.id == canvas_id), None)
        frame = canvas.printable_area(box) if canvas else None
        inside = overlap(box, frame) if frame else None
        if inside is None or inside[2] - inside[0] < MIN_BOX_PX or inside[3] - inside[1] < MIN_BOX_PX:
            raise ComicProjectError("The box is too small or not on the page")
        return inside

    def save_result(
        self,
        canvas_id: str,
        region_id: str,
        result: str,
        value: str,
        basis: str,
        instead_of: str | None = None,
        **details: object,
    ) -> None:
        """A stage's result; dropped when a person edited the field or its inputs changed meanwhile."""
        self._change(
            canvas_id,
            region_id,
            lambda region: (
                region.made(result, value, **details) if region.accepts(result, basis, instead_of) else region
            ),
        )

    def save_translation(
        self,
        canvas_id: str,
        region_id: str,
        value: str,
        basis: str,
        names: Mapping[str, str],
        mentions: Mentions,
        instead_of: str | None = None,
        checked: bool = False,
        note: str = "",
        instead_of_made: str | None = None,
    ) -> bool:
        """False when a term in this line changed while it was being translated with `names`: nothing is saved then.

        `instead_of_made` is the translation this one improves; another one that came since stays.
        """
        with self._transaction() as db:
            region = _load_region(db, canvas_id, region_id)
            now = _load_story(db).names
            used = mentions(names)(region)
            if now != names and mentions(now)(region) != used:
                return False
            is_replaced = instead_of_made is not None and region.translation != instead_of_made
            if region.accepts("translation", basis, instead_of) and not is_replaced:
                made = region.made("translation", value)
                made = replace(made, translated_terms=tuple(used.items()), checked=checked, note=note)
                _save_region(db, canvas_id, made)
        return True

    def save_checked(self, canvas_id: str, region_id: str, translation: str) -> None:
        self._change(
            canvas_id,
            region_id,
            lambda region: replace(region, checked=True) if region.translation == translation else region,
        )

    def save_too_small(self, canvas_id: str, region_id: str, translation: str, room: Box) -> None:
        self._change(
            canvas_id,
            region_id,
            lambda region: replace(region, too_small=room) if region.translation == translation else region,
        )

    def forget_translations(self) -> None:
        """Every line a model translated is translated again; until then the old one stays."""
        with self._transaction() as db:
            for canvas_id, data in db.execute("SELECT canvas, data FROM regions").fetchall():
                region = _region_from_json(data)
                if "translation" not in region.locked and region.translation is not None:
                    _save_region(db, canvas_id, replace(region, translation_basis=""))

    def save_patch(self, canvas_id: str, region_id: str, name: str, box: Box, basis: str) -> None:
        self.save_result(canvas_id, region_id, "patch", name, basis, patch_box=box, **_NOT_REFUSED)

    def save_erased(self, canvas_id: str, region_id: str, name: str, box: Box, basis: str) -> None:
        """Made on this computer; a painting that was paid for and refused can still be taken instead."""
        self.save_result(canvas_id, region_id, "patch", name, basis, patch_box=box)

    def save_refused(self, canvas_id: str, region_id: str, name: str, box: Box, problem: str, basis: str) -> None:
        self._change(
            canvas_id,
            region_id,
            lambda region: (
                replace(
                    region,
                    refused=name,
                    refused_box=box,
                    refused_basis=basis,
                    errors={**region.errors, "patch": problem},
                )
                if region.accepts("patch", basis)
                else region
            ),
        )

    def use_refused(self, canvas_id: str, region_id: str) -> Region:
        def apply(region: Region) -> Region:
            if self.refused_path(region) is None:
                raise ComicProjectError("There is no such picture any more")
            return region.made("patch", region.refused, patch_box=region.refused_box, **_NOT_REFUSED)

        return self._change(canvas_id, region_id, apply)

    def start_painting(self, canvas_id: str, region_id: str, basis: str) -> None:
        """Recorded before the call, so a crash or a lost answer is never paid for twice."""

        def apply(region: Region) -> Region:
            kept = {} if self.patch_path(region) else {"patch": "", "patch_basis": ""}
            return replace(region, **kept, painted_basis=basis, errors={**region.errors, "patch": INTERRUPTED})

        self._change(canvas_id, region_id, apply)

    def settle_interrupted(self) -> None:
        """What an earlier run left half painted is not being painted now."""
        with self._transaction() as db:
            rows = db.execute("SELECT canvas, data FROM regions WHERE instr(data, ?)", (INTERRUPTED,)).fetchall()
            for canvas_id, data in rows:
                region = _region_from_json(data)
                if region.errors.get("patch") == INTERRUPTED:
                    _save_region(db, canvas_id, replace(region, errors={**region.errors, "patch": LEFT_HALFWAY}))

    def cancel_painting(self, canvas_id: str, region_id: str, reason: str) -> None:
        """The service charged nothing, so the next run may ask again."""
        self._change(
            canvas_id,
            region_id,
            lambda region: replace(
                region,
                painted_basis="",
                errors=_without(region.errors, "patch") | ({"patch": reason} if reason else {}),
            ),
        )

    def save_failure(
        self,
        canvas_id: str,
        region_id: str,
        result: str,
        message: str,
        basis: str,
        instead_of: str | None = None,
    ) -> None:
        self._change(
            canvas_id,
            region_id,
            lambda region: (
                replace(region, errors={**region.errors, result: message})
                if region.accepts(result, basis, instead_of)
                else region
            ),
        )

    def story(self) -> Story:
        with self._transaction() as db:
            return _load_story(db)

    def save_scene(
        self,
        key: str,
        summary: str,
        characters: Iterable[Character],
        found_names: Iterable[str],
        speakers: Mapping[tuple[str, str], str],
        corrections: Mapping[tuple[str, str], str],
        met: Iterable[Character] | None = None,
        outside: Iterable[tuple[str, str]] = (),
    ) -> None:
        """`met` are the people the model was told about, `outside` the texts that are no part of the comic."""
        with self._transaction() as db:
            story = _load_story(db)
            characters, speakers = _without_clashes(story, characters, speakers, met)
            known = {person.id: person for person in (*story.characters, *characters)}
            _save_story(
                db,
                replace(
                    story,
                    characters=tuple(known.values()),
                    scenes={**story.scenes, key: summary},
                    refused={other: by for other, by in story.refused.items() if other != key},
                    read=tuple(dict.fromkeys((*story.read, *speakers))),
                    found_names=tuple(dict.fromkeys((*story.found_names, *found_names))),
                ),
            )
            _understand(db, speakers, corrections)
            for canvas_id, region_id in outside:
                region = _load_region(db, canvas_id, region_id)
                if not region.added and not region.locked:
                    _save_region(db, canvas_id, replace(region, keep_original=True))

    def save_review(
        self,
        key: str,
        characters: Iterable[Character],
        found_names: Iterable[str],
        speakers: Mapping[tuple[str, str], str],
        corrections: Mapping[tuple[str, str], str],
        respelled: Mapping[str, str],
        met: Iterable[Character] | None = None,
    ) -> None:
        """People nobody speaks as any more are dropped; a misread name goes on under its right spelling."""
        with self._transaction() as db:
            before = _load_story(db)
            characters, speakers = _without_clashes(before, characters, speakers, met)
            answered = {person.id for person in characters}
            others = tuple(person for person in before.characters if person.id not in answered)
            _understand(db, speakers, corrections)
            regions = [_region_from_json(data) for (data,) in db.execute("SELECT data FROM regions")]
            speaking = {region.speaker for region in regions}
            story = _load_story(db)
            chosen = {
                right: story.names[wrong]
                for wrong, right in respelled.items()
                if wrong in story.renamed and right not in story.renamed
            }
            kept = {
                name: written
                for name, written in story.names.items()
                if name not in respelled or name in story.renamed
            }
            _save_story(
                db,
                replace(
                    story,
                    characters=tuple(
                        person if person.by_hand else replace(person, name=respelled.get(person.name, person.name))
                        for person in (*characters, *others)
                        if person.by_hand or person.id in speaking
                    ),
                    found_names=tuple(
                        dict.fromkeys(respelled.get(name, name) for name in (*story.found_names, *found_names))
                    ),
                    names={**kept, **chosen},
                    renamed=tuple(dict.fromkeys((*story.renamed, *chosen))),
                    reviewed=key,
                ),
            )

    def save_refusal(self, key: str, by: str) -> None:
        with self._transaction() as db:
            story = _load_story(db)
            _save_story(db, replace(story, refused={**story.refused, key: by}))

    def save_scene_failure(self, regions: Iterable[tuple[str, str]], message: str) -> None:
        for canvas_id, region_id in regions:
            self._change(
                canvas_id, region_id, lambda region: replace(region, errors={**region.errors, "speaker": message})
            )

    def save_novel_cast(self, cast: str) -> None:
        with self._transaction() as db:
            _save_story(db, replace(_load_story(db), novel_cast=cast))

    def save_names(self, names: Mapping[str, str], mentions: Mentions) -> None:
        """Names already decided stay as they are, so a name reads the same from the first page to the last."""
        self.save_terms({name: Term(written) for name, written in names.items()}, (), mentions)

    def save_terms(self, terms: Mapping[str, Term], searched: Iterable[str], mentions: Mentions) -> None:
        """What a model found; it never changes what is settled, nor brings back what was deleted."""
        with self._transaction() as db:
            story = _load_story(db)
            new = {name: term for name, term in terms.items() if name not in story.dropped}
            again = {name for name in story.stale if name in new}
            decided = set(story.renamed)
            known = {name: term for name, term in new.items() if name not in decided}
            written = {name: term.written for name, term in new.items()}
            kinds = {name: term.kind for name, term in known.items() if term.kind}
            notes = {name: term.note for name, term in known.items() if term.note}
            names = {**written, **_without(story.names, *again)}
            _save_story(
                db,
                replace(
                    story,
                    names=names,
                    kinds={**kinds, **_without(story.kinds, *again)},
                    term_notes={**notes, **_without(story.term_notes, *again)},
                    searched=tuple(dict.fromkeys((*story.searched, *searched))),
                    stale=tuple(name for name in story.stale if name not in again),
                ),
            )
            changed = {name: names[name] for name in again if names[name] != story.names.get(name)}
            if changed:
                _compare_terms(db, mentions(changed), mentions(names))

    def search_again(self) -> None:
        """What a person decided stays; everything else has to be found again."""
        with self._transaction() as db:
            story = _load_story(db)
            stale = tuple(name for name in story.names if name not in story.renamed)
            _save_story(db, replace(story, searched=(), stale=stale))

    def drop_stale(self, words: Iterable[str], mentions: Mentions) -> None:
        with self._transaction() as db:
            story = _load_story(db)
            old = set(words) & set(story.stale)
            gone = {name: story.names[name] for name in old if name in story.names}
            names = _without(story.names, *gone)
            _save_story(
                db,
                replace(
                    story,
                    names=names,
                    kinds=_without(story.kinds, *gone),
                    term_notes=_without(story.term_notes, *gone),
                    stale=tuple(name for name in story.stale if name not in old),
                ),
            )
            if gone:
                _compare_terms(db, mentions(gone), mentions(names))

    def set_terms(self, terms: Mapping[str, Term], mentions: Mentions, is_decided: bool = True) -> None:
        """A person's choice; the lines that mention what is now written differently are translated again."""
        terms = {
            name.strip(): Term(term.written.strip(), term.kind.strip(), term.note.strip()) for name, term in terms.items()
        }
        for name, term in terms.items():
            if not name or not term.written or not is_storable(name + term.written + term.kind + term.note):
                raise ComicProjectError("A term needs both the original and the translation")
        with self._transaction() as db:
            story = _load_story(db)
            changed = {name: term.written for name, term in terms.items() if story.names.get(name) != term.written}
            names = {**story.names, **{name: term.written for name, term in terms.items()}}
            _save_story(
                db,
                replace(
                    story,
                    names=names,
                    kinds={**story.kinds, **{name: term.kind for name, term in terms.items()}},
                    term_notes={**story.term_notes, **{name: term.note for name, term in terms.items()}},
                    renamed=(*(name for name in story.renamed if name not in terms), *(terms if is_decided else ())),
                    dropped=tuple(name for name in story.dropped if name not in terms),
                    stale=tuple(name for name in story.stale if name not in terms),
                ),
            )
            _compare_terms(db, mentions(changed), mentions(names))

    def drop_terms(self, names: Iterable[str], mentions: Mentions) -> None:
        with self._transaction() as db:
            story = _load_story(db)
            gone = {name: story.names[name] for name in names if name in story.names}
            names = {name: written for name, written in story.names.items() if name not in gone}
            _save_story(
                db,
                replace(
                    story,
                    names=names,
                    renamed=tuple(name for name in story.renamed if name not in gone),
                    dropped=tuple(dict.fromkeys((*story.dropped, *gone))),
                ),
            )
            _compare_terms(db, mentions(gone), mentions(names))

    def add_person(self, name: str) -> Character:
        """Whoever already goes by this name is that person."""
        name = name.strip()
        if not name or not is_storable(name):
            raise ComicProjectError("A person needs a name")
        with self._transaction() as db:
            story = _load_story(db)
            for person in story.characters:
                if name in (person.name, story.names.get(person.name)):
                    return person
            person = Character(_free_id(story.characters), name, by_hand=True)
            _save_story(db, replace(story, characters=(*story.characters, person)))
            return person

    def forget_names(self, words: Mapping[str, str]) -> None:
        """Ordinary words taken for names; whoever was noted under one goes by the description given with it."""
        with self._transaction() as db:
            story = _load_story(db)
            for word, description in words.items():
                if word in story.names and word not in story.stale:
                    continue
                story = replace(story, found_names=tuple(name for name in story.found_names if name != word))
                if any(person.name == word for person in story.characters):
                    story = replace(
                        story,
                        characters=tuple(
                            replace(
                                person,
                                name=description if person.name == word else person.name,
                                about=without_word(person.about, word, description),
                            )
                            for person in story.characters
                        ),
                        scenes={
                            key: without_word(summary, word, description) for key, summary in story.scenes.items()
                        },
                    )
            _save_story(db, story)

    def patch_path(self, region: Region) -> Path | None:
        """The erased picture for this region, if it is up to date and still on disk."""
        path = self.directory / "assets" / region.patch
        return path if region.patch and region.is_current("patch") and path.is_file() else None

    def refused_path(self, region: Region) -> Path | None:
        path = self.directory / "assets" / region.refused
        is_current = region.refused_basis == region.basis("patch")
        return path if region.refused and is_current and path.is_file() else None

    def drop_unused_pictures(self) -> None:
        """Erased pictures that newer ones took the place of."""
        with self._transaction() as db:
            regions = [_region_from_json(data) for (data,) in db.execute("SELECT data FROM regions")]
            used = {name for region in regions for name in (region.patch, region.refused)}
            for path in (self.directory / "assets").iterdir():
                if path.name not in used:
                    path.unlink(missing_ok=True)

    def _change(self, canvas_id: str, region_id: str, apply: Callable[[Region], Region]) -> Region:
        with self._transaction() as db:
            before = _load_region(db, canvas_id, region_id)
            after = apply(before)
            if after != before:
                _save_region(db, canvas_id, after)
            return after

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """A short exclusive transaction, so the page and a running job never overwrite each other."""
        path = self.directory / "project.db"
        try:
            with closing(sqlite3.connect(path, timeout=_LOCK_TIMEOUT_SECONDS, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    yield db
                except BaseException:
                    db.execute("ROLLBACK")
                    raise
                db.execute("COMMIT")
        except (sqlite3.Error, json.JSONDecodeError, TypeError) as exc:
            raise ComicProjectError(f"Cannot use comic project data: {path}: {exc}") from exc


def without_word(text: str, word: str, instead: str) -> str:
    return re.sub(re.escape(word), lambda _: instead, text, flags=re.IGNORECASE)


def is_storable(text: str) -> bool:
    """A cut-off emoji leaves half a character, which cannot be written as UTF-8."""
    return not any("\ud800" <= char <= "\udfff" for char in text)


def _without(values: Mapping[str, str], *names: str) -> dict[str, str]:
    return {name: value for name, value in values.items() if name not in names}


def _load_region(db: sqlite3.Connection, canvas_id: str, region_id: str) -> Region:
    row = db.execute("SELECT data FROM regions WHERE canvas = ? AND id = ?", (canvas_id, region_id)).fetchone()
    if row is None:
        raise ComicProjectError(f"Unknown region: {canvas_id} {region_id}")
    return _region_from_json(row[0])


def _save_region(db: sqlite3.Connection, canvas_id: str, region: Region) -> None:
    db.execute(
        "UPDATE regions SET data = ? WHERE canvas = ? AND id = ?", (_region_to_json(region), canvas_id, region.id)
    )


def _exchange(db: sqlite3.Connection, part: Part, before: str, wanted: str) -> None:
    rows = db.execute("SELECT canvas, id, data FROM regions").fetchall()
    regions = {json.dumps([canvas_id, region_id]): asdict(_region_from_json(data)) for canvas_id, region_id, data in rows}
    known = db.execute("SELECT data FROM kept WHERE key = ?", (f"{part.result} {wanted}",)).fetchone()
    blank = (0, 0, 0, 0)
    changed, story, aside = exchange(
        part,
        regions,
        asdict(_load_story(db)),
        json.loads(known[0]) if known else {},
        asdict(Region("", blank, blank)),
        asdict(Story()),
    )
    db.executemany(
        "UPDATE regions SET data = ? WHERE canvas = ? AND id = ?",
        [(json.dumps(region, ensure_ascii=False), *json.loads(key)) for key, region in changed.items()],
    )
    _write_story(db, story)
    aside_text = json.dumps(aside, ensure_ascii=False)
    db.execute("INSERT OR REPLACE INTO kept VALUES (?, ?)", (f"{part.result} {before}", aside_text))


def _put_in_order(db: sqlite3.Connection, order: Callable[[list[Region]], list[Region]]) -> None:
    for (canvas_id,) in db.execute("SELECT DISTINCT canvas FROM regions").fetchall():
        rows = db.execute("SELECT data FROM regions WHERE canvas = ? ORDER BY position", (canvas_id,)).fetchall()
        regions = [_region_from_json(data) for (data,) in rows]
        ordered = order([replace(region, box=region.found or region.box) for region in regions])
        db.executemany(
            "UPDATE regions SET position = ? WHERE canvas = ? AND id = ?",
            [(position, canvas_id, region.id) for position, region in enumerate(ordered)],
        )


def _compare_terms(
    db: sqlite3.Connection,
    changed: Callable[[Region], Mapping[str, str]],
    now: Callable[[Region], Mapping[str, str]],
) -> None:
    """A line is out of date for as long as its terms are written differently than when it was translated."""
    for canvas_id, data in db.execute("SELECT canvas, data FROM regions").fetchall():
        region = _region_from_json(data)
        if "translation" not in region.locked and region.translation is not None and changed(region):
            differ = dict(region.translated_terms) != dict(now(region))
            _save_region(db, canvas_id, replace(region, terms_differ=differ))


def _free_id(people: Iterable[Character]) -> str:
    return f"c{max((int(person.id[1:]) for person in people if person.id[1:].isdigit()), default=0) + 1}"


def _without_clashes(
    story: Story,
    characters: Iterable[Character],
    speakers: Mapping[tuple[str, str], str],
    met: Iterable[Character] | None,
) -> tuple[tuple[Character, ...], dict[tuple[str, str], str]]:
    """People come in while a scene is read: from a scene beside it, or added by hand. What they say stays."""
    known = {person.id: person for person in story.characters}
    told = known if met is None else {person.id: person for person in met}
    others = {person.name.casefold(): person.id for person in story.characters if person.id not in told and person.name}
    people: list[Character] = []
    moved: dict[str, str] = {}
    for person in characters:
        before, now = told.get(person.id), known.get(person.id)
        twin = others.get(person.name.casefold()) if before is None else None
        if twin:
            moved[person.id] = twin
            continue
        if before is None and now is not None:
            moved[person.id] = _free_id((*known.values(), *people))
            person = replace(person, id=moved[person.id])
        elif before is not None and now is not None:
            is_renamed = now.by_hand or now.name != before.name
            person = replace(
                now,
                name=now.name if is_renamed else person.name,
                about=now.about if now.about != before.about else person.about,
            )
        people.append(person)
    return tuple(people), {key: moved.get(who, who) for key, who in speakers.items()}


def _understand(
    db: sqlite3.Connection,
    speakers: Mapping[tuple[str, str], str],
    corrections: Mapping[tuple[str, str], str],
) -> None:
    for key in {**speakers, **corrections}:
        region = _load_region(db, *key)
        if key in speakers and "speaker" not in region.locked:
            region = replace(region, speaker=speakers[key])
        if key in corrections and "source_text" not in region.locked:
            region = region.with_result("source_text", corrections[key])
        _save_region(db, key[0], replace(region, errors=_without(region.errors, "speaker")))


def _load_story(db: sqlite3.Connection) -> Story:
    row = db.execute("SELECT data FROM story WHERE key = 'story'").fetchone()
    if row is None:
        return Story()
    data = json.loads(row[0])
    return Story(
        characters=tuple(Character(**person) for person in data["characters"]),
        names=data["names"],
        scenes=data["scenes"],
        found_names=tuple(data["found_names"]),
        reviewed=data["reviewed"],
        novel_cast=data["novel_cast"],
        renamed=tuple(data["renamed"]),
        read=tuple((canvas_id, region_id) for canvas_id, region_id in data["read"]),
        kinds=data.get("kinds", {}),
        term_notes=data.get("term_notes", {}),
        dropped=tuple(data.get("dropped", ())),
        searched=tuple(data.get("searched", ())),
        stale=tuple(data.get("stale", ())),
        refused=data.get("refused", {}),
    )


def _save_story(db: sqlite3.Connection, story: Story) -> None:
    _write_story(db, asdict(story))


def _write_story(db: sqlite3.Connection, story: Mapping[str, object]) -> None:
    db.execute("INSERT OR REPLACE INTO story VALUES ('story', ?)", (json.dumps(story, ensure_ascii=False),))


def _region_to_json(region: Region) -> str:
    return json.dumps(asdict(region), ensure_ascii=False)


def _region_from_json(data: str) -> Region:
    known = {item.name for item in fields(Region)}
    items = json.loads(data).items()
    return Region(**{key: tuple(value) if isinstance(value, list) else value for key, value in items if key in known})


def _page_hashes(folder: ComicFolder) -> dict[str, str]:
    return {page.relative_path: page.sha256 for chapter in folder.chapters for page in chapter.pages}


def _open_books(
    known: Mapping[str, Mapping[str, object]], chosen: Sequence[str]
) -> tuple[dict[str, ComicFolder], dict[str, str]]:
    """One book that is gone or changed does not keep the others from being worked on."""
    opened: dict[str, ComicFolder] = {}
    broken: dict[str, str] = {}
    for book_id in (book_id for book_id in chosen if book_id in known):
        book = known[book_id]
        try:
            folder = open_comic_folder(Path(str(book["root"])), is_flat=book["is_flat"] is True)
        except ComicFolderError as exc:
            broken[book_id] = error_code(exc)
            continue
        if _page_hashes(folder) == book["pages"]:
            opened[book_id] = folder
        else:
            broken[book_id] = "changed"
    return opened, broken
