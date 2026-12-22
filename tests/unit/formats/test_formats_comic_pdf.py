from __future__ import annotations

import io
import time
import zlib
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw
from pypdf import PdfReader, PdfWriter
from pypdf.annotations import Link
from pypdf.errors import DependencyError
from pypdf.generic import ArrayObject, ByteStringObject, DictionaryObject, FloatObject, IndirectObject, NameObject, NumberObject, StreamObject

from transoria.formats.comic_folder import ComicFolderError, load_page, open_comic_folder
from transoria.formats.comic_pdf import ComicPdf, ProtectedPdf, export_comic_pdf, load_comic_pdf, unpack_comic_pdf


SIZE = (300, 400)
WHOLE = "q 300 0 0 400 0 0 cm /P0 Do Q"


def _picture(size: tuple[int, int] = SIZE, mode: str = "RGB") -> Image.Image:
    """No two corners look alike."""
    image = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(image)
    w, h = size
    draw.rectangle((0, 0, w // 2, h // 4), fill="red")
    draw.rectangle((w // 2, 0, w, h // 2), fill="blue")
    draw.rectangle((0, h - h // 8, w // 4, h), fill="black")
    return image.convert(mode)


def _stream(image: Image.Image, kind: str = "/DCTDecode", exif: bytes = b"", **extra: object) -> StreamObject:
    stream = StreamObject()
    if kind == "/DCTDecode":
        data = io.BytesIO()
        image.save(data, "JPEG", quality=95, subsampling=0, exif=exif)
        body = data.getvalue()
    else:
        body = zlib.compress(image.tobytes())
    space = "/DeviceRGB" if image.mode == "RGB" else "/DeviceCMYK" if image.mode == "CMYK" else "/DeviceGray"
    stream.set_data(body)
    stream.update(
        {
            NameObject("/Type"): NameObject("/XObject"),
            NameObject("/Subtype"): NameObject("/Image"),
            NameObject("/Width"): NumberObject(image.width),
            NameObject("/Height"): NumberObject(image.height),
            NameObject("/BitsPerComponent"): NumberObject(1 if image.mode == "1" else 8),
            NameObject("/ColorSpace"): NameObject(space),
            NameObject("/Filter"): NameObject(kind),
            **{NameObject(f"/{key}"): value for key, value in extra.items()},
        }
    )
    return stream


class Book:
    def __init__(self) -> None:
        self.writer = PdfWriter()

    def page(self, content: str, *streams: StreamObject, rotate: int = 0, size: tuple[int, int] = SIZE) -> Book:
        page = self.writer.add_blank_page(*size)
        objects = DictionaryObject()
        for index, stream in enumerate(streams):
            known = getattr(stream, "indirect_reference", None)
            objects[NameObject(f"/P{index}")] = known if known is not None else self.writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): objects})
        body = StreamObject()
        body.set_data(content.encode())
        page[NameObject("/Contents")] = self.writer._add_object(body)
        page[NameObject("/Rotate")] = NumberObject(rotate)
        return self

    def save(self, path: Path) -> Path:
        self.writer.write(path)
        return path


def _pages(book: ComicPdf) -> dict[str, Image.Image]:
    folder = open_comic_folder(book.pages)
    return {page.relative_path: load_page(folder, page) for chapter in folder.chapters for page in chapter.pages}


def _is_like(one: Image.Image, other: Image.Image, limit: int = 40) -> bool:
    if one.size != other.size:
        return False
    pair = [image.convert("RGB").reduce(4) for image in (one, other)]
    return max(high for _, high in ImageChops.difference(*pair).getextrema()) <= limit


def _stored(pdf: Path, page: int = 0, name: str = "/P0") -> StreamObject:
    return PdfReader(pdf).pages[page]["/Resources"]["/XObject"][name]


def _raw(pdf: Path) -> list[bytes]:
    return [
        stream.get_object()._data
        for page in PdfReader(pdf).pages
        for stream in page["/Resources"]["/XObject"].values()
    ]


def _marked(image: Image.Image) -> Image.Image:
    copy = image.convert("RGB")
    ImageDraw.Draw(copy).rectangle((160, 240, 250, 330), fill=(0, 160, 0))
    return copy.convert(image.mode)


def test_only_the_edited_picture_changes(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture())).page(WHOLE, _stream(_picture().rotate(180)))
    book.writer.add_outline_item(title="第二页", page_number=1)
    book.writer.add_metadata({"/Title": "漫画", "/Producer": "Scanner"})
    source = book.save(tmp_path / "book.pdf")
    before = source.read_bytes()
    comic = unpack_comic_pdf(source, tmp_path / "task")
    assert load_comic_pdf(tmp_path / "task") == comic
    assert load_comic_pdf(tmp_path) is None
    assert (list(comic.whole), comic.kept) == (["0001/0001.jpg", "0001/0002.jpg"], ())
    assert (comic.pages / "0001/0001.jpg").read_bytes() == _raw(source)[0]

    edited = _marked(_pages(comic)["0001/0002.jpg"])
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {"0001/0002.jpg": edited}, tmp_path / "out.pdf")
    old, new = PdfReader(source), PdfReader(out)
    assert _raw(out)[0] == _raw(source)[0]
    assert _is_like(Image.open(io.BytesIO(_raw(out)[1])), edited)
    assert (new.metadata, new.outline[0].title, new.pdf_header) == (old.metadata, "第二页", old.pdf_header)
    assert source.read_bytes() == before
    assert sorted(path.name for path in tmp_path.iterdir()) == ["book.pdf", "out.pdf", "task"]


def test_an_export_without_changes_keeps_every_picture(tmp_path: Path) -> None:
    source = Book().page(WHOLE, _stream(_picture())).save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {}, tmp_path / "out.pdf")
    assert _raw(out) == _raw(source)


