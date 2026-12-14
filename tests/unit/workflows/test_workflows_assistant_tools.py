from __future__ import annotations

import pytest

from transoria.domain import Language
from transoria.llm.tools import ToolCall
from transoria.workflows.assistant.tools import batch_positions, near_variants, run_tool
from transoria.workflows.assistant.workspace import BookInfo, Workspace


def _workspace(items, glossary) -> Workspace:
    book = BookInfo("1", "book", "task", Language.KOREAN, Language.CHINESE_SIMPLIFIED)
    local = [{**item, "segment_id": item["segment_id"].split("/", 1)[1]} for item in items]
    return Workspace.build([(book, local)], glossary=glossary)


def _index() -> Workspace:
    items = [
        {"segment_id": "1/0:0", "src": "민지가 들어왔다.", "dst": "敏智进来了。"},
        {"segment_id": "1/0:1", "src": "민지가 웃었다.", "dst": "民智笑了。", "tags": ["term_inconsistency"]},
        {"segment_id": "1/0:2", "src": "그가 떠났다.", "dst": "他离开了。"},
        {"segment_id": "1/1:0", "src": "민지는 잤다.", "dst": "敏智睡了。"},
    ]
    return _workspace(items, [{"src": "민지", "dst": "敏智", "info": "female"}])


def _call(name: str, **arguments) -> ToolCall:
    return ToolCall(id="c", name=name, arguments=arguments)


def test_search_counts_and_pages() -> None:
    outcome = run_tool(_index(), _call("search", query="민지", field="src", limit=2))

    assert outcome.summary == "3"
    assert "1/0:0 |" in outcome.text and "1/0:1 |" in outcome.text and "1/1:0 |" not in outcome.text
    assert "total 3, showing 1-2" in outcome.text


def test_search_regex_and_bad_regex() -> None:
    assert run_tool(_index(), _call("search", query="敏.", field="dst", regex=True)).summary == "2"
    bad = run_tool(_index(), _call("search", query="(", regex=True))
    assert not bad.ok and "regular expression" in bad.text


def test_read_stays_in_the_same_file() -> None:
    outcome = run_tool(_index(), _call("read", segment_id="1/0:2", before=5, after=5))

    assert "[1/0:0]" in outcome.text and "[1/0:2]" in outcome.text and "[1/1:0]" not in outcome.text


def test_term_usage_uses_glossary_translation_by_default() -> None:
    outcome = run_tool(_index(), _call("term_usage", src="민지"))

    assert "segments whose original contains '민지': 3" in outcome.text
    assert "translation contains '敏智': 2" in outcome.text
    assert "using none of these: 1" in outcome.text
    assert "1/0:1 |" in outcome.text


def test_list_flags_and_overview() -> None:
    assert run_tool(_index(), _call("list_flags", tag="term_inconsistency")).summary == "1"
    overview = run_tool(_index(), _call("overview")).text
    assert "book id 1 [task] book: 4 segments, ids 1/0:0 to 1/1:0, with original" in overview
    assert "term_inconsistency 1" in overview


def test_books_may_be_named_by_label_and_unknown_ids_show_the_chapter_range() -> None:
    index = _index()
    by_label = run_tool(index, _call("read", segment_id="book/0:1", before=0, after=0))
    assert by_label.ok and "1/0:1" in by_label.text
    assert run_tool(index, _call("list_flags", book="book")).ok
    missing = run_tool(index, _call("read", segment_id="1/0:99"))
    assert not missing.ok and "1/0 runs from 1/0:0 to 1/0:2" in missing.text


