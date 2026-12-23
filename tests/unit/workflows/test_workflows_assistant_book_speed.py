"""Accepting an edit reads only what changed, and gives exactly what a full parse gives."""

from __future__ import annotations

import os
import random
import zipfile
from collections import OrderedDict
from pathlib import Path

import pytest

from tests.unit.workflows.test_workflows_assistant_files import _CONTAINER, _page
from transoria.formats import epub_parser
from transoria.formats.epub_parser import build_elem_path_map, parse_epub_file, parse_xhtml_or_html, read_archive_entry
from transoria.formats.epub_writer import write_epub_to_path
from transoria.workflows.assistant import books
from transoria.workflows.assistant.books import load_book, write_book_edits

_CLONE = '<p lang="ko" style="opacity:0.50;">원문 {}</p>'


@pytest.fixture(autouse=True)
def cold(monkeypatch):
    monkeypatch.setattr(books, "_cache", {})
    monkeypatch.setattr(books, "_chapters", OrderedDict(), raising=False)
    monkeypatch.setattr(books, "_chapters_cost", 0, raising=False)


def _book(path: Path, pages: list[str], *, spine: list[int] | None = None, nav: bool = False, ncx: bool = False) -> Path:
    items = "".join(f'<item id="p{n}" href="p{n}.xhtml" media-type="application/xhtml+xml"/>' for n in range(len(pages)))
    items += '<item id="nav" href="nav.xhtml" properties="nav" media-type="application/xhtml+xml"/>' if nav else ""
    items += '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>' if ncx else ""
    refs = "".join(f'<itemref idref="p{n}"/>' for n in (spine or range(len(pages))))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", _CONTAINER)
        archive.writestr("OEBPS/book.opf", (
            '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata/>'
            f'<manifest>{items}</manifest><spine{" toc=" + chr(34) + "ncx" + chr(34) if ncx else ""}>{refs}</spine></package>'))
        for n, body in enumerate(pages):
            archive.writestr(f"OEBPS/p{n}.xhtml", _page(body))
        if nav:
            archive.writestr("OEBPS/nav.xhtml", _page('<nav><ol><li><a href="p0.xhtml">目录一</a></li></ol></nav>'))
        if ncx:
            archive.writestr("OEBPS/toc.ncx", (
                '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap><navPoint id="a">'
                '<navLabel><text>导航一</text></navLabel><content src="p0.xhtml"/></navPoint></navMap></ncx>'))
    return path


def _full_parse(path: Path) -> list[tuple[str, int, str, bool]]:
    """The reading rule written out plainly, with no reuse between chapters."""
    document = parse_epub_file(path)
    numbers: dict[str, int] = {}
    clones: dict[str, list[str]] = {}
    rows = []
    with zipfile.ZipFile(path) as archive:
        for segment in document.segments:
            if segment.doc_path not in numbers:
                numbers[segment.doc_path] = len(numbers)
                root = parse_xhtml_or_html(read_archive_entry(archive, segment.doc_path))
                paths = build_elem_path_map(root)
                clones[segment.doc_path] = [paths[e] for e in root.iter()
                                            if isinstance(e.tag, str) and "opacity:0.50" in e.get("style", "")]
            original = any(segment.block_path == c or segment.block_path.startswith(c + "/") for c in clones[segment.doc_path])
            rows.append((f"{numbers[segment.doc_path]}:{segment.index}", segment.index, segment.text, original))
    return rows


def _count_parses(monkeypatch) -> list[str]:
    parsed: list[str] = []
    parse = epub_parser.append_xhtml_segments

    def spy(archive, doc_path, *args, **kwargs):
        parsed.append(doc_path)
        return parse(archive, doc_path, *args, **kwargs)

    monkeypatch.setattr(epub_parser, "append_xhtml_segments", spy)
    return parsed


@pytest.mark.parametrize("chapters", [40, 1500])
def test_one_edit_parses_only_its_own_chapter(tmp_path, monkeypatch, chapters):
    path = _book(tmp_path / "book.epub", [f"<p>第{n}章。</p>" for n in range(chapters)])
    load_book(path)
    parsed = _count_parses(monkeypatch)
    recorded: list = []
    assert write_book_edits(path, {"7:7": ("第7章。", "第七章。")}, record_revision=lambda *row: recorded.append(row)) == []
    assert load_book(path).segments[7].dst == "第七章。"
    assert set(parsed) == {"OEBPS/p7.xhtml"} and len(parsed) == 2
    assert recorded[0][2] == {"7:7": "第七章。"}