T = Image.Transpose
TURNS = [
    ("300 0 0 400 0 0", 0, None),
    ("-300 0 0 400 300 0", 0, T.FLIP_LEFT_RIGHT),
    ("-300 0 0 -400 300 400", 0, T.ROTATE_180),
    ("300 0 0 -400 0 400", 0, T.FLIP_TOP_BOTTOM),
    ("0 -400 -300 0 300 400", 0, T.TRANSPOSE),
    ("0 -400 300 0 0 400", 0, T.ROTATE_90),
    ("0 400 300 0 0 0", 0, T.TRANSVERSE),
    ("0 400 -300 0 300 0", 0, T.ROTATE_270),
    ("400 0 0 300 0 0", 90, T.ROTATE_90),
    ("300 0 0 400 0 0", 180, T.ROTATE_180),
    ("400 0 0 300 0 0", 270, T.ROTATE_270),
]


@pytest.mark.parametrize("kind", ["/DCTDecode", "/FlateDecode"])
@pytest.mark.parametrize(("matrix", "rotate", "to_stored"), TURNS)
def test_a_turned_picture_is_read_upright_and_put_back_as_it_was(
    tmp_path: Path, matrix: str, rotate: int, to_stored: Image.Transpose | None, kind: str
) -> None:
    def stored(image: Image.Image) -> Image.Image:
        return image.transpose(to_stored) if to_stored is not None else image

    paper = SIZE if rotate % 180 == 0 else SIZE[::-1]
    page = Book().page(f"q {matrix} cm /P0 Do Q", _stream(stored(_picture()), kind), rotate=rotate, size=paper)
    source = page.save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    ((name, shown),) = _pages(comic).items()
    assert _is_like(shown, _picture())

    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {name: _marked(shown)}, tmp_path / "out.pdf")
    assert _is_like(_stored(out).decode_as_image(), stored(_marked(_picture())))


