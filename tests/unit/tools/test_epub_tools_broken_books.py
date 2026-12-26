"""Real books break the EPUB rules in many ways; every tool keeps their text or says what is wrong."""

from __future__ import annotations

import io
import posixpath
import re
import stat
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote

import pytest
from lxml import etree
from PIL import Image

from transoria.bridge.errors import BridgeError
from transoria.bridge.router import BridgeRouter, build_default_router
from transoria.formats import xhtml_repair
from transoria.formats.xhtml_repair import repair_xhtml

XHTML = "application/xhtml+xml"
HEAD = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>'
END = "</body></html>"
GOOD = f"{HEAD}<p>좋은 글</p>{END}"

BROKEN_PAGES: dict[str, tuple[str | bytes, tuple[str, ...]]] = {
    "text after the end": (f"{HEAD}<p>앞글</p>{END}<p>뒷글</p>", ("앞글", "뒷글")),
    "empty title": (
        f"{HEAD.replace('<title>t</title>', '<title/>')}<p>본문글</p>{END}",
        ("본문글",),
    ),
    "unclosed tags": (f"{HEAD}<div><p>앞글<b>굵게</p><p>뒷글</div>{END}", ("앞글", "굵게", "뒷글")),
    "undeclared entity": (f"{HEAD}<p>앞글&nbsp;뒷글&hellip;</p>{END}", ("앞글", "뒷글", "…")),
    "bare ampersand": (f"{HEAD}<p>앞글 & 뒷글</p>{END}", ("앞글 & 뒷글",)),
    "control character": (f"{HEAD}<p>앞글\x08뒷글</p>{END}", ("앞글", "뒷글")),
    "legacy encoding": (
        f'<?xml version="1.0" encoding="euc-kr"?>{HEAD}<p>한국어 글</p>{END}'.encode("cp949"),
        ("한국어 글",),
    ),
    "utf-16": (
        f'<?xml version="1.0" encoding="utf-16"?>{HEAD}<p>한국어 글</p>{END}'.encode("utf-16"),
        ("한국어 글",),
    ),
    "text after a comment": (f"{HEAD}<div> <!--말풍선--> 앞글<br/>뒷글</div>{END}", ("앞글", "뒷글")),
    "open title": (f"<html><head><title>제목</head><body><p>본문글</p>{END}", ("본문글",)),
    "open style": (f"<html><head><style>p{{}}</head><body><p>본문글</p>{END}", ("본문글",)),
    "open script": (f"<html><head><script>x()<body><p>본문글</p>{END}", ("본문글",)),
    "title without a head": ("<html><title>아주 긴 제목입니다</title><p>글<p>짧은글", ("짧은글",)),
    "picture whose description has brackets": (
        f'{HEAD}<p>글</p><img alt="<cover> and a long description" src="a.png">{END}', ("글",),
    ),
    "style that mentions a tag": (
        f"<html><head><title>a <body> b</title><style>/* <body> </body> */ p{{}}</style></head><body><p>본문글<b>x</p>{END}",
        ("본문글",),
    ),
    "encoding named in the text": (f"{HEAD}<p>앞글 charset=latin-1<b>뒷글</p>{END}", ("앞글", "뒷글")),
    "two semicolons": (f"{HEAD}<p>앞글;;뒷글</p>{END}", ("앞글;;뒷글",)),
}


@pytest.fixture
def router(tmp_path: Path) -> BridgeRouter:
    return build_default_router(cache_root=tmp_path / "cache")


