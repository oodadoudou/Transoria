from __future__ import annotations

import hashlib
import re
import struct
import subprocess
import sys
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageCms, ImageOps, ImageStat, JpegImagePlugin, PngImagePlugin

import transoria.formats.comic_folder as module

from transoria.formats.comic_books import find_books
from transoria.formats.comic_folder import (
    ComicFolderError,
    export_comic_folder,
    load_page,
    open_comic_folder,
    strip_layout,
)
from transoria.utils.paths import long_path


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tree(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): _digest(p) for p in root.rglob("*") if p.is_file()}


def _page(color: tuple[int, int, int], size: tuple[int, int] = (40, 60)) -> Image.Image:
    image = Image.new("RGB", size, color)
    for x in range(0, size[0], 3):
        image.putpixel((x, x % size[1]), (255 - color[0], 10, 200))
    return image


@pytest.fixture
def comic(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    ch1 = root / "008 - Ch.8"
    ch2 = root / "008.5 - Ch.8.5"
    ch10 = root / "010 - Ch.10"
    for folder in (ch1, ch2, ch10):
        folder.mkdir(parents=True)
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    exif = Image.Exif()
    exif[0x010F] = "scanner"
    _page((200, 30, 30)).save(ch1 / "2.webp", quality=80, icc_profile=srgb, exif=exif.tobytes())
    _page((30, 200, 30)).save(ch1 / "10.webp", lossless=True)
    _page((30, 30, 200)).save(ch1 / "1.jpg", quality=70)
    _page((90, 90, 90), (44, 60)).save(ch2 / "0001.png")
    _page((10, 10, 10), (80, 60)).save(ch2 / "0002.png")
    rotated = Image.Exif()
    rotated[0x0112] = 6
    _page((120, 60, 0), (60, 40)).save(ch10 / "0001.jpg", exif=rotated.tobytes())
    frames = [_page((0, 0, 0), (10, 10)), _page((255, 255, 255), (10, 10))]
    frames[0].save(ch10 / "anim.webp", save_all=True, append_images=frames[1:])
    (root / "info.json").write_text('{"title": "t"}', encoding="utf-8")
    (ch1 / "notes.txt").write_bytes(b"\xff\xfe raw")
    return root


def test_open_orders_chapters_and_pages_naturally(comic: Path) -> None:
    folder = open_comic_folder(comic)

    assert [c.relative_dir for c in folder.chapters] == ["008 - Ch.8", "008.5 - Ch.8.5", "010 - Ch.10"]
    assert [p.relative_path.split("/")[-1] for p in folder.chapters[0].pages] == ["1.jpg", "2.webp", "10.webp"]
    assert set(folder.other_files) == {"info.json", "008 - Ch.8/notes.txt", "010 - Ch.10/anim.webp"}
    lossless = {p.relative_path.split("/")[-1]: p.lossless for p in folder.chapters[0].pages}
    assert lossless == {"1.jpg": False, "2.webp": False, "10.webp": True}


def test_rotated_page_reports_upright_size(comic: Path) -> None:
    folder = open_comic_folder(comic)
    page = folder.page("010 - Ch.10/0001.jpg")

    assert (page.width, page.height, page.orientation) == (40, 60, 6)
    assert load_page(folder, page).size == (40, 60)


def test_strip_layout_centres_close_widths_and_flags_far_ones(comic: Path) -> None:
    chapter = open_comic_folder(comic).chapters[1]

    slots = strip_layout(chapter)

    assert [(s.x, s.y, s.joins_previous) for s in slots] == [(18, 0, False), (0, 60, False)]


def test_strip_layout_joins_pages_within_tolerance(comic: Path) -> None:
    chapter = open_comic_folder(comic).chapters[0]

    slots = strip_layout(chapter)

    assert [(s.x, s.y, s.joins_previous) for s in slots] == [(0, 0, False), (0, 60, True), (0, 120, True)]


def test_export_without_edits_is_byte_identical(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)

    out = export_comic_folder(folder, {}, tmp_path / "out")

    assert _tree(out) == _tree(comic)


def test_export_changes_only_the_edited_page_and_keeps_its_encoding(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    target = "008 - Ch.8/2.webp"
    edited = load_page(folder, folder.page(target))
    edited.paste((255, 255, 255), (5, 5, 20, 20))

    out = export_comic_folder(folder, {target: edited}, tmp_path / "out")

    before, after = _tree(comic), _tree(out)
    assert {k for k in before if before[k] != after[k]} == {target}
    with Image.open(comic / target) as src, Image.open(out / target) as dst:
        assert (dst.format, dst.mode, dst.size) == (src.format, src.mode, src.size)
        assert dst.info["icc_profile"] == src.info["icc_profile"]
        assert dst.getexif()[0x010F] == "scanner"
        assert min(dst.getpixel((10, 10))) > 230
    assert open_comic_folder(out).page(target).lossless is False


def test_export_keeps_jpeg_tables_and_lossless_webp(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    jpeg, webp = "008 - Ch.8/1.jpg", "008 - Ch.8/10.webp"
    edits = {jpeg: load_page(folder, folder.page(jpeg)), webp: load_page(folder, folder.page(webp))}

    out = export_comic_folder(folder, edits, tmp_path / "out")

    with Image.open(comic / jpeg) as src, Image.open(out / jpeg) as dst:
        assert dst.quantization == src.quantization
    with Image.open(comic / webp) as src, Image.open(out / webp) as dst:
        assert src.tobytes() == dst.tobytes()
    assert open_comic_folder(out).page(webp).lossless is True


def test_export_writes_rotated_page_back_in_stored_orientation(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    target = "010 - Ch.10/0001.jpg"
    upright = load_page(folder, folder.page(target))
    upright.paste((255, 255, 255), (0, 0, 40, 10))

    out = export_comic_folder(folder, {target: upright}, tmp_path / "out")

    with Image.open(out / target) as dst:
        assert dst.size == (60, 40)
        assert dst.getexif()[0x0112] == 6
    reread = load_page(open_comic_folder(out), open_comic_folder(out).page(target))
    assert min(reread.getpixel((20, 5))) > 230


def test_wrong_size_edit_is_rejected_without_leaving_files(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)

    with pytest.raises(ComicFolderError, match="expected 40x60"):
        export_comic_folder(folder, {"008 - Ch.8/1.jpg": Image.new("RGB", (41, 60))}, tmp_path / "out")

    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]


def test_source_changed_after_open_fails_and_cleans_up(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    (comic / "info.json").write_text("changed", encoding="utf-8")

    with pytest.raises(ComicFolderError, match="Source file changed"):
        export_comic_folder(folder, {}, tmp_path / "out")

    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]


@pytest.mark.parametrize("where", ["existing", "inside", "same"])
def test_export_never_writes_over_or_into_the_source(comic: Path, tmp_path: Path, where: str) -> None:
    folder = open_comic_folder(comic)
    before = _tree(comic)
    destination = {
        "existing": tmp_path / "taken",
        "inside": comic / "out",
        "same": comic,
    }[where]
    if where == "existing":
        destination.mkdir()

    with pytest.raises(ComicFolderError):
        export_comic_folder(folder, {}, destination)

    assert _tree(comic) == before


def test_unknown_page_and_empty_folder_are_rejected(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    with pytest.raises(ComicFolderError, match="Not a page"):
        export_comic_folder(folder, {"info.json": Image.new("RGB", (1, 1))}, tmp_path / "out")
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "readme.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ComicFolderError, match="No comic pages"):
        open_comic_folder(empty)


@pytest.mark.parametrize("cut", [-30, 8])
def test_corrupt_image_names_the_file(tmp_path: Path, cut: int) -> None:
    root = tmp_path / "bad"
    root.mkdir()
    buffer = BytesIO()
    _page((1, 2, 3)).save(buffer, format="PNG")
    (root / "0001.png").write_bytes(buffer.getvalue()[:cut])

    with pytest.raises(ComicFolderError, match="0001.png"):
        folder = open_comic_folder(root)
        load_page(folder, folder.chapters[-1].pages[0])


def _raw_png(path: Path, depth: int, colour_type: int, row: bytes) -> None:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\0" + row for _ in range(4))
    header = struct.pack(">IIBBBBB", 4, 4, depth, colour_type, 0, 0, 0)
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def _read_only_page(path: Path) -> None:
    rgb = _page((1, 2, 3), (16, 16))
    name = path.name
    if name == "deep16.png":
        _raw_png(path, depth=16, colour_type=2, row=b"\x12\x34" * 3 * 4)
    elif name == "grey4.png":
        _raw_png(path, depth=4, colour_type=0, row=b"\x12\x34")
    elif name == "interlaced.png":
        rgb.save(path)
        data = bytearray(path.read_bytes())
        data[28] = 1
        data[29:33] = zlib.crc32(data[12:29]).to_bytes(4, "big")
        path.write_bytes(data)
    elif name == "palette.png":
        rgb.convert("P").save(path)
    elif name == "colour_key.png":
        rgb.save(path, transparency=(1, 2, 3))
    elif name == "unsafe_chunk.png":
        rgb.save(path)
        _insert_png_chunk(path, b"prIV", b"x")
    elif name == "cmyk.jpg":
        Image.new("CMYK", (16, 16)).save(path)
    elif name == "rgb_coded.jpg":
        rgb.save(path, keep_rgb=True)
    elif name == "multi_picture.jpg":
        rgb.save(path)
        _insert_jpeg_segment(path, 0xE2, b"MPF\0" + bytes(8))
    elif name == "simple_with_exif.webp":
        rgb.save(path)
        body = path.read_bytes()[12:] + b"EXIF" + (4).to_bytes(4, "little") + b"meta"
        path.write_bytes(b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body)
    elif name == "arithmetic.jpg":
        rgb.save(path)
        path.write_bytes(path.read_bytes().replace(b"\xff\xc0", b"\xff\xc9", 1))
    elif name == "one_frame.webp":
        rgb.save(path)
        frame = bytes(6) + b"\x0f\0\0\x0f\0\0" + bytes(4) + path.read_bytes()[12:]
        body = b"".join(
            kind + len(data).to_bytes(4, "little") + data
            for kind, data in [
                (b"VP8X", b"\x02\0\0\0\x0f\0\0\x0f\0\0"), (b"ANIM", bytes(6)), (b"ANMF", frame),
            ]
        )
        path.write_bytes(b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body)
    else:
        rgb.save(path)


@pytest.mark.parametrize(
    "name",
    [
        "deep16.png", "grey4.png", "interlaced.png", "palette.png", "colour_key.png", "unsafe_chunk.png",
        "cmyk.jpg", "rgb_coded.jpg", "multi_picture.jpg", "arithmetic.jpg",
        "one_frame.webp", "simple_with_exif.webp",
        "page.bmp", "page.tif", "page.avif",
    ],
)
def test_pages_that_cannot_be_rewritten_safely_are_read_only(tmp_path: Path, name: str) -> None:
    root = tmp_path / "src"
    root.mkdir()
    path = root / name
    _read_only_page(path)
    folder = open_comic_folder(root)
    page = folder.page(name)

    assert page.editable is False
    with pytest.raises(ComicFolderError, match="cannot be rewritten safely"):
        export_comic_folder(folder, {name: Image.new("RGB", (page.width, page.height))}, tmp_path / "out")
    assert export_comic_folder(folder, {}, tmp_path / "copy").joinpath(name).read_bytes() == path.read_bytes()


def test_changed_edited_page_is_detected(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    target = "008.5 - Ch.8.5/0001.png"
    edit = load_page(folder, folder.page(target))
    _page((0, 0, 0), (44, 60)).save(comic / target, dpi=(99, 99))

    with pytest.raises(ComicFolderError, match="Source file changed"):
        export_comic_folder(folder, {target: edit}, tmp_path / "out")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]


@pytest.mark.parametrize("change", ["added", "deleted", "new_folder"])
def test_files_added_or_removed_after_open_are_detected(comic: Path, tmp_path: Path, change: str) -> None:
    folder = open_comic_folder(comic)
    if change == "added":
        _page((1, 1, 1)).save(comic / "008 - Ch.8" / "11.png")
    elif change == "deleted":
        (comic / "info.json").unlink()
    else:
        (comic / "extra").mkdir()

    with pytest.raises(ComicFolderError, match="added or removed"):
        export_comic_folder(folder, {}, tmp_path / "out")


def test_empty_folders_are_kept_and_hidden_files_are_ignored(comic: Path, tmp_path: Path) -> None:
    (comic / "covers").mkdir()
    (comic / ".DS_Store").write_bytes(b"finder")
    (comic / "008 - Ch.8" / "._1.jpg").write_bytes(b"\0\5\x16\7" + b"\0" * 40)
    folder = open_comic_folder(comic)
    (comic / ".DS_Store").write_bytes(b"finder rewrote this")

    out = export_comic_folder(folder, {}, tmp_path / "out")

    assert (out / "covers").is_dir()
    assert not (out / ".DS_Store").exists()
    assert not (out / "008 - Ch.8" / "._1.jpg").exists()


def test_destination_inside_source_is_found_through_a_case_variant(comic: Path, tmp_path: Path) -> None:
    variant = tmp_path / "SOURCE"
    if not variant.exists():
        pytest.skip("case-sensitive file system")
    folder = open_comic_folder(comic)

    with pytest.raises(ComicFolderError, match="outside the source"):
        export_comic_folder(folder, {}, variant / "out")
    assert not (comic / "out").exists()


def test_failure_while_writing_cleans_up_staging(comic: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import transoria.formats.comic_folder as module

    folder = open_comic_folder(comic)
    target = "008 - Ch.8/1.jpg"

    real = Path.write_bytes

    def full_disk(self: Path, data: bytes) -> int:
        if self.name == "10.webp":
            raise OSError(28, "No space left on device")
        return real(self, data)

    monkeypatch.setattr(Path, "write_bytes", full_disk)
    with pytest.raises(ComicFolderError, match="No space left"):
        export_comic_folder(folder, {target: load_page(folder, folder.page(target))}, tmp_path / "out")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]


def test_edited_image_metadata_does_not_leak_into_the_page(comic: Path, tmp_path: Path) -> None:
    folder = open_comic_folder(comic)
    target = "008.5 - Ch.8.5/0001.png"
    edit = load_page(folder, folder.page(target))
    rotated = Image.Exif()
    rotated[0x0112] = 6
    edit.info["exif"] = rotated.tobytes()
    edit.info["icc_profile"] = b"not ours"

    out = export_comic_folder(folder, {target: edit}, tmp_path / "out")

    with Image.open(out / target) as page:
        assert "icc_profile" not in page.info
        assert page.getexif().get(0x0112) is None


def test_jpeg_and_png_metadata_survive_an_edit(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    exif = Image.Exif()
    exif[0x010F] = "scanner"
    _page((9, 9, 9), (32, 32)).save(
        root / "a.jpg", dpi=(300, 300), subsampling=0, progressive=True, icc_profile=srgb,
        exif=exif.tobytes(), comment=b"c", xmp=b"<x:xmpmeta>a</x:xmpmeta>",
    )
    info = PngImagePlugin.PngInfo()
    info.add(b"gAMA", (100000).to_bytes(4, "big"))
    info.add_text("Author", "scan")
    _page((9, 9, 9), (32, 32)).save(root / "b.png", dpi=(150, 150), icc_profile=srgb, pnginfo=info)
    folder = open_comic_folder(root)
    edits = {name: load_page(folder, folder.page(name)) for name in ("a.jpg", "b.png")}

    out = export_comic_folder(folder, edits, tmp_path / "out")

    with Image.open(root / "a.jpg") as src, Image.open(out / "a.jpg") as dst:
        assert JpegImagePlugin.get_sampling(dst) == JpegImagePlugin.get_sampling(src) == 0
        for key in ("dpi", "progressive", "icc_profile", "comment", "xmp"):
            assert dst.info.get(key) == src.info.get(key), key
        assert dst.getexif()[0x010F] == "scanner"
    with Image.open(root / "b.png") as src, Image.open(out / "b.png") as dst:
        dst.load()
        src.load()
        for key in ("dpi", "icc_profile", "gamma"):
            assert dst.info.get(key) == src.info.get(key), key
        assert dst.text == src.text


def test_lossless_webp_keeps_colour_under_transparent_pixels(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    Image.new("RGBA", (8, 8), (200, 10, 10, 0)).save(root / "a.webp", lossless=True, exact=True)
    folder = open_comic_folder(root)

    out = export_comic_folder(folder, {"a.webp": load_page(folder, folder.page("a.webp"))}, tmp_path / "out")

    with Image.open(out / "a.webp") as page:
        assert page.getpixel((0, 0)) == (200, 10, 10, 0)


def test_odd_names_sort_without_errors(tmp_path: Path) -> None:
    root = tmp_path / "src"
    (root / "①").mkdir(parents=True)
    for name in ("1.jpg", "1.5.jpg", "2.jpg"):
        _page((1, 1, 1), (4, 4)).save(root / name)
    _page((1, 1, 1), (4, 4)).save(root / "①" / "1.jpg")

    folder = open_comic_folder(root)

    assert [p.relative_path for p in folder.chapters[0].pages] == ["1.jpg", "1.5.jpg", "2.jpg"]
    assert [c.relative_dir for c in folder.chapters] == ["", "①"]


def _insert_png_chunk(path: Path, kind: bytes, body: bytes) -> None:
    data = path.read_bytes()
    chunk = len(body).to_bytes(4, "big") + kind + body + zlib.crc32(kind + body).to_bytes(4, "big")
    path.write_bytes(data[:33] + chunk + data[33:])


@contextmanager
def _denied(folder: Path, right: str) -> Iterator[None]:
    """`right` is what Windows takes away; elsewhere the folder cannot be read or written at all."""
    if sys.platform != "win32":
        folder.chmod(0o500 if right == "AD" else 0)
        try:
            yield
        finally:
            folder.chmod(0o755)
        return
    subprocess.run(["icacls", str(folder), "/deny", f"*S-1-1-0:({right})"], check=True, capture_output=True)
    try:
        yield
    finally:
        subprocess.run(["icacls", str(folder), "/remove:d", "*S-1-1-0"], check=True, capture_output=True)


def test_unreadable_sub_folder_fails_instead_of_exporting_it_empty(comic: Path) -> None:
    locked = comic / "008.5 - Ch.8.5"
    with _denied(locked, "RD"), pytest.raises(ComicFolderError, match="Cannot read folder"):
        open_comic_folder(comic)


def test_chapter_folders_with_dots_sort_naturally(tmp_path: Path) -> None:
    root = tmp_path / "src"
    names = ["Vol.10", "Ch.10", "Ch.2", "Ch.1.5", "Vol.2", "Ch.1"]
    for name in names:
        (root / name).mkdir(parents=True)
        _page((1, 1, 1), (4, 4)).save(root / name / "1.png")

    folder = open_comic_folder(root)

    assert [c.relative_dir for c in folder.chapters] == ["Ch.1", "Ch.1.5", "Ch.2", "Ch.10", "Vol.2", "Vol.10"]


def test_opaque_edit_of_a_transparent_webp_page_exports(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    Image.new("RGBA", (8, 8), (9, 9, 9, 0)).save(root / "a.webp", quality=90)
    folder = open_comic_folder(root)

    out = export_comic_folder(folder, {"a.webp": Image.new("RGBA", (8, 8), (9, 9, 9, 255))}, tmp_path / "out")

    assert (out / "a.webp").exists()


def test_rgb_edit_keeps_the_page_transparency(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(root / "a.png")
    folder = open_comic_folder(root)

    out = export_comic_folder(folder, {"a.png": Image.new("RGB", (4, 4), (255, 0, 0))}, tmp_path / "out")

    with Image.open(out / "a.png") as page:
        assert page.getpixel((0, 0)) == (255, 0, 0, 0)


@pytest.mark.parametrize("error", [SyntaxError, struct.error, TypeError])
def test_broken_exif_does_not_hide_the_picture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type) -> None:
    root = tmp_path / "src"
    root.mkdir()
    _page((1, 2, 3), (8, 8)).save(root / "a.jpg")

    def broken(_self: Image.Image) -> Image.Exif:
        raise error("bad EXIF")

    monkeypatch.setattr(Image.Image, "getexif", broken)
    folder = open_comic_folder(root)

    assert load_page(folder, folder.page("a.jpg")).size == (8, 8)


@pytest.mark.parametrize("orientation", [2, 3, 4, 5, 6, 7, 8])
def test_every_orientation_round_trips(tmp_path: Path, orientation: int) -> None:
    root = tmp_path / "src"
    root.mkdir()
    stored = Image.new("RGB", (6, 4), (0, 0, 0))
    stored.paste((255, 255, 255), (0, 0, 2, 1))
    exif = Image.Exif()
    exif[0x0112] = orientation
    stored.save(root / "a.png", exif=exif.tobytes())
    folder = open_comic_folder(root)
    upright = load_page(folder, folder.page("a.png"))
    with Image.open(root / "a.png") as src:
        expected = ImageOps.exif_transpose(src)
    assert (upright.size, upright.tobytes()) == (expected.size, expected.tobytes())
    assert upright.size == (folder.page("a.png").width, folder.page("a.png").height)

    out = export_comic_folder(folder, {"a.png": upright}, tmp_path / "out")

    with Image.open(root / "a.png") as src, Image.open(out / "a.png") as dst:
        assert dst.tobytes() == src.tobytes()


def test_lossy_webp_edit_stays_close_to_the_source(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    image = Image.new("RGB", (64, 64))
    for x in range(64):
        for y in range(64):
            image.putpixel((x, y), (x * 4, y * 4, (x + y) * 2))
    image.save(root / "a.webp", quality=95)
    folder = open_comic_folder(root)
    edit = load_page(folder, folder.page("a.webp"))

    out = export_comic_folder(folder, {"a.webp": edit}, tmp_path / "out")

    with Image.open(out / "a.webp") as page:
        assert max(ImageStat.Stat(ImageChops.difference(page.convert("RGB"), edit)).mean) < 1.5


def _junction(link: Path, target: Path) -> None:
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def test_books_are_found_once_beside_a_link_to_the_folder_above(tmp_path: Path) -> None:
    root = tmp_path / "shelf"
    (root / "one").mkdir(parents=True)
    Image.new("RGB", (32, 32)).save(root / "one" / "1.png")
    link = _junction if sys.platform == "win32" else Path.symlink_to
    link(root / "one" / "back", root)

    assert [(book.id, book.pages) for book in find_books(root, [root], tmp_path / "cache")] == [("one", 1)]


def test_symlink_inside_the_folder_is_refused(comic: Path, tmp_path: Path) -> None:
    if sys.platform == "win32":
        _junction(comic / "linked", comic / "008.5 - Ch.8.5")
    else:
        (comic / "linked.png").symlink_to(comic / "008.5 - Ch.8.5" / "0001.png")

    with pytest.raises(ComicFolderError, match=r"Links are not supported inside a comic folder: linked(\.png)?$"):
        open_comic_folder(comic)


def test_copy_damaged_on_disk_is_caught_before_delivery(
    comic: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = open_comic_folder(comic)
    real = Path.write_bytes

    def short_write(self: Path, data: bytes) -> int:
        return real(self, data[:-1] if self.name == "info.json" else data)

    monkeypatch.setattr(Path, "write_bytes", short_write)
    with pytest.raises(ComicFolderError, match="not written correctly"):
        export_comic_folder(folder, {}, tmp_path / "out")
    assert sorted(p.name for p in tmp_path.iterdir()) == ["source"]


def test_destination_created_during_export_is_not_replaced(
    comic: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = open_comic_folder(comic)
    destination = tmp_path / "out"
    real_verify = module._verify

    def verify_then_race(*args: object) -> None:
        real_verify(*args)
        destination.mkdir()
        (destination / "theirs.txt").write_text("keep", encoding="utf-8")

    monkeypatch.setattr(module, "_verify", verify_then_race)
    with pytest.raises(ComicFolderError, match="already exists"):
        export_comic_folder(folder, {}, destination)
    assert [p.name for p in destination.iterdir()] == ["theirs.txt"]


def test_jpeg_with_unusual_chroma_layout_is_read_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "src"
    root.mkdir()
    _page((1, 2, 3), (8, 8)).save(root / "a.jpg")
    monkeypatch.setattr(JpegImagePlugin, "get_sampling", lambda _image: -1)

    assert open_comic_folder(root).page("a.jpg").editable is False


def test_empty_destination_created_just_before_the_move_is_not_replaced(
    comic: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = open_comic_folder(comic)
    destination = tmp_path / "out"
    real_move = module._move_into_new_folder

    def race(staging: Path, target: Path) -> None:
        target.mkdir()
        real_move(staging, target)

    monkeypatch.setattr(module, "_move_into_new_folder", race)
    with pytest.raises(ComicFolderError, match="already exists"):
        export_comic_folder(folder, {}, destination)
    assert list(destination.iterdir()) == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["out", "source"]


def _insert_jpeg_segment(path: Path, marker: int, body: bytes) -> None:
    data = path.read_bytes()
    segment = bytes([0xFF, marker]) + (len(body) + 2).to_bytes(2, "big") + body
    path.write_bytes(data[:2] + segment + data[2:])


def _export_repainted(root: Path, name: str, out: Path) -> tuple[bytes, bytes]:
    folder = open_comic_folder(root)
    page = folder.page(name)
    assert page.editable
    edit = Image.new("RGB", (page.width, page.height), (250, 250, 250))
    export_comic_folder(folder, {name: edit}, out)
    with Image.open(out / name) as written:
        assert min(written.convert("RGB").getpixel((3, 3))) > 240
    return (root / name).read_bytes(), (out / name).read_bytes()


def test_edited_png_keeps_every_chunk_but_the_picture(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    path = root / "a.png"
    _page((5, 5, 5), (16, 16)).save(path)
    for kind, body in [
        (b"zTXt", b"k\0\0" + zlib.compress(b"v")), (b"iTXt", b"k\0\0\0\0\0v"), (b"tEXt", b"a\0b"), (b"tEXt", b"a\0c"),
        (b"bKGD", bytes(6)), (b"pHYs", b"\0\0\0\2\0\0\0\1\0"), (b"sBIT", b"\5\6\5"), (b"gAMA", b"\0\1\x86\xa0"),
        (b"prIv", b"private"),
    ]:
        _insert_png_chunk(path, kind, body)
    data = path.read_bytes()
    late = b"tIME" + b"\x07\xe4\1\1\0\0\0"
    path.write_bytes(data[:-12] + b"\0\0\0\7" + late + zlib.crc32(late).to_bytes(4, "big") + data[-12:])

    before, after = _export_repainted(root, "a.png", tmp_path / "out")

    def others(raw: bytes) -> list[bytes]:
        return [chunk.raw for chunk in module._png_chunks(raw)[0] if chunk.kind != b"IDAT"]

    assert others(before) == others(after)
    assert before != after


@pytest.mark.parametrize("progressive", [False, True])
def test_edited_jpeg_keeps_every_metadata_segment(tmp_path: Path, progressive: bool) -> None:
    root = tmp_path / "src"
    root.mkdir()
    path = root / "a.jpg"
    _page((5, 5, 5), (32, 32)).save(path, quality=80, progressive=progressive, restart_marker_blocks=1)
    for marker, body in [
        (0xFE, b"first"), (0xFE, b"second"), (0xE1, b"http://ns.adobe.com/xmp/extension/\0rest"), (0xE2, b"FPXR\0x"),
        (0xE0, b"JFXX\0\x10thumb"), (0xED, b"Photoshop 3.0\0x"), (0xEE, b"Adobe\0\x64\0\0\0\0\1"), (0xE9, b"private"),
    ]:
        _insert_jpeg_segment(path, marker, body)

    before, after = _export_repainted(root, "a.jpg", tmp_path / "out")

    def metadata(raw: bytes) -> list[bytes]:
        return [c.raw for c in module._jpeg_segments(raw)[0] if 0xE0 <= c.kind[0] <= 0xEF or c.kind[0] == 0xFE]

    assert len(metadata(before)) == 9
    assert metadata(before) == metadata(after)


@pytest.mark.parametrize("lossless", [False, True])
def test_edited_webp_keeps_every_chunk_but_the_picture(tmp_path: Path, lossless: bool) -> None:
    root = tmp_path / "src"
    root.mkdir()
    path = root / "a.webp"
    exif = Image.Exif()
    exif[0x010F] = "scanner"
    _page((9, 9, 9), (16, 16)).save(
        path, quality=90, lossless=lossless, exif=exif.tobytes(), xmp=b"<x/>", icc_profile=b"profile!"
    )
    body = path.read_bytes()[12:] + b"XMP\0" + (5).to_bytes(4, "little") + b"meta!\0"
    path.write_bytes(b"RIFF" + (len(body) + 4).to_bytes(4, "little") + b"WEBP" + body)

    before, after = _export_repainted(root, "a.webp", tmp_path / "out")

    def others(raw: bytes) -> list[bytes]:
        return [chunk.raw for chunk in module._riff_chunks(raw)[0] if chunk.kind not in {b"VP8 ", b"VP8L"}]

    assert [raw[:4] for raw in others(before)] == [b"VP8X", b"ICCP", b"EXIF", b"XMP ", b"XMP\0"]
    assert others(before) == others(after)


@pytest.mark.parametrize("name", ["a.png", "a.jpg", "a.webp"])
def test_wrong_picture_from_the_encoder_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    root = tmp_path / "src"
    root.mkdir()
    _page((240, 240, 240), (400, 400)).save(root / name)
    folder = open_comic_folder(root)
    edit = load_page(folder, folder.page(name))
    real = module._encode_picture

    def damaged(stored: Image.Image, *args: object) -> bytes:
        broken = stored.copy()
        broken.paste((0, 0, 0), (0, 0, 24, 24))
        return real(broken, *args)

    monkeypatch.setattr(module, "_encode_picture", damaged)
    with pytest.raises(ComicFolderError, match=f"{name}.*does not match the edit"):
        export_comic_folder(folder, {name: edit}, tmp_path / "out")
    assert [p.name for p in tmp_path.iterdir()] == ["src"]


@pytest.mark.parametrize("name, quality", [("a.jpg", 50), ("a.jpg", 90), ("a.webp", 80)])
@pytest.mark.parametrize("kind", ["grain", "lines"])
def test_busy_artwork_is_not_mistaken_for_a_broken_picture(tmp_path: Path, name: str, quality: int, kind: str) -> None:
    root = tmp_path / "src"
    root.mkdir()
    if kind == "grain":
        art = Image.merge("RGB", [Image.effect_noise((160, 160), 40) for _ in range(3)])
    else:
        art = Image.new("RGB", (160, 160), "white")
        for x in range(0, 160, 4):
            art.paste([(255, 0, 0), (0, 0, 255), (0, 160, 0)][x // 4 % 3], (x, 0, x + 2, 160))
    art.save(root / name, quality=quality)
    folder = open_comic_folder(root)

    assert (export_comic_folder(folder, {name: art}, tmp_path / "out") / name).exists()


def test_page_damaged_on_disk_is_caught_before_delivery(
    comic: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = open_comic_folder(comic)
    target = "008 - Ch.8/1.jpg"
    edit = load_page(folder, folder.page(target))
    real = Path.write_bytes
    monkeypatch.setattr(Path, "write_bytes", lambda self, data: real(self, data[:-1] if self.name == "1.jpg" else data))

    with pytest.raises(ComicFolderError, match="not written correctly"):
        export_comic_folder(folder, {target: edit}, tmp_path / "out")


def test_failed_move_leaves_nothing_behind(comic: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = open_comic_folder(comic)
    real = module.os.rename
    calls: list[object] = []

    def flaky(source: Path, target: Path) -> None:
        calls.append(source)
        if len(calls) == 2:
            raise OSError(5, "Input/output error")
        real(source, target)

    monkeypatch.setattr(module.os, "rename", flaky)
    with pytest.raises(ComicFolderError, match="Input/output error"):
        export_comic_folder(folder, {}, tmp_path / "out")
    assert [p.name for p in tmp_path.iterdir()] == ["source"]


def test_unwritable_destination_names_the_destination(comic: Path, tmp_path: Path) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    destination = locked / "out"
    with _denied(locked, "AD"), pytest.raises(ComicFolderError, match=re.escape(str(destination))):
        export_comic_folder(open_comic_folder(comic), {}, destination)


def test_lossy_webp_edit_keeps_partial_transparency(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    image = Image.new("RGBA", (32, 32), (9, 9, 9, 255))
    image.paste((9, 9, 9, 0), (0, 0, 16, 32))
    image.save(root / "a.webp", quality=90)
    folder = open_comic_folder(root)

    out = export_comic_folder(folder, {"a.webp": Image.new("RGB", (32, 32), (250, 250, 250))}, tmp_path / "out")

    assert module._riff_chunks((out / "a.webp").read_bytes())[0][0].body[0] & 0x10
    with Image.open(out / "a.webp") as page:
        assert page.mode == "RGBA"
        assert [page.getpixel((x, 5))[3] for x in (2, 29)] == [0, 255]


def test_overlong_destination_name_is_a_plain_error(comic: Path, tmp_path: Path) -> None:
    said = "Cannot write the export to" if sys.platform == "win32" else "File name too long"
    with pytest.raises(ComicFolderError, match=said):
        export_comic_folder(open_comic_folder(comic), {}, tmp_path / ("n" * 300))


def test_damaged_transparency_from_the_encoder_is_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "src"
    root.mkdir()
    Image.new("RGBA", (32, 32), (9, 9, 9, 128)).save(root / "a.webp", quality=90)
    folder = open_comic_folder(root)
    edit = load_page(folder, folder.page("a.webp"))
    real = module._encode_picture

    def opaque(stored: Image.Image, *args: object) -> bytes:
        broken = stored.copy()
        broken.putalpha(255)
        return real(broken, *args)

    monkeypatch.setattr(module, "_encode_picture", opaque)
    with pytest.raises(ComicFolderError, match="does not match the edit"):
        export_comic_folder(folder, {"a.webp": edit}, tmp_path / "out")


@pytest.mark.parametrize("name", ["a.png", "a.jpg", "a.webp", "b.webp", "a.jfif"])
@pytest.mark.parametrize("tail", [b"\n", bytes(16), b"\xff\xd9", b"\xff\xff\xff"])
def test_bytes_after_the_picture_are_kept(tmp_path: Path, name: str, tail: bytes) -> None:
    root = tmp_path / "src"
    root.mkdir()
    options = {"icc_profile": b"profile!"} if name == "b.webp" else {}
    _page((9, 9, 9), (16, 16)).save(root / name, **options)
    size = (root / name).stat().st_size
    (root / name).write_bytes((root / name).read_bytes() + tail)

    before, after = _export_repainted(root, name, tmp_path / "out")

    assert before[size:] == tail
    assert after.endswith(tail)
    assert not after[: -len(tail)].endswith(tail) or tail == b"\xff\xd9"


def test_apple_layout_hint_is_dropped_with_the_picture_it_describes(tmp_path: Path) -> None:
    root = tmp_path / "src"
    root.mkdir()
    _page((9, 9, 9), (16, 16)).save(root / "a.png")
    _insert_png_chunk(root / "a.png", b"iDOT", bytes(28))

    _, after = _export_repainted(root, "a.png", tmp_path / "out")

    assert b"iDOT" not in {chunk.kind for chunk in module._png_chunks(after)[0]}


@pytest.mark.parametrize("folders", [("c" * 120,), ("c" * 120, "d" * 120)])
def test_pages_far_below_a_short_folder(tmp_path: Path, folders: tuple[str, ...]) -> None:
    root, below = tmp_path / "src", Path(*folders)
    name = "p" * 100 + ".png"
    long_path(root / below, always=True).mkdir(parents=True)
    Image.new("RGB", (32, 32), (9, 9, 9)).save(long_path(root / below, always=True) / name)
    assert len(str(root / below / name)) > 260

    folder = open_comic_folder(root)
    relative = (below / name).as_posix()
    assert folder.root == root
    assert load_page(folder, folder.page(relative)).size == (32, 32)
    assert [(book.id, book.pages) for book in find_books(root, [root], tmp_path / "cache")] == [(below.as_posix(), 1)]

    out = export_comic_folder(folder, {relative: Image.new("RGB", (32, 32), (250, 250, 250))}, tmp_path / "out")
    assert out == tmp_path / "out"
    with Image.open(long_path(out, always=True) / below / name) as page:
        assert page.getpixel((5, 5)) == (250, 250, 250)
    assert not list(tmp_path.glob(".cmx-*"))
