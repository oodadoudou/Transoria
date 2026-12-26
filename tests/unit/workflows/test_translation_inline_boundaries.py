import asyncio
from dataclasses import replace
import json

import pytest

from tests.unit.formats.test_formats_epub_parser import _write_minimal_epub
from tests.unit.workflows.test_workflows_translation_orchestrator import _build_config
from tests.unit.workflows.test_workflows_translation_runner import FakeTransport, _make_subtask, _model, _ok_body
from transoria.domain import Language
from transoria.llm import LlmClient
from transoria.llm.client import TransportResult
from transoria.prompts import PromptKind, default_preset
from transoria.workflows.translation import ReplacementRule, TranslationSubtaskRunner
from transoria.workflows.translation.orchestrator import _prepare_segments, _scan_and_parse, _segment_metadata
from transoria.workflows.translation.runner import _decode_subtask_payload


def _inline_task(*, tracked=True):
    task = _make_subtask(sources=("First\nemphasis\nending.",))
    if tracked:
        task.request_payload["segments"][0]["inline_slot_count"] = 3
    else:
        task.request_payload["segments"][0].pop("inline_slot_count", None)
    return task


def _runner(responses, *, retries=0):
    transport = FakeTransport(responses=[
        TransportResult(200, _ok_body(json.dumps({"0": text}, ensure_ascii=False)))
        for text in responses
    ])
    runner = TranslationSubtaskRunner(
        client=LlmClient(transport=transport), model=_model(),
        prompt_preset=default_preset(PromptKind.TRANSLATION),
        source_language=Language.ENGLISH, target_language=Language.CHINESE_SIMPLIFIED,
        enable_confidence_check=False, low_confidence_max_retries=retries,
    )
    return runner, transport


@pytest.mark.parametrize("candidate", ["前面强调词后面。", "前面\n强调词\n后面\n额外一行。"])
def test_inline_boundary_loss_is_flagged_even_without_optional_confidence_checks(candidate):
    runner, transport = _runner([candidate])
    result = asyncio.run(runner.run(_inline_task()))
    payload = json.loads(result.response_content)
    assert payload["translations"]["0:0"] == "First\nemphasis\nending."
    assert payload["low_confidence"][0]["inline_candidates"] == [candidate]
    assert "inline_format_boundary_mismatch" in payload["low_confidence"][0]["reasons"]
    assert len(transport.requests) == 1
    system = transport.requests[0]["payload"]["messages"][0]["content"]
    assert "Inline formatting boundaries" in system
    assert "Escaped \\n" in system


def test_inline_boundary_retry_recovers_format_without_replacing_other_segments():
    correct = "前面\n强调词\n后面。"
    runner, transport = _runner(["前面强调词后面。", correct], retries=1)
    result = asyncio.run(runner.run(_inline_task()))
    payload = json.loads(result.response_content)
    assert payload["translations"] == {"0:0": correct}
    assert not payload["low_confidence"]
    assert len(transport.requests) == 2


def test_persistent_missing_boundaries_retain_text_and_stop_at_existing_retry_budget():
    candidate = "前面强调词后面。"
    runner, transport = _runner([candidate, candidate], retries=1)
    result = asyncio.run(runner.run(_inline_task()))
    payload = json.loads(result.response_content)
    assert payload["translations"]["0:0"] == "First\nemphasis\nending."
    assert payload["low_confidence"][0]["inline_candidates"] == [candidate]
    assert "inline_format_boundary_mismatch" in payload["low_confidence"][0]["reasons"]
    assert len(transport.requests) == 2


def test_legacy_payload_and_txt_do_not_infer_inline_format_from_plain_newlines():
    task = _inline_task(tracked=False)
    _, metadata = _decode_subtask_payload(task.request_payload)
    assert metadata[0].inline_slot_count == 0
    runner, transport = _runner(["前面强调词后面。"])
    result = asyncio.run(runner.run(task))
    assert not json.loads(result.response_content)["low_confidence"]
    assert len(transport.requests) == 1


def test_epub_preparation_tracks_only_representable_inline_boundaries(tmp_path):
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    _write_minimal_epub(
        input_dir / "book.epub",
        chapter_body=(
            '<p>Normal <em>emphasis</em> ending.</p>'
            '<p><span class="cap">A</span> story.</p>'
            '<p>Before<?dp n="1"?>after.</p>'
            '<p>Before <ruby>word<rt>reading</rt></ruby>after.</p>'
        ),
    )
    (input_dir / "plain.txt").write_text("ordinary text\nnext line", encoding="utf-8")
    config = replace(
        _build_config(input_dir=input_dir, output_dir=tmp_path / "out"),
        source_language=Language.ENGLISH,
    )
    parsed = _scan_and_parse(input_dir, buffer_epub_archives=False, repair_pages=True)
    prepared, _ = _prepare_segments(parsed, config)
    by_text = {p.original_text: p for p in prepared}
    assert by_text["Normal\nemphasis\nending."].inline_slot_count == 3
    assert by_text["A\nstory."].inline_slot_count == 2
    assert by_text["Beforeafter."].inline_slot_count == 0
    assert by_text["Beforewordafter."].inline_slot_count == 0
    assert by_text["ordinary text"].inline_slot_count == 0
    assert _segment_metadata(by_text["Normal\nemphasis\nending."])["inline_slot_count"] == 3

    rewritten, _ = _prepare_segments(
        parsed,
        replace(config, pre_replacements=(ReplacementRule(src="\n", dst=""),)),
    )
    assert [(p.segment_id, p.original_text) for p in rewritten] == [
        (p.segment_id, p.original_text) for p in prepared
    ]
    assert all(p.inline_slot_count == 0 for p in rewritten)


