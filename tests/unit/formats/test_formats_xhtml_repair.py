from __future__ import annotations

import pytest
from lxml import etree

from transoria.formats import xhtml_repair
from transoria.formats.xhtml_repair import repair_xhtml

KOREAN = "그날 밤 그는 돌아오지 않았다. 문은 열려 있었다."
JAPANESE = "髙橋は①番の部屋で～と言った。山﨑も頷いた。"
CHINESE = "那天夜里他没有回来，門開著，鎔化。"


def page(text: str, encoding: str | None) -> str:
    declaration = f'<?xml version="1.0" encoding="{encoding}"?>' if encoding else ""
    return f"{declaration}<html><head><title>t</title></head><body><p>{text}</p><p>끝<br></p></body></html>"


def words(raw: bytes) -> str:
    return "".join(etree.fromstring(repair_xhtml(raw)).find(".//{*}body").itertext())


@pytest.mark.parametrize(
    ("text", "declared", "written"),
    [
        (KOREAN, "utf-8", "cp949"),
        (KOREAN, "euc-kr", "cp949"),
        (KOREAN + "똠", "euc-kr", "cp949"),
        (KOREAN, None, "cp949"),
        (KOREAN, "euc-kr", "utf-8"),
        (JAPANESE, "Shift_JIS", "cp932"),
        (JAPANESE, "x-sjis", "cp932"),
        (CHINESE, "gb2312", "gb18030"),
        ("It’s the end — “really”.", "utf-8", "cp1252"),
        ("그는", "euc-kr", "utf-8"),
        ("café", "gbk", "utf-8"),
        ("천천히", None, "cp949"),
        ("천천히", "utf-8", "cp949"),
        ("部屋で言った。", "iso-2022-jp", "iso-2022-jp"),
        (KOREAN, "hex", "cp949"),
        ("plain", "utf-16", "ascii"),
        ("plain!", "utf-16", "ascii"),
    ],
)
def test_the_encoding_a_page_is_written_in_is_found(text: str, declared: str | None, written: str):
    raw = page(text, declared).replace("끝", "").encode(written)
    assert words(raw) == text


@pytest.mark.parametrize(
    ("text", "encoding"),
    [(KOREAN, "utf-8"), ("Café. It|s the end.", "utf-8"), (KOREAN, "euc-kr"), (JAPANESE, "Shift_JIS")],
)
@pytest.mark.parametrize("fault", [b"\x92", b"\xff", b"\xb0"])
def test_a_stray_byte_does_not_change_the_rest_of_the_page(text: str, encoding: str, fault: bytes):
    codec = {"euc-kr": "cp949", "Shift_JIS": "cp932"}.get(encoding, encoding)
    raw = page(f"{text} STRAY ", encoding).replace("끝", "").encode(codec).replace(b"STRAY", fault)
    assert text in words(raw)


def test_markup_the_browser_reading_cannot_take_is_reported_as_an_invalid_page(monkeypatch: pytest.MonkeyPatch):
    def fail(text: str):
        raise AssertionError

    monkeypatch.setattr(xhtml_repair, "_browser_root", fail)
    with pytest.raises(ValueError, match="a.xhtml"):
        repair_xhtml(b"<html><body><p>x</div></body></html>", "a.xhtml")