def test_a_turn_noted_by_the_camera_is_ignored_like_viewers_do(tmp_path: Path) -> None:
    exif = Image.Exif()
    exif[0x0112] = 6
    source = Book().page(WHOLE, _stream(_picture(), exif=exif.tobytes())).save(tmp_path / "book.pdf")
    assert _is_like(_pages(unpack_comic_pdf(source, tmp_path / "task"))["0001/0001.jpg"], _picture())


def _inverted(image: Image.Image) -> StreamObject:
    return _stream(ImageChops.invert(image), "/FlateDecode", Decode=ArrayObject([FloatObject(1), FloatObject(0)]))


def _palette(image: Image.Image) -> StreamObject:
    small = image.quantize(16)
    table = ByteStringObject(bytes(small.getpalette()[:48]))
    space = [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(15), table]
    return _stream(Image.frombytes("L", small.size, small.tobytes()), "/FlateDecode", ColorSpace=ArrayObject(space))


def _jpeg2000(image: Image.Image) -> StreamObject:
    stream, data = _stream(image), io.BytesIO()
    image.save(data, "JPEG2000")
    stream.set_data(data.getvalue())
    stream[NameObject("/Filter")] = NameObject("/JPXDecode")
    del stream["/ColorSpace"], stream["/BitsPerComponent"]
    return stream


def _progressive(image: Image.Image) -> StreamObject:
    stream, data = _stream(image), io.BytesIO()
    image.save(data, "JPEG", progressive=True, quality=90)
    stream.set_data(data.getvalue())
    return stream


def _sixteen_colours(image: Image.Image) -> StreamObject:
    small = image.quantize(16)
    numbers = small.tobytes()
    table = ByteStringObject(bytes(small.getpalette()[:48]))
    space = [NameObject("/Indexed"), NameObject("/DeviceRGB"), NumberObject(15), table]
    stream = _stream(image, "/FlateDecode", ColorSpace=ArrayObject(space), BitsPerComponent=NumberObject(4))
    stream.set_data(zlib.compress(bytes(a << 4 | b for a, b in zip(numbers[::2], numbers[1::2], strict=True))))
    return stream


@pytest.mark.parametrize(
    ("stream", "mode"),
    [
        (_stream(_picture(), "/FlateDecode"), "RGB"),
        (_stream(_picture(mode="L"), "/FlateDecode"), "L"),
        (_stream(_picture(mode="L")), "L"),
        (_stream(_picture(mode="1"), "/FlateDecode"), "1"),
        (_inverted(_picture(mode="L")), "L"),
        (_palette(_picture()), "RGB"),
        (_sixteen_colours(_picture()), "RGB"),
        (_jpeg2000(_picture()), "RGB"),
        (_progressive(_picture()), "RGB"),
    ],
    ids=["colour", "grey", "grey jpeg", "black and white", "inverted", "palette", "4 bits", "jpeg 2000", "progressive"],
)
def test_kinds_of_pictures_keep_their_colours(tmp_path: Path, stream: StreamObject, mode: str) -> None:
    source = Book().page(WHOLE, stream).save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    ((name, shown),) = _pages(comic).items()
    expected = _picture(mode=mode)
    assert _is_like(shown, expected)
    edited = _marked(shown)
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {name: edited}, tmp_path / "out.pdf")
    written = _stored(out).decode_as_image()
    assert written.mode == mode
    assert mode == "1" or _is_like(written, edited)


def _cut(image: Image.Image, columns: int, rows: int) -> tuple[str, list[StreamObject]]:
    width, height = image.width // columns, image.height // rows
    content, streams = "", []
    for row in range(rows):
        for column in range(columns):
            x, y = column * width, row * height
            content += f"q {width} 0 0 {height} {x} {image.height - y - height} cm /P{len(streams)} Do Q "
            streams.append(_stream(image.crop((x, y, x + width, y + height))))
    return content, streams


