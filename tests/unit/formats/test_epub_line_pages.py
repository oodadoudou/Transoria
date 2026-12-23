"""Pages whose text is bare lines kept apart by ``<br>``, with no paragraph elements."""

import re
import zipfile

import pytest

from tests.unit.formats.test_formats_epub_parser import _write_minimal_epub
from transoria.domain import Language
from transoria.formats.epub_parser import EpubTextKind, parse_epub_file
from transoria.formats.epub_writer import write_bilingual_epub, write_translated_epub
from transoria.workflows.assistant.books import load_book, write_book_edits

RUBY = "<ruby>{}<rt>{}</rt></ruby>"
PAGE = f"""
  <span id="start"></span>　<br/>
  『手紙を書いた。』<br/>
  　男は{RUBY.format("洒落", "しゃれ")}た帽子を{RUBY.format("被", "かぶ")}った。<br/>
  <br/>
  　{RUBY.format("呟", "つぶや")}いて、外へ出た。<br/>
  　最後の行。"""
TEXTS = ["『手紙を書いた。』", "男は洒落た帽子を被った。", "呟いて、外へ出た。", "最後の行。"]


def _body(document):
    return [segment for segment in document.segments if segment.kind is EpubTextKind.BODY]


def _parse(tmp_path, body, **options):
    return parse_epub_file(_write_minimal_epub(tmp_path / "book.epub", chapter_body=body), **options)


def _page(path):
    with zipfile.ZipFile(path) as archive:
        return archive.read("OEBPS/Text/chapter.xhtml").decode()


def _visible(page):
    page = re.sub(r"\s*\n\s*(?=[^\s])", lambda m: "　" if "　" in m[0] else "", page[page.index("<body") :])
    return [re.sub(r"<[^>]+>", "", line) for line in re.split(r"<br\s*/>", page)]


def test_each_line_is_one_segment(tmp_path):
    assert [segment.text for segment in _body(_parse(tmp_path, PAGE))] == TEXTS


def test_translation_keeps_lines_indents_and_blank_lines(tmp_path):
    document = _parse(tmp_path, PAGE)
    written = write_translated_epub(
        document, {segment.index: f"译{i}" for i, segment in enumerate(_body(document))},
        tmp_path / "out", target_language=Language.CHINESE_SIMPLIFIED,
    )
    assert _visible(_page(written)) == ["　", "译0", "　译1", "", "　译2", "　译3"]
    assert [segment.text for segment in _body(parse_epub_file(written))] == ["译0", "译1", "译2", "译3"]


def test_bilingual_pairs_every_line_inside_one_body(tmp_path):
    document = _parse(tmp_path, PAGE)
    written = write_bilingual_epub(
        document, {segment.index: f"译{i}" for i, segment in enumerate(_body(document))},
        tmp_path / "out", source_language=Language.JAPANESE, target_language=Language.CHINESE_SIMPLIFIED,
    )
    page = _page(written)
    assert page.count("<body") == 1 and page.count("<rt>") == 3
    assert _visible(page) == [
        "　", "『手紙を書いた。』", "译0", "　男は洒落しゃれた帽子を被かぶった。", "　译1", "",
        "　呟つぶやいて、外へ出た。", "　译2", "　最後の行。", "　译3",
    ]
    book = load_book(written)
    assert [(row.src, row.dst) for row in book.segments[:4]] == [(text, f"译{i}") for i, text in enumerate(TEXTS)]


def test_an_edit_changes_only_its_own_line(tmp_path):
    path = _write_minimal_epub(tmp_path / "book.epub", chapter_body="　一行目。<br/>\n　二行目。<br/>\n　三行目。")
    rows = load_book(path).segments
    before = _page(path)
    assert write_book_edits(path, {rows[1].local_id: ("二行目。", "改后的第二行。")}) == []
    assert _page(path).split("<body>")[1].strip() == before.split("<body>")[1].strip().replace("二行目。", "改后的第二行。")