def write_book(
    path: Path,
    pages: dict[str, str | bytes],
    *,
    folder: str = "OEBPS",
    files: dict[str, tuple[str, bytes]] | None = None,
    declared: tuple[str, ...] = (),
    before: dict[str, str] | None = None,
    after: dict[str, str] | None = None,
) -> Path:
    """``declared`` names pages the package lists although the archive lacks them."""

    path.parent.mkdir(parents=True, exist_ok=True)
    names = [*pages, *declared]
    extra = files or {}
    items = [f'<item id="p{i}" href="{name}" media-type="{XHTML}"/>' for i, name in enumerate(names)]
    items += [
        f'<item id="f{i}" href="{name}" media-type="{kind}"/>'
        for i, (name, (kind, _)) in enumerate(extra.items())
    ]
    package = (
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="i">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="i">x</dc:identifier>'
        f"<dc:title>{path.stem}</dc:title><dc:language>ko</dc:language></metadata>"
        f"<manifest>{''.join(items)}</manifest>"
        f"<spine>{''.join(f'<itemref idref="p{i}"/>' for i in range(len(names)))}</spine></package>"
    )
    container = (
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
        f'<rootfile full-path="{folder}/content.opf" media-type="application/oebps-package+xml"/>'
        "</rootfiles></container>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        for name, text in (before or {}).items():
            archive.writestr(name, text)
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr(f"{folder}/content.opf", package)
        for name, page in pages.items():
            archive.writestr(f"{folder}/{name}", page)
        for name, (_, data) in extra.items():
            archive.writestr(f"{folder}/{name}", data)
        for name, text in (after or {}).items():
            archive.writestr(name, text)
    return path


def read_pages(path: Path) -> str:
    """The text of every page, read the way a strict reader does."""

    texts = []
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        assert archive.infolist()[0].filename == "mimetype"
        for name in archive.namelist():
            if name.lower().endswith((".xhtml", ".html")):
                body = etree.fromstring(archive.read(name)).find("{*}body")
                texts.append("".join(body.itertext()))
    return "\n".join(texts)


def run_task(router: BridgeRouter, kind: str, payload: dict[str, object]) -> dict[str, object]:
    task_id = router.call(f"{kind}.start_task", {"request_id": "r", **payload})["task_id"]
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        snapshot = router.call(f"{kind}.read_snapshot", {"task_id": task_id})["snapshot"]
        if snapshot["header"]["status"] not in ("pending", "running"):
            break
        time.sleep(0.01)
    failures = router.call(f"{kind}.list_failed_subtasks", {"task_id": task_id})["failures"]
    report = None
    if kind != "replacement":
        report = router.call(f"{kind}.read_report", {"task_id": task_id})
    return {
        "status": snapshot["header"]["status"],
        "files": router.call(f"{kind}.read_artifacts", {"task_id": task_id})["output_files"],
        "report": report,
        "errors": [failure["message"] for failure in failures],
    }


def merge(router: BridgeRouter, folder: Path, **options: object) -> dict[str, object]:
    payload = {
        "input_dir": str(folder),
        "options": {"output_format": "epub", "keep_original_images": True, **options},
    }
    plan = router.call("epub_merge.preview", payload)
    return run_task(
        router,
        "epub_merge",
        {**payload, "output_path": plan["output_path"], "actions": plan["actions"]},
    )


def single(router: BridgeRouter, kind: str, book: Path) -> dict[str, object]:
    options = {"epub_compress": {"suffix": "_c"}, "epub_convert": {"output_dir": ""}}[kind]
    payload = {"input_path": str(book), "mode": "file", "options": options}
    plan = router.call(f"{kind}.preview", payload)
    return run_task(router, kind, {**payload, "actions": plan["actions"]})


def replace(router: BridgeRouter, book: Path, output: Path) -> dict[str, object]:
    return run_task(
        router,
        "replacement",
        {
            "rules": [{"src": "없는말", "dst": "x"}],
            "input_folder": str(book.parent),
            "output_folder": str(output),
            "replace_originals": False,
        },
    )


def repair(router: BridgeRouter, book: Path, output: Path) -> dict[str, object]:
    payload = {"input_path": str(book), "output_path": str(output)}
    preview = router.call("epub_repair.preview", payload)
    result = router.call("epub_repair.apply", payload)
    assert result["documents_repaired"] == preview["documents_to_repair"]
    return result


@pytest.mark.parametrize("name", BROKEN_PAGES)
def test_every_tool_keeps_the_text_of_a_broken_page(router: BridgeRouter, tmp_path: Path, name: str):
    page, texts = BROKEN_PAGES[name]
    book = write_book(tmp_path / "in" / "book.epub", {"a.xhtml": GOOD, "b.xhtml": page})
    original = book.read_bytes()
    replaced = replace(router, book, tmp_path / "replaced")
    repair(router, book, tmp_path / "repaired.epub")
    converted = single(router, "epub_convert", book)
    merged = merge(router, book.parent)

    outputs = {
        "repair": read_pages(tmp_path / "repaired.epub"),
        "merge": read_pages(Path(merged["files"][0])),
        "replace": read_pages(Path(replaced["files"][0])),
        "convert": Path(converted["files"][0]).read_text("utf-8"),
    }
    for tool, output in outputs.items():
        for text in ("좋은 글", *texts):
            assert text in output, tool
    assert merged["report"]["result"]["skipped_files"] == 0
    assert book.read_bytes() == original


def test_a_page_whose_text_would_be_lost_is_refused(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(xhtml_repair, "_close_raw_text", lambda text: text)
    with pytest.raises(ValueError, match="Invalid EPUB page: a.xhtml"):
        repair_xhtml(BROKEN_PAGES["open title"][0].encode(), "a.xhtml")


def test_style_and_title_text_stays_out_of_the_page():
    text = repair_xhtml(BROKEN_PAGES["style that mentions a tag"][0].encode())
    assert "".join(etree.fromstring(text).find("{*}body").itertext()) == "본문글x"


@pytest.mark.parametrize("name", ["Text/첫 장.xhtml", "TEXT/A.XHTML"])
def test_a_file_name_that_differs_only_in_case_is_found(router: BridgeRouter, tmp_path: Path, name: str):
    source = write_book(tmp_path / "in" / "a.epub", {name.lower(): GOOD, "b.xhtml": f"{HEAD}<p>둘째</p>{END}"})
    book = tmp_path / "in2" / "a.epub"
    book.parent.mkdir()
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(book, "w") as new:
        for entry in old.namelist():
            new.writestr(f"OEBPS/{name}" if entry == f"OEBPS/{name.lower()}" else entry, old.read(entry))
    before = book.read_bytes()
    assert "좋은 글" in read_pages(Path(merge(router, book.parent)["files"][0]))
    for made in (single(router, "epub_convert", book)["files"][0], replace(router, book, tmp_path / "out")["files"][0]):
        made = Path(made)
        assert "좋은 글" in (made.read_text() if made.suffix == ".txt" else read_pages(made))
    result = repair(router, book, tmp_path / "fixed.epub")
    with zipfile.ZipFile(tmp_path / "fixed.epub") as archive:
        package = etree.fromstring(archive.read("OEBPS/content.opf"))
        assert len(package.findall(".//{*}itemref")) == 2
        for item in package.iterfind(".//{*}item"):
            assert f"OEBPS/{unquote(item.get('href'))}" in archive.namelist()
    assert result["output_path"]
    assert book.read_bytes() == before


def test_a_font_on_the_web_stays_in_the_package(router: BridgeRouter, tmp_path: Path):
    book = write_book(
        tmp_path / "a.epub",
        {"a.xhtml": BROKEN_PAGES["unclosed tags"][0]},
        files={"https://example.com/a.woff2": ("font/woff2", b"")},
    )
    repair(router, book, tmp_path / "fixed.epub")
    with zipfile.ZipFile(tmp_path / "fixed.epub") as archive:
        assert b"https://example.com/a.woff2" in archive.read("OEBPS/content.opf")


def test_a_rebuilt_page_has_plain_tag_names():
    page = HEAD + '<p epub:type="x">글<b>굵게</p><img src="a.png"><svg><image xlink:href="b.png"/></svg></body>'
    text = repair_xhtml(page.encode()).decode()
    root = etree.fromstring(text.encode())
    assert "html:" not in text and ' xlink:href="b.png"' in text
    assert root.find(".//{*}image").get("{http://www.w3.org/1999/xlink}href") == "b.png"
    assert root.find(".//{*}p").get("{http://www.idpf.org/2007/ops}type") == "x"


@pytest.mark.parametrize("data", [b"", b"<!-- nothing -->", b"not xml", b"<a>&amp;amp;</a>"])
def test_a_stray_xml_file_does_not_stop_a_book(router: BridgeRouter, tmp_path: Path, data: bytes):
    book = write_book(
        tmp_path / "in" / "a.epub",
        {"a.xhtml": BROKEN_PAGES["unclosed tags"][0]},
        files={"data.xml": ("application/xml", data)},
        after={"META-INF/x.xml": data.decode()},
    )
    replaced = replace(router, book, tmp_path / "out")
    assert replaced["status"] == "completed", replaced["errors"]
    with zipfile.ZipFile(replaced["files"][0]) as archive:
        assert archive.read("OEBPS/data.xml") == data
    assert single(router, "epub_convert", book)["status"] == "completed"
    repair(router, book, tmp_path / "repaired.epub")


def test_a_correct_page_is_not_rewritten():
    page = GOOD.encode()
    assert repair_xhtml(page) is page


def test_repairing_twice_changes_nothing_more():
    for page, _ in BROKEN_PAGES.values():
        once = repair_xhtml(page if isinstance(page, bytes) else page.encode())
        assert repair_xhtml(once) == once


def test_merge_reads_a_package_folder_with_a_dot_in_its_name(router: BridgeRouter, tmp_path: Path):
    write_book(tmp_path / "in" / "a.epub", {"Text/a.xhtml": GOOD}, folder="Book.v1")
    result = merge(router, tmp_path / "in")
    assert "좋은 글" in read_pages(Path(result["files"][0]))


def test_merge_names_the_book_it_left_out_and_keeps_none_of_its_pages(
    router: BridgeRouter, tmp_path: Path
):
    write_book(tmp_path / "in" / "1.epub", {"a.xhtml": GOOD})
    half = write_book(tmp_path / "in" / "2.epub", {"a.xhtml": f"{HEAD}<p>반쪽</p>{END}", "b.xhtml": f"{HEAD}<p>둘째</p>{END}"})
    raw = half.read_bytes()
    half.write_bytes(raw.replace("둘째".encode(), "둘쨰".encode(), 1))

    result = merge(router, tmp_path / "in")

    report = result["report"]["result"]
    assert result["status"] == "completed"
    assert report["outcome"] == "success_with_warnings"
    assert (report["merged_files"], report["skipped_files"]) == (1, 1)
    skipped = report["processed_files"][1]
    assert skipped["status"] == "skipped" and "Bad CRC-32" in skipped["warnings"][-1]
    text = read_pages(Path(result["files"][0]))
    assert "좋은 글" in text and "반쪽" not in text


def test_a_failed_merge_says_what_is_wrong_with_each_book(router: BridgeRouter, tmp_path: Path):
    (tmp_path / "in").mkdir()
    (tmp_path / "in" / "1.epub").write_bytes(b"not a book")
    write_book(tmp_path / "in" / "2.epub", {})
    result = merge(router, tmp_path / "in")
    assert result["status"] == "failed" and result["files"] == []
    rows = result["report"]["result"]["processed_files"]
    assert ["not a zip file" in rows[0]["warnings"][-1], "no readable spine" in rows[1]["warnings"][-1]] == [True, True]


def test_merge_keeps_links_into_a_page_and_to_scripts(router: BridgeRouter, tmp_path: Path):
    first = GOOD.replace("<title>t</title>", '<title>t</title><script src="book.js"></script>').replace(
        "<p>", """<p><a href="it's.xhtml#n1">주석</a></p><p>"""
    )
    note = f'{HEAD}<p id="n1">주석글</p>{END}'
    write_book(
        tmp_path / "in" / "a.epub",
        {"a.xhtml": first, "it's.xhtml": note},
        files={"book.js": ("text/javascript", b"var a;")},
    )
    result = merge(router, tmp_path / "in")
    with zipfile.ZipFile(result["files"][0]) as archive:
        names = set(archive.namelist())
        found = 0
        for name in [n for n in names if "/Text/" in n]:
            for link in etree.fromstring(archive.read(name)).xpath("//@href | //@src"):
                if re.match(r"\w+:", link):
                    continue
                target, _, fragment = link.partition("#")
                full = posixpath.normpath(posixpath.join(posixpath.dirname(name), target.replace("%27", "'")))
                assert full in names
                if fragment:
                    assert f'id="{fragment}"'.encode() in archive.read(full)
                found += 1
    assert found >= 2


def _image(kind: str, frames: int = 1) -> bytes:
    noise = [Image.effect_noise((400, 400), 90 + index).convert("RGB") for index in range(frames)]
    buffer = io.BytesIO()
    noise[0].save(buffer, kind, **({"save_all": True, "append_images": noise[1:]} if frames > 1 else {}))
    return buffer.getvalue()


@pytest.mark.parametrize(("suffix", "kind", "frames"), [("gif", "GIF", 1), ("gif", "GIF", 3), ("bmp", "BMP", 1), ("png", "PNG", 1)])
def test_merge_declares_the_format_an_image_really_has(
    router: BridgeRouter, tmp_path: Path, suffix: str, kind: str, frames: int
):
    page = GOOD.replace("<p>", f'<p><img src="i.{suffix}" alt=""/></p><p>')
    write_book(
        tmp_path / "in" / "a.epub",
        {"a.xhtml": page},
        files={f"i.{suffix}": (f"image/{suffix}", _image(kind, frames))},
    )
    result = merge(router, tmp_path / "in", keep_original_images=False)
    with zipfile.ZipFile(result["files"][0]) as archive:
        package = etree.fromstring(archive.read("EPUB/content.opf" if "EPUB/content.opf" in archive.namelist() else next(n for n in archive.namelist() if n.endswith(".opf"))))
        item = next(i for i in package.iterfind(".//{*}item") if i.get("media-type").startswith("image/"))
        name = next(n for n in archive.namelist() if n.endswith(item.get("href")))
        with Image.open(io.BytesIO(archive.read(name))) as stored:
            assert item.get("media-type") == f"image/{stored.format.lower()}"
            assert getattr(stored, "n_frames", 1) == frames
        assert Path(name).suffix in {".jpg", ".jpeg"} or Path(name).suffix == f".{stored.format.lower()}"


def test_compress_leaves_an_animation_as_it_is(router: BridgeRouter, tmp_path: Path):
    animation = _image("GIF", 3)
    book = write_book(tmp_path / "a.epub", {"a.xhtml": GOOD}, files={"i.gif": ("image/gif", animation)})
    result = single(router, "epub_compress", book)
    with zipfile.ZipFile(result["files"][0]) as archive:
        assert archive.read("OEBPS/i.gif") == animation


def test_repair_puts_the_mimetype_first_and_drops_what_is_not_there(router: BridgeRouter, tmp_path: Path):
    book = write_book(tmp_path / "a.epub", {"a.xhtml": GOOD}, declared=("gone.xhtml",), before={"note.txt": "x"})
    result = repair(router, book, tmp_path / "r.epub")
    assert result["structure_check"]["status"] == "ok"
    assert "좋은 글" in read_pages(tmp_path / "r.epub")
    with zipfile.ZipFile(tmp_path / "r.epub") as archive:
        assert archive.infolist()[0].compress_type == zipfile.ZIP_STORED
        assert b"gone.xhtml" not in archive.read("OEBPS/content.opf")
        assert archive.read("note.txt") == b"x"


DRM = (
    '<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" xmlns:e="http://www.w3.org/2001/04/xmlenc#">'
    "<e:EncryptedData><e:CipherData><e:CipherReference URI=\"{}\"/></e:CipherData></e:EncryptedData></encryption>"
)


def failure_of(call) -> str:
    try:
        result = call()
    except BridgeError as error:
        return str(error)
    assert result["status"] == "failed", result
    assert result["files"] == []
    reasons = list(result["errors"])
    if result["report"] and "result" in result["report"]:
        for row in result["report"]["result"]["processed_files"]:
            reasons += row["warnings"]
    return "\n".join(reasons)


@pytest.mark.parametrize(
    ("damage", "reason"),
    [
        ("not a zip", r"not a zip file|Invalid EPUB archive"),
        ("cut off", r"not a zip file|Invalid EPUB archive"),
        ("locked pages", "DRM protected"),
        ("no reading right", "Permission denied"),
    ],
)
def test_every_tool_gives_the_reason_it_failed(router: BridgeRouter, tmp_path: Path, damage: str, reason: str):
    folder = tmp_path / "in"
    drm = {"META-INF/encryption.xml": DRM.format("OEBPS/a.xhtml")} if damage == "locked pages" else None
    book = write_book(folder / "a.epub", {"a.xhtml": GOOD}, after=drm)
    if damage == "not a zip":
        book.write_bytes(b"hello")
    elif damage == "cut off":
        book.write_bytes(book.read_bytes()[:300])
    elif damage == "no reading right":
        book.chmod(0)
        try:
            book.open("rb").close()
            pytest.skip("this account reads every file")
        except PermissionError:
            pass
    target = {"input_path": str(book), "output_path": str(tmp_path / "o.epub")}
    calls = {
        "merge": lambda: merge(router, folder),
        "convert": lambda: single(router, "epub_convert", book),
        "replace": lambda: replace(router, book, tmp_path / "replaced"),
        "repair preview": lambda: router.call("epub_repair.preview", target),
        "repair": lambda: router.call("epub_repair.apply", target),
    }
    if damage != "locked pages":
        calls |= {
            "compress": lambda: single(router, "epub_compress", book),
            "metadata": lambda: router.call("epub_metadata.read", target),
            "editor": lambda: router.call("epub_content.open", target),
        }
    try:
        for tool, call in calls.items():
            assert re.search(reason, failure_of(call)), tool
    finally:
        book.chmod(stat.S_IRUSR | stat.S_IWUSR)
    assert not (tmp_path / "o.epub").exists()
    assert [path.name for path in folder.iterdir()] == ["a.epub"]


def test_encrypted_fonts_do_not_stop_a_book(router: BridgeRouter, tmp_path: Path):
    book = write_book(
        tmp_path / "in" / "a.epub",
        {"a.xhtml": GOOD},
        files={"f.ttf": ("font/ttf", b"x")},
        after={"META-INF/encryption.xml": DRM.format("OEBPS/f.ttf")},
    )
    repair(router, book, tmp_path / "r.epub")
    assert "좋은 글" in read_pages(Path(merge(router, book.parent)["files"][0]))


def test_replacing_in_an_empty_folder_is_an_error(router: BridgeRouter, tmp_path: Path):
    (tmp_path / "in").mkdir()
    with pytest.raises(BridgeError, match="no EPUB or TXT files found"):
        replace(router, tmp_path / "in" / "none.epub", tmp_path / "out")


def test_converting_a_book_without_pages_is_an_error(router: BridgeRouter, tmp_path: Path):
    book = write_book(tmp_path / "a.epub", {})
    assert "no readable spine" in failure_of(lambda: single(router, "epub_convert", book))
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp949", "utf-16"])
def test_txt_tools_read_the_encoding_of_the_file(router: BridgeRouter, tmp_path: Path, encoding: str):
    (tmp_path / "in").mkdir()
    source = tmp_path / "in" / "a.txt"
    source.write_bytes("첫 문장입니다.\r\n둘째 문장\x0b입니다.\r\n".encode(encoding))
    options = {"source_path": str(source), "output_dir": str(tmp_path / "out"), "title": "책", "toc_entries": []}
    built = run_task(router, "txt_to_epub", {"options": options})
    assert "첫 문장입니다." in read_pages(Path(built["files"][0]))
    merged = merge(router, tmp_path / "in", output_format="txt")
    assert "첫 문장입니다." in Path(merged["files"][0]).read_text("utf-8")