@pytest.mark.parametrize(("columns", "rows"), [(1, 10), (2, 2), (3, 1)])
def test_a_page_cut_into_pieces_is_one_picture(tmp_path: Path, columns: int, rows: int) -> None:
    content, streams = _cut(_picture(), columns, rows)
    source = Book().page(content, *streams).save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    ((name, shown),) = _pages(comic).items()
    assert (name, comic.kept) == ("0001/0001.png", ())
    assert _is_like(shown, _picture())

    edited = shown.copy()
    ImageDraw.Draw(edited).rectangle((10, 210, 40, 235), fill=(0, 160, 0))
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {name: edited}, tmp_path / "out.pdf")
    changed = [index for index, (a, b) in enumerate(zip(_raw(source), _raw(out), strict=True)) if a != b]
    assert changed == [{(1, 10): 5, (2, 2): 2, (3, 1): 0}[columns, rows]]
    (shown_again,) = _pages(unpack_comic_pdf(out, tmp_path / "again")).values()
    assert _is_like(shown_again, edited)


def test_pictures_apart_from_each_other_stay_apart_in_reading_order(tmp_path: Path) -> None:
    content = "q 210 0 0 210 40 10 cm /P0 Do Q q 210 0 0 210 40 300 cm /P1 Do Q"
    low, high = (Image.new("RGB", (210, 210), colour) for colour in ("red", "blue"))
    source = Book().page(content, _stream(low), _stream(high), size=(300, 600)).save(tmp_path / "book.pdf")
    pages = _pages(unpack_comic_pdf(source, tmp_path / "task"))
    assert [name for name in pages] == ["0001/0001-1.jpg", "0001/0001-2.jpg"]
    assert _is_like(pages["0001/0001-1.jpg"], high)


def test_a_picture_used_on_two_pages_is_translated_once(tmp_path: Path) -> None:
    book = Book()
    stream = _stream(_picture())
    book.page(WHOLE, stream).page(WHOLE, stream)
    source = book.save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    assert (list(comic.whole), comic.kept) == (["0001/0001.jpg"], ())
    edited = {"0001/0001.jpg": _marked(_picture())}
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), edited, tmp_path / "out.pdf")
    first, second = _raw(out)
    assert first == second != _raw(source)[0]


def test_a_picture_inside_a_form_is_found(tmp_path: Path) -> None:
    book = Book()
    form = StreamObject()
    form.set_data(b"q 1 0 0 1 0 0 cm /In Do Q")
    inner = book.writer._add_object(_stream(_picture()))
    form.update(
        {
            NameObject("/Subtype"): NameObject("/Form"),
            NameObject("/Matrix"): ArrayObject([FloatObject(value) for value in (300, 0, 0, 400, 0, 0)]),
            NameObject("/Resources"): DictionaryObject(
                {NameObject("/XObject"): DictionaryObject({NameObject("/In"): inner})}
            ),
        }
    )
    source = book.page("/P0 Do", form).save(tmp_path / "book.pdf")
    assert _is_like(_pages(unpack_comic_pdf(source, tmp_path / "task"))["0001/0001.jpg"], _picture())


@pytest.mark.parametrize("is_edited", [True, False])
def test_what_pages_inherit_is_used_and_kept(tmp_path: Path, is_edited: bool) -> None:
    book = Book().page(WHOLE, _stream(_picture().transpose(T.ROTATE_90)), rotate=90)
    page = book.writer.pages[0]
    tree = page["/Parent"].get_object()
    for key in ("/Resources", "/MediaBox", "/Rotate"):
        tree[NameObject(key)] = page.raw_get(key)
        del page[key]
    comic = unpack_comic_pdf(book.save(tmp_path / "book.pdf"), tmp_path / "task")
    ((name, shown),) = _pages(comic).items()
    assert _is_like(shown, _picture())
    edited = {name: _marked(shown)} if is_edited else {}
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), edited, tmp_path / "out.pdf")
    (again,) = _pages(unpack_comic_pdf(out, tmp_path / "again")).values()
    assert _is_like(again, edited.get(name, shown))


