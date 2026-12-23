from __future__ import annotations

import hashlib
import json
import posixpath
import re
import tempfile
import uuid
import zipfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import IO

from lxml import etree
from PIL import Image

from transoria.domain import Language
from transoria.formats.comic_folder import ComicFolder, ComicFolderError, NoComicPages, export_comic_folder
from transoria.formats.epub_parser import (
    is_html_document_path,
    open_epub,
    parse_epub_file,
    parse_package,
    parse_xhtml_or_html,
    read_archive_entry,
)
from transoria.formats.epub_paths import find_archive_entry_by_normalized_path, resolve_epub_href
from transoria.runtime.cache import atomic_write_text
from transoria.utils.paths import long_path


MANIFEST = "book.json"
PAGES = "pages"
# Ornaments, icons and characters drawn as pictures are smaller; changing those would damage the text.
MIN_PICTURE_PX = 200
NOVEL_OPENING_CHARS = 5000
NOVEL_SAMPLES = 10
NOVEL_SAMPLE_CHARS = 500
_SUFFIXES = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_KANA_OR_HANGUL = re.compile(r"[\u3041-\u30fa\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]")
_LATIN = re.compile(r"[A-Za-z]")


@dataclass(frozen=True)
class ComicEpub:
    """The pictures of an EPUB laid out as a comic folder, and where each one came from."""

    epub: Path
    sha256: str
    pages: Path
    entries: Mapping[str, str]


