"""Sampling receipts are never a claim of full coverage."""

import json
from collections import Counter

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)


def _requests(tmp_path):
    path = next(tmp_path.rglob("review-requests.jsonl"))
    return [row for line in path.read_text().splitlines() if (row := json.loads(line))["event"] == "sent"]


def test_sampled_job_is_persisted_and_does_not_review_whole_book(tmp_path):
    segments = [(f"{i // 100}:{i}", "비가 오는 날이다.", f"这是下雨的第{i}天。") for i in range(600)]
    transport = QueuedTransport([_text_reply("OK") for _ in range(100)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("普通校对", mode="sample", sources=[TASK_SOURCE])
    poll = env.wait(sid)
    assert poll["job"]["status"] == "completed"
    targets = [sid for row in _requests(tmp_path) for sid in row["targets"]]
    report = poll["job"]["sampling"]
    assert report["total"] == 600 and report["reviewed"] == report["planned"] == 120
    assert report["checked"] == 0 and report["verdict"] == "supported"
    assert len(targets) == len(set(targets)) == 120
    assert set(Counter(s.split(":")[0] for s in targets).values()) == {20}
    assert [row["sampling"] for row in poll["events"] if row["kind"] == "job_summary"] == [report]
    assert not env.proposals(sid)
    path = next(tmp_path.rglob("job.json"))
    from transoria.workflows.assistant.job import JobState

    saved = JobState.from_dict(json.loads(path.read_text()))
    assert saved.snapshot()["sampling"] == report
    assert {s for u in saved.units for s in u.selected} == set(targets)


def test_suspect_title_search_only_expands_unseen_matches_and_keeps_real_teachers(tmp_path, monkeypatch):
    from transoria.workflows.assistant import sampling

    def fixed_draw(chapters):
        return sampling.BookSample(90, {"1/0:0"}), {"1/0:0", "1/0:1"}

    monkeypatch.setattr(sampling, "draw", fixed_draw)
    segments = [(f"0:{i}", "조용하다.", "很安静。") for i in range(90)]
    for i in (0, 1, 21, 85):
        segments[i] = (f"0:{i}", "선생님, 살려 주세요!", "老师，请救救我！")
    segments[55] = ("0:55", "수학 선생님이 수업했다.", "数学老师讲课了。")

    def reply(*indices):
        rows = [{"id": f"1/0:{index}", "old": "老师", "new": "先生", "issue": "address", "reason": "此处为求救敬称"}
                for index in indices]
        if 21 in indices:
            rows.append({"id": "1/0:55", "old": "讲课", "new": "睡着", "issue": "mistranslation", "reason": "无关"})
        return _text_reply("\n".join(json.dumps(row) for row in [*rows, {"done": True, "unfinished": []}]))

    transport = QueuedTransport([reply(0, 1), reply(21, 85)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed"
    assert job["sampling"]["checked"] == 3 and job["sampling"]["verdict"] == "insufficient"
    first, follow = _requests(tmp_path)
    assert first["targets"] == ["1/0:0", "1/0:1"]
    assert follow["reason"] == "sample_check" and follow["targets"] == ["1/0:21", "1/0:55", "1/0:85"]
    assert "抽检扩查" in str(transport.captured[-1]["payload"]["messages"])
    assert {row["segment_id"] for row in env.proposals(sid)} == {"1/0:0", "1/0:1", "1/0:21", "1/0:85"}
    assert env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"][0]["dst"] == "老师，请救救我！"

    transport.responses.extend([_text_reply("OK") for _ in range(20)])
    env.send_with("深度校对", session_id=sid, mode="proofread")
    deep = env.wait(sid)["job"]
    assert deep["inherited"] == 2 and deep["coverage"]["reviewed_total"] == 90
    remaining = [key for row in _requests(tmp_path)[2:] for key in row["targets"]]
    assert set(remaining).isdisjoint(first["targets"])
    assert set(follow["targets"]) <= set(remaining)
    assert "跳过这些词" in str(transport.captured[2:])


def test_resume_keeps_the_draw_and_only_retries_the_missing_sample(tmp_path):
    segments = [(f"0:{i}", "비가 오는 날이다.", "今天下雨了。") for i in range(300)]
    transport = QueuedTransport([_text_reply("OK") for _ in range(20)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    job = env.wait(sid)["job"]
    assert job["status"] == "paused" and job["sampling"]["verdict"] == "incomplete"
    path = next(tmp_path.rglob("job.json"))
    original = json.loads(path.read_text())
    assert 0 < job["sampling"]["reviewed"] < job["sampling"]["planned"]
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    completed = env.wait(sid)["job"]
    assert completed["status"] == "completed"
    resumed = json.loads(path.read_text())
    assert original["samples"]["1"]["audit"] == resumed["samples"]["1"]["audit"]
    assert original["samples"]["1"]["evidence"].items() <= resumed["samples"]["1"]["evidence"].items()
    assert len(resumed["samples"]["1"]["evidence"]) == 60
    assert [u["selected"] for u in original["units"]] == [u["selected"] for u in resumed["units"]]
    actual = [sid for row in _requests(tmp_path) for sid in row["targets"]]
    assert len(set(actual)) == len(actual) == 60
    assert set(actual) == {sid for u in original["units"] for sid in u["selected"]}


def test_the_80_percent_test_is_conservative_and_excludes_expansion():
    from transoria.workflows.assistant.sampling import (
        BookSample,
        summary,
        supports_target,
    )

    assert not supports_target(10000, 13, 0)
    assert supports_target(10000, 14, 0)
    assert not supports_target(10000, 14, 1)
    assert not supports_target(10000, 14, 0, books=2)
    assert not supports_target(10000, 60, 12)
    sample = BookSample(10000, {str(i) for i in range(14)})
    sample.focus = {str(i): ["先生"] for i in range(14, 114)}
    seen = {str(i) for i in range(114)}
    report = summary({"1": sample}, {"1": seen}, 14, "completed")
    assert report["verdict"] == "supported" and report["audit"] == 14
    sample.flagged.add("0")
    assert summary({"1": sample}, {"1": seen}, 14, "completed")["verdict"] == "insufficient"
    assert summary({"1": sample}, {"1": seen - {"0"}}, 14, "completed")["verdict"] == "incomplete"


def test_followup_on_a_changed_name_checks_alternate_spellings_but_not_unrelated_rewrites():
    from transoria.llm.usage import TokenUsage
    from transoria.workflows.assistant.sampling import BookSample
    from transoria.workflows.assistant.workspace import Segment
    from transoria.workflows.translation.review import ReviewSuggestion
    from transoria.workflows.translation.review_batch import ReviewBatchOutcome

    book = BookSample(4, {"0"})
    edit = ReviewSuggestion("0", "小林到家了。", "林志远到家了。", "name", "原名", term="임지원", term_to="林志远")
    output = ReviewBatchOutcome(("0",), (edit,), (), TokenUsage())
    book.observe(output, [Segment("0", "임지원이 왔다.", edit.original_dst)])
    rows = [Segment("1", "임지원이 왔다.", "林智远来了。"),
            Segment("2", "", "小林回家了。"), Segment("3", "비가 왔다.", "下雨了。")]
    assert book.expand(rows, {"0"}) == ["1", "2"]
    assert book.expand(rows, {"0", "1", "2"}) == []
    unrelated = ReviewSuggestion("2", "小林回家了。", "林志远住院了。", "mistranslation", "猜测")
    assert not book.scoped(ReviewBatchOutcome(("2",), (unrelated,), (), TokenUsage()), rows).suggestions


def test_switching_modes_cannot_discard_an_unfinished_checkpoint(tmp_path):
    import pytest

    from transoria.bridge.errors import BridgeError

    env = _env(tmp_path, QueuedTransport([_text_reply("OK") for _ in range(50)]),
               [(f"0:{i}", "날씨가 좋다.", "天气很好。") for i in range(300)])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE], budget_tokens=1)
    original = env.wait(sid)["job"]
    assert original["status"] == "paused" and "sampling" not in original
    with pytest.raises(BridgeError, match="新对话"):
        env.send_with("抽检", session_id=sid, mode="sample")
    assert env.wait(sid)["job"] == original


def test_deep_review_only_sends_the_remainder_after_sampling(tmp_path):
    segments = [(f"{i // 100}:{i}", "봄이 왔다.", "春天来了。") for i in range(200)]
    transport = QueuedTransport([_text_reply("OK") for _ in range(60)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    before = _requests(tmp_path)
    sample_ids = {key for row in before for key in row["targets"]}
    assert len(sample_ids) == 40
    check = env.call("sessions", {"message": "深度校对", "mode": "proofread", "sources": [TASK_SOURCE]})
    assert check["checkpoint"]["session_id"] == sid and check["checkpoint"]["sampled"]
    env.send_with("深度校对", session_id=sid, mode="proofread")
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["inherited"] == 40
    assert "sampling" not in job and job["coverage"]["reviewed_total"] == 200
    remaining = [key for row in _requests(tmp_path)[len(before):] for key in row["targets"]]
    assert len(set(remaining)) == len(remaining) == 160
    assert sample_ids.isdisjoint(remaining)


def test_partial_sample_only_credits_finished_passages(tmp_path):
    env = _env(tmp_path, QueuedTransport([_text_reply("OK") for _ in range(70)]),
               [(f"0:{i}", "봄이 왔다.", "春天来了。") for i in range(300)])
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    original = env.wait(sid)["job"]
    assert original["status"] == "paused"
    env.send_with("深度校对", session_id=sid, mode="proofread")
    job = env.wait(sid)["job"]
    assert job["inherited"] == original["sampling"]["reviewed"] < 60
    assert job["coverage"]["reviewed_total"] == 300
    assert len([key for r in _requests(tmp_path) for key in r["targets"]]) == 300


def test_accepted_sample_survives_upgrade_and_only_the_unseen_text_is_reviewed(tmp_path, monkeypatch):
    from transoria.workflows.assistant import sampling

    def fixed_draw(chapters):
        return sampling.BookSample(30, {"1/0:0"}), {"1/0:0", "1/0:2"}

    monkeypatch.setattr(sampling, "draw", fixed_draw)
    segments = [(f"0:{i}", "봄이 왔다.", "春天来了。") for i in range(30)]
    segments[0] = ("0:0", "봄이 왔다.", "冬天来了。")
    reply = '{"id":"1/0:0","old":"冬天","new":"春天","reason":"봄 是春天","issue":"mistranslation"}\n{"done":true,"unfinished":[]}'
    transport = QueuedTransport([_text_reply(reply)] + [_text_reply("OK") for _ in range(10)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    [edit] = env.proposals(sid)
    env.call("set_backup", {"session_id": sid, "backup": False})
    env.call("resolve", {"action": "accept", "session_id": sid, "ids": [edit["id"]]})
    assert env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"][0]["dst"] == "春天来了。"
    env.send_with("深度校对", session_id=sid, mode="proofread")
    assert env.wait(sid)["job"]["inherited"] == 2
    assert Counter(key for r in _requests(tmp_path) for key in r["targets"]) == Counter(f"1/0:{i}" for i in range(30))


def test_changed_reference_and_changed_alignment_are_not_credited():
    from transoria.workflows.assistant.job import build_job
    from transoria.workflows.assistant.sampling import evidence_key
    from transoria.workflows.assistant.workspace import BookInfo, Workspace

    def workspace(ref_hash, src):
        target = BookInfo("1", "target", "epub", None, None, role="target", pair_with="2", content_hash="translation")
        ref = BookInfo("2", "ref", "epub", None, None, role="source_ref", content_hash=ref_hash)
        return Workspace.build([(target, [{"segment_id": "0:1", "src": src, "dst": "译文"}]), (ref, [])])
    earlier = workspace("first", "원문")
    task = build_job(earlier, goal="抽检", sampled=True)
    task.coverage.record("review", ["1/0:1"], task.focus)
    task.samples["1"].evidence["1/0:1"] = evidence_key(earlier.segments[0])
    for current, expected in [(earlier, 1), (workspace("first", ""), 0), (workspace("second", "원문"), 0)]:
        deep = build_job(current, goal="深度校对")
        deep.inherit_sample(task, current)
        assert deep.coverage.summary()["reviewed_total"] == expected
        assert deep.counts()["done"] == expected


def test_changed_book_does_not_silently_restart_the_review(tmp_path):
    path = tmp_path / "chapter.txt"
    path.write_text("第一句。\n第二句。\n第三句。\n", encoding="utf-8")
    transport = QueuedTransport([_text_reply("OK") for _ in range(10)])
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(path)]})["sources"]
    sid = env.send_with("抽检", mode="sample", sources=sources)
    original = env.wait(sid)["job"]
    calls = len(transport.captured)
    path.write_text("另一部书。\n", encoding="utf-8")
    env.send_with("深度校对", session_id=sid, mode="proofread")
    state = env.wait(sid)
    assert state["job"] == original and len(transport.captured) == calls
    assert any(e["kind"] == "error" and "保留原进度" in e["message"] for e in state["events"])