def _tree_of_pages(path: Path, taken_out: int | None = None) -> Path:
    """Ten pages in two branches, as programs write longer books, with a bookmark and a link to a page."""
    book = Book()
    for shade in range(10):
        book.page(WHOLE, _stream(Image.new("L", SIZE, shade * 20)))
    writer = book.writer
    writer.add_outline_item(title="End", page_number=9)
    writer.add_annotation(0, Link(rect=(0, 0, 50, 50), target_page_index=7))
    root = writer.root_object["/Pages"].get_object()
    kids, branches = list(list.__iter__(root["/Kids"])), ArrayObject()
    for part in (kids[:5], kids[5:]):
        branch = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Pages"),
                NameObject("/Kids"): ArrayObject(kept := [kid for kid in part if kids.index(kid) != taken_out]),
                NameObject("/Count"): NumberObject(len(kept)),
                NameObject("/Parent"): writer.root_object.raw_get("/Pages"),
            }
        )
        reference = writer._add_object(branch)
        branches.append(reference)
        for kid in part:
            kid.get_object()[NameObject("/Parent")] = reference
    root[NameObject("/Kids")] = branches
    writer.write(path)
    return path


def test_a_long_book_with_a_tree_of_pages_comes_back(tmp_path: Path) -> None:
    source = _tree_of_pages(tmp_path / "book.pdf")
    assert len(PdfReader(source).trailer["/Root"]["/Pages"]["/Kids"]) == 2
    comic = unpack_comic_pdf(source, tmp_path / "task")
    assert len(comic.whole) == 10
    edited = {"0001/0004.jpg": Image.new("L", SIZE, 255)}
    out = PdfReader(export_comic_pdf(comic, open_comic_folder(comic.pages), edited, tmp_path / "out.pdf"))
    assert [index for index, (a, b) in enumerate(zip(_raw(source), _raw(tmp_path / "out.pdf"))) if a != b] == [3]
    assert out.get_destination_page_number(out.outline[0]) == 9


def test_pages_in_another_order_are_not_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = _tree_of_pages(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    write = PdfWriter.write

    def shuffled(self: PdfWriter, target: object) -> object:
        kids = self.root_object["/Pages"]["/Kids"]
        first, *rest = list.__iter__(kids)
        kids.clear()
        kids.extend([*rest, first])
        return write(self, target)

    monkeypatch.setattr(PdfWriter, "write", shuffled)
    with pytest.raises(ComicFolderError):
        export_comic_pdf(comic, open_comic_folder(comic.pages), {}, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


@pytest.mark.parametrize("junk", [b"HTTP/1.1 200 OK\r\n", b"\n\n"])
def test_stray_bytes_in_front_do_not_spoil_the_copy(tmp_path: Path, junk: bytes) -> None:
    source = Book().page(WHOLE, _stream(_picture())).save(tmp_path / "book.pdf")
    source.write_bytes(junk + source.read_bytes())
    comic = unpack_comic_pdf(source, tmp_path / "task")
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {}, tmp_path / "out.pdf")
    assert out.read_bytes().startswith(b"%PDF-1.")


@pytest.mark.parametrize("size", [0, None])
def test_a_picture_without_a_size_costs_only_its_page(tmp_path: Path, size: int | None) -> None:
    broken = _stream(_picture())
    del broken["/Width"]
    if size is not None:
        broken[NameObject("/Width")] = NumberObject(size)
    book = Book().page(WHOLE, _stream(_picture())).page(WHOLE, broken).page(WHOLE, _stream(_picture(mode="L")))
    source = book.save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    assert (list(comic.whole), comic.kept) == (["0001/0001.jpg", "0001/0003.jpg"], (2,))
    edited = {"0001/0003.jpg": _marked(_picture(mode="L"))}
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), edited, tmp_path / "out.pdf")
    assert [a == b for a, b in zip(_raw(out), _raw(source), strict=True)] == [True, True, False]


