from __future__ import annotations

import hashlib
import json
import logging
import math
import struct
import tempfile
import uuid
import zlib
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image
from pypdf import PageObject, PdfReader, PdfWriter, apply_configuration, get_configuration
from pypdf.errors import DependencyError, PyPdfError
from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject, NameObject, NullObject, StreamObject

from transoria.formats.comic_folder import (
    STRIP_MIN_RATIO,
    ComicFolder,
    ComicFolderError,
    NoComicPages,
    export_comic_folder,
    open_comic_folder,
)
from transoria.formats.pdf_pictures import (
    Group,
    PageContent,
    PlacedPicture,
    MAX_LEFT_OUT,
    UnusablePicture,
    area,
    join_pieces,
    read_page_content,
    read_picture,
    separate,
    write_jpeg,
    write_picture,
)
from transoria.runtime.cache import atomic_write_text
from transoria.utils.paths import long_path


logger = logging.getLogger(__name__)

MANIFEST = "pdf.json"
PAGES = "pages"
PIECES = "pieces"
CHAPTER = "0001"
MIN_PICTURE_PX = 200
MAX_JOINED_PX = 60_000_000
# A page scanned in colour at 600 dpi takes about 105 MB unpacked.
MAX_STREAM_BYTES = 400_000_000
INHERITED = ("/Resources", "/MediaBox", "/CropBox", "/Rotate")
_ORIENTATION_TAG = 0x0112
_EXIF = b"Exif\0\0"
_TO_UPRIGHT = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}
# What pypdf raises on files that break the format; anything goes wrong in them.
_BROKEN = (
    PyPdfError, OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, AssertionError,
    NotImplementedError, RecursionError, zlib.error, struct.error, Image.DecompressionBombError,
)  # fmt: skip


class ProtectedPdf(ComicFolderError):
    code = "protected"


@dataclass(frozen=True)
class ComicPdf:
    """The pictures of a PDF laid out as a comic folder, and where each one came from."""

    pdf: Path
    sha256: str
    pages: Path
    pieces: Path
    # page of the folder -> number of its picture in the PDF
    whole: Mapping[str, int]
    # page of the folder -> its pieces: file, x, y, number of the picture in the PDF
    joined: Mapping[str, list[tuple[str, int, int, int]]]
    # pages of the PDF with something that cannot be translated
    kept: tuple[int, ...]


def unpack_comic_pdf(pdf: Path, directory: Path) -> ComicPdf:
    pages, pieces = directory / PAGES, directory / PIECES
    (pages / CHAPTER).mkdir(parents=True)
    pieces.mkdir()
    digest = _digest(pdf)
    whole: dict[str, int] = {}
    joined: dict[str, list[tuple[str, int, int, int]]] = {}
    kept: list[int] = []
    with _readable(pdf), _roomy(), _opened(pdf) as reader:
        numbers: dict[int, int] = {}
        for number, page in enumerate(reader.pages, 1):
            content = _content(page)
            for picture in content.pictures:
                numbers.setdefault(picture.key, len(numbers))
            taken = {*whole.values(), *(piece[3] for found in joined.values() for piece in found)}
            groups, is_kept = _usable_groups(content, {key for key, known in numbers.items() if known in taken})
            for place, group in enumerate(groups, 1):
                name = f"{CHAPTER}/{number:04}" + (f"-{place}" if len(groups) > 1 else "")
                try:
                    if len(group.pieces) == 1:
                        picture = group.pieces[0].picture
                        whole[_save_whole(pages, name, picture)] = numbers[picture.key]
                    else:
                        joined[f"{name}.png"] = _save_joined(pages, pieces, name, group, numbers)
                except UnusablePicture:
                    is_kept = True
            if is_kept:
                kept.append(number)
    if not whole and not joined:
        raise NoComicPages(f"No comic pages found in: {pdf}")
    manifest = {"pdf": str(pdf), "sha256": digest, "whole": whole, "joined": joined, "kept": kept}
    atomic_write_text(directory / MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=1))
    return ComicPdf(pdf, digest, pages, pieces, whole, joined, tuple(kept))


def look_at_pdf(pdf: Path) -> tuple[int, bool]:
    """How many pages it has, and whether most are long strips."""
    with _readable(pdf), _opened(pdf) as reader:
        sizes = [(float(page.mediabox.width), float(page.mediabox.height)) for page in reader.pages]
    tall = sum(height > STRIP_MIN_RATIO * width for width, height in sizes)
    return len(sizes), tall * 2 > len(sizes)