def test_propose_edits_gates_each_edit() -> None:
    outcome = run_tool(
        _index(),
        _call(
            "propose_edits",
            edits=[
                {"segment_id": "1/0:1", "old": "民智", "new": "敏智", "issue": "name", "reason": "术语表",
                 "term": "민지", "term_to": "敏智"},
                {"segment_id": "1/0:0", "old": "敏智", "new": "민지", "issue": "name", "reason": "x",
                 "term": "민지", "term_to": "민지"},
                {"segment_id": "1/0:2", "old": "离开", "new": "离开", "issue": "other", "reason": "same"},
                {"segment_id": "1/0:2", "old": "不在", "new": "x", "issue": "other", "reason": "x"},
                {"segment_id": "1/9:9", "old": "x", "new": "y", "issue": "other", "reason": "x"},
            ],
        ),
    )

    assert [(item.segment_id, item.suggested_dst) for item in outcome.proposals] == [("1/0:1", "敏智笑了。")]
    assert [rejection.segment_id for rejection in outcome.rejections] == ["1/0:0"]
    assert "1/0:2: unchanged" in outcome.text and "1/9:9: unknown segment id" in outcome.text
    assert "1/0:2: old is not in the current translation. Current translation: 他离开了。" in outcome.text


def test_unknown_tool_and_invalid_arguments_are_reported_to_the_model() -> None:
    assert not run_tool(_index(), _call("delete_book")).ok
    broken = ToolCall(id="c", name="search", arguments={}, invalid_arguments="{oops")
    assert "not a JSON object" in run_tool(_index(), broken).text


def test_glossary_check_lists_terms_with_gaps() -> None:
    outcome = run_tool(_index(), _call("glossary_check"))

    assert outcome.summary == "1/1"
    assert "민지 -> 敏智 (female): in 3 segments, lacks it in 1: none of these 1 (e.g. 1/0:1)" in outcome.text


def _named_index() -> Workspace:
    items = [
        {"segment_id": "1/0:0", "src": "이치웅이 왔다.", "dst": "李治雄来了。"},
        {"segment_id": "1/0:1", "src": "이치웅이 웃었다.", "dst": "李智雄笑了。"},
        {"segment_id": "1/0:2", "src": "이치웅은 잤다.", "dst": "他睡了。"},
        {"segment_id": "1/0:3", "src": "치웅이 말했다.", "dst": "治雄说道。"},
        {"segment_id": "1/0:4", "src": "이치웅이 갔다.", "dst": "李智雄走了，李智雄。"},
        {"segment_id": "1/0:5", "src": "그가 갔다.", "dst": "李智雄的朋友走了。"},
    ]
    return _workspace(items, [{"src": "이치웅", "dst": "李治雄"}, {"src": "치웅", "dst": "治雄"}])


def test_near_variants_ignore_particles_and_punctuation() -> None:
    assert near_variants("李智雄说李治的人，李治。", "李治雄") == {"李智雄": 1}
    assert near_variants("智雄", "治雄") == {}


def test_glossary_check_ranks_near_variants_first() -> None:
    outcome = run_tool(_named_index(), _call("glossary_check"))

    first = outcome.text.splitlines()[0]
    assert first.startswith("이치웅 -> 李治雄: in 4 segments, lacks it in 3: near variants 李智雄 ×3; none of these 1")


def test_replace_text_previews_then_proposes_one_group() -> None:
    index = _named_index()

    preview = run_tool(index, _call("replace_text", find="李智雄", replace="李治雄", issue="name", reason="x", preview=True))
    assert preview.summary == "3" and not preview.proposals
    assert "1/0:1: 李智雄笑了。 => 李治雄笑了。" in preview.text

    scoped = run_tool(
        index,
        _call("replace_text", find="李智雄", replace="李治雄", src_contains="이치웅", issue="name", reason="术语表"),
    )
    assert [item.segment_id for item in scoped.proposals] == ["1/0:1", "1/0:4"]
    assert scoped.proposals[1].suggested_dst == "李治雄走了，李治雄。"
    assert {item.group for item in scoped.proposals} == {"李智雄 → 李治雄"}
    assert scoped.proposals[0].to_dict()["group"] == "李智雄 → 李治雄"


def test_replace_text_reports_no_match_and_bad_input() -> None:
    index = _named_index()

    assert run_tool(index, _call("replace_text", find="王", replace="李", issue="name", reason="")).summary == "0"
    assert not run_tool(index, _call("replace_text", find="李", replace="李", issue="name", reason="")).ok
    rejected = run_tool(index, _call("replace_text", find="治雄", replace="치웅", issue="name", reason=""))
    assert not rejected.proposals and "rejected by checks" in rejected.text


