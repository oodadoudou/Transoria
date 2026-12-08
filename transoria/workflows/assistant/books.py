"""EPUB and TXT books on disk: read them as segments, write edited segments back in place."""

from __future__ import annotations

import re
import shutil
import threading
import zipfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from transoria.formats.epub_parser import (
    build_elem_path_map,
    parse_epub_file,
    parse_xhtml_or_html,
    read_archive_entry,
)
from transoria.formats.epub_writer import write_epub_to_path
from transoria.formats.text import parse_txt_file
from transoria.utils.files import file_sha256, stage_revision

BOOK_SUFFIXES = (".epub", ".txt")
MAX_CACHED_BOOKS = 64


@dataclass(frozen=True)
class BookText:
    """``local_id`` is ``chapter:index``; ``src`` is the original text when the book is bilingual."""

    local_id: str
    src: str
    dst: str


@dataclass(frozen=True)
class LoadedBook:
    path: Path
    kind: str
    segments: tuple[BookText, ...]
    bilingual: bool


_cache: dict[tuple[str, int, int], LoadedBook] = {}
_cache_lock = threading.Lock()


def load_book(path: Path) -> LoadedBook:
    stat = path.stat()
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    with _cache_lock:
        cached = _cache.get(key)
    if cached is not None:
        return cached
    suffix = path.suffix.lower()
    if suffix == ".epub":
        book = _load_epub(path)
    elif suffix == ".txt":
        book = _load_txt(path)
    else:
        raise ValueError(f"unsupported book format: {suffix or path.name}")
    with _cache_lock:
        if len(_cache) >= MAX_CACHED_BOOKS:
            _cache.clear()
        _cache[key] = book
    return book


def _is_clone(style: str) -> bool:
    return re.sub(r"\s+", "", style).endswith("opacity:0.50;")


def _clone_paths(archive: zipfile.ZipFile, doc_path: str) -> tuple[str, ...]:
    """Blocks holding the original text in a bilingual book written by this app."""

    try:
        root = parse_xhtml_or_html(read_archive_entry(archive, doc_path))
    except Exception:  # noqa: BLE001
        return ()
    paths = build_elem_path_map(root)
    return tuple(
        paths[elem] for elem in root.iter() if isinstance(elem.tag, str) and _is_clone(elem.get("style", ""))
    )


def _epub_ids(path: Path) -> tuple[list[tuple[str, int, str, bool]], bool]:
    """Every text segment as ``(local_id, index, text, is_original)``, in book order."""

    document = parse_epub_file(path)
    chapters: dict[str, int] = {}
    clones: dict[str, tuple[str, ...]] = {}
    with zipfile.ZipFile(path) as archive:
        for segment in document.segments:
            if segment.doc_path not in chapters:
                chapters[segment.doc_path] = len(chapters)
                clones[segment.doc_path] = _clone_paths(archive, segment.doc_path)
    rows = []
    for segment in document.segments:
        original = any(
            segment.block_path == clone or segment.block_path.startswith(clone + "/")
            for clone in clones[segment.doc_path]
        )
        rows.append((f"{chapters[segment.doc_path]}:{segment.index}", segment.index, segment.text, original))
    return rows, any(clones.values())


def _load_epub(path: Path) -> LoadedBook:
    rows, bilingual = _epub_ids(path)
    segments: list[BookText] = []
    pending: list[str] = []
    for local_id, _index, text, original in rows:
        if original:
            pending.append(text)
            continue
        segments.append(BookText(local_id=local_id, src="\n".join(pending), dst=text))
        pending = []
    return LoadedBook(path=path, kind="epub", segments=tuple(segments), bilingual=bilingual)


def _load_txt(path: Path) -> LoadedBook:
    document = parse_txt_file(path)
    segments = tuple(
        BookText(local_id=f"0:{segment.index}", src="", dst=segment.text)
        for segment in document.segments
        if segment.text.strip()
    )
    return LoadedBook(path=path, kind="txt", segments=segments, bilingual=False)


RevisionRecorder = Callable[[str, str, list[str]], None]


