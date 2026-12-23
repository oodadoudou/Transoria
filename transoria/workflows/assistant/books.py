"""EPUB and TXT books on disk: read them as segments, write edited segments back in place."""

from __future__ import annotations

import hashlib
import re
import shutil
import threading
import zipfile
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from transoria.formats.epub_parser import (
    EpubDocument,
    EpubTextKind,
    EpubTextSegment,
    append_document_segments,
    build_elem_path_map,
    open_epub,
    parse_package,
    parse_xhtml_or_html,
    read_archive_entry,
    read_epub_bytes,
    text_documents,
)
from transoria.formats.epub_writer import write_epub_to_path, xml_compatible_text
from transoria.formats.text import parse_txt_file
from transoria.utils.files import file_sha256, stage_revision

BOOK_SUFFIXES = (".epub", ".txt")
MAX_CACHED_BOOKS = 64
# By text, not by chapter: a limit below one book's chapter count would evict each chapter just before its next use.
MAX_CACHED_TEXT = 30_000_000
_ROW_COST = 100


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


_cache: dict[tuple[str, int, int, int], LoadedBook] = {}
_cache_lock = threading.Lock()


def load_book(path: Path) -> LoadedBook:
    stat = path.stat()
    # Windows clocks are coarse: two saves in one tick can share time and size, but each is a new file.
    key = (str(path), stat.st_ino, stat.st_mtime_ns, stat.st_size)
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
        # Every accepted edit makes a new edition; the old ones are never asked for again.
        for old in [item for item in _cache if item[0] == key[0]]:
            del _cache[old]
        if len(_cache) >= MAX_CACHED_BOOKS:
            _cache.clear()
        _cache[key] = book
    return book


def _is_clone(style: str) -> bool:
    return re.sub(r"\s+", "", style).endswith("opacity:0.50;")


def _clone_paths(raw: bytes) -> tuple[str, ...]:
    """Blocks holding the original text in a bilingual book written by this app."""

    try:
        root = parse_xhtml_or_html(raw)
    except Exception:  # noqa: BLE001
        return ()
    paths = build_elem_path_map(root)
    return tuple(
        paths[elem] for elem in root.iter() if isinstance(elem.tag, str) and _is_clone(elem.get("style", ""))
    )


@dataclass(frozen=True)
class _ChapterText:
    rows: tuple[tuple[str, bool], ...]
    bilingual: bool

    @property
    def cost(self) -> int:
        return _ROW_COST + sum(len(text) + _ROW_COST for text, _ in self.rows)


# Text depends only on the entry's bytes, so an unchanged chapter never needs parsing again.
_chapters: OrderedDict[tuple[bool, bytes], _ChapterText] = OrderedDict()
_chapters_cost = 0


def _chapter_text(archive: zipfile.ZipFile, doc_path: str, kind: EpubTextKind) -> _ChapterText:
    global _chapters_cost
    raw = read_archive_entry(archive, doc_path)
    key = (kind is EpubTextKind.NCX, hashlib.sha256(raw).digest())
    with _cache_lock:
        if key in _chapters:
            _chapters.move_to_end(key)
            return _chapters[key]
    segments: list[EpubTextSegment] = []
    append_document_segments(archive, doc_path, kind, 0, segments)
    clones = _clone_paths(raw) if segments else ()
    chapter = _ChapterText(
        tuple(
            (segment.text, any(segment.block_path == clone or segment.block_path.startswith(clone + "/") for clone in clones))
            for segment in segments
        ),
        bool(clones),
    )
    with _cache_lock:
        if key not in _chapters:
            _chapters[key] = chapter
            _chapters_cost += chapter.cost
        while _chapters_cost > MAX_CACHED_TEXT:
            _chapters_cost -= _chapters.popitem(last=False)[1].cost
    return chapter


def _epub_ids(path: Path, raw: bytes | None = None) -> tuple[list[tuple[str, int, str, bool]], bool]:
    """Every text segment as ``(local_id, index, text, is_original)``, in book order."""

    numbers: dict[str, int] = {}
    rows: list[tuple[str, int, str, bool]] = []
    bilingual = False
    with open_epub(path, raw) as archive:
        for doc_path, kind, _spine_index in text_documents(parse_package(archive)):
            chapter = _chapter_text(archive, doc_path, kind)
            if not chapter.rows:
                continue
            number = numbers.setdefault(doc_path, len(numbers))
            bilingual = bilingual or chapter.bilingual
            for text, original in chapter.rows:
                rows.append((f"{number}:{len(rows)}", len(rows), text, original))
    return rows, bilingual


