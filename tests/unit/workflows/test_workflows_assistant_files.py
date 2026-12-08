from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

from transoria.llm.tools import ToolCall
from transoria.workflows.assistant import epub_ops
from transoria.workflows.assistant.books import backup_copy, load_book, write_book_edits
from transoria.workflows.assistant.tables import RowChange, TableData, apply_glossary, load_xlsx, write_xlsx
from transoria.workflows.assistant.tools import run_tool
from transoria.workflows.assistant.workspace import BookInfo, TableInfo, Workspace

_CONTAINER = (
    '<?xml version="1.0"?><container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
    '<rootfiles><rootfile full-path="OEBPS/book.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'
)
_OPF = (
    '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
    '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">b</dc:identifier><dc:title>B</dc:title>'
    '<dc:language>zh</dc:language></metadata><manifest>'
    '<item id="one" href="one.xhtml" media-type="application/xhtml+xml"/>'
    '<item id="two" href="two.xhtml" media-type="application/xhtml+xml"/>'
    '</manifest><spine><itemref idref="one"/><itemref idref="two"/></spine></package>'
)


def _page(body: str) -> str:
    return f'<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'


def write_epub(path: Path, one: str, two: str = "<p>第二章。</p>") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", _CONTAINER)
        archive.writestr("OEBPS/book.opf", _OPF)
        archive.writestr("OEBPS/one.xhtml", _page(one))
        archive.writestr("OEBPS/two.xhtml", _page(two))
    return path


def test_translated_epub_reads_by_chapter_and_writes_one_segment(tmp_path: Path) -> None:
    path = write_epub(tmp_path / "book.epub", "<p>敏智进来了。</p><p>他笑了。</p>")

    book = load_book(path)

    assert not book.bilingual
    assert [(item.local_id, item.src, item.dst) for item in book.segments] == [
        ("0:0", "", "敏智进来了。"),
        ("0:1", "", "他笑了。"),
        ("1:2", "", "第二章。"),
    ]
    assert write_book_edits(path, {"0:1": ("他笑了。", "她笑了。"), "1:2": ("别的", "x")}) == ["1:2"]
    assert [item.dst for item in load_book(path).segments] == ["敏智进来了。", "她笑了。", "第二章。"]
    with zipfile.ZipFile(path) as archive:
        assert "<p>她笑了。</p>" in archive.read("OEBPS/one.xhtml").decode()


def test_bilingual_epub_pairs_the_original_with_its_translation(tmp_path: Path) -> None:
    clone = '<p lang="ko" style="opacity:0.50;">{}</p>'
    path = write_epub(
        tmp_path / "bilingual.epub",
        clone.format("민지가 웃었다.") + "<p>他笑了。</p>" + clone.format("끝.") + "<p>完。</p>",
    )

    book = load_book(path)

    assert book.bilingual
    assert [(item.src, item.dst) for item in book.segments[:2]] == [("민지가 웃었다.", "他笑了。"), ("끝.", "完。")]
    write_book_edits(path, {book.segments[0].local_id: ("他笑了。", "她笑了。")})
    assert [(item.src, item.dst) for item in load_book(path).segments[:1]] == [("민지가 웃었다.", "她笑了。")]


def test_txt_keeps_blank_lines_and_encoding(tmp_path: Path) -> None:
    path = tmp_path / "book.txt"
    path.write_bytes("第一行\r\n\r\n他笑了。\r\n".encode("gb18030"))

    book = load_book(path)

    assert [(item.local_id, item.dst) for item in book.segments] == [("0:0", "第一行"), ("0:2", "他笑了。")]
    assert write_book_edits(path, {"0:2": ("他笑了。", "她笑了。")}) == []
    assert path.read_bytes() == "第一行\r\n\r\n她笑了。\r\n".encode("gb18030")
    assert backup_copy(path).name == "book.backup.txt" and backup_copy(path).name == "book.backup-2.txt"


def _xlsx(path: Path) -> Path:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["src", "dst", "info", "count"])
    sheet.append(["민지", "民智", "female", 3])
    sheet.append(["치웅", "治雄", "", 1])
    workbook.save(path)
    return path


def test_xlsx_rows_update_add_and_delete_by_content(tmp_path: Path) -> None:
    path = _xlsx(tmp_path / "glossary.xlsx")
    table = load_xlsx(path)
    assert table.headers == ("src", "dst", "info", "count")
    assert table.rows[0] == ("민지", "民智", "female", "3")
    assert table.glossary_records() == [
        {"src": "민지", "dst": "民智", "info": "female"},
        {"src": "치웅", "dst": "治雄", "info": ""},
    ]

    stale = write_xlsx(
        path,
        [
            RowChange(before=("치웅", "治雄", "", "1"), after=None),
            RowChange(before=("민지", "民智", "female", "3"), after=("민지", "敏智", "female", "3")),
            RowChange(before=None, after=("이치웅", "李治雄", "male", "")),
            RowChange(before=("없음", "", "", ""), after=None),
        ],
    )

    assert stale == [3]
    rows = [[cell.value for cell in row] for row in load_workbook(path).active.iter_rows()]
    assert rows == [["src", "dst", "info", "count"], ["민지", "敏智", "female", 3], ["이치웅", "李治雄", "male", None]]