def test_overlapping_strips_and_cropped_pages_are_named(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture()))
    strips = [_stream(Image.new("RGB", (300, 150), (n * 40, 0, 0))) for n in range(4)]
    book.page(" ".join(f"q 300 0 0 150 0 {n * 83} cm /P{n} Do Q" for n in range(4)), *strips)
    tiles = [_stream(Image.new("RGB", (90, 90), (0, n * 40, 0))) for n in range(4)]
    places = ((0, 0), (105, 0), (0, 105), (105, 105))
    content = " ".join(f"q 90 0 0 90 {x} {y} cm /P{n} Do Q" for n, (x, y) in enumerate(places))
    book.page(content, *tiles, size=(3000, 3000))
    book.writer.pages[2].cropbox.upper_right = (200, 200)
    assert unpack_comic_pdf(book.save(tmp_path / "book.pdf"), tmp_path / "task").kept == (2, 3)


def _mask(grey: int) -> StreamObject:
    return _stream(Image.new("L", (300, 400), grey), "/FlateDecode")


def test_pieces_that_do_not_make_a_picture_are_named(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture()))
    shared = _stream(Image.new("RGB", (300, 250), "red"))
    lower = "q 300 0 0 150 0 0 cm /P1 Do Q"
    gaps = " ".join(f"q 148 0 0 198 {x} {y} cm /P{i} Do Q" for i, (x, y) in enumerate(((0, 0), (152, 0), (0, 202))))
    book.page(gaps, *(_stream(Image.new("RGB", (148, 198), colour)) for colour in ("red", "green", "blue")))
    book.page(f"q 300 0 0 250 0 150 cm /P0 Do Q {lower}", shared, _stream(Image.new("RGB", (300, 150), "white")))
    book.page(f"q 300 0 0 250 0 150 cm /P0 Do Q {lower}", shared, _stream(Image.new("RGB", (300, 150), "blue")))
    stripe = "q 300 0 0 100 0 {} cm /P0 Do Q"
    book.page(" ".join(stripe.format(y) for y in (0, 100, 200, 300)), _stream(Image.new("RGB", (300, 100), "red")))
    comic = unpack_comic_pdf(book.save(tmp_path / "book.pdf"), tmp_path / "task")
    assert (list(comic.whole), list(comic.joined)) == (["0001/0001.jpg"], ["0001/0003.png"])
    assert comic.kept == (2, 4, 5)


def test_a_small_page_number_is_not_worth_a_word(tmp_path: Path) -> None:
    number = "q 20 0 0 10 -30 0 cm /P1 Do Q"
    page = Book().page(f"{WHOLE} {number}", _stream(_picture()), _stream(Image.new("RGB", (40, 20), "black")))
    assert unpack_comic_pdf(page.save(tmp_path / "book.pdf"), tmp_path / "task").kept == ()


@pytest.mark.parametrize(
    ("key", "grey", "used"), [("SMask", 255, True), ("SMask", 0, False), ("SMask", 254, False), ("Mask", 255, False)]
)
def test_a_see_through_picture_stays_as_it_is(tmp_path: Path, key: str, grey: int, used: bool) -> None:
    book = Book().page(WHOLE, _stream(_picture(mode="L")))
    book.page(WHOLE, _stream(_picture(), **{key: book.writer._add_object(_mask(grey))}))
    comic = unpack_comic_pdf(book.save(tmp_path / "book.pdf"), tmp_path / "task")
    assert (len(comic.whole), comic.kept) == ((2, ()) if used else (1, (2,)))