def _editable_document(path: Path, raw: bytes, wanted: Mapping[int, str]) -> EpubDocument:
    """The book with segments only for chapters holding a ``wanted`` index; the writer copies the others."""

    segments: list[EpubTextSegment] = []
    first = 0
    with open_epub(path, raw) as archive:
        package = parse_package(archive)
        for doc_path, kind, spine_index in text_documents(package):
            count = len(_chapter_text(archive, doc_path, kind).rows)
            if any(index in wanted for index in range(first, first + count)):
                found: list[EpubTextSegment] = []
                append_document_segments(archive, doc_path, kind, spine_index, found)
                segments.extend(replace(segment, index=first + segment.index) for segment in found)
            first += count
    return EpubDocument(path=path, package=package, segments=segments, archive_bytes=raw)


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


# (hash before, hash after, local id -> text as the written book reads it)
RevisionRecorder = Callable[[str, str, dict[str, str]], None]


def same_words(left: str, right: str) -> bool:
    """A book rejoins its text nodes when read, so an edit can come back with other spaces and line breaks."""
    return "".join(xml_compatible_text(left).split()) == "".join(xml_compatible_text(right).split())


def write_book_edits(path: Path, edits: Mapping[str, tuple[str, str]], *,
                     record_revision: RevisionRecorder | None = None) -> list[str]:
    """Writes ``local_id -> (before, after)`` into the file; returns ids whose text no longer matches ``before``."""

    if path.suffix.lower() == ".epub":
        return _write_epub(path, edits, record_revision)
    return _write_txt(path, edits, record_revision)


def _write_epub(path: Path, edits: Mapping[str, tuple[str, str]], record_revision: RevisionRecorder | None) -> list[str]:
    raw = read_epub_bytes(path)
    baseline = hashlib.sha256(raw).hexdigest()
    rows, _bilingual = _epub_ids(path, raw)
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
        document = _editable_document(path, raw, translations)
        with stage_revision(path, baseline) as temporary:
            write_epub_to_path(document, translations, temporary)
            if record_revision:
                candidate, _ = _epub_ids(temporary)
                if len(candidate) == len(rows) and all(
                    (new[0], new[1], new[3]) == (old[0], old[1], old[3])
                    and (same_words(new[2], translations[old[1]]) if old[1] in translations else new[2] == old[2])
                    for new, old in zip(candidate, rows, strict=True)
                ):
                    record_revision(baseline, file_sha256(temporary),
                                    {sid: text for sid, index, text, _ in candidate if index in translations})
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
        # Each line is a paragraph of its own; one more would shift the ids of all that follow.
        changed[local_id] = " ".join(filter(None, map(str.strip, re.split(r"[\r\n]+", after)))) if re.search(r"[\r\n]", after) else after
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
                    record_revision(baseline, file_sha256(temporary), changed)
    return stale


def matches_previous_edition(path: Path, current: str, previous: str, reverse_edits: Mapping[str, tuple[str, str]]) -> bool:
    """Verify legacy changes against the original byte hash using only a temporary copy."""
    with TemporaryDirectory() as directory:
        copy = Path(directory) / path.name
        shutil.copyfile(path, copy)
        if file_sha256(copy) != current:
            return False
        stable = False

        def check(_before: str, after: str, _texts: dict[str, str]) -> None:
            nonlocal stable
            stable = after == previous

        stale = write_book_edits(copy, reverse_edits, record_revision=check)
        return stable and not stale


def matches_paired_copy(path: Path, paired: Path, reverse_edits: Mapping[str, tuple[str, str]]) -> bool:
    """Whether the book is its unchanged bilingual copy plus these edits, for old records whose bytes cannot be rebuilt."""
    current, copy = load_book(path).segments, load_book(paired).segments
    if len(current) != len(copy) or not reverse_edits.keys() <= {row.local_id for row in current}:
        return False
    for row, original in zip(current, copy, strict=True):
        after, before = reverse_edits.get(row.local_id, (row.dst, row.dst))
        if not same_words(row.dst, after) or not same_words(before, original.dst) or (row.src and row.src != original.src):
            return False
    return True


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


__all__ = ["BOOK_SUFFIXES", "backup_copy", "BookText", "LoadedBook", "find_books", "load_book", "matches_paired_copy", "matches_previous_edition", "same_words", "write_book_edits"]
