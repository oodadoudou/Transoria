"""Comic jobs: one task folder each, run in the background, with every result kept in its own project."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import os
import shutil
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from PIL import Image

from transoria.bridge.call_lock import released
from transoria.bridge.comic_image_model import ImageModels
from transoria.bridge.comic_library import (
    LIBRARY,
    PICTURES,
    books_of,
    can_open,
    chosen_of,
    drop_abandoned_exports,
    export_one,
    export_pictures,
    export_tag,
    is_missing,
    kept_in,
    look_into,
    look_through,
    prepare_books,
    skipped_of,
    title_of,
    with_errors,
)
from transoria.bridge.comic_place import read_place, save_place
from transoria.bridge.comic_presets import SHAPES, ComicPreset, ComicPresets, ComicPresetStore
from transoria.bridge.errors import BridgeError
from transoria.bridge.task_registry import RunningTask, TaskRegistry
from transoria.bridge.task_service import _format_request_events
from transoria.domain import Language, TaskKind, TaskStatus
from transoria.formats.comic_books import EPUB, FOLDER, error_code, export_book, free_name, join_books, kept_pages, open_book
from transoria.formats.comic_epub import novel_passages
from transoria.formats.comic_folder import (
    STRIP_MIN_RATIO,
    ComicChapter,
    ComicFolder,
    ComicFolderError,
    ComicPage,
    StripSlot,
    load_page,
)
from transoria.llm.config import effective_concurrency_limit
from transoria.runtime.cache import TaskCache, TaskNotFoundError
from transoria.prompts import PromptKind, PromptPreset, PromptPresetStore, usual_comic_prompt
from transoria.runtime.request_log import request_log_scope
from transoria.runtime.task_record import TaskRecord
from transoria.utils.paths import long_path, real_path
from transoria.workflows.comic.ark_painter import ArkPainter
from transoria.workflows.comic.canvas import (
    PAGED,
    STRIP,
    Box,
    Canvas,
    PageReader,
    overlap,
    page_of,
    shift,
    slot_box,
    to_colour,
    union,
)
from transoria.workflows.comic.component import ComponentInstaller
from transoria.workflows.comic.guide import Guide
from transoria.workflows.comic.llm_picture_reader import LlmPictureReader
from transoria.workflows.comic.llm_polish import LlmComicPolisher
from transoria.workflows.comic.llm_story import LlmStoryReader, LlmTermReader
from transoria.workflows.comic.llm_translator import LlmComicTranslator
from transoria.workflows.comic.local_eraser import LocalEraser
from transoria.workflows.comic.local_filler import LocalFiller
from transoria.workflows.comic.local_models import (
    ComponentError,
    ComponentWontStart,
    LocalDetector,
    LocalDetectors,
    LocalEnglishReader,
    LocalEnglishReaders,
    NoLocalReader,
)
from transoria.workflows.comic.pipeline import STOPS, ComicStages, run_comic, surroundings
from transoria.workflows.comic.polish import is_too_long, is_unchecked
from transoria.workflows.comic.project import (
    INTERRUPTED,
    REGION_KINDS,
    ComicProject,
    ComicProjectError,
    ComicSettings,
    Region,
    Replaced,
    Story,
    Term,
)
from transoria.workflows.comic.reading import reading_order
from transoria.workflows.comic.render import RenderedPages, can_be_lettered, put_on, region_issues
from transoria.workflows.comic.story import Report, StoryIndex, has_work, is_alike, missing_names, name_rules, scenes
from transoria.workflows.comic.terms import mentions
from transoria.workflows.comic.text_table import Row, read_table, write_lines, write_table
from transoria.workflows.comic.trial import try_comic
from transoria.workflows.comic.typeface import installed_styles
from transoria.workflows.comic.writing import stays_as_it_is
from transoria.workflows.translation.rules import Glossary

if TYPE_CHECKING:
    from transoria.llm.client import LlmClient
    from transoria.model_profiles import ModelProfileStore


logger = logging.getLogger(__name__)

KIND = "comic"
MAX_LOOKS_AT_ONCE = 16
# More of them would know too little of each other's people.
MAX_SCENES_AT_ONCE = 4
MAX_CHECKS_AT_ONCE = 6
MAX_PAINTINGS_AT_ONCE = 8
TRIAL = "trial"
IMAGE_MODEL_FILE = "comic_models.json"
ENDS_WITHIN_SECONDS = 10
_BEING_PAINTED = (f"failed: {INTERRUPTED}", "not_erased", "not_repainted")
PRESETS_FILE = "comic_presets.json"
# What new comics started with before there were presets.
DEFAULTS_FILE = "comic_defaults.json"
FONTS = (
    Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
    Path("C:/Windows/Fonts/msyhbd.ttc"),
    Path("C:/Windows/Fonts/msyh.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
)
MAX_PICTURE_PX = 4096
ABANDONED_SECONDS = 3600

RegionKey = tuple[str, str]
# The last hears which book is being translated.
Runner = Callable[[ComicProject, "Run", Callable[[], bool], Report, Callable[[str], None]], bool]
# How a job ended and what to remember about it; None when it was stopped early.
Outcome = tuple[TaskStatus, dict[str, object]] | None
GUIDED = {
    "story": PromptKind.COMIC_STORY,
    "terms": PromptKind.COMIC_TERMS,
    "translate": PromptKind.COMIC_TRANSLATION,
}
MAX_TEXT_CHARS = 4000
MAX_PROMPT_CHARS = 20_000
MAX_KIND_CHARS = 12
MAX_NAME_CHARS = 200
ON = "on"
PAGE_STATES = (ON, "off", "removed")


@dataclass(frozen=True)
class Stage:
    profile_id: str = ""
    prompt_id: str = ""
    pause: bool = False


@dataclass(frozen=True)
class Plan:
    """What a person chose for a job. A stage without a model of its own uses the translation model."""

    profile_id: str = ""
    paint: bool = False
    # The image model. None is from before a plan had one: then it is the one that was set for every comic.
    painter: str | None = None
    # Read the translation again in its context; without a model of its own by the translation model.
    check: bool = True
    check_model: str = ""
    # The translation prompt as rewritten for this comic; empty means the chosen preset as it is.
    prompt: str = ""
    stages: Mapping[str, Stage] = field(default_factory=lambda: {"terms": Stage(pause=True)})

    @classmethod
    def read(cls, raw: object) -> Plan:
        if not isinstance(raw, Mapping):
            return cls()
        stages = raw.get("stages")
        if not isinstance(stages, Mapping) or not set(stages) <= set(STOPS):
            raise BridgeError.invalid_argument("Unknown stage.", field="stages")
        return cls(
            _string(raw, "profile_id"),
            raw.get("paint") is True,
            None if raw.get("painter") is None else _string(raw, "painter"),
            raw.get("check") is not False,
            _string(raw, "check_model"),
            _string(raw, "prompt", MAX_PROMPT_CHARS),
            {
                name: Stage(_string(stage, "profile_id"), _string(stage, "prompt_id"), stage.get("pause") is True)
                for name, stage in stages.items()
                if isinstance(stage, Mapping)
            },
        )

    def stage(self, name: str) -> Stage:
        return self.stages.get(name, Stage())

    def profile_of(self, name: str) -> str:
        return self.stage(name).profile_id or self.profile_id


@dataclass(frozen=True)
class Run:
    plan: Plan
    until: str = ""
    only: frozenset[RegionKey] = frozenset()
    again: str = ""
    trial: bool = False
    # Pictures to paint again; the page adds more while they are being painted.
    waiting: deque[RegionKey] | None = None


@dataclass
class _Queue:
    """What a person asked for while the job was already at work. It is done before the job ends, unless it is stopped."""

    paint: deque[RegionKey] = field(default_factory=deque)
    # Each is prepared when it is asked for; those for `paint` are only needed when nothing is being painted.
    painter: tuple[Run, Runner] | None = None
    later: deque[tuple[Run, Runner]] = field(default_factory=deque)
    is_open: bool = True

    def regions(self) -> frozenset[RegionKey]:
        return frozenset(list(self.paint)).union(*(run.only for run, _ in list(self.later)))


@dataclass
class _Export:
    total: int
    done: int = 0


@dataclass(frozen=True)
class _Replacement:
    """What the last replacement in a job changed, and the terms before it."""

    result: str
    texts: Sequence[Replaced]
    terms: Mapping[str, Term]
    story: Story


@dataclass
class _BookCounts:
    texts: int = 0
    todo: int = 0
    issues: int = 0
    not_erased: int = 0
    is_found: bool = True


@dataclass(frozen=True)
class _Overview:
    issues: Mapping[str, int]
    waiting: bool
    counts: Mapping[str, int]
    books: Mapping[str, _BookCounts]
    # The models that refused a scene which is still unread.
    refused_by: frozenset[str] = frozenset()

    def ready(self) -> list[str]:
        return [name for name, book in self.books.items() if book.is_found and not book.todo]


@dataclass
class ComicService:
    cache: TaskCache
    registry: TaskRegistry
    profile_store: ModelProfileStore
    llm_client_factory: Callable[[], LlmClient]
    cache_root: Path
    installer: ComponentInstaller
    runner: Runner | None = None
    interface_language: Callable[[], str] = lambda: "zh"
    _folders: dict[str, ComicFolder] = field(default_factory=dict, init=False, repr=False)
    # Books of a library a person looked into before they were worked on.
    _looked: dict[str, dict[str, ComicFolder]] = field(default_factory=dict, init=False, repr=False)
    _projects: dict[str, ComicProject] = field(default_factory=dict, init=False, repr=False)
    _overviews: dict[str, tuple[object, _Overview]] = field(default_factory=dict, init=False, repr=False)
    _replaced: dict[str, _Replacement] = field(default_factory=dict, init=False, repr=False)
    _exports: dict[str, _Export] = field(default_factory=dict, init=False, repr=False)
    _opening: set[str] = field(default_factory=set, init=False, repr=False)
    _queues: dict[str, _Queue] = field(default_factory=dict, init=False, repr=False)
    # What each running job was asked for: everything, a trial, or a part.
    _runs: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    # Jobs

    def environment(self) -> dict[str, object]:
        return {"component": self.installer.state(), "faces": list(installed_styles(Language.CHINESE_SIMPLIFIED))}

    @property
    def _image_models(self) -> ImageModels:
        return ImageModels(self.cache_root / IMAGE_MODEL_FILE, self.profile_store)

    def install_component(self, path: str = "") -> dict[str, object]:
        self.installer.install(Path(path) if path else None)
        return self.environment()

    def cancel_component(self) -> dict[str, object]:
        self.installer.cancel()
        return self.environment()

    def open(self, paths: Sequence[str]) -> dict[str, object]:
        """One comic, or a folder or a handful of files with several books that are worked on together."""
        picked = [Path(path).expanduser() for path in paths]
        if not picked or not all(map(can_open, picked)):
            raise BridgeError("comic.unsupported", "Choose a comic folder, pictures, EPUBs or PDFs.")
        now = _now()
        task_id = f"comic-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
        directory = self.cache.task_dir(task_id)
        self._opening.add(task_id)
        try:
            with released(), _readable():
                opened = look_through([real_path(path) for path in picked], directory, self.cache_root.resolve())
                preset = self._presets.read().usual()
                metadata: dict[str, object] = {
                    "plan": dict(preset.plan) if preset else asdict(Plan()),
                    "preset": preset.id if preset else "",
                    "source": str(opened.source),
                    "source_kind": opened.kind,
                    "title": opened.title,
                }
                if opened.kind == LIBRARY:
                    usable = [book for book in opened.books if not book.error]
                    own = self._exports_of_jobs()
                    fresh = [book for book in usable if not _is_among(opened.source / book.id, own)]
                    tall = sum(book.is_tall for book in usable)
                    metadata |= {
                        "layout": STRIP if tall * 2 > len(usable) else PAGED,
                        "books": with_errors(opened.books, {}),
                        "chosen": [book.id for book in fresh or usable],
                        "picked": len(picked) > 1,
                    }
                else:
                    folder = self._opened(opened.kind, opened.source, directory)
                    self._folders[task_id] = folder
                    metadata |= {
                        "layout": PAGED if opened.kind == EPUB else _likely_layout(folder),
                        "kept_pages": list(kept_pages(opened.kind, directory)),
                    }
            self.cache.save_task(TaskRecord(task_id, TaskKind.COMIC, TaskStatus.PENDING, now, now, metadata))
        except BaseException:
            self._folders.pop(task_id, None)
            _remove(self.cache, task_id)
            raise
        finally:
            self._opening.discard(task_id)
        return self.snapshot(task_id)

    def made_from(self, paths: Sequence[str]) -> dict[str, object]:
        """The job whose own export was picked, if it is still there."""
        picked = [real_path(Path(path).expanduser()) for path in paths]
        known = self._exports_of_jobs()
        found = next((record for path, record in known.items() if any(one.is_relative_to(path) for one in picked)), None)
        return {"job": {"task_id": found.id, "title": str(found.metadata.get("title", ""))} if found else None}

    def _exports_of_jobs(self) -> dict[Path, TaskRecord]:
        """Newest job first."""
        records = [record for record in self.cache.list_tasks() if record.kind is TaskKind.COMIC]
        records.sort(key=lambda record: record.updated_at, reverse=True)
        found: dict[Path, TaskRecord] = {}
        for record in records:
            latest = [record.metadata.get("exported"), *dict(record.metadata.get("exported_books", {})).values()]
            for path in (*record.metadata.get("exports", []), *latest):
                if path:
                    found.setdefault(real_path(Path(str(path))), record)
        return found

    def choose_books(self, task_id: str, books: Sequence[str]) -> dict[str, object]:
        """Which books to work on. What was done for the others is kept."""
        record = self._idle(task_id)
        known = books_of(record)
        if not set(books) <= {book.id for book in known}:
            raise BridgeError.invalid_argument("Unknown book.", field="books")
        added = set(books) - set(chosen_of(record))
        changes: dict[str, object] = {"chosen": [book.id for book in known if book.id in books]}
        if added:
            # Its own names and terms are to be looked at too, and what could not be opened gets another try.
            changes |= {"passed": "", "paused_at": "", "books": with_errors(known, dict.fromkeys(added, ""))}
        self._save(record, **changes)
        self._forget(task_id)
        return self.snapshot(task_id)

    def skip_pages(self, task_id: str, paths: Sequence[str], state: str) -> dict[str, object]:
        """`off` and `removed` pages are left as they are; `on` takes them back with all that was done for them."""
        record = self._idle(task_id)
        if state not in PAGE_STATES:
            raise BridgeError.invalid_argument("Unknown state.", field="state")
        known = {page.relative_path for folder in self._known_folders(record) for page in _pages(folder)}
        if not paths or not set(paths) <= known:
            raise BridgeError.not_found("There is no such page in this comic.")
        before = skipped_of(record)
        after = {path: how for path, how in before.items() if path not in paths}
        after |= {} if state == ON else dict.fromkeys(paths, state)
        if after == before:
            return self.snapshot(task_id)
        # What is on a page that comes back is to be looked at too.
        again = {"passed": "", "paused_at": ""} if set(before) - set(after) else {}
        self._save(record, skipped=after, **again)
        for kept in (self._projects, self._overviews, self._replaced):
            kept.pop(task_id, None)
        if self._is_configured(task_id):
            with released(), _readable():
                self._save(self._record(task_id), **self._left(task_id))
        return self.snapshot(task_id)

    def book_pages(self, task_id: str, book_id: str) -> dict[str, object]:
        """The pages of one book of a library, also before it is worked on."""
        record = self._record(task_id)
        book = next((book for book in books_of(record) if book.id == book_id), None)
        if book is None:
            raise BridgeError.not_found("There is no such book.", details={"book": book_id})
        looked = self._looked.setdefault(task_id, {})
        if book_id not in looked:
            with released(), _readable():
                looked[book_id] = look_into(book, Path(str(record.metadata["source"])), self.cache.task_dir(task_id))
        folder = join_books(Path(), {book_id: looked[book_id]})
        skipped = skipped_of(record)
        return {"pages": [_shown_page(page, chapter, book_id, skipped) for chapter in folder.chapters for page in chapter.pages]}

    def _known_folders(self, record: TaskRecord) -> tuple[ComicFolder, ...]:
        with released(), _readable():
            return self._folder(record.id), join_books(Path(), self._looked.get(record.id, {}))

    def list_jobs(self) -> dict[str, object]:
        self._drop_abandoned()
        live = {running.task_id: running for running in self.registry.list_by_kind(KIND) if not running.is_done}
        records = [record for record in self.cache.list_tasks() if record.kind is TaskKind.COMIC]
        records.sort(key=lambda record: record.updated_at, reverse=True)
        return {
            "jobs": [
                {
                    "task_id": record.id,
                    "title": str(record.metadata.get("title", "")),
                    "status": _status(record, live.get(record.id)),
                    "updated_at": record.updated_at,
                    "books": len(chosen_of(record)),
                    "ready": len(set(record.metadata.get("ready", [])) & set(chosen_of(record))),
                }
                for record in records
            ]
        }

    def configure(self, task_id: str, settings: Mapping[str, object]) -> dict[str, object]:
        record = self._idle(task_id)
        directory = self._project_dir(task_id)
        try:
            wanted = ComicSettings(
                source_language=Language(str(settings.get("source_language"))),
                target_language=Language(str(settings.get("target_language"))),
                layout=str(settings.get("layout")),
                right_to_left=settings.get("right_to_left") is True,
            )
        except (ValueError, ComicProjectError) as exc:
            raise BridgeError.invalid_argument(str(exc), field="settings") from exc
        if self._is_configured(task_id):
            self._reconfigure(record, wanted)
        else:
            with released(), _readable():
                has_books = _is_library(record)
                source = Path(str(record.metadata["source"])) if has_books else self._folder(task_id).root
                project = ComicProject.create(directory, source, wanted, has_books)
                self._projects[task_id] = replace(project, skipped=frozenset(skipped_of(record)))
            self._save(record, layout=wanted.layout)
        return self.snapshot(task_id)

    def _reconfigure(self, record: TaskRecord, wanted: ComicSettings) -> None:
        """What the new settings leave to do is done on the next run; the rest stays."""
        project = self._project(record.id)
        before = project.settings
        if wanted == before:
            return
        if record.id in self._exports:
            raise BridgeError.conflict("This comic is being exported.", details={"task_id": record.id})
        with released(), _readable():
            project.change_settings(wanted, lambda regions: reading_order(regions, wanted.layout, wanted.right_to_left))
        self._forget(record.id)
        # Only what comes after the texts depends on the language they are translated into.
        is_read_the_same = replace(before, target_language=wanted.target_language) == wanted
        passed = str(record.metadata.get("passed", "")) if is_read_the_same else ""
        passed = "story" if passed in ("terms", "translate") else passed
        paused_at = passed if record.metadata.get("paused_at") == passed else ""
        status = TaskStatus.PENDING if record.status is TaskStatus.PENDING else TaskStatus.STOPPED
        self._save(record, status, layout=wanted.layout, passed=passed, paused_at=paused_at, tried_with="", error="")
        with released(), _readable():
            self._save(record, **self._left(record.id))

    def delete(self, task_id: str) -> dict[str, object]:
        self._idle(task_id)
        if task_id in self._exports:
            raise BridgeError.conflict("This comic is being exported.", details={"task_id": task_id})
        _remove(self.cache, task_id)
        self._forget(task_id)
        return {"task_id": task_id}

    def plan(self, task_id: str, plan: Mapping[str, object], preset_id: str = "") -> dict[str, object]:
        """`preset_id` when the plan is that of a preset, as it is."""
        self._save(self._record(task_id), plan=asdict(Plan.read(plan)), preset=preset_id)
        if preset_id:
            self._presets.change(lambda known: replace(known, used=preset_id) if known.find(preset_id) else known)
        return self.snapshot(task_id)

    # Presets

    @property
    def _presets(self) -> ComicPresetStore:
        return ComicPresetStore(self.cache_root / PRESETS_FILE, self._first_preset)

    def _first_preset(self) -> ComicPreset:
        usual = {
            "name": "Default" if self.interface_language() == "en" else "默认",
            "source_language": Language.KOREAN.value,
            "target_language": Language.CHINESE_SIMPLIFIED.value,
        }
        try:
            known = json.loads((self.cache_root / DEFAULTS_FILE).read_text(encoding="utf-8"))
            return _preset("default", {**usual, **known, "plan": self._shown_plan(known.get("plan"))})
        except (OSError, ValueError, AttributeError, TypeError, BridgeError):
            return _preset("default", {**usual, "plan": self._shown_plan(None)})

    def presets(self) -> dict[str, object]:
        known = self._presets.read()
        usual = known.usual()
        return {
            "presets": [{**asdict(preset), "plan": self._shown_plan(preset.plan)} for preset in known.presets],
            "used": usual.id if usual else "",
        }

    def save_preset(self, preset_id: str, preset: Mapping[str, object]) -> dict[str, object]:
        """Without an id it is a new one."""
        wanted = _preset(preset_id or f"preset-{uuid.uuid4().hex[:6]}", preset)

        def save(known: ComicPresets) -> ComicPresets:
            if preset_id and known.find(preset_id) is None:
                raise BridgeError.not_found(f"preset {preset_id!r} does not exist.")
            return known.with_preset(wanted)

        self._presets.change(save)
        return {**self.presets(), "saved": wanted.id}

    def delete_preset(self, preset_id: str) -> dict[str, object]:
        self._presets.change(lambda known: known.without(preset_id))
        return self.presets()

    # Work

    def remember(self, task_id: str, place: Mapping[str, object]) -> dict[str, object]:
        self._record(task_id)
        save_place(self.cache.task_dir(task_id), place)
        return {}

    def start(self, task_id: str, trial: bool = False) -> dict[str, object]:
        """Go on until everything is done, or until the next place where the person wants to look.

        A trial ends after the first scenes. When the prompt was changed since, they are translated again.
        """
        record = self._idle(task_id)
        project = self._project(task_id)
        plan = Plan.read(record.metadata.get("plan"))
        passed = str(record.metadata.get("passed", ""))
        ahead = STOPS[STOPS.index(passed) + 1 :] if passed in STOPS else STOPS
        if _is_library(record) and not chosen_of(record):
            raise BridgeError.invalid_argument("Choose at least one book.", field="books")
        with released(), _readable():
            can_try = self._can_try(record, self._overview(task_id, project))
        if trial and not can_try:
            raise BridgeError.conflict("This comic is already translated further than that.", details={"task_id": task_id})
        until = "" if trial else next((name for name in ahead if plan.stage(name).pause), "")
        ended = (TaskStatus.STOPPED, {"paused_at": until, "passed": until}) if until else (TaskStatus.COMPLETED, {})
        ended = (TaskStatus.STOPPED, {"paused_at": TRIAL}) if trial else ended
        run = Run(plan, until, trial=trial)
        prepared = self._prepared(record, project, run)
        tried, now = str(record.metadata.get("tried_with", "")), self._way_of(plan)
        if tried and (trial or tried != now):
            with _readable():
                project.forget_translations()
        record = self._save(record, paused_at="", tried_with=now if trial else "")
        return self._run(record, project, run, prepared, ended, TaskStatus.FAILED)

    def _way_of(self, plan: Plan) -> str:
        """What the lines of a trial were translated with."""
        chosen = self._chosen_prompt(PromptKind.COMIC_TRANSLATION, plan.stage("translate").prompt_id)
        # The usual prompt changes with the language, which is no reason to throw away what was tried.
        way = [plan.profile_of("translate"), plan.prompt or (chosen.system_prompt if chosen else "")]
        return hashlib.sha256(json.dumps(way).encode()).hexdigest()[:16]

    def _can_try(self, record: TaskRecord, overview: _Overview) -> bool:
        is_first = bool(record.metadata.get("tried_with")) or not overview.counts.get("made")
        return is_first and record.status is not TaskStatus.COMPLETED

    def redo(
        self, task_id: str, regions: Sequence[RegionKey], result: str, wish: str | None = None
    ) -> dict[str, object]:
        """Make some results again, and nothing else: right away, or after what is being made."""
        record = self._record(task_id)
        running = self._running(task_id)
        if running is not None and running.stop_requested:
            raise BridgeError.conflict("This comic is being stopped.", details={"task_id": task_id})
        project = self._project(task_id)
        plan = Plan.read(record.metadata.get("plan"))
        run = Run(plan, "read" if result == "source_text" else "", frozenset(regions), result)
        prepared = self._prepared(record, project, run)
        with _readable():
            for region in regions if wish is not None else ():
                project.edit(*region, wish=wish)
        if self._joins(project, run, prepared):
            return self.snapshot(task_id)
        if running is not None and running.thread is not None:
            with released():
                running.thread.join(ENDS_WITHIN_SECONDS)
        return self._run(self._idle(task_id), project, run, prepared)

    def _joins(self, project: ComicProject, run: Run, prepared: Runner) -> bool:
        """False when nothing is running, or what runs is just ending."""
        task_id = project.directory.parent.name
        with self._lock:
            queue = self._queues.get(task_id)
            if queue is None or not queue.is_open:
                return False
            is_painting = run.again == "patch"
            same = [*queue.paint] if is_painting else []
            same += [key for other, _ in queue.later if other.again == run.again for key in other.only]
            regions = {key: project.region(*key) for key in sorted(run.only.difference(same))}
            if is_painting:
                # Paid for each time, so a second click while it is being painted asks for nothing.
                regions = {key: region for key, region in regions.items() if region.errors.get("patch") != INTERRUPTED}
            ready = [key for key, region in regions.items() if is_painting and region.translation]
            rest = frozenset(regions).difference(ready)
            if ready:
                queue.painter = (run, prepared)
                queue.paint.extend(ready)
            if rest:
                queue.later.append((replace(run, only=rest), prepared))
            return True

    def _work_off(self, task_id: str, *hears: Callable[..., object]) -> None:
        """What was asked for in the meantime."""
        should_stop = hears[0]
        queue = self._queues[task_id]
        while not should_stop():
            with self._lock:
                if queue.paint and queue.painter:
                    (run, prepared), queue.painter = queue.painter, None
                    run = replace(run, only=frozenset(queue.paint))
                elif queue.later:
                    run, prepared = queue.later.popleft()
                else:
                    queue.is_open = False
                    return
            self._runs[task_id] = "part"
            prepared(self._project(task_id), self._with_queue(task_id, run), *hears)

    def _with_queue(self, task_id: str, run: Run) -> Run:
        if run.again != "patch":
            return run
        paint = self._queues[task_id].paint
        paint.extend(key for key in sorted(run.only) if key not in paint)
        return replace(run, waiting=paint)

    def extract_terms(self, task_id: str) -> dict[str, object]:
        """Look for all terms anew; what a person decided or deleted stays that way."""
        record = self._idle(task_id)
        project = self._project(task_id)
        run = Run(Plan.read(record.metadata.get("plan")), "terms")
        prepared = self._prepared(record, project, run)
        with _readable():
            project.search_again()
        return self._run(record, project, run, prepared)

    def _prepared(self, record: TaskRecord, project: ComicProject, run: Run) -> Runner:
        return self.runner or self._prepared_runner(record, project, run)

    def _run(
        self,
        record: TaskRecord,
        project: ComicProject,
        run: Run,
        prepared: Runner,
        ended: tuple[TaskStatus, dict[str, object]] | None = None,
        failed: TaskStatus | None = None,
    ) -> dict[str, object]:
        """A run for only a part of the comic leaves the job as far as it was."""
        before = TaskStatus(_status(record, None))

        def work(should_stop: Callable[[], bool], report: Report, enter: Callable[[str], None]) -> Outcome:
            current = self._with_books(record, project, should_stop, report) if ended else project
            done = current is not None and prepared(
                current, self._with_queue(record.id, run), should_stop, report, enter
            )
            return (ended or (before, {})) if done else (None if ended else (before, {}))

        self._runs[record.id] = (TRIAL if run.trial else "all") if ended else "part"
        return self._launch(record, work, failed or before)

    def stop(self, task_id: str) -> dict[str, object]:
        running = self._running(task_id)
        if running is not None:
            running.request_stop()
        return self.snapshot(task_id)

    def _with_books(
        self, record: TaskRecord, project: ComicProject, should_stop: Callable[[], bool], report: Report
    ) -> ComicProject | None:
        """Every chosen book that can be opened; None when stopped."""
        if not _is_library(record):
            return project
        if project.broken:
            self._projects.pop(record.id, None)
            project = self._project(record.id)
        errors = prepare_books(record, project, self.cache.task_dir(record.id), should_stop, report)
        if errors is None:
            return None
        if errors:
            self._save(record, books=with_errors(books_of(record), errors))
        self._projects.pop(record.id, None)
        project = self._project(record.id)
        if not project.books:
            raise ComicFolderError(next(iter({**project.broken, **errors}.values()), "no_pages"))
        return project

    def export(self, task_id: str, folder: str = "", books: Sequence[str] | None = None) -> dict[str, object]:
        """Runs beside the job, so finished books can be taken out while others are still being translated."""
        record = self._record(task_id)
        project = self._project(task_id)
        source = Path(str(record.metadata["source"]))
        parent = Path(folder) if folder else _usual_export_folder(record)
        if not parent.is_absolute() or not long_path(parent).is_dir():
            raise BridgeError.invalid_argument("Choose a folder for the export.", field="folder")
        wanted = [book for book in books_of(record) if book.id in project.books and (books is None or book.id in books)]
        if _is_library(record) and not wanted:
            raise BridgeError.invalid_argument("Choose at least one book.", field="books")
        if _is_library(record) and not record.metadata.get("picked") and real_path(parent).is_relative_to(real_path(source)):
            raise BridgeError("comic.inside_source", "Choose a folder outside the comic folder.")
        font, suffix = _font(), export_tag(project.settings.target_language)
        directory = self.cache.task_dir(task_id)

        def exports(new: Sequence[object]) -> list[str]:
            return list(dict.fromkeys([*record.metadata.get("exports", []), *map(str, new)]))

        def single() -> dict[str, object]:
            pages, kind = RenderedPages(project, font), str(record.metadata.get("source_kind", FOLDER))
            if kind == PICTURES:
                target = export_pictures(project.folder, pages, parent, source, suffix)
            else:
                target = free_name(parent, source.name, suffix, kind)
                export_book(kind, directory, project.folder, pages, target)
            return {"exported": str(target), "exports": exports([target])}

        def several() -> dict[str, object]:
            before = Path(str(record.metadata.get("exported", "")))
            title = str(record.metadata.get("title", ""))
            goes_on = before.is_absolute() and before.parent == parent and long_path(before).is_dir()
            target = before if goes_on else free_name(parent, title, suffix, FOLDER)
            on_disk = long_path(target)
            on_disk.mkdir(exist_ok=True)
            paths, errors = {}, {}
            for book in wanted:
                try:
                    name = title_of(book, record)
                    paths[book.id] = str(export_one(project, book, name, directory, target, suffix, font))
                except (ComicFolderError, ComicProjectError, OSError) as error:
                    errors[book.id] = error_code(error) if isinstance(error, ComicFolderError) else str(error)
                running.done += 1
            exported = {**record.metadata.get("exported_books", {}), **paths}
            if not any(on_disk.iterdir()):
                on_disk.rmdir()
                return {"export_errors": errors}
            made = exports([target, *paths.values()])
            return {"exported": str(target), "exported_books": exported, "exports": made, "export_errors": errors}

        def body() -> None:
            try:
                drop_abandoned_exports(parent)
                self._save(record, **(several() if _is_library(record) else single()))
            except Exception as error:  # noqa: BLE001 - the page shows it
                logger.exception("comic export %s failed", task_id)
                reason = error_code(error) if isinstance(error, ComicFolderError) else str(error)
                self._save(record, export_error=reason or type(error).__name__)
            finally:
                self._exports.pop(task_id, None)

        running = _Export(len(wanted) or 1)
        with self._lock:
            if task_id in self._exports:
                raise BridgeError.conflict("This comic is being exported.", details={"task_id": task_id})
            self._exports[task_id] = running
        self._save(record, export_error="", export_errors={})
        threading.Thread(target=body, name=f"export-{task_id}", daemon=True).start()
        return self.snapshot(task_id)

    def exported_paths(self) -> list[Path]:
        paths = [
            Path(str(record.metadata["exported"]))
            for record in self.cache.list_tasks()
            if record.kind is TaskKind.COMIC and record.metadata.get("exported")
        ]
        return [folder for path in paths for folder in (path, path.parent)]

    # Reading

    def snapshot(self, task_id: str) -> dict[str, object]:
        # Looked up before the record: a job that ends in between has saved its outcome by then.
        running = self._running(task_id)
        exporting = self._exports.get(task_id)
        record = self._record(task_id)
        project = self._project(task_id) if self._is_configured(task_id) else None
        with released(), _readable():
            folder = project.folder if project else self._folder(task_id)
            overview = self._overview(task_id, project) if project else _Overview({}, False, {}, {})
        settings = project.settings if project else None
        story = project.story() if project else None
        skipped = skipped_of(record)
        return {
            "task_id": task_id,
            "title": str(record.metadata.get("title", "")),
            "source": str(record.metadata.get("source", "")),
            "source_kind": str(record.metadata.get("source_kind", "folder")),
            "kept_pages": record.metadata.get("kept_pages", []),
            "status": _status(record, running),
            "progress": running.live_progress if running else None,
            "run": self._runs.get(task_id, "") if running else "",
            "waiting": overview.waiting
            or bool(overview.refused_by - {Plan.read(record.metadata.get("plan")).profile_of("story")})
            or (project is not None and any(is_missing(book, record, project) for book in books_of(record))),
            "error": str(record.metadata.get("error", "")),
            "exported": str(record.metadata.get("exported", "")),
            "export_folder": str(_export_parent(record)),
            "exporting": asdict(exporting) if exporting else None,
            "export_error": str(record.metadata.get("export_error", "")),
            "books": self._books(record, project, folder, overview),
            "plan": self._shown_plan(record.metadata.get("plan")),
            "preset": str(record.metadata.get("preset", "")),
            "paused_at": str(record.metadata.get("paused_at", "")),
            "can_try": self._can_try(record, overview),
            "spent": record.metadata.get("spent", {}),
            "counts": overview.counts,
            "revision": self._revision(project) if project else "",
            "layout": str(record.metadata.get("layout", PAGED)),
            "settings": {
                "source_language": settings.source_language.value,
                "target_language": settings.target_language.value,
                "layout": settings.layout,
                "right_to_left": settings.right_to_left,
            }
            if settings
            else None,
            "place": read_place(self.cache.task_dir(task_id)),
            "pages": [
                _shown_page(
                    page,
                    chapter,
                    project.book_of(page.relative_path) if project and project.books else chapter.relative_dir,
                    skipped,
                    overview.issues.get(page.relative_path, 0),
                )
                for chapter in folder.chapters
                for page in chapter.pages
            ],
            "people": [
                {"id": who.id, "name": story.names.get(who.name, who.name), "about": who.about}
                for who in story.characters
            ]
            if story
            else [],
        }

    def _books(
        self, record: TaskRecord, project: ComicProject | None, folder: ComicFolder, overview: _Overview
    ) -> list[dict[str, object]]:
        """What a person can switch between: the books, or else the folders of a comic made of pictures."""
        skipped = skipped_of(record)
        if not _is_library(record):
            chapters = [chapter for chapter in folder.chapters if len(folder.chapters) > 1]
            chapters = chapters if record.metadata.get("source_kind") == FOLDER else []
            return [
                _shown_book(chapter.relative_dir, chapter.relative_dir or str(record.metadata.get("title", "")), sum(page.relative_path not in skipped for page in chapter.pages))
                | _progress(overview.books.get(chapter.relative_dir))
                for chapter in chapters
            ]
        chosen, exported = chosen_of(record), record.metadata.get("exported_books", {})
        errors = {**(project.broken if project else {}), **record.metadata.get("export_errors", {})}
        directory = self.cache.task_dir(record.id)
        return [
            _shown_book(book.id, title_of(book, record), book.pages - sum(path.startswith(f"{book.id}/") for path in skipped))
            | {
                "kind": book.kind,
                "chosen": book.id in chosen,
                "error": book.error or errors.get(book.id, ""),
                "exported": exported.get(book.id, ""),
                "kept_pages": kept_in(book, directory) if project and book.id in project.books else [],
            }
            | _progress(overview.books.get(book.id))
            for book in books_of(record)
        ]

    def texts(self, task_id: str, book: str | None = None) -> dict[str, object]:
        """Every text of the comic, or of one of its books, in reading order."""
        project = self._project(task_id)
        with released(), _readable():
            story = project.story()
            rules, font, told = name_rules(story.names), _font(), frozenset(story.read)
            queued = self._queued(project)
            found = [
                {
                    **self._region(project, region, canvas.id, _issues(project, canvas, region, font, rules), rules, told, queued),
                    "page": page_of(canvas, region.box).relative_path,
                }
                for canvas in project.canvases
                if book is None or _book_of(project, canvas) == book
                for region in project.state(canvas.id).regions
            ]
        return {"items": found}

    def terms(self, task_id: str) -> dict[str, object]:
        project = self._project(task_id)
        with released(), _readable():
            story = project.story()
            rules = name_rules(story.names)
            places: dict[str, list[dict[str, str]]] = {name: [] for name in story.names}
            for canvas in project.canvases:
                for region in project.state(canvas.id).regions:
                    for entry in rules.match(region.source_text or ""):
                        places[entry.info].append({"canvas_id": canvas.id, "region_id": region.id})
        return {
            "items": [
                {
                    "src": name,
                    "dst": written,
                    "kind": story.kinds.get(name, ""),
                    "note": story.term_notes.get(name, ""),
                    "info": _info(story.kinds.get(name, ""), story.term_notes.get(name, "")),
                    "decided": name in story.renamed,
                    "places": places[name],
                }
                for name, written in story.names.items()
            ]
        }

    def request_log(self, task_id: str, limit: int | None, offset: int, status: str) -> dict[str, object]:
        record = self._record(task_id)
        if offset or status:
            events, is_cut = self.cache.load_request_events(task_id), False
        else:
            events, is_cut = self.cache.load_recent_request_events(task_id)
        now = TaskStatus(_status(record, self._running(task_id)))
        shown, total = _format_request_events(
            events, limit=limit, offset=offset, status=status, task_status=now, subtask_statuses={}, live_subtask_ids=set()
        )
        return {"events": shown, "total": total, "truncated": is_cut}

    def page(self, task_id: str, path: str) -> dict[str, object]:
        project = self._project(task_id)
        canvas, slot = _slot(project, path)
        left, top, _, _ = frame = slot_box(slot)
        with released(), _readable():
            state = project.state(canvas.id)
            story = project.story()
            rules, font, told = name_rules(story.names), _font(), frozenset(story.read)
            queued = self._queued(project)
            regions = [
                {
                    **self._region(project, region, canvas.id, _issues(project, canvas, region, font, rules), rules, told, queued),
                    "box": shift(region.box, -left, -top),
                    "area": shift(region.area, -left, -top),
                }
                for region in state.regions
                if overlap(union(region.box, region.area), frame) is not None
            ]
        return {"path": path, "error": state.error, "regions": regions}

    def picture(self, task_id: str, path: str, result: bool, width: int) -> dict[str, object]:
        with released(), _readable():
            image = self._result(task_id, path) if result and self._is_configured(task_id) else None
            if image is None:
                folder, page = self._find_page(task_id, path)
                image = to_colour(load_page(folder, page))
            return _shown_picture(image, width)

    def refused_picture(self, task_id: str, canvas_id: str, region_id: str, width: int) -> dict[str, object]:
        """What the drawing would look like with the painting that was not taken."""
        project = self._project(task_id)
        with released(), _readable():
            region = project.region(canvas_id, region_id)
            canvas = next((canvas for canvas in project.canvases if canvas.id == canvas_id), None)
            path = project.refused_path(region)
            around = surroundings(canvas, region.box) if canvas else None
            if path is None or canvas is None or around is None:
                raise BridgeError.not_found("There is no such picture any more.", details={"region_id": region_id})
            with Image.open(path) as patch:
                before = PageReader(project.folder).crop(canvas, around)
                painted = put_on(before, around, patch.convert("RGBA"), region.refused_box or region.box)
            return _shown_picture(painted, width)

    def use_refused(self, task_id: str, canvas_id: str, region_id: str) -> dict[str, object]:
        with _readable():
            self._project(task_id).use_refused(canvas_id, region_id)
        return self._changed(task_id)

    # A person's changes

    def edit(self, task_id: str, regions: Sequence[RegionKey], changes: Mapping[str, object]) -> dict[str, object]:
        project = self._project(task_id)
        with _readable():
            if "speaker" in changes and changes["speaker"] not in ("", *(p.id for p in project.story().characters)):
                raise BridgeError.invalid_argument("Unknown person.", field="speaker")
            for region in regions:
                project.edit(*region, **changes)
        return self._changed(task_id)

    def replace_texts(
        self, task_id: str, regions: Sequence[RegionKey], result: str, old: str, new: str, with_terms: bool = False
    ) -> dict[str, object]:
        """One wording for another in many texts, and with `with_terms` also in how the terms are written."""
        project = self._project(task_id)
        with released(), _readable():
            wanted = set(regions)
            usable = [
                (canvas.id, region.id)
                for canvas in project.canvases
                for region in project.state(canvas.id).regions
                if (canvas.id, region.id) in wanted and not (result == "translation" and stays_as_it_is(region, project.settings))
            ]
            done = project.replace_in(usable, result, old, new)
            before = project.story()
            terms = {
                name: Term(now, before.kinds.get(name, ""), before.term_notes.get(name, ""))
                for name, written in (before.names.items() if with_terms else ())
                if (now := written.replace(old, new).strip()) and now != written
            }
            if terms:
                project.set_terms(terms, mentions)
        self._replaced[task_id] = _Replacement(result, done, terms, before)
        return {**self._changed(task_id), "replaced": len(done), "terms": len(terms)}

    def undo_replace(self, task_id: str) -> dict[str, object]:
        """Only the last one. What was changed again since stays."""
        project = self._project(task_id)
        last = self._replaced.pop(task_id, None)
        if last is None:
            return self.snapshot(task_id)
        with released(), _readable():
            project.put_back(last.texts, last.result)
            now = project.story()
            unchanged = [name for name, term in last.terms.items() if now.names.get(name) == term.written]
            for is_decided in (True, False):
                back = {
                    name: Term(last.story.names[name], last.story.kinds.get(name, ""), last.story.term_notes.get(name, ""))
                    for name in unchanged
                    if (name in last.story.renamed) is is_decided
                }
                if back:
                    project.set_terms(back, mentions, is_decided)
        return self._changed(task_id)

    def add_person(self, task_id: str, name: str) -> dict[str, object]:
        with _readable():
            person = self._project(task_id).add_person(name)
        return {**self._changed(task_id), "person": person.id}

    def add_box(self, task_id: str, path: str, box: Box) -> dict[str, object]:
        """`box` is where it is on the page at `path`."""
        project = self._project(task_id)
        canvas, slot = _slot(project, path)
        settings = project.settings
        with _readable():
            region = project.add_region(
                canvas.id,
                shift(box, slot.x, slot.y),
                lambda regions: reading_order(regions, settings.layout, settings.right_to_left),
            )
        return {**self._changed(task_id), "added": {"canvas_id": canvas.id, "region_id": region.id}}

    def move_box(
        self, task_id: str, region: RegionKey, path: str, box: Box | None, area: Box | None
    ) -> dict[str, object]:
        project = self._project(task_id)
        _, slot = _slot(project, path)
        with _readable():
            project.move(*region, *(shift(part, slot.x, slot.y) if part else None for part in (box, area)))
        return self._changed(task_id)

    def remove_boxes(self, task_id: str, regions: Sequence[RegionKey], removed: bool) -> dict[str, object]:
        with _readable():
            for region in regions:
                self._project(task_id).set_removed(*region, removed)
        return self._changed(task_id)

    def set_terms(
        self, task_id: str, entries: Sequence[Mapping[str, object]], is_decided: bool = True
    ) -> dict[str, object]:
        with _readable():
            self._project(task_id).set_terms(
                {
                    _string(entry, "src"): Term(_string(entry, "dst"), _string(entry, "kind"), _string(entry, "note"))
                    for entry in entries
                },
                mentions,
                is_decided,
            )
        return self._changed(task_id)

    def drop_terms(self, task_id: str, names: Sequence[str]) -> dict[str, object]:
        with _readable():
            self._project(task_id).drop_terms(names, mentions)
        return self._changed(task_id)

    def adopt_terms(self, task_id: str, entries: Sequence[Mapping[str, object]]) -> dict[str, object]:
        """Take over a glossary: only what this comic mentions, for a novel's list can have thousands."""
        project = self._project(task_id)
        with released(), _readable():
            usable = {
                name: entry
                for entry in entries
                if (name := _string(entry, "src").strip())
                and _string(entry, "dst").strip()
                and not entry.get("regex")
                and entry.get("enabled") is not False
            }
            rules = name_rules({name: name for name in usable})
            used = {
                found.info
                for canvas in project.canvases
                for region in project.state(canvas.id).regions
                for found in rules.match(region.source_text or "")
            }
            project.set_terms(
                {name: Term(_string(usable[name], "dst"), *_kind_and_note(_string(usable[name], "info"))) for name in used},
                mentions,
            )
        return {**self._changed(task_id), "used": len(used)}

    def export_texts(self, task_id: str, path: str) -> dict[str, object]:
        target = Path(path)
        if not target.is_absolute() or not target.parent.is_dir() or target.suffix.lower() not in (".xlsx", ".txt"):
            raise BridgeError.invalid_argument("Choose where to save the table.", field="path")
        project = self._project(task_id)
        with released(), _readable():
            index = StoryIndex(project)
            rows = [
                Row(
                    f"{canvas.id}/{region.id}",
                    page_of(canvas, region.box).relative_path,
                    region.kind,
                    index.speaker(region.speaker),
                    region.source_text or "",
                    region.translation or "",
                )
                for canvas in project.canvases
                for region in project.state(canvas.id).regions
            ]
            try:
                (write_lines if target.suffix.lower() == ".txt" else write_table)(target, rows)
            except OSError as exc:
                raise BridgeError("bridge.io_error", f"Cannot save the table: {exc}", retryable=True) from exc
        return {"path": str(target), "count": len(rows)}

    def import_texts(self, task_id: str, path: str) -> dict[str, object]:
        """Only cells that differ from what is there now are a change; an empty cell is none."""
        project = self._project(task_id)
        with released(), _readable():
            rows = read_table(Path(path))
            index = StoryIndex(project)
            known = {
                f"{canvas.id}/{region.id}": (canvas.id, region)
                for canvas in project.canvases
                for region in project.state(canvas.id).regions
            }
            if not _is_same_comic(rows, {key: region for key, (_, region) in known.items()}):
                raise BridgeError("comic.other_table", "This table belongs to another comic.")
            changed = 0
            for row in rows:
                if row.id not in known:
                    continue
                canvas_id, region = known[row.id]
                changes: dict[str, object] = {}
                if row.src and row.src != (region.source_text or "").strip():
                    changes["source_text"] = row.src
                if row.dst and row.dst != (region.translation or "").strip():
                    changes["translation"] = row.dst
                if row.speaker and row.speaker != index.speaker(region.speaker).strip():
                    changes["speaker"] = project.add_person(row.speaker).id
                if row.kind in REGION_KINDS and row.kind != region.kind:
                    changes["kind"] = row.kind
                if changes:
                    project.edit(canvas_id, region.id, **changes)
                    changed += 1
        return {**self._changed(task_id), "changed": changed}

    def keep_originals(self, task_id: str, book: str | None = None) -> dict[str, object]:
        """Settle every text that would stay in the original anyway."""
        if self._idle(task_id).status is not TaskStatus.COMPLETED:
            raise BridgeError.conflict("This comic is not finished yet.", details={"task_id": task_id})
        project = self._project(task_id)
        with released(), _readable():
            font = _font()
            for canvas in (canvas for canvas in project.canvases if book is None or _book_of(project, canvas) == book):
                for region in project.state(canvas.id).regions:
                    drawn = can_be_lettered(project, canvas, region, font) and project.patch_path(region) is not None
                    if not drawn and region_issues(project, canvas, region, font):
                        project.edit(canvas.id, region.id, keep_original=True)
        return self._changed(task_id)

    # Internals

    def _launch(
        self,
        record: TaskRecord,
        work: Callable[[Callable[[], bool], Report, Callable[[str], None]], Outcome],
        failed: TaskStatus,
    ) -> dict[str, object]:
        running = RunningTask(record.id, KIND, self.cache, record.created_at)
        with self._lock:
            if self._running(record.id) is not None:
                raise BridgeError.conflict("This comic is already being worked on.", details={"task_id": record.id})
            record = self._save(record, TaskStatus.RUNNING, error="")
            self.registry.add(running)
            self._queues[record.id] = _Queue()
        spent = _Clock(dict(record.metadata.get("spent", {})))
        at = {"book": ""}

        def enter(book: str) -> None:
            at["book"] = book
            if running.live_progress:
                running.set_live_progress({**running.live_progress, **at})

        def report(step: str, done: int, total: int) -> None:
            spent.now_at(step)
            running.set_live_progress({"step": step, "done": done, "total": total, **at})

        def body() -> None:
            error: BaseException | None = None
            hears = (lambda: running.stop_requested, report, enter)
            status, result = failed, {}
            try:
                self._project(record.id).settle_interrupted()
                status, result = work(*hears) or (TaskStatus.STOPPED, {})
                self._work_off(record.id, *hears)
                self._save(record, status, **{"spent": spent.total(), **self._left(record.id), **result})
            except Exception as exc:  # noqa: BLE001 - the page shows it, and the job can be continued
                logger.exception("comic job %s failed", record.id)
                error = exc
                self._save(record, status, **{**result, "error": str(exc) or type(exc).__name__, "spent": spent.total()})
            finally:
                self._queues.pop(record.id, None)
                running.mark_done(error)

        running.thread = threading.Thread(target=body, name=f"comic-{record.id}", daemon=True)
        running.thread.start()
        return self.snapshot(record.id)

    def _left(self, task_id: str) -> dict[str, object]:
        """After a run: what is ready, for the list of jobs; pictures nothing uses any more are deleted."""
        project = self._project(task_id)
        if task_id not in self._exports:
            project.drop_unused_pictures()
        return {"ready": self._overview(task_id, project).ready()} if project.books else {}

    def _prepared_runner(self, record: TaskRecord, project: ComicProject, run: Run) -> Runner:
        """Everything that can be wrong is found here, before the job starts."""
        plan = run.plan
        usual = self.profile_store.get(plan.profile_id)
        if usual is None:
            raise BridgeError.invalid_argument("Choose a translation model.", field="profile_id")
        component = self.installer.component()
        if component is None:
            raise BridgeError("comic.component_missing", "The picture component is not installed.")
        font = _font()
        is_repainting = run.again == "patch"
        painter_id = self._image_models.usual() if plan.painter is None else plan.painter
        image_model = self._image_models.connection(painter_id) if plan.paint or is_repainting else None
        if is_repainting and image_model is None:
            raise BridgeError("comic.no_image_model", "No image model is set up.")
        wanted = {**{name: plan.stage(name).profile_id for name in STOPS}, "check": plan.check_model}
        models = {
            name: (self.profile_store.get(profile_id) if profile_id else None) or usual for name, profile_id in wanted.items()
        }
        guides = self._guides(plan, project.settings.target_language)
        client = self.llm_client_factory()
        try:
            picture_reader = LlmPictureReader(client, models["read"])
            story_reader = LlmStoryReader(client, models["story"], guides["story"])
        except ValueError as exc:
            raise BridgeError("comic.model_cannot_see", str(exc)) from exc
        is_english = project.settings.source_language is Language.ENGLISH
        # Each process already uses four cores, and a third one makes all of them slower.
        beside = 2 if (os.cpu_count() or 1) >= 8 else 1

        async def work(
            project: ComicProject, run: Run, should_stop: Callable[[], bool], report: Report, enter: Callable[[str], None]
        ) -> bool:
            async with httpx.AsyncClient() as pictures:
                painter = (
                    ArkPainter(pictures, image_model["url"], image_model["model_id"], image_model["api_key"])
                    if image_model
                    else None
                )
                stages = ComicStages(
                    detector=LocalDetectors([LocalDetector(component) for _ in range(beside)]),
                    recognizer=(
                        LocalEnglishReaders([LocalEnglishReader(component) for _ in range(beside)])
                        if is_english
                        else NoLocalReader()
                    ),
                    translator=LlmComicTranslator(client, models["translate"], guides["translate"]),
                    eraser=LocalEraser(),
                    filler=LocalFiller(component),
                    picture_reader=picture_reader,
                    painter=painter,
                    story_reader=story_reader,
                    term_reader=LlmTermReader(client, models["terms"], guides["terms"]),
                    novel=_novel(record, project),
                    checker=LlmComicPolisher(client, models["check"], guides["translate"]) if plan.check else None,
                    shortener=LlmComicPolisher(client, models["translate"], guides["translate"]),
                    story_by=plan.profile_of("story"),
                    font_path=font,
                    find_at_once=beside,
                    read_at_once=beside,
                    look_at_once=min(MAX_LOOKS_AT_ONCE, effective_concurrency_limit(models["read"])),
                    story_at_once=min(MAX_SCENES_AT_ONCE, effective_concurrency_limit(models["story"])),
                    check_at_once=min(MAX_CHECKS_AT_ONCE, effective_concurrency_limit(models["check"])),
                    paint_at_once=min(MAX_PAINTINGS_AT_ONCE, self._image_models.at_once(painter_id)),
                )
                try:
                    with request_log_scope(self.cache, task_id=record.id, subtask_id="comic", subtask_attempt=1):
                        if run.trial:
                            return await try_comic(project, stages, should_stop, report)
                        return await run_comic(project, stages, should_stop, report, run.until, run.only, run.again, enter, run.waiting)
                except ComponentWontStart as exc:
                    self.installer.forget()
                    raise ComponentError("component_missing") from exc
                finally:
                    await client.aclose()

        return lambda current, run, should_stop, report, enter: asyncio.run(work(current, run, should_stop, report, enter))

    def _shown_plan(self, raw: object) -> dict[str, object]:
        plan = Plan.read(raw) if raw is not None else Plan()
        painter = self._image_models.usual() if plan.painter is None else plan.painter
        return {**asdict(plan), "painter": painter, "stages": {name: asdict(plan.stage(name)) for name in STOPS}}

    def _guides(self, plan: Plan, target: Language) -> dict[str, Guide]:
        language = "en" if target is Language.ENGLISH else self.interface_language()
        guides = {
            name: Guide(self._chosen_prompt(kind, plan.stage(name).prompt_id) or usual_comic_prompt(kind, language))
            for name, kind in GUIDED.items()
        }
        if plan.prompt.strip():
            guides["translate"] = Guide(replace(guides["translate"].preset, system_prompt=plan.prompt))
        return guides

    def _chosen_prompt(self, kind: PromptKind, prompt_id: str) -> PromptPreset | None:
        """A person's own preset; None means the usual one."""
        preset = PromptPresetStore(self.cache_root / f"prompts.{kind.value}.json", kind).get_active(prompt_id or None)
        return None if preset.is_system else preset

    def _result(self, task_id: str, path: str) -> Image.Image | None:
        project = self._project(task_id)
        canvas, _ = _slot(project, path)
        pages = RenderedPages(project, _font(), (canvas,))
        return pages[path] if path in pages else None

    def _overview(self, task_id: str, project: ComicProject) -> _Overview:
        stamp = (project.directory / "project.db").stat().st_mtime_ns, tuple(project.books), project.skipped
        known = self._overviews.get(task_id)
        if known and known[0] == stamp:
            return known[1]
        story = project.story()
        rules, font = name_rules(story.names), _font()
        issues: dict[str, int] = {}
        books = {book: _BookCounts() for book in project.books}
        counts = {"texts": 0, "unsure": 0, "terms": len(story.names), "translated": 0}
        counts |= {"made": 0, "unread": 0, "unchecked": 0}
        for canvas in project.canvases:
            book = books.setdefault(_book_of(project, canvas), _BookCounts())
            state = project.state(canvas.id)
            book.is_found = book.is_found and (state.detected or bool(state.error))
            for region in state.regions:
                found = _issues(project, canvas, region, font, rules)
                if found:
                    path = page_of(canvas, region.box).relative_path
                    issues[path] = issues.get(path, 0) + 1
                book.issues += bool(found)
                book.not_erased += "not_erased" in found
                is_too_wide = "does_not_fit" in found and is_too_long(project, region, font)
                book.todo += is_too_wide or _is_waiting(project, region)
                book.texts += 1
                counts["texts"] += bool(region.source_text)
                counts["unsure"] += "unsure_reading" in found
                counts["made"] += region.translation is not None and "translation" not in region.locked
                counts["unread"] += _is_unread(project, region)
                counts["unchecked"] += is_unchecked(project, region)
                counts["translated"] += bool(region.translation) or stays_as_it_is(region, project.settings)
        unread = {scene.key for scene in scenes(project)} & set(story.refused) if story.refused else set()
        refused_by = frozenset(story.refused[key] for key in unread)
        overview = _Overview(issues, any(book.todo for book in books.values()), counts, books, refused_by)
        self._overviews[task_id] = (stamp, overview)
        return overview

    def _region(
        self,
        project: ComicProject,
        region: Region,
        canvas_id: str,
        issues: tuple[str, ...],
        rules: Glossary,
        told: frozenset[RegionKey],
        queued: frozenset[RegionKey],
    ) -> dict[str, object]:
        as_it_is = stays_as_it_is(region, project.settings)
        # Written down before the call, so until the run is over it only means that the picture is being made.
        painting = region.errors.get("patch") == INTERRUPTED and self._running(project.directory.parent.name) is not None
        is_queued = (canvas_id, region.id) in queued
        return {
            "canvas_id": canvas_id,
            "region_id": region.id,
            "kind": region.kind,
            "source_text": region.source_text or "",
            "translation": (region.source_text if as_it_is else region.translation) or "",
            "as_it_is": as_it_is,
            "speaker": region.speaker,
            "speaker_looked_for": "speaker" in region.locked or (canvas_id, region.id) in told,
            "speaker_unread": _is_unread(project, region),
            "note": region.note,
            "keep_original": region.keep_original,
            "translated": region.translation is not None,
            "wish": region.wish,
            "face": region.face,
            "size": region.size,
            "direction": region.direction,
            "history": list(region.history),
            "typed": "translation" in region.locked,
            "terms": [{"src": entry.info, "dst": entry.dst} for entry in rules.match(region.source_text or "")],
            "painting": painting,
            "refused": region.refused if project.refused_path(region) and not region.keep_original else "",
            "queued": is_queued,
            "issues": [issue for issue in issues if not ((painting or is_queued) and issue in _BEING_PAINTED)],
        }

    def _changed(self, task_id: str) -> dict[str, object]:
        self._save(self._record(task_id))
        return self.snapshot(task_id)

    def _save(self, record: TaskRecord, status: TaskStatus | None = None, **metadata: object) -> TaskRecord:
        """Always on top of what is on disk: a job and the page may both be writing."""
        with self._lock:
            current = self._record(record.id)
            saved = replace(
                current,
                status=status or current.status,
                updated_at=_now(),
                metadata={**current.metadata, **metadata},
            )
            self.cache.save_task(saved)
            return saved

    def _queued(self, project: ComicProject) -> frozenset[RegionKey]:
        queue = self._queues.get(project.directory.parent.name)
        return queue.regions() if queue else frozenset()

    def _revision(self, project: ComicProject) -> str:
        return f"{(project.directory / 'project.db').stat().st_mtime_ns}-{len(self._queued(project))}-{hash(project.skipped)}"

    def _record(self, task_id: str) -> TaskRecord:
        try:
            record = self.cache.load_record(task_id)
        except (TaskNotFoundError, ValueError) as exc:
            self._forget(task_id)
            raise BridgeError.not_found("This comic job no longer exists.", details={"task_id": task_id}) from exc
        if record.kind is not TaskKind.COMIC:
            raise BridgeError.not_found("This is not a comic job.", details={"task_id": task_id})
        return record

    def _idle(self, task_id: str) -> TaskRecord:
        record = self._record(task_id)
        if self._running(task_id) is not None:
            raise BridgeError.conflict("This comic is being worked on.", details={"task_id": task_id})
        return record

    def _running(self, task_id: str) -> RunningTask | None:
        running = self.registry.get(task_id)
        return running if running is not None and not running.is_done else None

    def _forget(self, task_id: str) -> None:
        for known in (self._folders, self._looked, self._projects, self._overviews, self._replaced):
            known.pop(task_id, None)

    def _opened(self, kind: str, source: Path, directory: Path) -> ComicFolder:
        return open_book(FOLDER, directory / PICTURES, directory) if kind == PICTURES else open_book(kind, source, directory)

    def _drop_abandoned(self) -> None:
        """What is left of jobs whose opening or deleting was cut short; they are in no list, so nobody could delete them."""
        for path in self.cache.root.glob("comic-*"):
            try:
                is_job = path.name in self._opening or (path / "task.json").exists() or not path.is_dir()
                if not is_job and time.time() - path.stat().st_mtime > ABANDONED_SECONDS:
                    shutil.rmtree(path)
            except OSError:
                logger.warning("cannot remove what is left of %s", path.name)

    def _project_dir(self, task_id: str) -> Path:
        return self.cache.task_dir(task_id) / "project"

    def _is_configured(self, task_id: str) -> bool:
        return (self._project_dir(task_id) / "project.json").exists()

    def _folder(self, task_id: str) -> ComicFolder:
        if task_id not in self._folders:
            record = self._record(task_id)
            source = Path(str(record.metadata["source"]))
            if _is_library(record):
                return self._project(task_id).folder if self._is_configured(task_id) else join_books(source, {})
            kind = str(record.metadata.get("source_kind", FOLDER))
            self._folders[task_id] = self._opened(kind, source, self.cache.task_dir(task_id))
        return self._folders[task_id]

    def _find_page(self, task_id: str, path: str) -> tuple[ComicFolder, ComicPage]:
        for folder in self._known_folders(self._record(task_id)):
            for page in _pages(folder):
                if page.relative_path == path:
                    return folder, page
        raise BridgeError.not_found("There is no such page in this comic.", details={"path": path})

    def _project(self, task_id: str) -> ComicProject:
        record = self._record(task_id)
        if not self._is_configured(task_id):
            raise BridgeError.conflict("Choose the languages first.", details={"task_id": task_id})
        if task_id not in self._projects:
            with released(), _readable():
                self._projects[task_id] = ComicProject.open(self._project_dir(task_id), chosen_of(record), skipped_of(record))
        return self._projects[task_id]


