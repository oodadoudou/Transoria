"""The books in a folder: every PDF, every EPUB and every folder with pictures is one."""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from types import ModuleType

from PIL import Image

from transoria.formats.comic_epub import (
    count_epub_pictures,
    export_comic_epub,
    load_comic_epub,
    unpack_comic_epub,
)
from transoria.formats.comic_folder import (
    IMAGE_SUFFIXES,
    STRIP_MIN_RATIO,
    ComicFolder,
    ComicFolderError,
    export_comic_folder,
    is_link,
    natural_path_key,
    open_comic_folder,
)
from transoria.utils.paths import long_path


FOLDER, EPUB, PDF = "folder", "epub", "pdf"
BOOK_SUFFIXES = {".epub": EPUB, ".pdf": PDF}


class PdfToolsMissing(ComicFolderError):
    code = "pdf_missing"


@dataclass(frozen=True)
class Book:
    """`id` is where it is inside the opened folder; its pages are named after it."""

    id: str
    kind: str
    pages: int = 0
    is_tall: bool = False
    error: str = ""


def book_kind(path: Path) -> str:
    return FOLDER if long_path(path).is_dir() else BOOK_SUFFIXES.get(path.suffix.lower(), "")


def find_books(root: Path, picked: Sequence[Path], skipped: Path) -> tuple[Book, ...]:
    """Everything under `picked`, named relative to `root`. Only counts pages, so a large folder opens quickly."""
    found: dict[str, Book] = {}
    for path in picked:
        for book in _under(path, root, skipped) if long_path(path).is_dir() else [_look_at(path, root)]:
            found.setdefault(book.id, book)
    return tuple(sorted(found.values(), key=lambda book: natural_path_key(book.id)))


def _under(folder: Path, root: Path, skipped: Path) -> Iterator[Book]:
    disk, skipped = long_path(folder, always=True), long_path(skipped, always=True)

    def fail(error: OSError) -> None:
        if error.filename == str(disk):
            raise ComicFolderError(f"Cannot read folder {error.filename}: {error.strerror}") from error

    for current, dirnames, filenames in os.walk(disk, onerror=fail):
        base = Path(current)
        dirnames[:] = [
            name for name in dirnames if not name.startswith(".") and not is_link(base / name) and base / name != skipped
        ]
        files = [base / name for name in filenames if not name.startswith(".") and not (base / name).is_symlink()]
        pictures = [path for path in files if path.suffix.lower() in IMAGE_SUFFIXES]
        if pictures:
            yield Book(_name(folder / base.relative_to(disk), root), FOLDER, len(pictures), _is_tall(pictures[0]))
        yield from (_look_at(folder / path.relative_to(disk), root) for path in files if path.suffix.lower() in BOOK_SUFFIXES)


def _look_at(path: Path, root: Path) -> Book:
    kind = book_kind(path)
    book = Book(_name(path, root), kind)
    try:
        if kind == PDF:
            pages, is_tall = _pdf_tools().look_at_pdf(path)
            return replace(book, pages=pages, is_tall=is_tall)
        return replace(book, pages=count_epub_pictures(path))
    except ComicFolderError as error:
        return replace(book, error=error_code(error))


def error_code(error: ComicFolderError) -> str:
    """A code the page has words for, or else what happened."""
    return error.code if error.code != ComicFolderError.code else str(error)


def _name(path: Path, root: Path) -> str:
    name = path.relative_to(root).as_posix()
    return "" if name == "." else name


def _is_tall(picture: Path) -> bool:
    try:
        with Image.open(picture) as image:
            return image.height > STRIP_MIN_RATIO * image.width
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def open_book(kind: str, path: Path, directory: Path, *, is_flat: bool = False) -> ComicFolder:
    """The pages of a book; those of a PDF or an EPUB are unpacked into `directory` the first time."""
    if kind == FOLDER:
        return open_comic_folder(path, is_flat=is_flat)
    tools = _pdf_tools() if kind == PDF else None
    known = tools.load_comic_pdf(directory) if tools else load_comic_epub(directory)
    if known is None:
        known = tools.unpack_comic_pdf(path, directory) if tools else unpack_comic_epub(path, directory)
    return open_comic_folder(known.pages)


def is_unpacked(kind: str, directory: Path) -> bool:
    if kind == FOLDER:
        return False
    try:
        return (_pdf_tools().load_comic_pdf(directory) if kind == PDF else load_comic_epub(directory)) is not None
    except ComicFolderError:
        return False


def kept_pages(kind: str, directory: Path) -> tuple[int, ...]:
    book = _pdf_tools().load_comic_pdf(directory) if kind == PDF else None
    return book.kept if book else ()


def export_book(
    kind: str, directory: Path, folder: ComicFolder, replacements: Mapping[str, Image.Image], destination: Path
) -> Path:
    if kind == FOLDER:
        return export_comic_folder(folder, replacements, destination)
    if kind == PDF:
        tools = _pdf_tools()
        return tools.export_comic_pdf(tools.load_comic_pdf(directory), folder, replacements, destination)
    book = load_comic_epub(directory)
    if book is None:
        raise ComicFolderError(f"The list of pictures is missing: {directory}")
    return export_comic_epub(book, folder, replacements, destination)


def join_books(root: Path, books: Mapping[str, ComicFolder]) -> ComicFolder:
    """One comic out of several books; every page is named after the book it is in."""
    files: dict[str, Path] = {}
    chapters = []
    for book_id, folder in books.items():
        for chapter in folder.chapters:
            pages = []
            for page in chapter.pages:
                name = _inside(book_id, page.relative_path)
                files[name] = folder.root / page.relative_path
                pages.append(replace(page, relative_path=name))
            chapters.append(replace(chapter, relative_dir=_inside(book_id, chapter.relative_dir), pages=tuple(pages)))
    return ComicFolder(root, tuple(chapters), {}, frozenset(), files)


def _inside(book_id: str, relative: str) -> str:
    return "/".join(part for part in (book_id, relative) if part)


def free_name(parent: Path, name: str, suffix: str, kind: str) -> Path:
    path = Path(name)
    stem, ending = (path.name, "") if kind == FOLDER else (path.stem, path.suffix)
    number = 1
    while True:
        target = parent / f"{stem}-{suffix}{f' {number}' if number > 1 else ''}{ending}"
        if not long_path(target).exists():
            return target
        number += 1


def _pdf_tools() -> ModuleType:
    """Loaded only for a PDF, so that the app still starts where its library is not installed."""
    try:
        from transoria.formats import comic_pdf  # noqa: PLC0415
    except ModuleNotFoundError as error:
        raise PdfToolsMissing(str(error)) from error
    return comic_pdf
