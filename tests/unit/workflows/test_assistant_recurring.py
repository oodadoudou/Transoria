"""Regression cases for a local search followed by contextual, individually gated decisions."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import _env, _text_reply, _tool_reply
from transoria.bridge.handlers.assistant import resolve_paths
from transoria.bridge.handlers.assistant_apply import alternatives
from transoria.domain import Language
from transoria.llm.client import ChatResponse, LlmRequestError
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
    assert [p.segment_id for p in index.picks([2, 3, 4], ["name"])] == ["1/0:4"]


def test_name_uses_full_form_and_pronouns_keep_exceptions():
    name = correction(_entry(0, "徐军", "徐俊", term="서준", src="서준이"))
    assert name and (name.old, name.new) == ("徐军", "徐俊")
    assert not correction(_entry(0, "徐军", "徐俊", term="서준", src="민호"))
    rows = [_entry(i, "她", "他", issue="gender", term="", term_to="") for i in range(2)]
    index = RecurringEdits(_workspace(["她来了。", "她来了。", "她走了。", "她看着她。"]), [("1/0:0", "1/0:3")], "")
    index.refresh("1", rows, [])
    assert index.picks([2, 3], ["gender"]) == [ReviewPick("1/0:2", "她", "他", "gender")]


@pytest.mark.parametrize("pick", [[1, 2], [0], [True], [], ["1"], [-1]])
def test_selection_cannot_reach_context_or_unknown_ids(pick):
    client = AsyncMock()
    client.chat.return_value = ChatResponse(json.dumps({"pick": pick, "reason": "称呼"}), TokenUsage())
    with pytest.raises(LlmRequestError, match="Invalid recurring"):
        asyncio.run(review_positions(
            client=client, model=AsyncMock(), system_prompt="", book=[ReviewItem(str(i), "", "老师") for i in range(2)],
            positions=[0], glossary=None, source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED,
            strict_reply=True, picks=[ReviewPick(str(i), "老师", "先生", "address") for i in range(2)],
        ))


def test_whole_job_decides_in_existing_batches_then_accept_and_undo(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.workflows.assistant.session.REVIEW_GROUP", 2)
    target = tmp_path / "译文.txt"
    original = "俊老师，请留步。\n谢谢老师。\n老师正在授课。\n俊老师来了。\n"
    target.write_text(original)
    sources, _ = resolve_paths([str(target)])
    first = "\n".join(json.dumps(dict(id=f"1/0:{i}", old="老师", new="先生", issue="name", term="老师",
                                      term_to="先生", reason="对恩人的尊称")) for i in [0, 1])
    transport = QueuedTransport([
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply(first),
        _text_reply(json.dumps({"pick": [2], "reason": "仍在称呼恩人俊先生"})),
    ])
    env = _env(tmp_path, transport)
    ModelProfileStore.from_cache_root(env.root / "cache").update("agent", {"concurrency_limit": 1})
    sid = env.send("检查全书译名", sources=sources)
    state = env.wait(sid)
    assert state["job"]["coverage"]["reviewed_total"] == 4
    assert len(transport.captured) == 3
    assert "Optional corrections" not in str(transport.captured[1])
    assert "Optional corrections" in str(transport.captured[2])
    pending = env.proposals(sid)
    assert {row["segment_id"] for row in pending} == {"1/0:0", "1/0:1", "1/0:3"}
    assert all(row["group"] == "老师 → 先生" for row in pending)
    assert target.read_text() == original
    payload = {"session_id": sid, "ids": [row["id"] for row in pending]}
    assert not env.call("resolve", {**payload, "action": "accept"})["skipped"]
    assert target.read_text() == "俊先生，请留步。\n谢谢先生。\n老师正在授课。\n俊先生来了。\n"
    assert not env.call("resolve", {**payload, "action": "undo"})["skipped"]
    assert target.read_text() == original