class _Clock:
    """How long a job was busy with each step, over all its runs."""

    def __init__(self, spent: Mapping[str, float]) -> None:
        self._spent = dict(spent)
        self._step = ""
        self._since = time.monotonic()

    def now_at(self, step: str) -> None:
        now = time.monotonic()
        if self._step:
            self._spent[self._step] = round(self._spent.get(self._step, 0) + now - self._since, 1)
        self._step, self._since = step, now

    def total(self) -> dict[str, float]:
        self.now_at("")
        return dict(self._spent)


def _string(raw: Mapping[str, object], key: str, longest: int = MAX_TEXT_CHARS) -> str:
    value = raw.get(key, "")
    if not isinstance(value, str) or len(value) > longest:
        raise BridgeError.invalid_argument(f"{key} must be a short text.", field=key)
    return value


def _preset(preset_id: str, raw: Mapping[str, object]) -> ComicPreset:
    name, shape = _string(raw, "name", MAX_NAME_CHARS).strip(), _string(raw, "shape")
    if not name:
        raise BridgeError.invalid_argument("A preset needs a name.", field="name")
    if shape not in SHAPES:
        raise BridgeError.invalid_argument("Unknown shape.", field="shape")
    try:
        source, target = (Language(str(raw.get(key))) for key in ("source_language", "target_language"))
        ComicSettings(source, PAGED, target_language=target)
    except (ValueError, ComicProjectError) as exc:
        raise BridgeError.invalid_argument(str(exc), field="preset") from exc
    # A rewritten prompt is about one comic.
    plan = replace(Plan.read(raw.get("plan")), prompt="")
    return ComicPreset(preset_id, name, source.value, target.value, shape, asdict(plan))


