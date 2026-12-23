from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import struct
import sys
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, JpegImagePlugin

from transoria.utils.paths import long_path


IMAGE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".jfif", ".webp", ".bmp", ".tif", ".tiff", ".avif"})
STRIP_WIDTH_TOLERANCE_PX = 8
STRIP_MIN_RATIO = 1.7
LOSSY_WEBP_QUALITY = 95
CHECK_BLOCK_PX = 8
MAX_BLOCK_LUMA_DIFFERENCE = 32

# An edited page keeps every byte of its source file except the picture data,
# so metadata never has to be listed. Encodings that cannot be spliced that way
# stay readable but refuse edits.
_PNG_COLOUR_TYPES = {0: "L", 2: "RGB", 4: "LA", 6: "RGBA"}
_PNG_EDITABLE_CHUNKS = {
    b"IHDR", b"IDAT", b"IEND", b"iCCP", b"sRGB", b"gAMA", b"cHRM", b"sBIT", b"cICP",
    b"pHYs", b"bKGD", b"tEXt", b"zTXt", b"iTXt", b"tIME", b"eXIf",
    b"iDOT",  # Offsets into the picture data; dropped when that data is replaced.
}
_JPEG_BASELINE_FRAMES = {0xC0, 0xC1, 0xC2}
_JPEG_MARKER = re.compile(rb"\xff[^\x00\xd0-\xd7\xff]")
_WEBP_IMAGE_CHUNKS = {b"VP8 ", b"VP8L", b"ALPH"}
_WEBP_ANIMATION_CHUNKS = {b"ANIM", b"ANMF"}
_WEBP_ALPHA_FLAG = 0x10
_MULTI_FRAME_FORMATS = {"GIF", "PNG", "WEBP", "TIFF", "AVIF"}
_READ_ERRORS = (OSError, ValueError, SyntaxError, EOFError, struct.error, Image.DecompressionBombError)
_EXIF_ORIENTATION_TAG = 0x0112
_TO_STORED = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_90,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_270,
}
_TO_UPRIGHT = {**_TO_STORED, 6: Image.Transpose.ROTATE_270, 8: Image.Transpose.ROTATE_90}


class ComicFolderError(ValueError):
    code = "unusable"


class NoComicPages(ComicFolderError):
    code = "no_pages"


@dataclass(frozen=True)
class ComicPage:
    relative_path: str
    width: int
    height: int
    format: str
    mode: str
    orientation: int
    lossless: bool
    editable: bool
    sha256: str


@dataclass(frozen=True)
class ComicChapter:
    relative_dir: str
    pages: tuple[ComicPage, ...]


@dataclass(frozen=True)
class ComicFolder:
    root: Path
    chapters: tuple[ComicChapter, ...]
    other_files: Mapping[str, str]
    directories: frozenset[str]
    # Where pages are that are not below `root`.
    files: Mapping[str, Path] = field(default_factory=dict)
    # Without the folders inside it and without other books.
    is_flat: bool = False

    def page(self, relative_path: str) -> ComicPage:
        for chapter in self.chapters:
            for page in chapter.pages:
                if page.relative_path == relative_path:
                    return page
        raise ComicFolderError(f"Not a page of this comic: {relative_path}")


@dataclass(frozen=True)
class StripSlot:
    page: ComicPage
    x: int
    y: int
    joins_previous: bool


@dataclass(frozen=True)
class _Chunk:
    kind: bytes
    body: bytes
    raw: bytes


def open_comic_folder(root: Path, *, is_flat: bool = False) -> ComicFolder:
    disk = long_path(root, always=True)
    if not disk.is_dir():
        raise ComicFolderError(f"Comic folder does not exist: {root}")
    files, directories = _scan(root, is_flat)
    pages_by_dir: dict[str, list[ComicPage]] = {}
    other_files: dict[str, str] = {}
    for relative in files:
        path = disk / relative
        page = _read_page(path, relative) if path.suffix.lower() in IMAGE_SUFFIXES else None
        if page is None:
            other_files[relative] = hashlib.sha256(_read_bytes(path, relative)).hexdigest()
            continue
        parent = Path(relative).parent.as_posix()
        pages_by_dir.setdefault("" if parent == "." else parent, []).append(page)
    if not pages_by_dir:
        raise NoComicPages(f"No comic pages found in: {root}")
    chapters = tuple(
        ComicChapter(relative_dir=directory, pages=tuple(pages))
        for directory, pages in sorted(pages_by_dir.items(), key=lambda item: natural_path_key(item[0]))
    )
    return ComicFolder(root, chapters, other_files, directories, is_flat=is_flat)