def test_a_page_of_a_thousand_strips_opens_quickly(tmp_path: Path) -> None:
    strips = [_stream(Image.new("RGB", (300, 1), (n % 256, 0, 0)), "/FlateDecode") for n in range(1000)]
    content = " ".join(f"q 300 0 0 1 0 {999 - n} cm /P{n} Do Q" for n in range(1000))
    source = Book().page(content, *strips, size=(300, 1000)).save(tmp_path / "book.pdf")
    started = time.monotonic()
    comic = unpack_comic_pdf(source, tmp_path / "task")
    assert time.monotonic() - started < 10
    assert [picture.size for picture in _pages(comic).values()] == [(300, 1000)]


def test_forms_that_multiply_do_not_hang(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture()))
    inner = None
    for _ in range(7):
        form = StreamObject()
        form.set_data(b"/In Do " * 10)
        form[NameObject("/Subtype")] = NameObject("/Form")
        objects = DictionaryObject({NameObject("/In"): inner} if inner is not None else {})
        form[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): objects})
        inner = book.writer._add_object(form)
    source = book.page("/P0 Do", inner.get_object()).save(tmp_path / "book.pdf")
    started = time.monotonic()
    assert unpack_comic_pdf(source, tmp_path / "task").kept == (2,)
    assert time.monotonic() - started < 5


class _LongNumber(FloatObject):
    def write_to_stream(self, stream: io.BytesIO, encryption_key: object = None) -> None:
        stream.write(b"5517.2900390625")


def test_the_version_a_dead_reference_and_a_long_number_survive(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture()))
    book.writer.pdf_header = "%PDF-1.7"
    book.writer.pages[0][NameObject("/Bar")] = _LongNumber("5517.2900390625")
    book.writer.pages[0][NameObject("/Foo")] = IndirectObject(999, 0, book.writer)
    source = book.save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    edited = {"0001/0001.jpg": _marked(_picture())}
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), edited, tmp_path / "out.pdf")
    assert out.read_bytes().startswith(b"%PDF-1.7")


TEXT = "BT /F0 12 Tf 10 10 Td (Hello) Tj ET"


@pytest.mark.parametrize(
    ("content", "streams", "kept"),
    [
        (WHOLE, [_picture()], False),
        ("", [], False),
        (f"{WHOLE} BT 3 Tr (Hello) Tj ET", [_picture()], False),
        (f"{TEXT} {WHOLE}", [_picture()], False),
        (f"{WHOLE} {TEXT}", [_picture()], True),
        (TEXT, [], True),
        ("0 0 50 50 re f", [], True),
        (WHOLE, [_picture(mode="CMYK")], True),
        (f"{WHOLE} q 200 0 0 300 20 20 cm /P1 Do Q", [_picture(), _picture()], True),
    ],
    ids=["scan", "blank", "hidden text", "text under", "text", "text only", "drawing", "print colours", "layers"],
)
def test_pages_that_cannot_be_translated_are_named(
    tmp_path: Path, content: str, streams: list[Image.Image], kept: bool
) -> None:
    source = (
        Book().page(WHOLE, _stream(_picture())).page(content, *map(_stream, streams)).save(tmp_path / "book.pdf")
    )
    comic = unpack_comic_pdf(source, tmp_path / "task")
    assert comic.kept == ((2,) if kept else ())
    assert "0001/0001.jpg" in comic.whole
    out = export_comic_pdf(
        comic, open_comic_folder(comic.pages), {"0001/0001.jpg": _marked(_picture())}, tmp_path / "out.pdf"
    )
    assert _raw(out)[1:] == _raw(source)[1:]


def test_protected_broken_and_empty_files_are_refused(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture()))
    book.writer.encrypt("", "owner", algorithm="RC4-128")
    broken = tmp_path / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 nothing")
    empty = Book().page(TEXT).save(tmp_path / "empty.pdf")
    for number, (path, reason) in enumerate(
        [(book.save(tmp_path / "locked.pdf"), "protected"), (broken, "Cannot read"), (empty, "No comic pages")]
    ):
        with pytest.raises(ComicFolderError, match=reason):
            unpack_comic_pdf(path, tmp_path / str(number))


