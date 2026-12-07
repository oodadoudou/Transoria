from __future__ import annotations

import pytest

from transoria.domain import Language
from transoria.llm.tools import ToolCall
from transoria.workflows.translation.agent_tools import BookIndex, batch_positions, run_tool


def _index() -> BookIndex:
    items = [
        {"segment_id": "0:0", "src": "민지가 들어왔다.", "dst": "敏智进来了。"},
        {"segment_id": "0:1", "src": "민지가 웃었다.", "dst": "民智笑了。", "tags": ["term_inconsistency"]},
        {"segment_id": "0:2", "src": "그가 떠났다.", "dst": "他离开了。"},
        {"segment_id": "1:0", "src": "민지는 잤다.", "dst": "敏智睡了。"},
    ]
    return BookIndex.from_snapshot(
        items,
        [{"src": "민지", "dst": "敏智", "info": "female"}],
        source_language=Language.KOREAN,
        target_language=Language.CHINESE_SIMPLIFIED,
    )


def _call(name: str, **arguments) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=arguments)


def test_search_counts_and_pages() -> None:
    outcome = run_tool(_index(), _call("search", query="민지", field="src", limit=2))

    assert outcome.summary == "3"
    assert "0:0 |" in outcome.text and "0:1 |" in outcome.text and "1:0 |" not in outcome.text
    assert "total 3, showing 1-2" in outcome.text


def test_search_regex_and_bad_regex() -> None:
    assert run_tool(_index(), _call("search", query="敏.", field="dst", regex=True)).summary == "2"
    bad = run_tool(_index(), _call("search", query="(", regex=True))
    assert not bad.ok and "regular expression" in bad.text


def test_read_stays_in_the_same_file() -> None:
    outcome = run_tool(_index(), _call("read", segment_id="0:2", before=5, after=5))

    assert "[0:0]" in outcome.text and "[0:2]" in outcome.text and "[1:0]" not in outcome.text


def test_term_usage_uses_glossary_translation_by_default() -> None:
    outcome = run_tool(_index(), _call("term_usage", src="민지"))

    assert "segments whose source contains '민지': 3" in outcome.text
    assert "translation contains '敏智': 2" in outcome.text
    assert "using none of these: 1" in outcome.text
    assert "0:1 |" in outcome.text


def test_list_flags_and_overview() -> None:
    assert run_tool(_index(), _call("list_flags", tag="term_inconsistency")).summary == "1"
    overview = run_tool(_index(), _call("overview")).text
    assert "segments: 4" in overview and "term_inconsistency 1" in overview


def test_propose_edits_gates_each_edit() -> None:
    outcome = run_tool(
        _index(),
        _call(
            "propose_edits",
            edits=[
                {"segment_id": "0:1", "dst": "敏智笑了。", "issue": "name", "reason": "术语表"},
                {"segment_id": "0:0", "dst": "민지进来了。", "issue": "name", "reason": "x"},
                {"segment_id": "0:2", "dst": "他离开了。", "issue": "other", "reason": "same"},
                {"segment_id": "9:9", "dst": "x", "issue": "other", "reason": "x"},
            ],
        ),
    )

    assert [suggestion.segment_id for suggestion in outcome.suggestions] == ["0:1"]
    assert [rejection.segment_id for rejection in outcome.rejections] == ["0:0"]
    assert "0:2: unchanged" in outcome.text and "9:9: unknown segment id" in outcome.text


def test_unknown_tool_and_invalid_arguments_are_reported_to_the_model() -> None:
    assert not run_tool(_index(), _call("delete_book")).ok
    broken = ToolCall(id="c", name="search", arguments={}, invalid_arguments="{oops")
    assert "not a JSON object" in run_tool(_index(), broken).text


def test_glossary_check_lists_terms_with_gaps() -> None:
    outcome = run_tool(_index(), _call("glossary_check"))

    assert outcome.summary == "1/1"
    assert "민지 -> 敏智: in 3 segments, translation lacks it in 1 (e.g. 0:1)" in outcome.text


def test_batch_positions_range_ids_and_flags() -> None:
    index = _index()

    assert batch_positions(index, {"start_id": "0:2", "end_id": "0:0"}) == [0, 1, 2]
    assert batch_positions(index, {"segment_ids": ["1:0", "0:1"]}) == [1, 3]
    assert batch_positions(index, {"start_id": "0:0", "end_id": "1:0", "only_flagged": True}) == [1]
    with pytest.raises(ValueError, match="start_id and end_id"):
        batch_positions(index, {"start_id": "9:9"})
    with pytest.raises(ValueError, match="no segments"):
        batch_positions(index, {"start_id": "0:2", "only_flagged": True})