def test_the_chapter_cache_stays_within_its_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(books, "MAX_CACHED_TEXT", 2000)
    path = _book(tmp_path / "book.epub", [f"<p>第{n}章。</p>" for n in range(40)])
    expected = [f"第{n}章。" for n in range(40)]
    assert [item.dst for item in load_book(path).segments] == expected
    assert 0 < books._chapters_cost == sum(chapter.cost for chapter in books._chapters.values()) <= 2000
    assert write_book_edits(path, {"0:0": ("第0章。", "序章。")}) == []
    assert [item.dst for item in load_book(path).segments] == ["序章。", *expected[1:]]


def test_old_editions_of_a_book_are_not_kept(tmp_path):
    path = _book(tmp_path / "book.epub", ["<p>第0版。</p>"])
    other = _book(tmp_path / "other.epub", ["<p>别的书。</p>"])
    load_book(other)
    for n in range(10):
        assert load_book(path).segments[0].dst == f"第{n}版。"
        write_book_edits(path, {"0:0": (f"第{n}版。", f"第{n + 1}版。")})
    assert sorted(key[0] for key in books._cache) == sorted([str(path), str(other)])


def test_a_write_that_touches_another_chapter_is_not_recorded_as_the_edit(tmp_path, monkeypatch):
    path = _book(tmp_path / "book.epub", ["<p>甲。</p>", "<p>乙。</p>"])
    load_book(path)
    write = books.write_epub_to_path

    def damaged(document, translations, output):
        write(document, translations, output)
        whole = parse_epub_file(output, buffer_archive=True)
        write(whole, {1: "被改坏。"}, output)

    monkeypatch.setattr(books, "write_epub_to_path", damaged)
    recorded: list = []
    write_book_edits(path, {"0:0": ("甲。", "丙。")}, record_revision=lambda *row: recorded.append(row))
    assert recorded == []


@pytest.mark.parametrize("seed", range(12))
def test_random_edits_match_a_full_parse_and_a_full_write(tmp_path, seed):
    rng = random.Random(seed)
    # Identical, empty and bilingual chapters; repeated spine entries; tables of contents in and out of the spine.
    makers = [
        lambda: "<p>相同章节。</p><p>相同章节。</p>",
        lambda: "<div></div>",
        lambda: "".join(_CLONE.format(n) + f"<p>译文{rng.random()}</p>" for n in range(3)),
        lambda: f"<h1>标题</h1><p>他说<b>好{rng.randint(0, 9)}</b>。<br/>然后走了。</p><div>直排<p>段落</p>尾巴</div>",
        lambda: "<p><ruby>敏智<rt>민지</rt></ruby>来了。</p>",
    ]
    pages = [rng.choice(makers)() for _ in range(9)]
    spine = [*range(9), 3] if seed % 3 == 0 else None
    path = _book(tmp_path / "book.epub", pages, spine=spine, nav=seed % 2 == 0, ncx=seed % 4 < 2)
    for step in range(6):
        rows = _full_parse(path)
        assert books._epub_ids(path) == (rows, any(row[3] for row in rows))
        chosen = rng.sample(rows, min(len(rows), rng.choice([1, 2, 8])))
        edits = {sid: (text, text + f"改{step}") for sid, _, text, _ in chosen}
        expected = tmp_path / "expected.epub"
        write_epub_to_path(parse_epub_file(path, buffer_archive=True),
                           {index: edits[sid][1] for sid, index, _, _ in chosen}, expected)
        missing = {"99:99": ("没有", "x")}
        assert write_book_edits(path, {**edits, **missing}) == ["99:99"]
        assert path.read_bytes() == expected.read_bytes()


def test_an_edition_saved_in_the_same_instant_is_not_mistaken_for_the_one_before(tmp_path: Path) -> None:
    book = tmp_path / "book.txt"
    for text in ("他挥手。", "他招手。", "他摆手。"):
        edition = tmp_path / "edition.txt"
        edition.write_text(text, encoding="utf-8")
        os.utime(edition, ns=(1_000_000_000, 1_000_000_000))
        os.replace(edition, book)
        assert [segment.dst for segment in load_book(book).segments] == [text]