def _info(kind: str, note: str) -> str:
    return f"{kind}：{note}" if kind and note else kind or note


def _kind_and_note(info: str) -> tuple[str, str]:
    """Glossaries have one column for both."""
    kind, mark, note = info.strip().partition("：")
    if len(kind) > MAX_KIND_CHARS:
        return "", info.strip()
    return kind.strip(), note.strip()


def _status(record: TaskRecord, running: RunningTask | None) -> str:
    if running is not None:
        return TaskStatus.STOPPING.value if running.stop_requested else TaskStatus.RUNNING.value
    # The app was closed in the middle of the job.
    return (TaskStatus.STOPPED if record.status is TaskStatus.RUNNING else record.status).value


def _is_same_comic(rows: Sequence[Row], regions: Mapping[str, Region]) -> bool:
    """Two comics are often numbered alike, so what is written in the table has to be alike too."""
    shared = [(row, regions[row.id]) for row in rows if row.id in regions]
    alike = [
        is_alike(region.source_text or "", row.src) or row.dst == region.translation
        for row, region in shared
        if (row.src and region.source_text) or (row.dst and region.translation)
    ]
    is_empty = not any(region.source_text or region.translation for _, region in shared)
    return bool(shared) and (is_empty or (bool(alike) and sum(alike) * 2 >= len(alike)))


