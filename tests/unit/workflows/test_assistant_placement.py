"""Offline checks for a finished review with an unplaceable correction."""
import json

import pytest

from tests.helpers.transport import QueuedTransport, TransportResult
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)


def _edit(old, new):
    return {"id": "1/0:0", "old": old, "new": new, "issue": "mistranslation", "reason": "核对第二声招呼"}


def _reply(*rows, unfinished=()):
    return _text_reply("\n".join(json.dumps(row, ensure_ascii=False) for row in [
        *rows, {"done": True, "unfinished": list(unfinished)},
    ]))


def _review(tmp_path, dst, responses):
    transport = QueuedTransport(responses=list(responses))
    env = _env(tmp_path, transport, [("0:0", "여보세요? 어! 전해 줘.", dst), ("0:1", "그는 갔다.", "他走了。")])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    sent = [r for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()
            if (r := json.loads(line))["event"] == "sent"]
    questions = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    return job, env.proposals(sid), questions, sent, transport


def test_width_and_spacing_are_repaired_locally_without_overwriting_punctuation(tmp_path):
    result = _review(tmp_path, "喂？  喂！请通知他们。", [
        _reply(_edit("喂?喂!", "喂?啊!"), _edit("通知", "转告")),
        _reply(_edit("通知他们", "告诉他们")),
    ])
    job, edits, questions, sent, _ = result
    assert len(sent) == 1 and job["coverage"]["reviewed_total"] == 2 and not questions
    assert {e["suggested_dst"] for e in edits} == {"喂？  啊！请通知他们。", "喂？  喂！请转告他们。"}
    assert all(not e.get("alternative") for e in edits)


@pytest.mark.parametrize("selection", [2, 0, 3, True, "2", None])
def test_one_location_request_only_selects_a_fixed_change(tmp_path, selection):
    choice = _text_reply(json.dumps({"1": selection})) if selection is not None else _reply(_edit("通知", "传话给"))
    job, edits, questions, sent, transport = _review(tmp_path, "喂？喂！请通知他们。", [
        _reply(_edit("喂", "啊"), _edit("通知", "转告")), choice,
    ])
    assert [(r["reason"], r["targets"]) for r in sent] == [
        ("", ["1/0:0", "1/0:1"]), ("placement", ["1/0:0"])]
    assert sent[1]["parent"] == sent[0]["id"]
    assert "转告" not in str(transport.captured[-1]["payload"]["messages"])
    assert job["coverage"]["reviewed_total"] == 2
    assert not any(e.get("alternative") for e in edits)
    if selection == 2:
        assert {e["suggested_dst"] for e in edits} == {"喂？啊！请通知他们。", "喂？喂！请转告他们。"}
        assert not questions
    else:
        assert [e["suggested_dst"] for e in edits] == ["喂？喂！请转告他们。"]
        assert len(questions) == 1 and not questions[0]["replacements"]


def test_missing_anchor_keeps_the_other_finding_and_creates_only_a_question(tmp_path):
    job, edits, questions, sent, _ = _review(tmp_path, "喂？请通知他们。", [
        _reply(_edit("不在这里", "啊"), _edit("通知", "转告")),
    ])
    assert len(sent) == 1 and job["coverage"]["reviewed_total"] == 2
    assert [e["suggested_dst"] for e in edits] == ["喂？请转告他们。"]
    assert len(questions) == 1 and "不在这里" in questions[0]["question"] and not questions[0]["replacements"]


def test_explicit_unfinished_is_not_satisfied_by_repair(tmp_path):
    job, _, _, sent, _ = _review(tmp_path, "喂？喂！请通知他们。", [
        _reply(_edit("喂", "啊"), unfinished=["1/0:0"]), _reply(unfinished=["1/0:0"]),
    ])
    assert [r["reason"] for r in sent] == ["", "format"]
    assert job["coverage"]["reviewed_total"] == 1 and job["status"] == "partial"


def test_rejected_selector_does_not_trigger_splitting_or_block_the_paragraph(tmp_path):
    filtered = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    job, _, questions, sent, _ = _review(tmp_path, "喂？喂！请通知他们。", [_reply(_edit("喂", "啊")), filtered])
    assert len(sent) == 2 and len(questions) == 1
    assert job["coverage"]["reviewed_total"] == 2 and job["refusals"]["open"] == 0


def test_second_context_request_is_a_gap_not_another_whole_review(tmp_path):
    ask = {"id": "1/0:0", "more_context": 12}
    job, _, questions, sent, _ = _review(tmp_path, "收到。", [
        _reply(ask), _reply(ask), _text_reply("OK"),
    ])
    assert [r["reason"] for r in sent] == ["", "context"]
    assert job["coverage"]["reviewed_total"] == 1 and job["status"] == "partial"
    assert len(questions) == 1 and not questions[0]["replacements"]


def test_bad_evidence_does_not_repeat_the_whole_review(tmp_path):
    unsupported = {"id": "1/0:0", "gap": "evidence"}
    job, _, questions, sent, _ = _review(tmp_path, "收到。", [
        _reply(unsupported), _reply(unsupported), _text_reply("OK"),
    ])
    assert [r["reason"] for r in sent] == ["", "evidence"]
    assert sent[1]["targets"] == ["1/0:0"] and sent[1]["parent"] == sent[0]["id"]
    assert job["coverage"]["reviewed_total"] == 1 and job["status"] == "partial"
    assert len(questions) == 1 and not questions[0]["replacements"]