def _quoted_task():
    task = _make_subtask(sources=("She wrote\n‘a letter’\nthis morning.",))
    task.request_payload["segments"][0]["inline_slot_count"] = 3
    return task


def test_rejoin_only_extra_breaks_outside_unique_inline_quote():
    runner, transport = _runner(["她今天\n早上写了\n‘一封信’\n给他。"], retries=1)
    result = json.loads(asyncio.run(runner.run(_quoted_task())).response_content)
    assert result["translations"] == {"0:0": "她今天早上写了\n‘一封信’\n给他。"}
    assert not result["low_confidence"] and len(transport.requests) == 1


@pytest.mark.parametrize("text", ["她写了\n‘一封信’\n给他。\n无关内容。", "她\n写了\n‘信’和‘诗’\n给他。"])
def test_ambiguous_inline_text_only_becomes_an_editor_candidate(text):
    runner, transport = _runner([text, text], retries=1)
    result = json.loads(asyncio.run(runner.run(_quoted_task())).response_content)
    assert result["translations"]["0:0"] == "She wrote\n‘a letter’\nthis morning."
    assert result["low_confidence"][0]["inline_candidates"] == [text]
    assert len(transport.requests) == 2
    retry = transport.requests[-1]["payload"]["messages"][-1]["content"]
    assert "index 0" in retry and "4 parts" in retry and "exactly 3 parts" in retry


def test_inline_repair_never_rejoins_untracked_text():
    task = _quoted_task()
    task.request_payload["segments"][0].pop("inline_slot_count")
    text = "她今天\n早上写了\n‘一封信’\n给他。"
    runner, _ = _runner([text])
    result = json.loads(asyncio.run(runner.run(task)).response_content)
    assert result["translations"] == {"0:0": text}


def test_inline_repair_survives_epub_write_and_reopen(tmp_path):
    from zipfile import ZipFile

    from lxml import etree

    from transoria.formats.epub_parser import parse_epub_file
    from transoria.formats.epub_writer import write_translated_epub

    source = tmp_path / "source.epub"
    _write_minimal_epub(source, chapter_body='<p>She wrote <em class="accent">‘a letter’</em> this morning.</p>')
    document = parse_epub_file(source)
    row = next(item for item in document.segments if "a letter" in item.text)
    assert row.text == _quoted_task().request_payload["segments"][0]["original_text"]
    runner, _ = _runner(["她今天\n早上写了\n‘一封信’\n给他。"])
    translated = json.loads(asyncio.run(runner.run(_quoted_task())).response_content)["translations"]["0:0"]
    output = write_translated_epub(document, {row.index: translated}, tmp_path / "out",
                                   target_language=Language.CHINESE_SIMPLIFIED)
    with ZipFile(output) as archive:
        root = etree.fromstring(archive.read(row.doc_path))
        [element] = root.xpath('//*[local-name()="em" and @class="accent"]')
        assert (element.getparent().text, element.text, element.tail) == ("她今天早上写了", "‘一封信’", "给他。")
    assert parse_epub_file(output).segments[row.index].text == translated


def test_inline_retry_keeps_chinese_candidate_even_after_source_echo():
    runner, _ = _runner(["She wrote\n‘a letter’\nthis morning.", "今天写了\n一封\n信\n给他。"], retries=1)
    runner = replace(runner, enable_confidence_check=True)
    data = json.loads(asyncio.run(runner.run(_quoted_task())).response_content)
    assert data["low_confidence"][0]["inline_candidates"] == ["今天写了\n一封\n信\n给他。"]


def test_mixed_retry_specifies_only_affected_indices_and_retains_good_row():
    task = _make_subtask(sources=("Done.", *(f"Start {i}\nitalic\nend." for i in range(4))))
    for row in task.request_payload["segments"][1:]:
        row["inline_slot_count"] = 3

    def reply(entries):
        raw = "\n".join(json.dumps({str(key): value}) for key, value in entries.items())
        return TransportResult(200, _ok_body(raw))

    runner, transport = _runner([], retries=1)
    transport.responses.extend([
        reply({0: "完成。", **{i: f"第{i}处斜体结束。" for i in range(1, 5)}}),
        reply({i: f"第{i}处\n斜体\n结束。" for i in range(1, 5)}),
    ])
    result = json.loads(asyncio.run(runner.run(task)).response_content)
    assert len(transport.requests) == 2 and not result["low_confidence"]
    prompt = transport.requests[-1]["payload"]["messages"][-1]["content"]
    assert "index 0:" not in prompt and "Done." not in prompt
    assert all(f"index {i}: received 1 part, return exactly 3 parts" in prompt for i in range(1, 5))
    assert result["translations"]["0:0"] == "完成。"
    assert result["translations"]["0:4"] == "第4处\n斜体\n结束。"