def test_term_usage_shows_notes_and_near_variants() -> None:
    text = run_tool(_named_index(), _call("term_usage", src="이치웅")).text
    assert "near variants: 李智雄 ×3" in text
    assert "glossary note: female" in run_tool(_index(), _call("term_usage", src="민지")).text


def test_batch_positions_range_ids_and_flags() -> None:
    index = _index()

    assert batch_positions(index, {"start_id": "1/0:2", "end_id": "1/0:0"}) == [0, 1, 2]
    assert batch_positions(index, {"segment_ids": ["1/1:0", "1/0:1"]}) == [1, 3]
    assert batch_positions(index, {"start_id": "1/0:0", "end_id": "1/1:0", "only_flagged": True}) == [1]
    with pytest.raises(ValueError, match="start_id and end_id"):
        batch_positions(index, {})
    with pytest.raises(ValueError, match="1/0 runs from 1/0:0 to 1/0:2"):
        batch_positions(index, {"start_id": "1/0:0", "end_id": "1/0:300"})
    with pytest.raises(ValueError, match="no segments"):
        batch_positions(index, {"start_id": "1/0:2", "only_flagged": True})


def test_uncertainty_replacements_require_grounded_issue_and_independent_valid_edits():
    workspace = _index()
    args = {"segment_id": "1/0:1", "question": "两处是同一人吗？", "reason": "同一韩文名在译文中有两种写法。",
            "evidence": "민지", "confidence": "medium", "replacements": [{"old": "民智", "new": "敏智"}]}
    record = lambda **changes: run_tool(workspace, _call("record_uncertainty", **{**args, **changes}))
    [item] = record().uncertainties
    assert item.replacements == ("敏智笑了。",)
    assert not record(confidence="low").uncertainties
    assert not record(reason="可能有误。").uncertainties
    assert not record(evidence="书中没有的引文").ok
    assert not record(replacements=[{"old": "敏智", "new": "敏之"}]).ok
    assert not record(replacements=[{"old": "民智", "new": "换行\n敏智"}]).ok


def test_task_glossaries_override_shared_rules_only_for_their_own_book() -> None:
    books = [
        (BookInfo(bid, bid, "task", None, None), [{"segment_id": "0:0", "src": "ALPHA", "dst": label}])
        for bid, label in [("1", "甲"), ("2", "乙")]
    ]
    workspace = Workspace.build(books, glossary=[{"src": "alpha", "dst": "通用"}],
                                scoped={"1": [{"src": "alpha", "dst": "甲"}], "2": [{"src": "alpha", "dst": "乙"}]})
    for bid, label in [("1", "甲"), ("2", "乙")]:
        assert [t.dst for t in workspace.matched_terms("ALPHA", bid)] == [label]
        outcome = run_tool(workspace, _call("term_usage", book=bid, src="alpha"))
        assert f"contains '{label}': 1" in outcome.text
        assert "通用" not in run_tool(workspace, _call("glossary", book=bid)).text
    assert not run_tool(workspace, _call("term_usage", src="alpha")).ok


def test_read_sparse_list_delivers_only_exact_hits_and_reports_all_small_gaps():
    index = _workspace([{"segment_id": f"1/2:{n}", "dst": f"paragraph {n}"} for n in (368, 370, 372, 380)], [])
    requested = [f"1/2:{n}" for n in (372, 369, 368, 369, 371, 368)]
    read = run_tool(index, _call("read", segment_ids=requested))
    assert read.ok and read.read_ids == ("1/2:368", "1/2:372")
    assert "Skipped 2 unknown IDs: 1/2:369, 1/2:371" in read.text
    assert "paragraph 370" not in read.text and "paragraph 380" not in read.text
    none = run_tool(index, _call("read", segment_ids=["1/2:369", "1/2:371"]))
    assert not none.ok and not none.read_ids and "1/2:368, 1/2:370" in none.text
    assert not run_tool(index, _call("read", book="2", segment_ids=requested)).ok
    assert not run_tool(index, _call("replace_text", find="paragraph", replace="text", segment_ids=requested)).ok


