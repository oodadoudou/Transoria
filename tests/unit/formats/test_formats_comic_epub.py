from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from transoria.domain import Language
from transoria.formats.comic_epub import export_comic_epub, load_comic_epub, novel_passages, unpack_comic_epub
from transoria.formats.comic_folder import ComicFolderError, open_comic_folder


CONTAINER = (
    '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
    '<rootfile full-path="OPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
)


def _image(size: tuple[int, int], colour: str, kind: str = "JPEG") -> bytes:
    data = io.BytesIO()
    Image.new("RGB", size, colour).save(data, kind)
    return data.getvalue()


def _book(path: Path, body: str = "朱尹看着韩在庆。" * 100) -> Path:
    documents = {
        "cover": '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
        '<image xlink:href="img/cover.jpg"/></svg>',
        "text": f'<p>{body}<img src="img/tiny.png"/></p>',
        "comic": '<img src="img/b%20two.jpg"/><img src="img/one.png"/><img src="img/b%20two.jpg"/>'
        '<img src="img/gone.jpg"/><img src="img/broken.jpg"/><img src="https://example.test/x.jpg"/>',
    }
    items = "".join(f'<item id="{name}" href="{name}.xhtml" media-type="application/xhtml+xml"/>' for name in documents)
    spine = "".join(f'<itemref idref="{name}"/>' for name in documents)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", CONTAINER, zipfile.ZIP_DEFLATED)
        archive.writestr(
            "OPS/content.opf",
            f'<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata/><manifest>{items}</manifest>'
            f"<spine>{spine}</spine></package>",
            zipfile.ZIP_DEFLATED,
        )
        for name, content in documents.items():
            page = f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>{content}</body></html>'
            archive.writestr(f"OPS/{name}.xhtml", page, zipfile.ZIP_DEFLATED)
        archive.writestr("OPS/img/one.png", _image((300, 400), "white", "PNG"))
        archive.writestr("OPS/img/b two.jpg", _image((300, 500), "white"))
        archive.writestr("OPS/img/cover.jpg", _image((400, 600), "red"))
        archive.writestr("OPS/img/tiny.png", _image((40, 40), "black", "PNG"))
        archive.writestr("OPS/img/broken.jpg", b"\xff\xd8 not a picture")
        archive.writestr("OPS/img/unused.jpg", _image((400, 600), "blue"))
    return path


def _contents(path: Path) -> list[tuple[str, int, bytes]]:
    with zipfile.ZipFile(path) as archive:
        return [(info.filename, info.compress_type, archive.read(info)) for info in archive.infolist()]


def test_pictures_come_out_once_in_reading_order(tmp_path: Path) -> None:
    book = unpack_comic_epub(_book(tmp_path / "book.epub"), tmp_path / "task")
    assert book.entries == {
        "0001/0001.jpg": "OPS/img/cover.jpg",
        "0003/0002.jpg": "OPS/img/b two.jpg",
        "0003/0003.png": "OPS/img/one.png",
    }
    assert load_comic_epub(tmp_path / "task") == book
    assert load_comic_epub(tmp_path) is None


def test_only_the_edited_picture_changes_in_the_exported_book(tmp_path: Path) -> None:
    source = _book(tmp_path / "book.epub")
    before = source.read_bytes()
    book = unpack_comic_epub(source, tmp_path / "task")
    folder = open_comic_folder(book.pages)
    out = export_comic_epub(book, folder, {"0003/0003.png": Image.new("RGB", (300, 400), "green")}, tmp_path / "out.epub")

    old, new = _contents(source), _contents(out)
    assert [entry[:2] for entry in new] == [entry[:2] for entry in old]
    assert [a[0] for a, b in zip(old, new, strict=True) if a[2] != b[2]] == ["OPS/img/one.png"]
    changed = Image.open(io.BytesIO(dict((name, data) for name, _, data in new)["OPS/img/one.png"]))
    assert (changed.size, changed.format, changed.convert("RGB").getpixel((5, 5))) == ((300, 400), "PNG", (0, 128, 0))
    assert source.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["book.epub", "out.epub", "task"]


def test_export_never_overwrites_and_notices_a_changed_book(tmp_path: Path) -> None:
    source = _book(tmp_path / "book.epub")
    book = unpack_comic_epub(source, tmp_path / "task")
    folder = open_comic_folder(book.pages)
    with pytest.raises(ComicFolderError, match="already exists"):
        export_comic_epub(book, folder, {}, source)
    with zipfile.ZipFile(source, "a") as archive:
        archive.writestr("OPS/new.txt", "x")
    with pytest.raises(ComicFolderError, match="changed"):
        export_comic_epub(book, folder, {}, tmp_path / "out.epub")
    assert not (tmp_path / "out.epub").exists()


def test_book_without_pictures_is_refused(tmp_path: Path) -> None:
    source = tmp_path / "book.epub"
    source.write_bytes(b"not a zip")
    with pytest.raises(ComicFolderError):
        unpack_comic_epub(source, tmp_path / "task")


@pytest.mark.parametrize(
    ("body", "language", "used"),
    [
        ("朱尹看着韩在庆。" * 100, Language.CHINESE_SIMPLIFIED, True),
        ("주윤은 현재경을 보았다. " * 100, Language.CHINESE_SIMPLIFIED, False),
        ("朱尹看着韩在庆。" * 100, Language.ENGLISH, False),
        ("Yoon looked at Jaekyung. " * 100, Language.ENGLISH, True),
        ("短", Language.CHINESE_SIMPLIFIED, False),
    ],
)
def test_novel_text_is_used_only_when_it_is_already_translated(
    tmp_path: Path, body: str, language: Language, used: bool
) -> None:
    passages = novel_passages(_book(tmp_path / "book.epub", body), language)
    assert bool(passages) is used
    assert len(passages) <= 5000 + 10 * 510