@pytest.mark.parametrize("body, texts", [
    ("<h2>一章</h2>朝だ。<br/>夜だ。", ["一章", "朝だ。", "夜だ。"]),
    ("前書き<br/><div>この話は長い。<br/>まだ続く。</div>後書き", ["前書き", "この話は長い。", "まだ続く。", "後書き"]),
    ("朝だ。<hr/>夜だ。<br/>", ["朝だ。", "夜だ。"]),
    ("<b>朝だ。<br/>夜だ。</b><br/>昼だ。", ["朝だ。", "夜だ。", "昼だ。"]),
    ("朝だ。<br>夜だ。<br>昼だ。", ["朝だ。", "夜だ。", "昼だ。"]),
    ("朝だ。<br/>夜だ。<br>昼だ。<b>また</b>朝。<br/>", ["朝だ。", "夜だ。", "昼だ。\nまた\n朝。"]),
    ('朝<br/><a href="#x"><div>昼</div><b>夜</b></a>川<br/>', ["朝", "昼", "夜\n川"]),
    ("朝だ。<!-- x --><br/>夜だ。", ["朝だ。", "夜だ。"]),
])
def test_line_pages_with_other_markup(tmp_path, body, texts):
    document = _parse(tmp_path, body)
    assert [segment.text for segment in _body(document)] == texts
    written = write_translated_epub(
        document, {segment.index: f"译{i}" for i, segment in enumerate(_body(document))},
        tmp_path / "out", target_language=Language.CHINESE_SIMPLIFIED,
    )
    assert [segment.text for segment in _body(parse_epub_file(written))] == [f"译{i}" for i in range(len(texts))]


@pytest.mark.parametrize("bilingual", [False, True])
def test_a_line_starting_inside_a_shared_style_stays_after_the_line_before_it(tmp_path, bilingual):
    document = _parse(tmp_path, "<b>朝だ。<br/>夜</b>だ。<br/>昼だ。")
    translations = {segment.index: text for segment, text in zip(_body(document), ["早。", "夜。", "午。"], strict=True)}
    if bilingual:
        written = write_bilingual_epub(document, translations, tmp_path / "out", source_language=Language.JAPANESE,
                                       target_language=Language.CHINESE_SIMPLIFIED)
        expected = ["朝だ。", "早。", "夜だ。", "夜。", "昼だ。", "午。"]
    else:
        written = write_translated_epub(document, translations, tmp_path / "out", target_language=Language.CHINESE_SIMPLIFIED)
        expected = ["早。", "夜。", "午。"]
    assert _visible(_page(written)) == expected


@pytest.mark.parametrize("line, shown", [
    ("<ruby>昼<rt>あ</rt>夜<rt>い</rt></ruby>", "<ruby>昼<rt>あ</rt>夜<rt>い</rt></ruby>"),
    ("<i>先<br/><ruby>夜<rt>よ</rt></ruby>だ</i>ね", "夜だね"),
    ("夜<i>昼<b><p></p>川</b></i>", "夜昼"),
])
def test_an_original_line_is_whole_and_outside_ruby(tmp_path, line, shown):
    document = _parse(tmp_path, f"朝だ。<br/>{line}<br/>")
    written = write_bilingual_epub(
        document, {segment.index: f"译{i}" for i, segment in enumerate(_body(document))}, tmp_path / "out",
        source_language=Language.JAPANESE, target_language=Language.CHINESE_SIMPLIFIED,
    )
    page = _page(written)
    clones = re.findall(r'<span style="opacity:0.50;"[^>]*>(.*?)</span>', page)
    assert clones.count(shown) == 1
    assert not re.search(r"<ruby>(?:(?!</ruby>).)*<span", page, re.S)
    assert "".join(clones).count("川") <= 1


@pytest.mark.parametrize("body", [
    "<p>一行目。<br/>二行目。</p><p>次の段落。</p>",
    "<div>一行目。<br/>二行目。</div><div>次の段落。</div>",
    "表題<br/><p>本文の段落。</p>",
    "* * *<br/><div>長い本文の段落がここにある。</div><div>もう一つの段落。</div>",
    "<div><div>表題<br/>著者</div></div>",
    "改行のない本文。",
])
def test_every_other_page_is_read_as_before(tmp_path, body):
    assert _parse(tmp_path, body).segments == _parse(tmp_path, body, split_lines=False).segments
