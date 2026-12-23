"""Jobs with several books: which there are, which are worked on, and how far each one is."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from PIL import Image

from transoria.domain import Language, filename_tag
from transoria.formats.comic_books import (
    BOOK_SUFFIXES,
    FOLDER,
    Book,
    book_kind,
    error_code,
    export_book,
    find_books,
    free_name,
    is_unpacked,
    kept_pages,
    open_book,
)
from transoria.formats.comic_folder import IMAGE_SUFFIXES, ComicFolder, ComicFolderError, NoComicPages
from transoria.runtime.task_record import TaskRecord
from transoria.utils.paths import long_path
from transoria.workflows.comic.project import ComicProject
from transoria.workflows.comic.render import RenderedPages


LIBRARY = "library"
PICTURES = "pictures"
# No folder can be called that.
PICTURES_ID = ":pictures"
_STAGING = re.compile(r"\.cmx-[0-9a-f]{8}(\.pdf|\.epub)?")
_ABANDONED_SECONDS = 24 * 3600
_UNPACKING = threading.Lock()


@dataclass(frozen=True)
class Opened:
    """What a person picked: one comic (`books` is empty), or several that are worked on together."""

    source: Path
    title: str
    kind: str
    books: tuple[Book, ...] = ()


def look_through(paths: Sequence[Path], directory: Path, skipped: Path) -> Opened:
    pictures = [path for path in paths if long_path(path).is_file() and path.suffix.lower() in IMAGE_SUFFIXES]
    others = [path for path in paths if path not in pictures]
    root = Path(os.path.commonpath([path.parent for path in paths])) if len(paths) > 1 else paths[0]
    if len(paths) == 1 and long_path(paths[0]).is_file():
        root = paths[0].parent
    if pictures:
        _copy(pictures, directory / PICTURES)
    if not others:
        return Opened(pictures[0], pictures[0].stem, PICTURES)
    books = find_books(root, others, skipped)
    if pictures:
        books = (*books, Book(PICTURES_ID, PICTURES, len(pictures)))
    if not books:
        raise NoComicPages(f"No comic pages found in: {root}")
    if len(books) > 1:
        return Opened(root, root.name if len(paths) == 1 else paths[0].stem, LIBRARY, books)
    (book,) = books
    is_whole = book.kind == FOLDER and len(paths) == 1
    source = paths[0] if is_whole else root / book.id
    return Opened(source, source.name if book.kind == FOLDER else source.stem, book.kind)


def can_open(path: Path) -> bool:
    return path.is_absolute() and bool(book_kind(path) if long_path(path).is_dir() else _has_known_ending(path))


def _has_known_ending(path: Path) -> bool:
    return long_path(path).is_file() and path.suffix.lower() in {*BOOK_SUFFIXES, *IMAGE_SUFFIXES}


def _copy(pictures: Sequence[Path], target: Path) -> None:
    target.mkdir(parents=True)
    for number, path in enumerate(pictures, 1):
        name = path.name if not long_path(target / path.name).exists() else f"{path.stem} {number}{path.suffix}"
        shutil.copyfile(long_path(path), long_path(target / name))


def title_of(book: Book, record: TaskRecord) -> str:
    return str(record.metadata.get("title", "")) if book.id in ("", PICTURES_ID) else book.id


def books_of(record: TaskRecord) -> tuple[Book, ...]:
    return tuple(Book(**book) for book in record.metadata.get("books", []))


def chosen_of(record: TaskRecord) -> tuple[str, ...]:
    return tuple(record.metadata.get("chosen", []))


def skipped_of(record: TaskRecord) -> dict[str, str]:
    """Pages that stay as they are: `off` ones are still listed, `removed` ones are not."""
    return dict(record.metadata.get("skipped", {}))


def with_errors(books: Sequence[Book], errors: Mapping[str, str]) -> list[dict[str, object]]:
    return [asdict(replace(book, error=errors.get(book.id, book.error))) for book in books]


def unpack_dir(task_dir: Path, book_id: str) -> Path:
    return task_dir / "books" / hashlib.sha256(book_id.encode()).hexdigest()[:16]


def prepare_books(
    record: TaskRecord,
    project: ComicProject,
    task_dir: Path,
    should_stop: Callable[[], bool],
    report: Callable[[str, int, int], None],
) -> dict[str, str] | None:
    """Unpack what was chosen and is not in the project yet; answers with what could not be opened, None when stopped."""
    errors: dict[str, str] = {}
    source = Path(str(record.metadata["source"]))
    new = [book for book in books_of(record) if is_missing(book, record, project)]
    for index, book in enumerate(new):
        if should_stop():
            return None
        report("open", index, len(new))
        try:
            folder = look_into(book, source, task_dir)
        except ComicFolderError as error:
            errors[book.id] = error_code(error)
            continue
        ComicProject.add_book(project.directory, book.id, folder)
    return errors


def is_missing(book: Book, record: TaskRecord, project: ComicProject) -> bool:
    known = book.id in project.books or book.id in project.broken
    return book.id in chosen_of(record) and not known and not book.error


def look_into(book: Book, source: Path, task_dir: Path) -> ComicFolder:
    if book.kind == PICTURES:
        return open_book(FOLDER, task_dir / PICTURES, task_dir, is_flat=True)
    directory = unpack_dir(task_dir, book.id)
    with _UNPACKING:
        if not is_unpacked(book.kind, directory):
            # Left behind by a run that was cut short.
            shutil.rmtree(directory, ignore_errors=True)
        try:
            return open_book(book.kind, source / book.id, directory, is_flat=True)
        except ComicFolderError:
            shutil.rmtree(directory, ignore_errors=True)
            raise


def kept_in(book: Book, task_dir: Path) -> tuple[int, ...]:
    return kept_pages(book.kind, unpack_dir(task_dir, book.id))


class _InBook(Mapping[str, Image.Image]):
    """The finished pages under the names they have inside their own book."""

    def __init__(self, pages: RenderedPages, book_id: str) -> None:
        self._pages = pages
        self._start = f"{book_id}/" if book_id else ""

    def __getitem__(self, relative: str) -> Image.Image:
        return self._pages[self._start + relative]

    def __contains__(self, relative: object) -> bool:
        return f"{self._start}{relative}" in self._pages

    def __iter__(self) -> Iterator[str]:
        return (path.removeprefix(self._start) for path in self._pages)

    def __len__(self) -> int:
        return len(self._pages)


def export_tag(language: Language) -> str:
    """Unlike the `-zh` of a novel, so that the two can be told apart."""
    return f"[{filename_tag(language)}]"


def export_one(
    project: ComicProject, book: Book, title: str, task_dir: Path, target_dir: Path, suffix: str, font: Path
) -> Path:
    """`title` is where the book is inside the comic, so the export is laid out like the original."""
    canvases = [canvas for canvas in project.canvases if project.book_of(canvas.id) == book.id]
    pages = _InBook(RenderedPages(project, font, canvases), book.id)
    parent = target_dir / Path(title).parent
    long_path(parent).mkdir(parents=True, exist_ok=True)
    drop_abandoned_exports(parent)
    kind = FOLDER if book.kind == PICTURES else book.kind
    target = free_name(parent, Path(title).name, suffix, kind)
    return export_book(kind, unpack_dir(task_dir, book.id), project.books[book.id], pages, target)


def export_pictures(folder: ComicFolder, pages: Mapping[str, Image.Image], parent: Path, first: Path, suffix: str) -> Path:
    """Loose pictures: a single one comes back as a picture, several in a folder."""
    names = [page.relative_path for chapter in folder.chapters for page in chapter.pages]
    target = free_name(parent, first.stem, suffix, FOLDER)
    if len(names) > 1:
        return export_book(FOLDER, parent, folder, pages, target)
    single = free_name(parent, first.name, suffix, PICTURES)
    export_book(FOLDER, parent, folder, pages, target)
    try:
        os.rename(long_path(target / names[0]), long_path(single))
    finally:
        shutil.rmtree(long_path(target, always=True))
    return single


def drop_abandoned_exports(parent: Path) -> None:
    """Half-written exports of an app that was closed meanwhile."""
    for path in long_path(parent, always=True).iterdir():
        try:
            if not _STAGING.fullmatch(path.name) or time.time() - path.stat().st_mtime < _ABANDONED_SECONDS:
                continue
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        except OSError:
            continue