def _is_waiting(project: ComicProject, region: Region) -> bool:
    """Whether another run would do something for this text."""
    if region.keep_original or stays_as_it_is(region, project.settings):
        return False
    if "translation" not in region.locked and region.source_text != "" and not region.is_current("translation"):
        return True
    return bool(region.translation) and "patch" not in region.errors and project.patch_path(region) is None


def _is_unread(project: ComicProject, region: Region) -> bool:
    """The scene it is in was not read, so its translation was made without knowing who speaks."""
    return "speaker" in region.errors and "speaker" not in region.locked and has_work(project, region)


def _is_among(path: Path, exports: Mapping[Path, TaskRecord]) -> bool:
    return any(real_path(path).is_relative_to(export) for export in exports)


def _issues(project: ComicProject, canvas: Canvas, region: Region, font: Path, rules: Glossary) -> tuple[str, ...]:
    found = region_issues(project, canvas, region, font)
    # Also what is no text at all, such as a pattern in the drawing: nothing to do there.
    if found == ("no_text_found",):
        return ()
    is_typed = "translation" in region.locked
    # What was there before is still used, but it is not what the person asked for.
    if found and "patch" in region.errors and "not_repainted" not in found and "not_erased" not in found:
        found = (*found, "not_repainted")
    if not region.keep_original and not is_typed and missing_names(region, rules):
        return (*found, "name_differs")
    return found