def test_sparse_read_warning_preserves_pagination_and_fragment_budget(monkeypatch):
    from transoria.workflows.assistant import tools

    monkeypatch.setattr(tools, "MAX_LIST", 1)
    index = _index()
    read = run_tool(index, _call("read", segment_ids=["1/0:0", "1/0:800", "1/0:2"]))
    assert read.ok and read.read_ids == ("1/0:0",)
    assert "remaining requested segment_ids starting at 1/0:2" in read.text
    index = _workspace([{"segment_id": "1/0:0", "dst": "文" * tools.MAX_RESULT_CHARS}], [])
    ids = ["1/0:0", *(f"1/0:{n}" for n in range(1, 200))]
    read = run_tool(index, _call("read", segment_ids=ids))
    assert read.ok and not read.read_ids and read.fragment
    assert len(read.text) <= tools.MAX_RESULT_CHARS and "Skipped 199 unknown IDs" in read.text
    assert f"char_offset={read.fragment[2]}" in read.text


def test_read_checkpoint_ids_take_precedence_over_a_display_unit_label() -> None:
    index = _workspace([{"segment_id": "1/2:8", "src": "", "dst": "起点"},
                        {"segment_id": "1/2:11", "src": "", "dst": "终点"}], [])
    assert "chapter starts: 1/2:8" in run_tool(index, _call("overview")).text
    for args in ({"segment_id": "1/2:8"}, {"start_id": "1/2:8", "end_id": "1/2:11"}):
        result = run_tool(index, _call("read", book="book 1", chapter="2#1", **args))
        assert result.ok and result.read_ids == ("1/2:8", "1/2:11")
    bad = run_tool(index, _call("read", book="1", chapter="2#1", segment_id="1/2:1"))
    assert not bad.ok and "1/2:8" in bad.text and not bad.read_ids
    assert not run_tool(index, _call("read", book="2", segment_id="1/2:8")).ok


def test_scan_pages_and_term_variants_reuse_only_the_current_revision():
    workspace = _index()
    scan = _call("scan_translation", book="1")
    run_tool(workspace, scan)
    hits = workspace.scan_cache["1", ""]
    run_tool(workspace, _call("scan_translation", book="1", offset=1))
    assert workspace.scan_cache["1", ""] is hits
    term = _call("term_usage", book="1", src="민지")
    assert "'敏智': 2" in run_tool(workspace, term).text
    matches = workspace.term_cache["1", "민지"]
    assert "'民智': 1" in run_tool(workspace, _call("term_usage", book="1", src="민지", variants=["民智"])).text
    assert workspace.term_cache["1", "민지"] is matches
    workspace.apply_revision("1", "", "after", {"0:1": "敏智笑了。"})
    assert not workspace.scan_cache and not workspace.term_cache
    assert "'敏智': 3" in run_tool(workspace, term).text


def test_replace_text_needs_real_name_evidence_and_states_its_mapping() -> None:
    items = [{"segment_id": f"1/0:{i}", "src": "헤이드가 말했다.", "dst": "海德说。"} for i in range(100)]
    index = _workspace(items, [])

    def rename(issue="name", **scope):
        return run_tool(index, _call("replace_text", find="海德", replace="哈罗德", issue=issue, reason="统一", **scope))

    for blind in (rename(), rename(src_contains=".")):
        assert not blind.proposals and len(blind.rejections) == 100
        assert {r.failed for r in blind.rejections} == {("name_unsupported",)}
    # Mapping confirmation happens where every entry point saves its proposals.
    for outcome in (rename(src_contains="헤이드"), rename(issue="mistranslation")):
        assert len(outcome.proposals) == 100
        assert {(item.term, item.term_to) for item in outcome.proposals} <= {("헤이드", "哈罗德"), ("海德", "哈罗德")}


def test_model_name_edit_must_cite_its_source_name() -> None:
    edit = {"segment_id": "1/0:1", "old": "民智", "new": "敏智", "issue": "name", "reason": "术语表"}
    outcome = run_tool(_index(), _call("propose_edits", edits=[edit]))
    assert not outcome.proposals and [r.failed for r in outcome.rejections] == [("name_unsupported",)]
