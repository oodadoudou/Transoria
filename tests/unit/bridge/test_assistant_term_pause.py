"""Public synthetic book fixtures. No network or paid review is required."""

import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_assistant_discussion import ask
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
    _tool_reply,
)


def _reply(*edits):
    return _text_reply("\n".join(json.dumps(item, ensure_ascii=False) for item in (*edits, {"done": True, "unfinished": []})))


def _edit(index, old, new, reason):
    return {"id": f"1/0:{index}", "old": old, "new": new, "issue": "mistranslation", "reason": reason}


def _questions(env, sid):
    return env.call("uncertainties", {"session_id": sid})["uncertainties"]


@pytest.mark.parametrize("mode", ["sample", "proofread"])
def test_name_scan_finds_minorities_before_dispatch_and_releases_only_verified_positions(tmp_path, mode):
    segments = [(f"0:{i}", "김하늘 씨가 왔다.", f"{'金' if i < 60 else '今' if i < 64 else '锦'}夏宁先生来了。")
                for i in range(66)]
    segments[60] = ("0:60", "김하늘 씨, 의사를 불러요.", "今夏宁先生，去叫主治医生。")
    segments += [("0:66", "다른 사람이다.", "今夏宁先生来了。"), ("0:67", "김하늘 씨는 웃었다.", "他笑了。")]
    segments += [(f"0:{i}", "김하늘 씨가 갔다.", "金夏宁先生走了。") for i in range(68, 71)]
    transport = QueuedTransport([_text_reply("OK") for _ in range(12)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("校对全书", mode=mode, sources=[TASK_SOURCE])
    before = env.wait(sid)["job"]
    assert before["status"] == "paused" and before["pause_reason"] == "term_confirmation"
    assert not transport.captured and not env.proposals(sid)
    [q] = _questions(env, sid)
    assert q["term"] == "김하늘" and set(q["candidates"]) == {"金夏宁", "今夏宁", "锦夏宁"}
    assert "4 处" in q["reason"] and "2 处" in q["reason"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": q["id"], "action": "decide_term",
                                     "term_src": "김하늘", "term_dst": "金夏宁", "scope": "work"})
    proposals = env.proposals(sid)
    assert {p["segment_id"] for p in proposals} == {f"1/0:{i}" for i in range(60, 66)}
    assert all(p["suggested_dst"] == "金夏宁" + p["original_dst"][3:] and p["basis"] == "decision" for p in proposals)
    assert env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"][60]["dst"] == "今夏宁先生，去叫主治医生。"
    after = env.wait(sid)["job"]
    assert after["id"] == before["id"] and after["status"] == "completed"
    assert len(env.proposals(sid)) == 6


def test_deep_review_asks_about_each_doubted_place_and_never_resends_completed_batch(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)
    transport = QueuedTransport([_reply(_edit(0, "哨兵", "超能力者", "에스퍼一词含义不同"),
                                        _edit(1, "哨兵", "异能者", "에스퍼另有译法")),
                                 _reply(_edit(20, "哨兵", "异能者", "에스퍼建议改用另一译法")), _text_reply("OK")])
    env = _env(tmp_path, transport, [(f"0:{i}", "에스퍼가 왔다.", "哨兵来了。") for i in range(48)])
    sid = env.send_with("完整校对", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed" and len(transport.captured) == 3
    questions = _questions(env, sid)
    assert [q["segment_id"] for q in questions] == ["1/0:0", "1/0:1"]
    assert "另有 1 处" in questions[1]["missing_evidence"]
    assert questions[0]["candidates"] == ["哨兵", "超能力者"] and not env.proposals(sid)
    requests = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    targets = [k for r in requests if r["event"] == "sent" for k in r["targets"]]
    assert len(targets) == len(set(targets)) == 48


def test_perspective_and_wordplay_require_local_review_but_spoken_correction_survives(tmp_path):
    segments = [("0:0", "그는 저를 놀렸다.", "小伙子把他当傻子。"),
                ("0:1", "“나를 불러?”", "“叫他吗？”"),
                ("0:2", "“흰 우유?”", "“白牛奶？”"), ("0:3", "귀엽게….", "真可爱……")]
    transport = QueuedTransport([_reply(_edit(0, "他", "我", "저를指我"), _edit(1, "他", "我", "나를是我"),
                                        _edit(2, "白牛奶", "白宇允", "原文是谐音"), _edit(3, "真可爱", "可爱地", "副词"))])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    assert [r["segment_id"] for r in env.proposals(sid)] == ["1/0:1"]
    questions = _questions(env, sid)
    assert {q["segment_id"] for q in questions} == {"1/0:0", "1/0:2", "1/0:3"}
    assert not any(q.get("bulk_dst") for q in questions)


def test_legacy_bulk_cannot_remove_an_open_or_confirmed_term(tmp_path):
    segments = [(f"0:{i}", "에스퍼가 왔다.", "哨兵来了。") for i in range(10)]
    env = _env(tmp_path, QueuedTransport([]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    root = tmp_path / "cache" / "assistant" / sid
    card = {"id": "q", "source": "1", "status": "open", "term": "에스퍼", "segment_id": "1/0:0",
            "candidates": ["哨兵", "超能力者"], "origin": "model", "consistency": True,
            "question": "沿用原译吗？", "dst": "哨兵来了。", "src": "에스퍼가 왔다."}
    (root / "uncertainties.json").write_text(json.dumps({"items": [card], "term_decisions": []}))
    row = {"id": "p", "source": "1", "kind": "text", "status": "pending", "segment_id": "1/0:1",
           "issue": "mistranslation", "src": "에스퍼가 왔다.", "original_dst": "哨兵来了。",
           "suggested_dst": "异能者来了。", "reason": "术语"}
    (root / "proposals.json").write_text(json.dumps({"items": [row], "rejected": []}))
    for _ in range(2):
        result = env.call("resolve", {"action": "accept", "session_id": sid, "ids": ["p"]})
        assert result["skipped"] == ["p"]
        assert not env.call("changes", {"session_id": sid})["changes"]
        if _ == 0:
            env.call("resolve_uncertainty", {"session_id": sid, "id": "q", "action": "decide_term",
                                             "term_src": "에스퍼", "term_dst": "哨兵"})


def test_same_term_twice_shared_suffix_and_compound_homonym():
    from transoria.workflows.assistant.sample_index import SampleIndex
    from transoria.workflows.assistant.workspace import Segment
    from transoria.workflows.translation.review import ReviewSuggestion

    def suspect(src, before, after, reason):
        rows = [Segment(f"1/0:{i}", src, before) for i in range(20)]
        return SampleIndex(rows).question(ReviewSuggestion("1/0:0", before, after, "mistranslation", reason), rows[0])

    assert suspect("에스퍼와 에스퍼", "哨兵和哨兵", "哨兵和超能力者", "原文에스퍼").term == "에스퍼"
    rows = [Segment(f"1/0:{i}", "가이딩", "疏导") for i in range(20)]
    rows.append(Segment("1/0:20", "가이딩하자", "强力疏导"))
    edit = ReviewSuggestion("1/0:20", "强力疏导", "用力引导", "mistranslation", "가이딩하자")
    assert SampleIndex(rows).question(edit, rows[-1]).candidates == ("疏导", "引导")
    assert not suspect("동정심", "同情心", "生手心", "原文동정")


@pytest.mark.parametrize("reason", ["term_confirmation", "user_paused", "source_lost", "budget_exceeded"])
def test_only_the_last_answer_resumes_a_term_pause(tmp_path, reason):
    transport = QueuedTransport([_text_reply("OK") for _ in range(10)])
    rows = [(f"0:{i}", "김하늘 씨가 왔다.", ("金" if i < 60 else "今") + "夏宁先生来了。")
            for i in range(65)]
    rows += [(f"0:{i}", "이하준 씨가 왔다.", ("李" if i < 125 else "黎") + "河俊先生来了。")
             for i in range(65, 130)]
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检比例：30%\n按章抽检", mode="sample", sources=[TASK_SOURCE])
    before = env.wait(sid)["job"]
    first, last = _questions(env, sid)
    assert not transport.captured
    path = tmp_path / "cache" / "assistant" / sid / "job.json"
    job = json.loads(path.read_text(encoding="utf-8"))
    job["pause_reason"] = reason
    path.write_text(json.dumps(job), encoding="utf-8")

    def confirm(q):
        env.call("resolve_uncertainty", {"session_id": sid, "id": q["id"], "action": "decide_term",
                                         "term_src": q["term"], "term_dst": q["candidates"][0]})

    confirm(first)
    assert env.wait(sid)["job"]["status"] == "paused" and not transport.captured
    confirm(last)
    after = env.wait(sid)["job"]
    assert before["id"] == after["id"]
    if reason == "term_confirmation":
        assert after["status"] == "completed" and transport.captured
    else:
        assert after["pause_reason"] == reason and not transport.captured


def _spelling_pause(tmp_path, replies, odd={7: "今"}):
    rows = [(f"0:{i}", "김하늘 씨가 왔다.", odd.get(i, "金") + f"夏宁先生第{i}次来了。") for i in range(40)]
    transport = QueuedTransport(replies)
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["pause_reason"] == "term_confirmation" and not transport.captured
    [question] = _questions(env, sid)
    return env, sid, question


def test_spelling_question_shows_how_often_and_where_each_candidate_is_used(tmp_path):
    _, _, question = _spelling_pause(tmp_path, [])
    common, odd = question["usages"]
    assert (common["text"], common["count"]) == ("金夏宁", 39) and "金夏宁" in common["dst"]
    assert odd == {"text": "今夏宁", "count": 1, "src": "김하늘 씨가 왔다.", "dst": "今夏宁先生第7次来了。",
                   "before": "金夏宁先生第6次来了。", "after": "金夏宁先生第8次来了。"}


@pytest.mark.parametrize("answer", [{"action": "keep"}, {"action": "edit", "dst": "金夏宁先生第7次来了。"}])
def test_an_answer_for_one_place_also_ends_the_wait(tmp_path, answer):
    env, sid, question = _spelling_pause(tmp_path, [_text_reply("OK") for _ in range(8)])
    env.call("set_backup", {"session_id": sid, "backup": False})
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], **answer})
    assert env.wait(sid)["job"]["status"] == "completed"
    assert all(q["status"] != "open" for q in _questions(env, sid))


def test_an_edit_found_by_asking_again_also_ends_the_wait(tmp_path):
    edit = ("propose_edits", {"edits": [{"segment_id": "1/0:7", "old": "今夏宁", "new": "金夏宁",
                                         "issue": "mistranslation", "reason": "同一人"}]})
    env, sid, question = _spelling_pause(tmp_path, [_tool_reply(edit), *[_text_reply("OK") for _ in range(8)]])
    env.call("set_backup", {"session_id": sid, "backup": False})
    card = {"session_id": sid, "key": f"question:{question['id']}:{question['segment_id']}"}
    state = ask(env, card, "generate", "只改这一处")
    assert env.call("poll", {"session_id": sid})["job"]["status"] == "paused"
    env.call("discuss", {**card, "action": "apply", "version": state["version"]})
    assert env.wait(sid)["job"]["status"] == "completed"


def test_answering_one_place_moves_on_to_the_next_until_none_is_left(tmp_path):
    env, sid, question = _spelling_pause(
        tmp_path, [_text_reply("OK") for _ in range(8)], {7: "今", 20: "今", 30: "锦"})
    env.call("set_backup", {"session_id": sid, "backup": False})
    seen = []
    for dst in ("金夏宁先生第7次来了。", "金夏宁先生第20次来了。", "金夏宁先生第30次来了。"):
        assert env.wait(sid)["job"]["status"] == "paused"
        [question] = [q for q in _questions(env, sid) if q["status"] == "open"]
        seen.append((question["segment_id"], [(use["text"], use["count"]) for use in question["usages"]]))
        env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "edit", "dst": dst})
    assert seen == [("1/0:7", [("金夏宁", 37), ("今夏宁", 2), ("锦夏宁", 1)]),
                    ("1/0:20", [("金夏宁", 38), ("今夏宁", 1), ("锦夏宁", 1)]),
                    ("1/0:30", [("金夏宁", 39), ("锦夏宁", 1)])]
    assert env.wait(sid)["job"]["status"] == "completed"
    assert not [q for q in _questions(env, sid) if q["status"] == "open"]