def load_comic_pdf(directory: Path) -> ComicPdf | None:
    try:
        data = json.loads((directory / MANIFEST).read_text(encoding="utf-8"))
        joined = {name: [tuple(piece) for piece in found] for name, found in data["joined"].items()}
        return ComicPdf(
            Path(data["pdf"]),
            data["sha256"],
            directory / PAGES,
            directory / PIECES,
            data["whole"],
            joined,
            tuple(data["kept"]),
        )
    except FileNotFoundError:
        return None
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ComicFolderError(f"The list of pictures is damaged: {directory / MANIFEST}") from exc


def export_comic_pdf(
    book: ComicPdf, folder: ComicFolder, replacements: Mapping[str, Image.Image], destination: Path
) -> Path:
    """The same PDF with only the edited pictures changed."""
    target = long_path(destination)
    if target.exists():
        raise ComicFolderError(f"Export destination already exists: {destination}")
    if not target.parent.is_dir():
        raise ComicFolderError(f"Export parent folder does not exist: {destination.parent}")
    if _digest(book.pdf) != book.sha256:
        raise ComicFolderError(f"The book changed since it was opened: {book.pdf}")
    staging = target.with_name(f".cmx-{uuid.uuid4().hex[:8]}.pdf")
    try:
        with tempfile.TemporaryDirectory() as space, _readable(book.pdf), _roomy():
            edited = _edited_files(book, folder, replacements, Path(space).resolve())
            written = _write_copy(book.pdf, staging, edited)
            _verify_copy(book.pdf, staging, written)
        target.open("xb").close()  # Claims the name; a rename alone would replace a file made meanwhile.
        staging.replace(target)
    except OSError as exc:
        raise ComicFolderError(f"Cannot write the export to {destination}: {exc.strerror or exc}") from exc
    finally:
        staging.unlink(missing_ok=True)
    return destination


@contextmanager
def _opened(pdf: Path) -> Iterator[PdfReader]:
    # Given a path, pypdf first loads the whole file into memory.
    with long_path(pdf).open("rb") as file:
        try:
            reader = PdfReader(file)
            is_protected = reader.is_encrypted
        except DependencyError:  # Newer encryption needs a package the app does without.
            is_protected = True
        if is_protected:
            raise ProtectedPdf(f"This PDF is protected with a password or against changes: {pdf.name}")
        yield reader


@contextmanager
def _readable(pdf: Path) -> Iterator[None]:
    try:
        yield
    except ComicFolderError:
        raise
    except _BROKEN as exc:
        raise ComicFolderError(f"Cannot read {pdf.name}: {getattr(exc, 'strerror', None) or exc}") from exc


@contextmanager
def _roomy() -> Iterator[None]:
    wider = get_configuration().with_overwrites(
        maximum_declared_stream_length=MAX_STREAM_BYTES,
        zlib_maximum_output_length=MAX_STREAM_BYTES,
        lzw_maximum_output_length=MAX_STREAM_BYTES,
        run_length_maximum_output_length=MAX_STREAM_BYTES,
    )
    with apply_configuration(wider):
        yield


def _content(page: PageObject) -> PageContent:
    try:
        return read_page_content(page)
    except _BROKEN:
        logger.warning("A page of the PDF cannot be read and stays as it is", exc_info=True)
        return PageContent((), True, 0.0)


def _usable_groups(content: PageContent, taken: set[int]) -> tuple[list[Group], bool]:
    """What to translate on a page in reading order, and whether something on it stays as it is."""
    groups: list[Group] = []
    seen: set[int] = set(taken)
    apart = separate(content.pictures)
    stacked = [picture for picture in content.pictures if picture not in apart]
    left_out = sum(area(picture.frame) for picture in stacked)
    is_kept = content.has_other_content or any(min(picture.shown_size) >= MIN_PICTURE_PX for picture in stacked)
    for group in join_pieces(apart, MAX_JOINED_PX):
        keys = {piece.picture.key for piece in group.pieces}
        if keys <= seen:
            continue
        # Page numbers and ornaments are small; many small ones may still be a page.
        if keys & seen or min(group.width, group.height) < MIN_PICTURE_PX:
            left_out += sum(area(piece.picture.frame) for piece in group.pieces)
            continue
        groups.append(group)
        seen |= keys
    is_kept = is_kept or left_out > MAX_LEFT_OUT * content.area
    return sorted(groups, key=_reading_place), is_kept


def _reading_place(group: Group) -> tuple[float, float]:
    frames = [piece.picture.frame for piece in group.pieces]
    return min(frame[1] for frame in frames), min(frame[0] for frame in frames)