def test_export_never_overwrites_and_notices_a_changed_book(tmp_path: Path) -> None:
    source = Book().page(WHOLE, _stream(_picture())).save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    folder = open_comic_folder(comic.pages)
    with pytest.raises(ComicFolderError, match="already exists"):
        export_comic_pdf(comic, folder, {}, source)
    source.write_bytes(source.read_bytes() + b"\n")
    with pytest.raises(ComicFolderError, match="changed"):
        export_comic_pdf(comic, folder, {}, tmp_path / "out.pdf")
    assert not (tmp_path / "out.pdf").exists()


def test_a_copy_that_lost_something_is_not_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    book = Book().page(WHOLE, _stream(_picture()))
    book.writer.add_outline_item(title="一", page_number=0)
    source = book.save(tmp_path / "book.pdf")
    comic = unpack_comic_pdf(source, tmp_path / "task")
    write = PdfWriter.write

    def lossy(self: PdfWriter, target: object) -> object:
        del self.root_object[NameObject("/Outlines")]
        return write(self, target)

    monkeypatch.setattr(PdfWriter, "write", lossy)
    with pytest.raises(ComicFolderError, match="differs"):
        export_comic_pdf(comic, open_comic_folder(comic.pages), {}, tmp_path / "out.pdf")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["book.pdf", "task"]


def test_newer_encryption_is_refused_by_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def needs_a_package(*_: object, **__: object) -> None:
        raise DependencyError("cryptography is required")

    source = Book().page(WHOLE, _stream(_picture())).save(tmp_path / "book.pdf")
    monkeypatch.setattr("transoria.formats.comic_pdf.PdfReader", needs_a_package)
    with pytest.raises(ProtectedPdf):
        unpack_comic_pdf(source, tmp_path / "task")


INLINE = "q {} cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x40 EI Q"


@pytest.mark.parametrize(("place", "kept"), [("300 0 0 150 0 0", (1,)), ("20 0 0 10 0 0", ())])
def test_a_picture_written_into_the_page_is_named(tmp_path: Path, place: str, kept: tuple[int, ...]) -> None:
    content = f"q 300 0 0 250 0 150 cm /P0 Do Q {INLINE.format(place)}"
    comic = unpack_comic_pdf(Book().page(content, _stream(_picture((300, 250)))).save(tmp_path / "b.pdf"), tmp_path / "t")
    assert (len(comic.whole), comic.kept) == (1, kept)


@pytest.mark.parametrize("rotate", [0, 90, 180, 270])
def test_what_the_crop_box_hides_does_not_count(tmp_path: Path, rotate: int) -> None:
    text = "BT /F1 40 Tf 320 200 Td (Hi) Tj ET"
    book = Book().page(WHOLE, _stream(_picture()))
    book.page(f"{text} {WHOLE}", _stream(_picture(mode="L")), size=(600, 400), rotate=rotate)
    book.page(f"{text} q 300 0 0 400 300 0 cm /P0 Do Q", _stream(_picture()), size=(600, 400), rotate=rotate)
    for page in book.writer.pages[1:]:
        page.cropbox.lower_left = (300, 0)
    comic = unpack_comic_pdf(book.save(tmp_path / "book.pdf"), tmp_path / "task")
    assert (list(comic.whole), comic.kept) == (["0001/0001.jpg", "0001/0003.jpg"], (2,))


def test_a_blank_page_is_not_named(tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_picture())).page("q Q")
    assert unpack_comic_pdf(book.save(tmp_path / "book.pdf"), tmp_path / "task").kept == ()


def test_a_link_to_a_page_taken_out_of_the_book_is_no_obstacle(tmp_path: Path) -> None:
    source = _tree_of_pages(tmp_path / "book.pdf", taken_out=7)
    comic = unpack_comic_pdf(source, tmp_path / "task")
    out = export_comic_pdf(comic, open_comic_folder(comic.pages), {}, tmp_path / "out.pdf")
    assert len(PdfReader(out).pages) == 9