def write_book_edits(path: Path, edits: Mapping[str, tuple[str, str]], *,
                     record_revision: RevisionRecorder | None = None) -> list[str]:
    """Writes ``local_id -> (before, after)`` into the file; returns ids whose text no longer matches ``before``."""

    if path.suffix.lower() == ".epub":
        return _write_epub(path, edits, record_revision)
    return _write_txt(path, edits, record_revision)


def _write_epub(path: Path, edits: Mapping[str, tuple[str, str]], record_revision: RevisionRecorder | None) -> list[str]:
    baseline = file_sha256(path)
    rows, _bilingual = _epub_ids(path)
    by_id = {local_id: (index, text) for local_id, index, text, _original in rows}
    translations: dict[int, str] = {}
    stale: list[str] = []
    for local_id, (before, after) in edits.items():
        found = by_id.get(local_id)
        if found is None or found[1] != before:
            stale.append(local_id)
            continue
        translations[found[0]] = after
    if translations:
        document = parse_epub_file(path, buffer_archive=True)
        with stage_revision(path, baseline) as temporary:
            write_epub_to_path(document, translations, temporary)
            if record_revision:
                expected = [(sid, index, translations.get(index, text), original) for sid, index, text, original in rows]
                candidate, _ = _epub_ids(temporary)
                if candidate == expected:
                    record_revision(baseline, file_sha256(temporary), [sid for sid, (index, _) in by_id.items() if index in translations])
    return stale


def _write_txt(path: Path, edits: Mapping[str, tuple[str, str]], record_revision: RevisionRecorder | None) -> list[str]:
    baseline = file_sha256(path)
    document = parse_txt_file(path)
    texts = {f"0:{segment.index}": segment.text for segment in document.segments}
    changed: dict[str, str] = {}
    stale: list[str] = []
    for local_id, (before, after) in edits.items():
        if texts.get(local_id) != before:
            stale.append(local_id)
            continue
        changed[local_id] = after
    if changed:
        body = "".join(
            f"{changed.get(f'0:{segment.index}', segment.text)}{segment.newline}" for segment in document.segments
        )
        try:
            data = body.encode(document.encoding)
        except (UnicodeEncodeError, LookupError):
            data = body.encode("utf-8")
        with stage_revision(path, baseline) as temporary:
            temporary.write_bytes(data)
            if record_revision:
                expected = tuple(BookText(sid, "", changed.get(sid, text)) for sid, text in texts.items() if text.strip())
                if _load_txt(temporary).segments == expected:
                    record_revision(baseline, file_sha256(temporary), list(changed))
    return stale


def matches_previous_edition(path: Path, current: str, previous: str, reverse_edits: Mapping[str, tuple[str, str]]) -> bool:
    """Verify legacy changes against the original byte hash using only a temporary copy."""
    with TemporaryDirectory() as directory:
        copy = Path(directory) / path.name
        shutil.copyfile(path, copy)
        if file_sha256(copy) != current:
            return False
        stable = False

        def check(_before: str, after: str, _ids: list[str]) -> None:
            nonlocal stable
            stable = after == previous

        stale = write_book_edits(copy, reverse_edits, record_revision=check)
        return stable and not stale


def backup_copy(path: Path) -> Path:
    """Copies ``path`` next to itself as ``<stem>.backup<suffix>``, numbered when that name is taken."""

    target = path.with_name(f"{path.stem}.backup{path.suffix}")
    number = 2
    while target.exists():
        target = path.with_name(f"{path.stem}.backup-{number}{path.suffix}")
        number += 1
    shutil.copy2(path, target)
    return target


def find_books(folder: Path, limit: int) -> list[Path]:
    found = sorted(
        item
        for item in folder.rglob("*")
        if item.is_file() and item.suffix.lower() in BOOK_SUFFIXES and not item.name.startswith(".")
    )
    return found[:limit]


__all__ = ["BOOK_SUFFIXES", "backup_copy", "BookText", "LoadedBook", "find_books", "load_book", "write_book_edits"]