def _slot(project: ComicProject, path: str) -> tuple[Canvas, StripSlot]:
    for canvas in project.canvases:
        for slot in canvas.slots:
            if slot.page.relative_path == path:
                return canvas, slot
    raise BridgeError.not_found("There is no such page in this comic.", details={"path": path})


def _pages(folder: ComicFolder) -> Iterator[ComicPage]:
    return (page for chapter in folder.chapters for page in chapter.pages)


def _shown_page(
    page: ComicPage, chapter: ComicChapter, book: str, skipped: Mapping[str, str], issues: int = 0
) -> dict[str, object]:
    return {
        "path": page.relative_path,
        "chapter": chapter.relative_dir,
        "book": book,
        "width": page.width,
        "height": page.height,
        "editable": page.editable,
        "issues": issues,
        "state": skipped.get(page.relative_path, ON),
    }


def _shown_picture(image: Image.Image, width: int) -> dict[str, object]:
    shown = Image.new("RGB", image.size, "white")
    shown.paste(image, (0, 0), image.getchannel("A") if image.mode == "RGBA" else None)
    shown.thumbnail((max(16, min(width, MAX_PICTURE_PX)), MAX_PICTURE_PX), Image.Resampling.LANCZOS)
    data = io.BytesIO()
    shown.save(data, "JPEG", quality=88)
    return {"data_url": "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode()}


def _likely_layout(folder: ComicFolder) -> str:
    pages = [page for chapter in folder.chapters for page in chapter.pages]
    tall = sum(page.height > STRIP_MIN_RATIO * page.width for page in pages)
    return STRIP if tall * 2 > len(pages) else PAGED


def _font() -> Path:
    for font in FONTS:
        if font.is_file():
            return font
    raise BridgeError("comic.font_missing", "No font for the translated text was found on this computer.")


def _usual_export_folder(record: TaskRecord) -> Path:
    source = Path(str(record.metadata["source"]))
    return source if record.metadata.get("picked") else source.parent


def _export_parent(record: TaskRecord) -> Path:
    exported = str(record.metadata.get("exported", ""))
    return Path(exported).parent if exported else _usual_export_folder(record)


def _is_library(record: TaskRecord) -> bool:
    return record.metadata.get("source_kind") == LIBRARY


def _book_of(project: ComicProject, canvas: Canvas) -> str:
    if project.books:
        return project.book_of(canvas.id)
    parent = Path(canvas.slots[0].page.relative_path).parent.as_posix()
    return "" if parent == "." else parent


def _shown_book(book_id: str, title: str, pages: int) -> dict[str, object]:
    return {
        "id": book_id, "title": title, "kind": FOLDER, "pages": pages,
        "chosen": True, "error": "", "exported": "", "kept_pages": [],
    }  # fmt: skip


def _progress(counts: _BookCounts | None) -> dict[str, object]:
    known = counts or _BookCounts(is_found=False)
    return {
        "texts": known.texts, "todo": known.todo, "issues": known.issues, "not_erased": known.not_erased,
        "ready": known.is_found and not known.todo,
    }  # fmt: skip


def _novel(record: TaskRecord, project: ComicProject) -> str:
    source = Path(str(record.metadata["source"]))
    if not _is_library(record):
        books = [source] if record.metadata.get("source_kind") == EPUB else []
    else:
        books = [source / book.id for book in books_of(record) if book.kind == EPUB and book.id in project.books]
    passages = (novel_passages(book, project.settings.target_language) for book in books if long_path(book).is_file())
    return next((text for text in passages if text), "")


class _readable:
    """Comic errors are meant for the person; anything else is a bug and stays one."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, kind: object, error: BaseException | None, trace: object) -> None:
        if isinstance(error, (ComicFolderError, ComicProjectError)):
            raise BridgeError(f"comic.{getattr(error, 'code', 'unusable')}", str(error)) from error


def _remove(cache: TaskCache, task_id: str) -> None:
    try:
        cache.delete(task_id)
    except TaskNotFoundError:
        pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()