def test_a_place_fixed_by_hand_is_skipped_and_the_card_follows_the_live_text(tmp_path):
    env, sid, question = _spelling_pause(
        tmp_path, [_text_reply("OK") for _ in range(8)], {7: "今", 20: "今", 30: "锦"})
    env.call("set_backup", {"session_id": sid, "backup": False})
    assert "另有 2 处" in question["missing_evidence"]
    for segment, dst in (("0:20", "金夏宁先生第20次来了！"), ("0:30", "锦夏宁先生第30次来了！")):
        env.router.call("proofreading.update_segment", {"task_id": TASK_SOURCE["task_id"], "segment_id": segment, "dst": dst})
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "edit", "dst": "金夏宁先生第7次来了。"})
    [card] = [q for q in _questions(env, sid) if q["status"] == "open"]
    assert (card["segment_id"], card["dst"]) == ("1/0:30", "锦夏宁先生第30次来了！")
    assert [(use["text"], use["count"]) for use in card["usages"]] == [("金夏宁", 39), ("锦夏宁", 1)]
    assert not card["missing_evidence"]


def test_deciding_another_source_word_does_not_leave_the_job_waiting_for_nothing(tmp_path):
    env, sid, question = _spelling_pause(tmp_path, [_text_reply("OK") for _ in range(8)])
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": "하늘", "term_dst": "夏宁"})
    assert env.wait(sid)["job"]["status"] == "completed"
