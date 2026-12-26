"""Books with faulty pages: new tasks read all of their text, older tasks keep the segments they were made with."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from tests.unit.bridge.test_bridge_handlers_proofreading import _make_service
from tests.unit.tools.test_epub_tools_broken_books import BROKEN_PAGES, END, GOOD, HEAD, read_pages, write_book
from tests.unit.workflows import test_workflows_glossary_orchestrator as glossary_tests
from tests.unit.workflows import test_workflows_translation_orchestrator as translation_tests
from transoria.bridge.handlers.proofreading import register
from transoria.bridge.router import BridgeRouter
from transoria.domain import TaskStatus
from transoria.formats.epub_parser import parse_epub_file
from transoria.formats.xhtml_repair import REPAIRED_PAGES, repair_xhtml
from transoria.workflows.glossary import orchestrator as glossary
from transoria.workflows.translation import orchestrator as translation

LAST = "신해범 마지막 글"
PAGES = {"a.xhtml": f"{HEAD}<p>첫째 글</p>{END}<p>{LAST}</p>", "b.xhtml": GOOD}
PREFIX = translation_tests._PREFIX


def folder(tmp_path: Path, pages: dict[str, str | bytes] = PAGES) -> Path:
    write_book(tmp_path / "in" / "책.epub", pages)
    return tmp_path / "in"


def translate(tmp_path: Path, cache: Path, transport: translation_tests.EchoTranslateTransport, **options: object):
    config = translation_tests._build_config(
        input_dir=tmp_path / "in", output_dir=tmp_path / "out", chunk_size=1, **options
    )
    return asyncio.run(translation_tests._new_orchestrator(transport, cache).run(config))


def forget_repair(root: Path, orchestrator) -> None:
    cache = orchestrator(None, root).cache
    record = cache.load_record("task-0000")
    metadata = {key: value for key, value in record.metadata.items() if key != REPAIRED_PAGES}
    cache.save_task(replace(record, metadata=metadata))


@pytest.mark.parametrize("name", BROKEN_PAGES)
def test_a_new_translation_holds_all_text_of_a_broken_page(tmp_path: Path, name: str):
    page, words = BROKEN_PAGES[name]
    book = folder(tmp_path, {"a.xhtml": page, "b.xhtml": GOOD}) / "책.epub"
    before = book.read_bytes()
    result = translate(tmp_path, tmp_path / "cache", translation_tests.EchoTranslateTransport(), bilingual=True)
    assert result.final_status is TaskStatus.COMPLETED
    for output in (*result.translated_outputs, *result.bilingual_outputs):
        text = read_pages(output)
        assert PREFIX in text
        for word in (*words, "좋은 글"):
            assert word in text
    assert book.read_bytes() == before


def test_a_correct_book_is_read_as_before(tmp_path: Path):
    book = folder(tmp_path, {"a.xhtml": GOOD, "b.xhtml": f"{HEAD}<div>글<br/>둘 <b>셋</b></div>{END}"}) / "책.epub"
    document = parse_epub_file(book, repair_page=repair_xhtml)
    assert document.segments == parse_epub_file(book).segments
    assert not document.repaired_pages


def test_a_page_beyond_repair_is_still_read(tmp_path: Path):
    def refuse(raw: bytes, name: str) -> bytes:
        raise ValueError(name)

    book = folder(tmp_path) / "책.epub"
    assert parse_epub_file(book, repair_page=refuse).segments == parse_epub_file(book).segments


@pytest.mark.parametrize("made_before", [True, False])
def test_a_continued_and_a_proofread_task_keep_their_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made_before: bool
):
    folder(tmp_path)
    service = _make_service(tmp_path)
    root = service.cache.root
    if made_before:
        monkeypatch.setattr(translation, "repair_xhtml", lambda raw, name: raw)
    first = translate(tmp_path, root, translation_tests.EchoTranslateTransport(forced_failure_chunks=(0,)))
    assert first.final_status is TaskStatus.FAILED
    monkeypatch.undo()
    if made_before:
        forget_repair(root, translation_tests._new_orchestrator)

    again = translation_tests.EchoTranslateTransport()
    result = translate(tmp_path, root, again)
    assert result.final_status is TaskStatus.COMPLETED
    assert len(again.requests) == 1
    whole = "" if made_before else f"{PREFIX}{LAST}"
    assert read_pages(result.translated_outputs[0]).split("\n") == [f"{PREFIX}첫째 글{whole}", f"{PREFIX}좋은 글"]

    router = BridgeRouter()
    register(router, service=service)
    items = router.call("proofreading.load_snapshot", {"task_id": "task-0000"})["items"]
    last = next(item for item in items if item["src"] == "좋은 글")
    router.call(
        "proofreading.update_segment", {"task_id": "task-0000", "segment_id": last["segment_id"], "dst": "校对后"}
    )
    regenerated = router.call("proofreading.regenerate_outputs", {"task_id": "task-0000"})
    assert not regenerated["failed_files"]
    text = read_pages(Path(regenerated["translated_files"][0]))
    assert text.split("\n") == [f"{PREFIX}첫째 글{whole}", "校对后"]


@pytest.mark.parametrize("made_before", [True, False])
def test_glossary_extraction_reads_the_whole_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, made_before: bool):
    folder(tmp_path, {**PAGES, "b.xhtml": GOOD.replace("좋은", "신해범")})

    def extract(**options: object):
        transport = glossary_tests.CandidateEmittingTransport(**options)
        config = replace(glossary_tests._config(tmp_path / "in", tmp_path / "out"), chunk_char_limit=12)
        result = asyncio.run(glossary_tests._new_orchestrator(transport, tmp_path / "cache").run(config))
        return result, "".join(json.dumps(transport.requests, ensure_ascii=False).split())

    if made_before:
        monkeypatch.setattr(glossary, "repair_xhtml", lambda raw, name: raw)
    result, sent = extract(forced_failures=(0,))
    assert result.final_status is TaskStatus.FAILED
    assert ("마지막글" in sent) is not made_before
    monkeypatch.undo()
    if made_before:
        forget_repair(tmp_path / "cache", glossary_tests._new_orchestrator)
    result, _ = extract()
    assert result.final_status is TaskStatus.COMPLETED
    rows = json.loads(next((tmp_path / "out").rglob("*.json")).read_text(encoding="utf-8"))
    assert {row["src"]: row["frequency"] for row in rows}["신해범"] == (1 if made_before else 2)