def test_glossary_records_keep_their_other_fields() -> None:
    records = [{"src": "민지", "dst": "民智", "info": "", "regex": False, "enabled": False}]

    updated, stale = apply_glossary(
        records,
        [RowChange(before=("민지", "民智", ""), after=("민지", "敏智", "")), RowChange(before=None, after=("치웅", "治雄", ""))],
    )

    assert stale == []
    assert updated == [
        {"src": "민지", "dst": "敏智", "info": "", "regex": False, "enabled": False},
        {"src": "치웅", "dst": "治雄", "info": "", "enabled": True},
    ]


def _call(name: str, **arguments) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=arguments)


def test_table_tools_read_and_propose_row_changes() -> None:
    data = TableData(headers=("src", "dst", "info"), rows=(("민지", "民智", ""), ("치웅", "治雄", "")))
    workspace = Workspace.build([], [TableInfo("3", "术语表.xlsx", "xlsx", data)])

    read = run_tool(workspace, _call("table_read", table="3", query="민"))
    assert "row 1: 민지 | 民智 | " in read.text and "row 2" not in read.text and read.summary == "1"

    edit = run_tool(
        workspace,
        _call(
            "table_edit",
            table="3",
            reason="外部建议",
            edits=[
                {"action": "update", "row": 1, "values": {"dst": "敏智"}},
                {"action": "delete", "row": 2},
                {"action": "add", "values": {"src": "이치웅", "dst": "李治雄"}},
                {"action": "update", "row": 1, "values": {"note": "x"}},
                {"action": "update", "row": 9},
            ],
        ),
    )

    assert [(item.before, item.after) for item in edit.proposals] == [
        (("민지", "民智", ""), ("민지", "敏智", "")),
        (("치웅", "治雄", ""), None),
        (None, ("이치웅", "李治雄", "")),
    ]
    assert {item.group for item in edit.proposals} == {"术语表.xlsx · 外部建议"}
    assert "unknown columns note" in edit.text and "row must be a row number" in edit.text
    assert not run_tool(workspace, _call("table_read", table="9")).ok


def test_translation_only_books_gate_against_the_old_translation(tmp_path: Path) -> None:
    book = BookInfo("2", "book.epub", "epub", None, None, path=tmp_path / "book.epub")
    workspace = Workspace.build([(book, [{"segment_id": "0:0", "src": "", "dst": "他笑了。\n然后走了。"}])])

    outcome = run_tool(
        workspace,
        _call(
            "propose_edits",
            edits=[{"segment_id": "2/0:0", "old": "他笑", "new": "她笑", "issue": "gender", "reason": "x"}],
        ),
    )

    assert [item.suggested_dst for item in outcome.proposals] == ["她笑了。\n然后走了。"]
    assert "translation only" in run_tool(workspace, _call("overview")).text
    assert "[2/0:0]\n他笑了。" in run_tool(workspace, _call("read", segment_id="2/0:0")).text


def test_epub_operations_preview_and_apply(tmp_path: Path) -> None:
    path = write_epub(tmp_path / "book.epub", "<p>敏智進來了。<span>他</span>笑了。</p>")
    info = BookInfo("4", "book.epub", "epub", None, None, path=path)
    workspace = Workspace.build([(info, [])])

    assert "issues: 0" in run_tool(workspace, _call("epub_check", book="4")).text
    proposed = run_tool(workspace, _call("epub_fix", book="4", operation="chinese_script", conversion="t2s", reason="繁转简"))
    assert proposed.proposals[0].count >= 1 and proposed.proposals[0].files == ("OEBPS/one.xhtml",)
    assert not run_tool(workspace, _call("epub_fix", book="9", operation="clean_spans", reason="x")).ok

    epub_ops.apply(path, "chinese_script", {"conversion": "t2s"})
    assert "进来" in load_book(path).segments[0].dst

def test_editor_save_during_assistant_book_edit_is_preserved(tmp_path: Path, monkeypatch) -> None:
    from transoria.workflows.assistant import books

    path = write_epub(tmp_path / "edition.epub", "<p>第一章。</p>")
    writer = books.write_epub_to_path

    def external_save(document, translations, candidate):
        writer(document, translations, candidate)
        write_epub(path, "<p>编辑器刚保存的新版本。</p>")

    monkeypatch.setattr(books, "write_epub_to_path", external_save)
    with pytest.raises(ValueError, match="文件已变化"):
        write_book_edits(path, {"0:0": ("第一章。", "第一卷。")})
    assert load_book(path).segments[0].dst == "编辑器刚保存的新版本。"