def test_filter_with_no_context_does_not_repeat_identical_request(tmp_path):
    filtered = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    transport = QueuedTransport([filtered, filtered])
    env = _env(tmp_path, transport, [("0:0", "오늘.", "今天。")])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert len(transport.captured) == 1 and job["refusals"]["open"] == 1


def test_bad_receipt_retry_does_not_rewrite_a_successful_finding(tmp_path):
    job, edits, questions, sent, transport = _review(tmp_path, "喂？喂！请通知他们。", [
        _reply(_edit("通知", "转告"), unfinished=["1/0:0"]),
        _reply(_edit("通知", "告诉"), _edit("喂？喂", "喂？啊")),
    ])
    assert [r["reason"] for r in sent] == ["", "format"] and job["coverage"]["reviewed_total"] == 2
    assert {e["suggested_dst"] for e in edits} == {"喂？喂！请转告他们。", "喂？啊！请通知他们。"}
    assert "通知" in transport.captured[-1]["payload"]["messages"][-1]["content"]
    assert "转告" in transport.captured[-1]["payload"]["messages"][-1]["content"]
    assert len(questions) == 1 and not questions[0]["replacements"]
    assert "通知 → 告诉" in questions[0]["candidates"]
    assert not any(e.get("alternative") for e in edits)


def test_multiple_failed_anchors_at_one_word_keep_all_uncertain_options(tmp_path):
    job, edits, questions, sent, _ = _review(tmp_path, "收到。", [
        _reply(_edit("收到啦", "知道"), _edit("收到啦", "明白")),
    ])
    assert job["coverage"]["reviewed_total"] == 2 and not edits and len(sent) == 1
    assert {text for q in questions for text in q["candidates"]} == {"收到啦 → 知道", "收到啦 → 明白"}


def test_missing_old_text_never_closes_a_review_without_correction(tmp_path):
    job, edits, _, sent, _ = _review(tmp_path, "收到。", [
        _reply(_edit("", "随意添加")), _reply(_edit("", "随意添加")),
    ])
    assert not edits and job["coverage"]["reviewed_total"] == 1 and job["status"] == "partial"
    assert [r["reason"] for r in sent] == ["", "format"]


def test_repaired_locations_still_go_through_number_gate(tmp_path):
    job, edits, questions, sent, _ = _review(tmp_path, "走。走！", [
        _reply(_edit("走", "走30步")), _text_reply('{"1":2}'),
    ])
    assert len(sent) == 2 and job["coverage"]["reviewed_total"] == 2
    assert not edits and len(questions) == 1 and "数字" in questions[0]["missing_evidence"]


def test_locally_matched_anchors_keep_the_original_layout(tmp_path):
    job, edits, _, sent, _ = _review(tmp_path, "喂？  喂！请通知他们。", [
        _reply(_edit("喂?喂!", "喂？啊！")),
    ])
    assert len(sent) == 1 and job["coverage"]["reviewed_total"] == 2
    assert [e["suggested_dst"] for e in edits] == ["喂？  啊！请通知他们。"]


def test_competing_edits_from_one_review_are_not_silently_removed(tmp_path):
    job, edits, _, sent, _ = _review(tmp_path, "请通知他们。", [
        _reply(_edit("通知", "转告"), _edit("通知", "告诉")),
    ])
    assert len(sent) == 1 and job["coverage"]["reviewed_total"] == 2
    assert len(edits) == 2 and all(e.get("alternative") for e in edits)


def test_pause_during_location_selection_keeps_saved_work_on_resume(tmp_path):
    import asyncio
    import threading

    selecting = threading.Event()

    class PauseOnSelection(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if "[Locations]" in payload["messages"][-1]["content"]:
                selecting.set()
                await asyncio.sleep(10)
            return await super().execute(url, headers, payload, timeout)

    transport = PauseOnSelection([_reply(_edit("通知", "转告"), _edit("喂", "啊"))])
    env = _env(tmp_path, transport, [("0:0", "여보세요? 어!", "喂？喂！请通知他们。"), ("0:1", "가.", "走。")])
    sid = env.call("send", {"message": "校对全书", "mode": "proofread", "sources": [TASK_SOURCE]})["session_id"]
    assert selecting.wait(3)
    job = env.call("poll", {"session_id": sid})["job"]
    assert job["coverage"]["reviewed_total"] == 1
    assert len(env.proposals(sid)) == 1
    env.call("job_action", {"session_id": sid, "action": "pause"})
    paused = env.wait(sid)["job"]
    assert paused["status"] == "paused" and paused["coverage"]["reviewed_total"] == 2
    assert len(env.call("uncertainties", {"session_id": sid})["uncertainties"]) == 1
    env.call("job_action", {"session_id": sid, "action": "resume"})
    assert env.wait(sid)["job"]["status"] == "completed"
    assert len(env.proposals(sid)) == 1
    assert [r["reason"] for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()
            if (r := json.loads(line))["event"] == "sent"] == ["", "placement"]