def _save_whole(folder: Path, name: str, placed: PlacedPicture) -> str:
    """The picture as an image file that shows upright; its own bytes when it is a JPEG."""
    jpeg, picture = _read(placed.stream)
    exif = Image.Exif()
    if placed.orientation != 1:
        exif[_ORIENTATION_TAG] = placed.orientation
    if jpeg:
        (folder / f"{name}.jpg").write_bytes(_with_exif(jpeg, exif.tobytes() if placed.orientation != 1 else b""))
        if _is_editable(folder, f"{name}.jpg"):
            return f"{name}.jpg"
        (folder / f"{name}.jpg").unlink()
    picture.save(folder / f"{name}.png", exif=exif)
    return f"{name}.png"


def _save_joined(
    pages: Path, pieces: Path, name: str, group: Group, numbers: Mapping[int, int]
) -> list[tuple[str, int, int, int]]:
    read = [_read(piece.picture.stream)[1] for piece in group.pieces]
    mode = "RGB" if any(picture.mode == "RGB" for picture in read) else "L"
    page = Image.new(mode, (group.width, group.height), "white")
    (pieces / name).mkdir(parents=True)
    saved: list[tuple[str, int, int, int]] = []
    for index, (piece, picture) in enumerate(zip(group.pieces, read, strict=True), 1):
        page.paste(_upright(picture, piece.picture.orientation), (piece.x, piece.y))
        file = _save_whole(pieces, f"{name}/{index:04}", piece.picture)
        saved.append((file, piece.x, piece.y, numbers[piece.picture.key]))
    page.save(pages / f"{name}.png")
    return saved


def _read(stream: StreamObject) -> tuple[bytes, Image.Image]:
    try:
        return read_picture(stream)
    except UnusablePicture:
        raise
    except _BROKEN as exc:
        raise UnusablePicture(str(exc)) from exc


def _upright(picture: Image.Image, orientation: int) -> Image.Image:
    return picture.transpose(_TO_UPRIGHT[orientation]) if orientation != 1 else picture


def _is_editable(folder: Path, name: str) -> bool:
    with tempfile.TemporaryDirectory() as space:
        (Path(space) / "page.jpg").write_bytes((folder / name).read_bytes())
        try:
            return open_comic_folder(Path(space)).page("page.jpg").editable
        except ComicFolderError:
            return False


def _with_exif(jpeg: bytes, exif: bytes) -> bytes:
    """PDF viewers ignore the turn a camera noted in the file, so only ours may stay."""
    kept, offset = [], 2
    while jpeg[offset : offset + 1] == b"\xff" and 0xE0 <= jpeg[offset + 1] <= 0xEF:
        end = offset + 2 + int.from_bytes(jpeg[offset + 2 : offset + 4], "big")
        if jpeg[offset + 1] != 0xE1 or jpeg[offset + 4 : offset + 10] != _EXIF:
            kept.append(jpeg[offset:end])
        offset = end
    body = exif if exif.startswith(_EXIF) or not exif else _EXIF + exif
    own = b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body if body else b""
    return b"".join((jpeg[:2], own, *kept, jpeg[offset:]))


def _edited_files(
    book: ComicPdf, folder: ComicFolder, replacements: Mapping[str, Image.Image], space: Path
) -> dict[int, Path]:
    if not replacements:
        return {}
    pages = export_comic_folder(folder, replacements, space / PAGES)
    edited = {book.whole[name]: pages / name for name in replacements if name in book.whole}
    changed: dict[str, Image.Image] = {}
    numbers: dict[str, int] = {}
    for name in replacements:
        if name not in book.joined:
            continue
        with Image.open(folder.root / name) as before, Image.open(pages / name) as after:
            for file, x, y, number in book.joined[name]:
                piece = _piece_size(book.pieces / file)
                box = (x, y, x + piece[0], y + piece[1])
                part = after.crop(box)
                if part.tobytes() != before.crop(box).tobytes():
                    changed[file], numbers[file] = part, number
    if changed:
        pieces = export_comic_folder(open_comic_folder(book.pieces), changed, space / PIECES)
        edited |= {numbers[file]: pieces / file for file in changed}
    return edited


def _piece_size(file: Path) -> tuple[int, int]:
    with Image.open(file) as picture:
        width, height = picture.size
        return (height, width) if picture.getexif().get(_ORIENTATION_TAG, 1) >= 5 else (width, height)


def _numbered(document: PdfReader | PdfWriter) -> list[StreamObject]:
    found: dict[int, StreamObject] = {}
    for page in document.pages:
        for picture in _content(page).pictures:
            found.setdefault(picture.key, picture.stream)
    return list(found.values())


