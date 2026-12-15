"""Regression cases for a local search followed by contextual, individually gated decisions."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    _env,
    _text_reply,
    _tool_reply,
)
from transoria.bridge.handlers.assistant import resolve_paths
from transoria.bridge.handlers.assistant_apply import alternatives
from transoria.domain import Language
from transoria.llm.client import ChatResponse
from transoria.llm.usage import TokenUsage
from transoria.model_profiles import ModelProfileStore
from transoria.workflows.assistant.align import align_books
from transoria.workflows.assistant.recurring import RecurringEdits, correction
from transoria.workflows.assistant.renames import name_renames
from transoria.workflows.assistant.workspace import BookInfo, Workspace
from transoria.workflows.translation.review import ReviewItem
from transoria.workflows.translation.review_batch import ReviewPick, review_positions


def _align(left, right):
    def rows(lines):
        return [dict(segment_id=str(i), src=f"src{i}", dst=line) for i, line in enumerate(lines)]
    return align_books(rows(left), rows(right)).mapping


def test_changed_dialogue_matching_a_later_chapter_does_not_move_the_alignment():
    lines = ["开场。", "啊？不，不用了。", "天边一抹霞光。", "接着他走到窗前。", "客人都走光了。", "我走了。", "结束。"]
    refs = [*lines]
    refs[1], refs[5] = "对不起。", lines[1]
    result = _align(lines, refs)
    assert not result["1"].reliable
    assert all(result[str(i)].src == f"src{i}" for i in [0, 2, 3, 4, 6])
    long = "他推开了门，徐军却早已经离开了办公室。"
    result = _align(["开场。", "对。", long, "结束。"], ["开场。", "是。", long.replace("军", "俊"), "结束。"])
    assert not result["1"].reliable and result["2"].src == "src2"
    assert _align(["开场", "我走了他也走了", "结尾"], ["开场", "我走了", "他也走了", "结尾"])["1"].src == "src1\nsrc2"


def _entry(i, old="老师", new="先生", **extra):
    return dict(id=str(i), source="1", kind="text", status="pending", at="2026", issue="name",
                segment_id=f"1/0:{i}", original_dst=f"{old}来了。", suggested_dst=f"{new}来了。",
                src="선생님", term="선생님", term_to=new) | extra


def test_group_titles_across_model_labels_but_never_turn_them_into_canonical_names():
    rows = [_entry(0), _entry(1, "俊老师", "俊先生", term="준 선생님", src="준 선생님"),
            _entry(2, issue="mistranslation"), _entry(3, source="2"), _entry(4, core_conflict="老师"),
            _entry(5, conflict_dst="教授"), _entry(6, stale=True), _entry(7, reference_kind="candidate"),
            _entry(8), _entry(8, new="教授", id="other")]
    assert not name_renames(rows)
    view = alternatives(rows)
    assert all(r["group"] == "老师 → 先生" and r["group_issue"] == "address" for r in view[:3])
    assert not any("group" in r for r in view[3:] + rows)
    assert all(r["alternative"] for r in view[-2:])


def test_do_not_propagate_ordinary_semantic_rewrites_or_mixed_edits():
    assert not correction(_entry(0, "轻轻", "用力", issue="mistranslation"))
    assert not correction(_entry(0, original_dst="老师来了。", suggested_dst="先生走了。"))
    assert not correction(_entry(0, original_dst="老师叫住老师。", suggested_dst="先生叫住先生。"))


def test_two_independent_title_edits_in_one_paragraph_can_be_accepted_and_undone(tmp_path):
    target = tmp_path / "译文.txt"
    original = "老师来了，老师坐下了。\n"
    target.write_text(original)
    env = _env(tmp_path, QueuedTransport([]))
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    edits = [dict(segment_id="1/0:0", old=fragment, new=fragment.replace("老师", "先生"),
                  issue="address", reason="对恩人的尊称") for fragment in ("老师来了", "老师坐下")]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    pending = env.proposals(sid)
    assert len(pending) == 2 and all(r["group"] == "老师 → 先生" for r in pending)
    payload = {"session_id": sid, "ids": [r["id"] for r in pending]}
    assert not env.call("resolve", {**payload, "action": "accept"})["skipped"]
    assert target.read_text() == original.replace("老师", "先生")
    assert not env.call("resolve", {**payload, "action": "undo"})["skipped"]
    assert target.read_text() == original


def _workspace(lines):
    return Workspace.build([
        (BookInfo("1", "目标", "txt", None, None),
         [dict(segment_id=f"0:{i}", dst=line, src="선생님") for i, line in enumerate(lines)]),
        (BookInfo("2", "对照", "txt", None, None, role="bilingual_ref"), [dict(segment_id="0:0", dst=lines[0])]),
    ])


def test_scoped_search_resume_rejections_conflicts_and_revisions():
    workspace = _workspace(["先生来了。", "老师来了。", "老师来了。", "老师来了。", "老师来了。", "老师来了。"])
    index = RecurringEdits(workspace, [("1/0:0", "1/0:2"), ("1/0:4", "1/0:4")], "2026")
    rows = [_entry(0, status="accepted"), _entry(1)]
    denied = [_entry(2, status="rejected")]
    index.refresh("1", rows[:1] + [_entry(1, at="2025")], denied)
    assert not index.picks([4], ["name"])
    index.refresh("1", rows, denied)
    assert index.hits["1", "老师"] == {1, 2, 4}
    assert [p.segment_id for p in index.picks(range(7), ["name"])] == ["1/0:4"]
    assert not index.picks([4], ["gender"])
    index.refresh("1", [*rows, _entry(2, new="教授")], [])
    assert not index.picks([4], ["name"])
    workspace.apply_revision("1", "", "new", {"0:4": "先生来了。"})
    index.refresh("1", rows, denied)
    assert not index.picks([4], ["name"])


def test_teacher_role_stays_individual_even_when_the_model_calls_the_title_a_name():
    rows = [_entry(0), _entry(1), _entry(2, src="선생님 수업"), _entry(
        3, original_dst="请老师上课。", suggested_dst="请先生上课。",
    )]
    view = alternatives(rows)
    assert all(r["group"] == "老师 → 先生" for r in view[:2])
    assert all(r["context_sensitive"] and "group" not in r for r in view[2:])
    index = RecurringEdits(_workspace(["老师来了。", "老师来了。", "老师请坐。", "请老师上课。"]),
                           [("1/0:0", "1/0:3")], "")
    index.refresh("1", rows[:2], [])
    assert [p.segment_id for p in index.picks([2, 3], ["name"])] == ["1/0:2"]


def test_mixed_titles_protect_glossary_and_core_terms():
    rows = [_entry(0), _entry(1, issue="mistranslation")]
    targets = [dict(segment_id=f"0:{i}", dst=dst, src=src) for i, (src, dst) in enumerate([
        ("선생님", "老师来了。"), ("선생님", "老师来了。"), ("준 선생님", "俊老师来了。"),
        ("선생님", "老师来了。"), ("선생", "老师好。"),
    ])]
    info = BookInfo("1", "目标", "txt", None, None, core_names=(("준 선생님", "俊老师"),))
    w = Workspace.build([(info, targets)], glossary=[dict(src="선생님", dst="老师", regex=False)])
    index = RecurringEdits(w, [("1/0:0", "1/0:4")], "")
    index.refresh("1", rows, [])
    # 선생 is not the cited 선생님, so no rename is offered there; the address check still sees it.
    assert index.picks([2, 3, 4], ["name"]) == []
    assert [p.segment_id for p in index.picks([2, 3, 4], ["address"])] == ["1/0:4"]
    assert index.rules["1"][0][0].term == "선생님"


def test_name_uses_full_form_and_pronouns_keep_exceptions():
    name = correction(_entry(0, "徐军", "徐俊", term="서준", src="서준이"))
    assert name and (name.old, name.new) == ("徐军", "徐俊")
    assert not correction(_entry(0, "徐军", "徐俊", term="서준", src="민호"))
    rows = [_entry(i, "她", "他", issue="gender", term="", term_to="") for i in range(2)]
    index = RecurringEdits(_workspace(["她来了。", "她来了。", "她走了。", "她看着她。"]), [("1/0:0", "1/0:3")], "")
    index.refresh("1", rows, [])
    assert index.picks([2, 3], ["gender"]) == []


@pytest.mark.parametrize("pick", [[1, 2], [0], [True], [], ["1"], [-1]])
def test_selection_cannot_reach_context_or_unknown_ids(pick):
    client = AsyncMock()
    client.chat.return_value = ChatResponse(json.dumps({"pick": pick, "reason": "称呼"}) + '\n{"done": true, "unfinished": []}', TokenUsage())
    result = asyncio.run(review_positions(
        client=client, model=AsyncMock(), system_prompt="", book=[ReviewItem(str(i), "", "老师") for i in range(2)],
        positions=[0], glossary=None, source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED,
        strict_reply=True, picks=[ReviewPick(str(i), "老师", "先生", "address") for i in range(2)],
    ))
    # An invalid selection belongs to no item it could prove: nothing is saved and nothing counts as read.
    assert result.suggestions == () and result.reviewed == () and result.format_issue == "unplaced_line"


def test_whole_job_decides_in_existing_batches_then_accept_and_undo(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.workflows.assistant.session.REVIEW_GROUP", 2)
    target = tmp_path / "译文.txt"
    original = "俊老师，请留步。\n谢谢老师。\n老师正在授课。\n俊老师来了。\n"
    target.write_text(original)
    sources, _ = resolve_paths([str(target)])
    first = "\n".join(json.dumps(dict(id=f"1/0:{i}", old="老师", new="先生", issue="name", term="老师",
                                      term_to="先生", reason="对恩人的尊称")) for i in [0, 1]) + '\n{"done": true, "unfinished": []}'
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply(first),
        _text_reply(json.dumps({"pick": [1], "reason": "仍在称呼恩人俊先生"}) + '\n{"done": true, "unfinished": []}'),
    ])
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", {"concurrency_limit": 1})
    sid = env.send("检查全书译名", sources=sources)
    state = env.wait(sid)
    assert state["job"]["coverage"]["reviewed_total"] == 4
    assert len(transport.captured) == 3
    assert "Optional corrections" not in str(transport.captured[1])
    options = transport.captured[2]["payload"]["messages"][-1]["content"].split("Optional corrections")[1]
    assert "1/0:2" not in options and "1/0:3" in options
    pending = env.proposals(sid)
    assert {row["segment_id"] for row in pending} == {"1/0:0", "1/0:1", "1/0:3"}
    assert all(row["group"] == "老师 → 先生" for row in pending)
    assert target.read_text() == original
    payload = {"session_id": sid, "ids": [row["id"] for row in pending]}
    assert not env.call("resolve", {**payload, "action": "accept"})["skipped"]
    assert target.read_text() == "俊先生，请留步。\n谢谢先生。\n老师正在授课。\n俊先生来了。\n"
    assert not env.call("resolve", {**payload, "action": "undo"})["skipped"]
    assert target.read_text() == original


def test_reciprocal_role_changes_are_one_decision_with_undo(tmp_path):
    target = tmp_path / "译文.txt"
    original = "门开了。我扶着他回家。\n"
    target.write_text(original)
    sources, _ = resolve_paths([str(target)])
    lines = [json.dumps(dict(id="1/0:0", old=old, new=new, issue="pronoun", reason=reason))
             for old, new, reason in [("我", "他", "扶人的是他"), ("他", "我", "受伤的是我")]]
    transport = QueuedTransport([_tool_reply(("review_job", {"issues": ["pronoun"]})),
                                 _text_reply("\n".join([*lines, '{"done": true, "unfinished": []}']))])
    env = _env(tmp_path, transport)
    sid = env.send("检查指代", sources=sources)
    assert env.wait(sid)["job"]["status"] == "completed" and len(transport.captured) == 2
    [item] = env.proposals(sid)
    assert item["suggested_dst"] == "门开了。他扶着我回家。"
    payload = {"session_id": sid, "ids": [item["id"]]}
    assert not env.call("resolve", {**payload, "action": "accept"})["skipped"]
    assert target.read_text() == "门开了。他扶着我回家。\n"
    assert not env.call("resolve", {**payload, "action": "undo"})["skipped"]
    assert target.read_text() == original


def test_rejected_role_correction_is_not_revived_by_linking():
    from transoria.bridge.handlers.assistant import _same_change
    from transoria.workflows.translation.review_batch import role_swap_parts

    row = dict(kind="text", source="1", segment_id="1/0:0", original_dst="我扶着他。", issue="pronoun")
    pair = dict(row, suggested_dst="他扶着我。")
    rejected = dict(row, suggested_dst="他扶着他。", status="rejected")
    assert _same_change(pair, rejected) and _same_change(rejected, pair)
    assert not _same_change(pair, dict(rejected, suggested_dst="她扶着他。"))
    assert not role_swap_parts("我回家。他留守。", "他回家。我留守。")
    assert not role_swap_parts("我扶着他们。", "他扶着我们。")
    assert not role_swap_parts("她扶着他。", "他扶着她。")


def test_recurring_title_rename_keeps_its_source_word_through_the_pick():
    rows = [_entry(0), _entry(1)]
    targets = [{"segment_id": f"0:{i}", "dst": "老师来了。", "src": "선생님이 왔다."} for i in range(3)]
    w = Workspace.build([(BookInfo("1", "目标", "txt", Language.KOREAN, Language.CHINESE_SIMPLIFIED), targets)])
    index = RecurringEdits(w, [("1/0:0", "1/0:2")], "")
    index.refresh("1", rows, [])
    [pick] = index.picks([2], ["name"])
    assert pick == ReviewPick("1/0:2", "老师", "先生", "name", "선생님")

    client = AsyncMock()
    client.chat.return_value = ChatResponse(json.dumps({"pick": [1], "reason": "对恩人的尊称"}), TokenUsage())
    result = asyncio.run(review_positions(
        client=client, model=AsyncMock(), system_prompt="", book=[ReviewItem(t["segment_id"], t["src"], t["dst"]) for t in targets],
        positions=[2], glossary=None, source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED,
        strict_reply=True, picks=[ReviewPick("0:2", "老师", "先生", "name", "선생님")],
    ))
    assert [s.suggested_dst for s in result.suggestions] == ["先生来了。"] and not result.rejections


def test_repeated_batches_reuse_the_index_until_proposals_change(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.workflows.assistant.session.REVIEW_GROUP", 2)
    builds = []
    refresh = RecurringEdits.refresh

    def counted(self, book, items, rejected):
        builds.append(len(items))
        refresh(self, book, items, rejected)

    monkeypatch.setattr(RecurringEdits, "refresh", counted)
    target = tmp_path / "译文.txt"
    target.write_text("".join(f"第{i}天，俊老师来了。\n" for i in range(8)))
    sources, _ = resolve_paths([str(target)])
    findings = [json.dumps({"id": f"1/0:{i}", "old": "老师", "new": "先生", "issue": "address", "reason": "尊称"})
                for i in [2, 3]]
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["address"]})), _text_reply("OK"),
        _text_reply("\n".join([*findings, '{"done": true, "unfinished": []}'])), _text_reply("OK"), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", {"concurrency_limit": 1})
    sid = env.send("检查全书称谓", sources=sources)
    assert env.wait(sid)["job"]["coverage"]["reviewed_total"] == 8
    assert ["Optional corrections" in str(r) for r in transport.captured[1:]] == [False, False, True, True]
    assert builds == [0, 2]


@pytest.mark.parametrize("issue", ["gender", "pronoun", "mistranslation", "name"])
def test_pronouns_never_seed_another_scene_or_form_a_global_group(issue):
    rows = [_entry(i, "他", "她", issue=issue, term="민지", term_to="她", src="민지") for i in range(2)]
    index = RecurringEdits(_workspace(["他来了。", "他来了。", "他走了。"]), [("1/0:0", "1/0:2")], "")
    for status in ("pending", "accepted"):
        index.refresh("1", [dict(r, status=status) for r in rows], [])
        assert not index.picks([2], [issue])
    assert not any(r.get("group") for r in alternatives(rows))


def test_gender_evidence_is_book_local_and_cannot_be_inferred_from_appearance():
    from transoria.llm.tools import ToolCall
    from transoria.workflows.assistant.tools import run_tool

    def book(key, fact):
        return BookInfo(key, key, "txt", Language.KOREAN, Language.CHINESE_SIMPLIFIED), [
            {"segment_id": "0:0", "src": fact, "dst": "小夏在海边。"},
            {"segment_id": "1:1", "src": "윤하가 웃었다.", "dst": "他笑了。"},
        ]
    w = Workspace.build([book("1", "윤하라는 남자가 왔다."), book("2", "윤하라는 여자가 왔다.")])

    def propose(key):
        return run_tool(w, ToolCall(id="x", name="propose_edits", arguments={"edits": [
            {"segment_id": key + "/1:1", "issue": "mistranslation", "old": "他", "new": "她", "reason": "윤하是女性"}
        ]}))
    assert not propose("1").proposals
    assert propose("2").proposals[0].suggested_dst == "她笑了。"


def test_repeated_pronoun_replace_is_not_a_name_mapping_or_a_bulk_decision(tmp_path):
    target = tmp_path / "draft.txt"
    target.write_text("他到了。\n他走了。\n")
    env = _env(tmp_path, QueuedTransport([]))
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    result = env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": {
        "find": "他", "replace": "她", "issue": "other", "reason": "统一"}})
    assert not result["proposed"] and not env.proposals(sid)