def strip_layout(chapter: ComicChapter) -> tuple[StripSlot, ...]:
    widest = max(page.width for page in chapter.pages)
    slots: list[StripSlot] = []
    y = 0
    previous: ComicPage | None = None
    for page in chapter.pages:
        joins = previous is not None and abs(page.width - previous.width) <= STRIP_WIDTH_TOLERANCE_PX
        slots.append(StripSlot(page=page, x=(widest - page.width) // 2, y=y, joins_previous=joins))
        y += page.height
        previous = page
    return tuple(slots)


def load_page(folder: ComicFolder, page: ComicPage) -> Image.Image:
    try:
        path = folder.files.get(page.relative_path) or folder.root / page.relative_path
        with Image.open(long_path(path)) as image:
            image.load()
            return image.transpose(_TO_UPRIGHT[page.orientation]) if page.orientation != 1 else image.copy()
    except _READ_ERRORS as exc:
        raise ComicFolderError(f"Cannot read image {page.relative_path}: {exc}") from exc


def export_comic_folder(
    folder: ComicFolder,
    replacements: Mapping[str, Image.Image],
    destination: Path,
) -> Path:
    _check_destination(folder.root, destination)
    pages = {page.relative_path: page for chapter in folder.chapters for page in chapter.pages}
    _check_replacements(pages, replacements)
    expected = {**folder.other_files, **{rel: page.sha256 for rel, page in pages.items()}}
    current_files, current_dirs = _scan(folder.root, folder.is_flat)
    if set(current_files) != set(expected) or current_dirs != folder.directories:
        raise ComicFolderError("Files were added or removed in the comic folder since it was opened")
    source = long_path(folder.root, always=True)
    staging = long_path(destination.parent, always=True) / f".cmx-{uuid.uuid4().hex[:8]}"
    try:
        staging.mkdir()
        for directory in folder.directories:
            (staging / directory).mkdir(parents=True, exist_ok=True)
        delivered = dict(expected)
        for relative, digest in expected.items():
            data = _read_unchanged(source / relative, relative, digest)
            if relative in replacements:
                data = _edited_bytes(data, pages[relative], replacements[relative])
                delivered[relative] = hashlib.sha256(data).hexdigest()
            (staging / relative).write_bytes(data)
        _verify(staging, delivered)
        _move_into_new_folder(staging, staging.parent / destination.name)
    except OSError as exc:
        raise ComicFolderError(f"Cannot write the export to {destination}: {exc.strerror or exc}") from exc
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return destination


def _check_replacements(pages: Mapping[str, ComicPage], replacements: Mapping[str, Image.Image]) -> None:
    for relative in replacements:
        page = pages.get(relative)
        if page is None:
            raise ComicFolderError(f"Not a page of this comic: {relative}")
        if not page.editable:
            raise ComicFolderError(f"Page {relative} ({page.format} {page.mode}) cannot be rewritten safely")


def _move_into_new_folder(staging: Path, destination: Path) -> None:
    # mkdir is the only exclusive claim; a rename would replace an empty folder created meanwhile.
    try:
        destination.mkdir()
    except FileExistsError as exc:
        raise ComicFolderError(f"Export destination already exists: {destination}") from exc
    try:
        for entry in list(staging.iterdir()):
            os.rename(entry, destination / entry.name)
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def _scan(root: Path, is_flat: bool) -> tuple[list[str], frozenset[str]]:
    def fail(error: OSError) -> None:
        raise ComicFolderError(f"Cannot read folder {error.filename}: {error.strerror}") from error

    root = long_path(root, always=True)
    files: list[str] = []
    directories: set[str] = set()
    for current, dirnames, filenames in os.walk(root, onerror=fail):
        base = Path(current)
        dirnames[:] = [name for name in dirnames if not name.startswith(".")]
        visible = [name for name in filenames if not name.startswith(".")]
        if is_flat:
            dirnames.clear()
            visible = [name for name in visible if Path(name).suffix.lower() in IMAGE_SUFFIXES]
        for name in (*dirnames, *visible):
            if is_link(base / name):
                raise ComicFolderError(f"Links are not supported inside a comic folder: {(base / name).relative_to(root)}")
        directories.update((base / name).relative_to(root).as_posix() for name in dirnames)
        files.extend((base / name).relative_to(root).as_posix() for name in visible)
    return sorted(files, key=_file_key), frozenset(directories)


def is_link(path: Path) -> bool:
    # A Windows junction is no symlink, but os.walk follows it just the same.
    return path.is_symlink() or (
        sys.platform == "win32" and path.lstat().st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    )


def _read_bytes(path: Path, relative: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise ComicFolderError(f"Cannot read {relative}: {exc}") from exc


def _read_unchanged(path: Path, relative: str, digest: str) -> bytes:
    data = _read_bytes(path, relative)
    if hashlib.sha256(data).hexdigest() != digest:
        raise ComicFolderError(f"Source file changed since it was opened: {relative}")
    return data


def _read_page(path: Path, relative: str) -> ComicPage | None:
    data = _read_bytes(path, relative)
    try:
        with Image.open(BytesIO(data)) as image:
            image_format = image.format or ""
            if image_format in _MULTI_FRAME_FORMATS and getattr(image, "n_frames", 1) > 1:
                return None
            orientation = _orientation(data, image)
            width, height = image.size
            if orientation in (5, 6, 7, 8):
                width, height = height, width
            return ComicPage(
                relative_path=relative,
                width=width,
                height=height,
                format=image_format,
                mode=image.mode,
                orientation=orientation,
                lossless=_is_lossless(data, image_format),
                editable=_is_editable(data, image),
                sha256=hashlib.sha256(data).hexdigest(),
            )
    except _READ_ERRORS as exc:
        raise ComicFolderError(f"Cannot read image {relative}: {exc}") from exc


def _orientation(data: bytes, image: Image.Image) -> int:
    if image.format == "TIFF":
        return 1
    try:
        if image.format == "PNG":
            # Pillow decodes the whole picture to look for a late eXIf chunk.
            exif = Image.Exif()
            exif.load(next((chunk.body for chunk in _png_chunks(data, strict=False)[0] if chunk.kind == b"eXIf"), b""))
        else:
            exif = image.getexif()
        value = exif.get(_EXIF_ORIENTATION_TAG, 1)
    except Exception:  # Pillow raises almost anything on a malformed EXIF block; the picture is still usable.
        return 1
    return value if value in _TO_STORED else 1


def _is_lossless(data: bytes, image_format: str) -> bool:
    if image_format != "WEBP":
        return image_format in {"PNG", "BMP", "TIFF"}
    return any(chunk.kind == b"VP8L" for chunk in _riff_chunks(data, strict=False)[0])


def _is_editable(data: bytes, image: Image.Image) -> bool:
    try:
        if image.format == "PNG":
            return _png_is_editable(data, image.mode)
        if image.format == "JPEG":
            return _jpeg_is_editable(data, image)
        if image.format == "WEBP":
            kinds = [chunk.kind for chunk in _riff_chunks(data)[0]]
            if kinds[0] != b"VP8X" and len(kinds) > 1:
                return False
            return image.mode in {"RGB", "RGBA"} and not _WEBP_ANIMATION_CHUNKS & set(kinds)
    except ComicFolderError:
        return False
    return False


def _png_is_editable(data: bytes, mode: str) -> bool:
    chunks, _ = _png_chunks(data)
    header = chunks[0].body
    if header[8] != 8 or _PNG_COLOUR_TYPES.get(header[9]) != mode or header[12] != 0:
        return False
    # An unknown chunk may depend on the picture unless its name marks it safe to copy,
    # and a tRNS colour key would turn edits painted in that colour transparent.
    return all(chunk.kind in _PNG_EDITABLE_CHUNKS or chunk.kind[3:4].islower() for chunk in chunks)


def _jpeg_is_editable(data: bytes, image: Image.Image) -> bool:
    segments, _, _ = _jpeg_segments(data)
    frames = [chunk for chunk in segments if 0xC0 <= chunk.kind[0] <= 0xCF and chunk.kind[0] not in (0xC4, 0xC8, 0xCC)]
    if len(frames) != 1 or frames[0].kind[0] not in _JPEG_BASELINE_FRAMES or frames[0].body[0] != 8:
        return False
    if any(chunk.kind == b"\xe2" and chunk.body.startswith(b"MPF\0") for chunk in segments):
        return False
    if image.mode == "L":
        return True
    return (
        image.mode == "RGB"
        and image.info.get("adobe_transform", 1) == 1
        and JpegImagePlugin.get_sampling(image) != -1
    )


def _png_chunks(data: bytes, strict: bool = True) -> tuple[list[_Chunk], bytes]:
    """Chunks up to IEND, and whatever follows the picture."""
    chunks: list[_Chunk] = []
    offset = 8
    while offset < len(data) and (not chunks or chunks[-1].kind != b"IEND"):
        size = int.from_bytes(data[offset : offset + 4], "big")
        raw = data[offset : offset + 12 + size]
        if len(raw) != 12 + size:
            break
        chunks.append(_Chunk(kind=raw[4:8], body=raw[8 : 8 + size], raw=raw))
        offset += len(raw)
    if strict and (not chunks or chunks[0].kind != b"IHDR" or chunks[-1].kind != b"IEND"):
        raise ComicFolderError("PNG has an unusual structure")
    return chunks, data[offset:]


def _jpeg_segments(data: bytes) -> tuple[list[_Chunk], int, int]:
    """Segments before the first scan, the offset of that scan, and the end of the picture."""
    segments: list[_Chunk] = []
    offset, scan = 2, 0
    while True:
        if data[offset : offset + 1] != b"\xff" or offset + 2 > len(data):
            raise ComicFolderError("JPEG has an unusual structure")
        marker = data[offset + 1]
        if marker == 0xFF:
            offset += 1
            continue
        if marker == 0xD9 and scan:
            return segments, scan, offset + 2
        size = int.from_bytes(data[offset + 2 : offset + 4], "big")
        raw = data[offset : offset + 2 + size]
        if size < 2 or len(raw) != 2 + size:
            raise ComicFolderError("JPEG has an unusual structure")
        if marker == 0xDA:
            scan = scan or offset
            following = _JPEG_MARKER.search(data, offset + len(raw))
            if following is None:
                raise ComicFolderError("JPEG has an unusual structure")
            offset = following.start()
            continue
        if not scan:
            segments.append(_Chunk(kind=bytes([marker]), body=raw[4:], raw=raw))
        offset += len(raw)


def _riff_chunks(data: bytes, strict: bool = True) -> tuple[list[_Chunk], bytes]:
    """Chunks inside the declared size, and whatever follows the picture."""
    chunks: list[_Chunk] = []
    offset, end = 12, 8 + int.from_bytes(data[4:8], "little")
    while offset < end:
        size = int.from_bytes(data[offset + 4 : offset + 8], "little")
        raw = data[offset : offset + 8 + size + (size & 1)]
        if len(raw) != 8 + size + (size & 1):
            break
        chunks.append(_Chunk(kind=raw[:4], body=raw[8 : 8 + size], raw=raw))
        offset += len(raw)
    if strict and (offset != end or not chunks):
        raise ComicFolderError("WebP has an unusual structure")
    return chunks, data[end:]


def _edited_bytes(source: bytes, page: ComicPage, edited: Image.Image) -> bytes:
    if edited.size != (page.width, page.height):
        raise ComicFolderError(
            f"Edited page {page.relative_path} is {edited.size[0]}x{edited.size[1]}, "
            f"expected {page.width}x{page.height}"
        )
    try:
        with Image.open(BytesIO(source)) as original:
            original.load()
            stored = edited.transpose(_TO_STORED[page.orientation]) if page.orientation != 1 else edited.copy()
            stored = _match_mode(stored, original)
            stored.info = {}
            encoded = _encode_picture(stored, original, page)
        splice = {"PNG": _splice_png, "JPEG": _splice_jpeg, "WEBP": _splice_webp}[page.format]
        data = splice(source, encoded)
        _check_picture(data, stored, page)
    except _READ_ERRORS as exc:
        raise ComicFolderError(f"Cannot write page {page.relative_path}: {exc}") from exc
    return data


def _match_mode(image: Image.Image, original: Image.Image) -> Image.Image:
    if "A" in original.getbands() and "A" not in image.getbands():
        image = image.convert(original.mode)
        image.putalpha(original.getchannel("A"))
        return image
    return image if image.mode == original.mode else image.convert(original.mode)


def _encode_picture(stored: Image.Image, original: Image.Image, page: ComicPage) -> bytes:
    options: dict[str, object] = {}
    if page.format == "JPEG":
        options = {"qtables": original.quantization, "progressive": bool(original.info.get("progressive"))}
        if original.mode == "RGB":
            options["subsampling"] = JpegImagePlugin.get_sampling(original)
    elif page.format == "WEBP":
        quality = 100 if page.lossless else LOSSY_WEBP_QUALITY
        options = {"lossless": page.lossless, "quality": quality, "exact": True}
    buffer = BytesIO()
    stored.save(buffer, format=page.format, **options)
    return buffer.getvalue()


def _splice_png(source: bytes, encoded: bytes) -> bytes:
    (chunks, tail), (fresh, _) = _png_chunks(source), _png_chunks(encoded)
    if chunks[0].body != fresh[0].body:
        raise ComicFolderError("PNG header would change")
    first = next(index for index, chunk in enumerate(chunks) if chunk.kind == b"IDAT")
    before = [chunk.raw for chunk in chunks[:first] if chunk.kind != b"iDOT"]
    picture = [chunk.raw for chunk in fresh if chunk.kind == b"IDAT"]
    after = [chunk.raw for chunk in chunks[first:] if chunk.kind != b"IDAT"]
    return source[:8] + b"".join((*before, *picture, *after, tail))


def _splice_jpeg(source: bytes, encoded: bytes) -> bytes:
    def is_metadata(chunk: _Chunk) -> bool:
        return 0xE0 <= chunk.kind[0] <= 0xEF or chunk.kind[0] == 0xFE

    original, _, end = _jpeg_segments(source)
    metadata = [chunk.raw for chunk in original if is_metadata(chunk)]
    segments, scan, _ = _jpeg_segments(encoded)
    tables = [chunk.raw for chunk in segments if not is_metadata(chunk)]
    return b"\xff\xd8" + b"".join((*metadata, *tables)) + encoded[scan:] + source[end:]


def _splice_webp(source: bytes, encoded: bytes) -> bytes:
    (chunks, tail), (fresh, _) = _riff_chunks(source), _riff_chunks(encoded)
    if chunks[0].kind != b"VP8X":
        return encoded + tail
    picture = b"".join(chunk.raw for chunk in fresh if chunk.kind in _WEBP_IMAGE_CHUNKS)
    has_alpha = any(
        chunk.kind == b"ALPH" or (chunk.kind == b"VP8L" and int.from_bytes(chunk.body[1:5], "little") >> 28 & 1)
        for chunk in fresh
    )
    flags = chunks[0].body[0] & ~_WEBP_ALPHA_FLAG | (_WEBP_ALPHA_FLAG if has_alpha else 0)
    header = chunks[0].raw[:8] + bytes([flags]) + chunks[0].raw[9:]
    first = next(index for index, chunk in enumerate(chunks) if chunk.kind in _WEBP_IMAGE_CHUNKS)
    before = b"".join(chunk.raw for chunk in chunks[1:first])
    after = b"".join(chunk.raw for chunk in chunks[first:] if chunk.kind not in _WEBP_IMAGE_CHUNKS)
    body = b"WEBP" + header + before + picture + after
    return b"RIFF" + len(body).to_bytes(4, "little") + body + tail


def _check_picture(data: bytes, stored: Image.Image, page: ComicPage) -> None:
    with Image.open(BytesIO(data)) as written:
        written.load()
        actual = written.convert(stored.mode)
    if page.lossless:
        if actual.tobytes() != stored.tobytes():
            raise ComicFolderError("the saved picture does not match the edit")
        return
    bands = [(actual.convert("L"), stored.convert("L"))]
    if "A" in stored.getbands():
        bands.append((actual.getchannel("A"), stored.getchannel("A")))
    for pair in bands:
        blocks = [band.reduce(CHECK_BLOCK_PX) for band in pair]
        if ImageChops.difference(*blocks).getextrema()[1] > MAX_BLOCK_LUMA_DIFFERENCE:
            raise ComicFolderError("the saved picture does not match the edit")


def _verify(staging: Path, delivered: Mapping[str, str]) -> None:
    for relative, digest in delivered.items():
        if hashlib.sha256((staging / relative).read_bytes()).hexdigest() != digest:
            raise ComicFolderError(f"Exported file was not written correctly: {relative}")


def _check_destination(root: Path, destination: Path) -> None:
    parent = long_path(destination.parent)
    try:
        if os.path.lexists(long_path(destination)):
            raise ComicFolderError(f"Export destination already exists: {destination}")
        if not parent.is_dir():
            raise ComicFolderError(f"Export parent folder does not exist: {parent}")
        if any(os.path.samefile(ancestor, long_path(root)) for ancestor in (parent, *parent.resolve().parents)):
            raise ComicFolderError("Export destination must be outside the source folder")
    except OSError as exc:
        raise ComicFolderError(f"Cannot use export destination {destination}: {exc.strerror or exc}") from exc


def _natural_key(text: str) -> tuple[tuple[int, int | str], ...]:
    return tuple(
        (0, int(part)) if part.isdecimal() else (1, part.casefold())
        for part in re.split(r"(\d+)", text)
        if part
    )


def natural_path_key(relative: str) -> tuple[object, ...]:
    return tuple(_natural_key(part) for part in Path(relative).parts if part != ".")


def _file_key(relative: str) -> tuple[object, ...]:
    path = Path(relative)
    return (*natural_path_key(path.parent.as_posix()), _natural_key(path.stem), ((1, path.suffix.casefold()),))