def _put(stream: StreamObject, file: Path) -> None:
    data = file.read_bytes()
    with Image.open(BytesIO(data)) as picture:
        picture.load()
        if picture.format == "JPEG":
            write_jpeg(stream, _with_exif(data, b""), picture.mode)
        else:
            write_picture(stream, picture.copy())


def _write_copy(source: Path, target: Path, edited: Mapping[int, Path]) -> dict[int, bytes]:
    """The picture data that went into the copy, by the number of the picture."""
    with _opened(source) as reader:
        writer = PdfWriter(clone_from=reader)
        if _has_version(reader):
            writer.pdf_header = reader.pdf_header
        streams = _numbered(writer)
        for number, file in edited.items():
            _put(streams[number], file)
        writer.write(target)
        return {number: streams[number]._data for number in edited}


def _verify_copy(source: Path, target: Path, written: Mapping[int, bytes]) -> None:
    with _opened(source) as before, _opened(target) as after:
        old, new = _numbered(before), _numbered(after)
        if len(before.pages) != len(after.pages) or len(old) != len(new):
            raise ComicFolderError("Exported PDF lost some of its pages")
        if any(new[number]._data != data for number, data in written.items()):
            raise ComicFolderError("Exported picture was not written correctly")
        if _has_version(before) and before.pdf_header != after.pdf_header:
            raise ComicFolderError("Exported PDF has another version")
        _write_out_inherited(before)
        edited = {old[number].indirect_reference.idnum for number in written}
        if not _is_same(before, after, edited):
            raise ComicFolderError("Exported PDF differs from the source outside the edited pictures")


def _has_version(reader: PdfReader) -> bool:
    """Some files carry stray bytes in front, which viewers skip."""
    return reader.pdf_header.startswith("%PDF-")


def _write_out_inherited(reader: PdfReader) -> None:
    """The copy repeats on each page what the source says once for many."""
    for page in reader.pages:
        stored = page.indirect_reference.get_object()
        for key in INHERITED:
            if key in page and key not in stored:
                stored[NameObject(key)] = page.raw_get(key)


def _is_same(before: PdfReader, after: PdfReader, edited: set[int]) -> bool:
    """The pages in order and all else reachable from the catalog, whatever numbers the objects carry.

    The copy has one flat list of pages where the source may have a tree.
    """
    places = [{page.indirect_reference.idnum: n for n, page in enumerate(book.pages)} for book in (before, after)]
    pages = [[page.indirect_reference.get_object() for page in book.pages] for book in (before, after)]
    waiting = [(one, other, "/Parent") for one, other in zip(*pages, strict=True)]
    waiting.append((before.trailer["/Root"], after.trailer["/Root"], "/Pages"))
    seen: set[tuple[int, int]] = set()
    while waiting:
        a, b, ignored = waiting.pop()
        if isinstance(a, IndirectObject) and isinstance(b, IndirectObject):
            if a.idnum in places[0] or b.idnum in places[1]:
                if places[0].get(a.idnum) != places[1].get(b.idnum):
                    return False
                continue
            if (a.idnum, b.idnum) in seen or a.idnum in edited:
                continue
            seen.add((a.idnum, b.idnum))
        a, b = (item.get_object() if isinstance(item, IndirectObject) else item for item in (a, b))
        # A reference to an object that does not exist counts as null.
        a, b = (None if isinstance(item, NullObject) else item for item in (a, b))
        if isinstance(a, DictionaryObject) and isinstance(b, DictionaryObject):
            # Links may still lead to pages taken out of the book, and those name the old tree.
            ignored = "/Parent" if a.get("/Type") == "/Page" else ignored
            keys = set(a) - {"/Length", ignored}
            if keys != set(b) - {"/Length", ignored} or getattr(a, "_data", None) != getattr(b, "_data", None):
                return False
            waiting += [(a.raw_get(key), b.raw_get(key), "") for key in keys]
        elif isinstance(a, ArrayObject) and isinstance(b, ArrayObject):
            if len(a) != len(b):
                return False
            waiting += [(one, other, "") for one, other in zip(list.__iter__(a), list.__iter__(b), strict=True)]
        elif isinstance(a, float) and isinstance(b, (float, int)):
            # Written with fewer digits than some programs give.
            if not math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-5):
                return False
        elif a != b:
            return False
    return True


def _digest(path: Path) -> str:
    try:
        with long_path(path).open("rb") as file:
            return hashlib.file_digest(file, "sha256").hexdigest()
    except OSError as exc:
        raise ComicFolderError(f"Cannot read {path}: {exc.strerror or exc}") from exc