def unpack_comic_epub(epub: Path, directory: Path) -> ComicEpub:
    pages = directory / PAGES
    pages.mkdir(parents=True)
    entries: dict[str, str] = {}
    digest = _digest(epub)
    try:
        with open_epub(long_path(epub)) as archive:
            for chapter, names in enumerate(_pictures_by_document(archive), 1):
                for name in names:
                    data = archive.read(name)
                    suffix = _picture_suffix(BytesIO(data))
                    if suffix is None:
                        continue
                    relative = f"{chapter:04}/{len(entries) + 1:04}{suffix}"
                    (pages / relative).parent.mkdir(exist_ok=True)
                    (pages / relative).write_bytes(data)
                    entries[relative] = name
    except (ValueError, OSError, RuntimeError, zipfile.BadZipFile, etree.LxmlError) as exc:
        raise ComicFolderError(f"Cannot read {epub.name}: {exc}") from exc
    if not entries:
        raise NoComicPages(f"No comic pages found in: {epub}")
    manifest = {"epub": str(epub), "sha256": digest, "entries": entries}
    atomic_write_text(directory / MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
    return ComicEpub(epub, digest, pages, entries)


def count_epub_pictures(epub: Path) -> int:
    try:
        with open_epub(long_path(epub)) as archive:
            count = 0
            for name in (name for names in _pictures_by_document(archive) for name in names):
                with archive.open(name) as data:
                    count += _picture_suffix(data) is not None
    except (ValueError, OSError, RuntimeError, zipfile.BadZipFile, etree.LxmlError) as exc:
        raise ComicFolderError(f"Cannot read {epub.name}: {exc}") from exc
    if not count:
        raise NoComicPages(f"No comic pages found in: {epub}")
    return count


def load_comic_epub(directory: Path) -> ComicEpub | None:
    try:
        manifest = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
        return ComicEpub(Path(manifest["epub"]), manifest["sha256"], directory / PAGES, manifest["entries"])
    except FileNotFoundError:
        return None
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ComicFolderError(f"The list of pictures is damaged: {directory / MANIFEST}") from exc


def export_comic_epub(
    book: ComicEpub, folder: ComicFolder, replacements: Mapping[str, Image.Image], destination: Path
) -> Path:
    """The same book with only the edited pictures changed; every other entry keeps its bytes."""
    target = long_path(destination)
    if target.exists():
        raise ComicFolderError(f"Export destination already exists: {destination}")
    if not target.parent.is_dir():
        raise ComicFolderError(f"Export parent folder does not exist: {destination.parent}")
    if _digest(book.epub) != book.sha256:
        raise ComicFolderError(f"The book changed since it was opened: {book.epub}")
    staging = target.with_name(f".cmx-{uuid.uuid4().hex[:8]}.epub")
    try:
        with tempfile.TemporaryDirectory() as space:
            edited = export_comic_folder(folder, replacements, Path(space).resolve() / "pages")
            new = {book.entries[relative]: (edited / relative).read_bytes() for relative in replacements}
            _write_copy(long_path(book.epub), staging, new)
        _verify_copy(long_path(book.epub), staging, new)
        target.open("xb").close()  # Claims the name; a rename alone would replace a file made meanwhile.
        staging.replace(target)
    except (OSError, zipfile.BadZipFile) as exc:
        raise ComicFolderError(f"Cannot write the export to {destination}: {getattr(exc, 'strerror', None) or exc}") from exc
    finally:
        staging.unlink(missing_ok=True)
    return destination


def novel_passages(epub: Path, language: Language) -> str:
    """The opening and samples of the rest, when the book's own text is already in `language`."""
    try:
        text = "\n".join(segment.text for segment in parse_epub_file(long_path(epub)).segments)
    except (ValueError, OSError, KeyError) as exc:
        raise ComicFolderError(f"Cannot read {epub.name}: {exc}") from exc
    if len(text) < NOVEL_SAMPLE_CHARS or not _is_written_in(text, language):
        return ""
    rest = text[NOVEL_OPENING_CHARS:]
    step = max(NOVEL_SAMPLE_CHARS, len(rest) // NOVEL_SAMPLES)
    samples = [rest[start : start + NOVEL_SAMPLE_CHARS] for start in range(0, len(rest), step)]
    return "\n...\n".join([text[:NOVEL_OPENING_CHARS], *samples[:NOVEL_SAMPLES]])


def _is_written_in(text: str, language: Language) -> bool:
    han, other, latin = (len(pattern.findall(text)) for pattern in (_HAN, _KANA_OR_HANGUL, _LATIN))
    wanted = latin if language is Language.ENGLISH else han
    return wanted > 0.8 * (han + other + latin)


def _pictures_by_document(archive: zipfile.ZipFile) -> Iterator[list[str]]:
    seen: set[str] = set()
    for document in parse_package(archive).spine_paths:
        if not is_html_document_path(document):
            continue
        try:
            root = parse_xhtml_or_html(read_archive_entry(archive, document))
        except (KeyError, ValueError, etree.LxmlError):
            continue
        base = posixpath.dirname(document)
        found = [find_archive_entry_by_normalized_path(archive, resolve_epub_href(base, link)) for link in _links(root)]
        new = [name for name in dict.fromkeys(found) if name and name not in seen]
        seen.update(new)
        if new:
            yield new


def _links(root: etree._Element) -> Iterable[str]:
    for element in root.iter():
        if not isinstance(element.tag, str):
            continue
        tag = etree.QName(element).localname.lower() if element.tag.startswith("{") else element.tag.lower()
        if tag == "img" and element.get("src"):
            yield element.get("src")
        elif tag == "image":
            link = element.get("{http://www.w3.org/1999/xlink}href") or element.get("href") or element.get("xlink:href")
            if link:
                yield link


def _picture_suffix(data: IO[bytes]) -> str | None:
    try:
        with Image.open(data) as picture:
            return _SUFFIXES.get(picture.format or "") if min(picture.size) >= MIN_PICTURE_PX else None
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


def _write_copy(source: Path, target: Path, new: Mapping[str, bytes]) -> None:
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(target, "w") as copy:
        for info in original.infolist():
            entry = zipfile.ZipInfo(info.filename, info.date_time)
            entry.compress_type = info.compress_type
            entry.external_attr = info.external_attr
            entry.create_system = info.create_system
            entry.comment = info.comment
            copy.writestr(entry, new.get(info.filename) or original.read(info))
        copy.comment = original.comment


def _verify_copy(source: Path, target: Path, new: Mapping[str, bytes]) -> None:
    with zipfile.ZipFile(source) as original, zipfile.ZipFile(target) as copy:
        if [info.filename for info in original.infolist()] != [info.filename for info in copy.infolist()]:
            raise ComicFolderError("Exported book lost some of its files")
        for before, after in zip(original.infolist(), copy.infolist(), strict=True):
            if copy.read(after) != (new.get(before.filename) or original.read(before)):
                raise ComicFolderError(f"Exported file was not written correctly: {before.filename}")


def _digest(path: Path) -> str:
    try:
        with long_path(path).open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()
    except OSError as exc:
        raise ComicFolderError(f"Cannot read {path}: {exc.strerror or exc}") from exc
