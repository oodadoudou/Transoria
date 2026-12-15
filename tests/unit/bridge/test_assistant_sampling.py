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

    def fixed_draw(chapters, rate):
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

    def fixed_draw(chapters, rate):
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


def test_sample_search_limits_consistent_hits_and_preserves_ambiguous_names_after_restart():
    from transoria.llm.usage import TokenUsage
    from transoria.workflows.assistant.sampling import BookSample
    from transoria.workflows.assistant.workspace import Segment
    from transoria.workflows.translation.review import ReviewSuggestion
    from transoria.workflows.translation.review_batch import ReviewBatchOutcome

    rows = [Segment(str(i), "신율이 왔다.", "信律来了。") for i in range(1000)]
    rows.extend([Segment("old", "신율", "申律"), Segment("mixed", "신율", "信律与申律"),
                 Segment("missing", "신율", "他"), Segment("twice", "신율과 신율", "信律"),
                 Segment("unpaired", "", "申律"), Segment("unreliable", "신율", "别名", alignment_reliable=False)])
    book = BookSample(len(rows), {"0", "1"})
    change = ReviewSuggestion("old", "申律", "信律", "name", "音译", term="신율", term_to="信律")
    book.observe(ReviewBatchOutcome(("0", "1", "old"), (change,), (), TokenUsage(), dropped=1), rows)
    assert book.flagged == {"old"}
    restored = BookSample.from_dict(json.loads(json.dumps(book.to_dict())))
    selected = restored.expand(rows, {"0", "old"})
    assert selected == book.expand(rows, {"0", "old"})
    assert selected[-4:] == ["mixed", "missing", "twice", "unpaired"]
    assert len(selected) == 12 and len(set(selected)) == 12 and "0" not in selected
    assert book.expand(rows, set(selected)) == []
    legacy = book.to_dict()
    legacy.pop("forms")
    assert BookSample.from_dict(legacy).focus == book.focus


def test_repeated_term_challenge_opens_one_question_across_batches_and_resume(tmp_path, monkeypatch):
    from transoria.workflows.assistant import sampling

    segments = [(f"0:{i}", "에스퍼가 왔다.", "哨兵来了。") for i in range(100)]
    monkeypatch.setattr(sampling, "draw", lambda _, rate: (
        sampling.BookSample(100, {"1/0:0"}), {f"1/0:{i}" for i in range(60)}))

    def reply(i, word):
        row = {"id": f"1/0:{i}", "old": "哨兵", "new": word, "issue": "mistranslation", "reason": "原文“에스퍼”指超能力者"}
        return _text_reply(json.dumps(row) + '\n{"done":true,"unfinished":[]}')

    transport = QueuedTransport([reply(0, "异能者"), reply(20, "超能力者"), reply(40, "异能者")])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    assert env.wait(sid)["job"]["status"] == "paused"
    [first] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert first["consistency"] and "100" in first["reason"] and "bulk_dst" not in first
    import pytest

    from transoria.bridge.errors import BridgeError

    assert env.wait(sid)["job"]["pause_reason"] == "term_confirmation"
    with pytest.raises(BridgeError, match="术语确认"):
        env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    with pytest.raises(BridgeError, match="术语确认"):
        env.send_with("深度校对", session_id=sid, mode="proofread")
    assert len(_requests(tmp_path)) == 1
    decision = env.call("resolve_uncertainty", {"session_id": sid, "id": first["id"], "action": "decide_term",
                                               "term_src": "에스퍼", "term_dst": "哨兵", "scope": "work"})
    assert decision["term_decisions"][0]["dst"] == "哨兵"
    assert env.wait(sid)["job"]["pause_reason"] == "budget_exceeded"
    assert len(_requests(tmp_path)) == 1
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    assert env.wait(sid)["job"]["status"] == "completed"
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["id"] == first["id"] and question["status"] == "term_decided"
    assert "에스퍼 → 哨兵" in str(transport.captured[1]["payload"]["messages"])
    assert len(_requests(tmp_path)) == 3 and not env.proposals(sid)
    assert len({k for r in _requests(tmp_path) for k in r["targets"]}) == 60
    transport.responses.extend([reply(60, "超能力者"), *[_text_reply("OK") for _ in range(10)]])
    env.send_with("深度校对", session_id=sid, mode="proofread")
    assert env.wait(sid)["job"]["inherited"] == 60
    assert "에스퍼 → 哨兵" in str(transport.captured[3]["payload"]["messages"])
    assert not env.proposals(sid)


def test_sample_kinship_hints_are_local_logged_and_cannot_be_bulk_accepted(tmp_path, monkeypatch):
    from transoria.workflows.assistant import sampling

    monkeypatch.setattr(sampling, "draw", lambda _, rate: (sampling.BookSample(2, {"1/1:1"}), {"1/1:1"}))
    edit = {"id": "1/1:1", "old": "老爸", "new": "混蛋", "issue": "mistranslation", "reason": "애비是骂人的词"}
    transport = QueuedTransport([_text_reply(json.dumps(edit) + '\n{"done":true,"unfinished":[]}')])
    env = _env(tmp_path, transport, [("0:0", "아비에게 칼을 맞았다.", "被父亲刺伤。"),
                                    ("1:1", "찌른 애비는 어딨대?", "捅我的老爸在哪儿？")])
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    [request] = _requests(tmp_path)
    assert request["targets"] == ["1/1:1"] and request["context"] == ["1/0:0"]
    assert "아비에게" in str(transport.captured[0]["payload"]["messages"])
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert "老爸" in question["question"] and not question.get("bulk_dst") and not env.proposals(sid)


def test_decision_during_sample_blocks_late_term_change_and_reaches_next_request(tmp_path, monkeypatch):
    import asyncio
    import threading

    from transoria.workflows.assistant import sampling

    monkeypatch.setattr(sampling, "draw", lambda _, rate: (
        sampling.BookSample(300, {"1/0:0"}), {f"1/0:{i}" for i in range(60)}))
    # Two requests launch before a term question pauses the third.
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 2)
    ready, decided = threading.Event(), threading.Event()

    class MidReview(QueuedTransport):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            if len(self.captured) == 1:
                assert await asyncio.to_thread(ready.wait, 5)
            elif len(self.captured) == 2:
                ready.set()
                assert await asyncio.to_thread(decided.wait, 6)
            return result

    def reply(index):
        row = {"id": f"1/0:{index}", "old": "哨兵", "new": "异能者", "issue": "mistranslation", "reason": "에스퍼指异能者"}
        return _text_reply(json.dumps(row) + '\n{"done":true,"unfinished":[]}')

    transport = MidReview([reply(0), reply(20), _text_reply("OK")])
    env = _env(tmp_path, transport, [(f"0:{i}", "에스퍼가 왔다.", "哨兵来了。") for i in range(300)])
    sid = env.call("send", {"message": "抽检", "mode": "sample", "sources": [TASK_SOURCE],
                            "budget_tokens": 50000})["session_id"]
    try:
        import time

        assert ready.wait(5)
        for _ in range(100):
            if env.call("uncertainties", {"session_id": sid})["uncertainties"]:
                break
            time.sleep(0.01)
        [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
        assert env.call("poll", {"session_id": sid})["running"]
        env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                         "term_src": "에스퍼", "term_dst": "哨兵", "scope": "work"})
    finally:
        decided.set()
    assert env.wait(sid)["job"]["status"] == "completed"
    assert not env.proposals(sid) and len(transport.captured) == 3
    assert "에스퍼 → 哨兵" in str(transport.captured[-1]["payload"]["messages"])
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["status"] == "term_decided"


def test_wrong_actor_does_not_expand_every_other_character_or_drop_unpaired_hits():
    from transoria.workflows.assistant.sampling import BookSample
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment(f"a{i}", "태성", "泰成") for i in range(50)]
    rows += [Segment(f"b{i}", "신율", "信律") for i in range(100)]
    rows += [Segment("both", "신율", "泰成和信律"), Segment("solo", "", "泰成")]
    sample = BookSample(len(rows), set(), clues={("泰成", "신율")}, forms={"신율": {"信律"}})
    hits = sample.expand(rows, set())
    assert {"both", "solo"} <= set(hits)
    assert not any(key.startswith("a") for key in hits)


def test_refused_role_context_is_never_reintroduced_and_mixed_usage_is_not_a_standard():
    from transoria.workflows.assistant.sample_index import SampleIndex
    from transoria.workflows.assistant.workspace import Segment
    from transoria.workflows.translation.review import ReviewSuggestion

    role = Segment("1/1:1", "아저씨라고 불러라.", "叫大叔。")
    next_role = Segment("1/2:2", "네, 아저씨.", "是，大叔。")
    index = SampleIndex([role, next_role])
    assert index.hints([next_role], frozenset({"1/1:1"})) == ("", [])
    rows = [Segment(str(i), "에스퍼", "哨兵" if i < 10 else "能力者") for i in range(20)]
    change = ReviewSuggestion("0", "哨兵", "异能者", "mistranslation", "原文에스퍼")
    assert SampleIndex(rows).question(change, rows[0]) is None


def test_old_name_inside_full_spelling_is_not_a_separate_occurrence():
    from transoria.workflows.assistant.sampling import BookSample
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment(str(i), "한신율", "韩信律") for i in range(40)]
    rows.append(Segment("mixed", "한신율", "韩信律和信律"))
    book = BookSample(len(rows), set(), clues={("信律", "한신율")}, forms={"한신율": {"韩信律"}})
    hits = book.expand(rows, set())
    assert len(hits) == 2 and "mixed" in hits


def test_half_sample_resumes_frozen_draw_then_deep_only_fills_remaining_half(tmp_path):
    env = _env(tmp_path, transport := QueuedTransport([_text_reply("OK") for _ in range(80)]),
               [(f"{i // 100}:{i}", "봄이 왔다.", "春天来了。") for i in range(400)])
    prompt = "抽检比例：５０％\n按章抽检，保留叙事视角。"
    sid = env.send_with(prompt, mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    job = env.wait(sid)["job"]
    assert job["status"] == "paused" and job["sampling"]["planned"] == 200
    path = next(tmp_path.rglob("job.json"))
    checkpoint = json.loads(path.read_text())
    selected = {s for u in checkpoint["units"] for s in u["selected"]}
    assert len(selected) == 200 and checkpoint["goal"] == prompt
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    assert env.wait(sid)["job"]["sampling"]["reviewed"] == 200
    first = [s for call in _requests(tmp_path) for s in call["targets"]]
    assert set(first) == selected and len(first) == 200
    assert {s.split(":")[0] for s in first} == {"1/0", "1/1", "1/2", "1/3"}
    for sent in transport.captured:
        messages = str(sent["payload"]["messages"])
        assert "保留叙事视角" in messages and "抽检比例" not in messages
    env.send_with("深度校对", session_id=sid, mode="proofread")
    deep = env.wait(sid)["job"]
    assert deep["inherited"] == 200 and deep["coverage"]["reviewed_total"] == 400
    targets = [s for call in _requests(tmp_path) for s in call["targets"]]
    assert len(targets) == len(set(targets)) == 400


def test_bad_sample_rate_does_not_start_a_job(tmp_path):
    import pytest

    from transoria.bridge.errors import BridgeError

    transport = QueuedTransport()
    env = _env(tmp_path, transport, [("0:0", "봄", "春天")])
    for value in ("0%", "-10%", "101%", "20%\n抽检比例：50%", "0.001%", "一半", ""):
        with pytest.raises(BridgeError, match="抽检比例"):
            env.call("send", {"message": f"抽检比例：{value}\n抽检", "mode": "sample", "sources": [TASK_SOURCE]})
    assert not transport.captured and not list(tmp_path.rglob("job.json"))


def test_sample_rates_round_up_once_per_book_even_with_many_one_line_chapters():
    from transoria.workflows.assistant.sampling import draw, sample_request

    chapters = {str(n): [str(n)] for n in range(101)}
    for prompt, expected in (("抽检", 21), ("Sample rate: 12.5%", 13), ("抽检比例：1%", 2),
                             ("抽检比例: 50", 51), ("抽检比例：100%", 101), ("抽检比例：0.01%", 1)):
        rate, _ = sample_request(prompt)
        book, targets = draw(chapters, rate)
        assert len(targets) == expected
        assert book.audit <= targets <= chapters.keys()


def test_high_rate_windows_fit_after_reserving_random_audit():
    from fractions import Fraction
    from math import ceil

    from transoria.workflows.assistant.sampling import draw

    chapters = {i: [f"{i}:{n}" for n in range(size)]
                for i, size in enumerate((102, 208, 58, 185, 175, 58, 115, 31, 222, 25))}
    for percent in (90, 95, 98, 99, 100):
        rate = Fraction(percent, 100)
        book, targets = draw(chapters, rate)
        assert len(targets) == ceil(book.total * rate)
        assert book.audit <= targets


def test_explicit_default_finds_and_resumes_existing_legacy_draw(tmp_path):
    transport = QueuedTransport([_text_reply("OK") for _ in range(20)])
    env = _env(tmp_path, transport, [(f"0:{i}", "봄", "春天") for i in range(300)])
    sid = env.send_with("按章抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    job = env.wait(sid)["job"]
    assert job["status"] == "paused"
    prompt = "抽检比例：20%\n按章抽检"
    found = env.call("sessions", {"message": prompt, "sources": [TASK_SOURCE]})
    assert found["checkpoint"]["session_id"] == sid
    changed = env.call("sessions", {"message": prompt.replace("20", "50"), "sources": [TASK_SOURCE]})
    assert not changed["checkpoint"]
    env.send_with(prompt, session_id=sid, mode="sample")
    assert env.wait(sid)["job"]["id"] == job["id"]


def test_replan_from_pause_keeps_receipts_budget_and_original_audit(tmp_path):
    transport = QueuedTransport([_text_reply("OK") for _ in range(50)])
    env = _env(tmp_path, transport, [(f"{i // 100}:{i}", "봄", "春天") for i in range(400)])
    sid = env.send_with("抽检比例：30%\n按章抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    path = next(tmp_path.rglob("job.json"))
    before = json.loads(path.read_text())
    assert before["pause_reason"] == "budget_exceeded"
    env.send_with("抽检比例：40%\n只检查性别", mode="sample", session_id=sid)
    after = json.loads(path.read_text())
    assert after["id"] == before["id"] and after["pause_reason"] == "budget_exceeded"
    assert after["coverage"] == before["coverage"] and after["tokens_used"] == before["tokens_used"]
    assert after["samples"]["1"]["audit"] == before["samples"]["1"]["audit"]
    assert env.wait(sid)["job"]["sampling"]["planned"] == 160
    assert len(transport.captured) == 1
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    report = env.wait(sid)["job"]["sampling"]
    assert report["reviewed"] == 160 and report["verdict"] == "insufficient"
    targets = [key for req in _requests(tmp_path) for key in req["targets"]]
    assert len(set(targets)) == len(targets) == 160
    assert {s.split(":")[0] for s in targets} == {"1/0", "1/1", "1/2", "1/3"}
    assert all("只检查性别" in str(req["payload"]) and "抽检比例" not in str(req["payload"])
               for req in transport.captured[1:])


def test_live_rate_steering_drains_then_resizes_without_replaying(tmp_path, monkeypatch):
    import asyncio
    import threading

    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)
    ready, release = threading.Event(), threading.Event()

    class HeldTransport(QueuedTransport):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            if len(self.captured) == 1:
                ready.set()
                assert await asyncio.to_thread(release.wait, 6)
            return result

    transport = HeldTransport([_text_reply("OK") for _ in range(40)])
    env = _env(tmp_path, transport, [(f"{i // 100}:{i}", "봄", "春天") for i in range(400)])
    sid = env.call("send", {"message": "抽检比例：30%\n按章抽检", "mode": "sample", "sources": [TASK_SOURCE]})["session_id"]
    assert ready.wait(5)
    first = env.call("poll", {"session_id": sid})["job"]
    try:
        env.call("send", {"message": "抽检比例：50%\n只检查性别", "mode": "sample", "session_id": sid})
        env.call("send", {"message": "把抽检比例改成 40%", "session_id": sid})
    finally:
        release.set()
    done = env.wait(sid)["job"]
    assert done["id"] == first["id"] and done["status"] == "completed"
    assert done["sampling"]["planned"] == done["sampling"]["reviewed"] == 160
    assert all("只检查性别" in str(req["payload"]) and "抽检比例" not in str(req["payload"])
               for req in transport.captured[1:])
    targets = [key for req in _requests(tmp_path) for key in req["targets"]]
    assert len(targets) == len(set(targets)) == 160


def test_reduce_sample_below_already_checked_then_deep_review(tmp_path):
    transport = QueuedTransport([_text_reply("OK") for _ in range(30)])
    env = _env(tmp_path, transport, [(f"0:{i}", "봄", "春天") for i in range(200)])
    sid = env.send_with("抽检比例：50%\n按章抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=1)
    checked = env.wait(sid)["job"]["sampling"]["reviewed"]
    assert checked == 20
    env.send_with("抽检改到 5%", session_id=sid)
    job = env.wait(sid)["job"]
    assert job["status"] == "completed"
    assert job["sampling"]["reviewed"] == job["sampling"]["planned"] == checked
    assert len(transport.captured) == 1
    env.send_with("深度校对", session_id=sid, mode="proofread")
    assert env.wait(sid)["job"]["inherited"] == checked
    targets = [key for req in _requests(tmp_path) for key in req["targets"]]
    assert len(targets) == len(set(targets)) == 200


def test_replan_while_awaiting_term_never_bypasses_user(tmp_path):
    transport = QueuedTransport([_text_reply("OK") for _ in range(10)])
    rows = [(f"0:{i}", "김하늘 씨가 왔다.", ("金" if i < 60 else "今") + "夏宁先生来了。")
            for i in range(65)]
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检比例：30%\n按章抽检", mode="sample", sources=[TASK_SOURCE])
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    env.send_with("抽检比例：40%\n按章抽检", session_id=sid, mode="sample")
    env.send_with("后续保留角色口癖", session_id=sid)
    pending = env.wait(sid)["job"]
    assert pending["pause_reason"] == "term_confirmation" and not transport.captured
    assert pending["sampling"]["rate"] == 40 and pending["sampling"]["planned"] == 26
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": question["term"], "term_dst": question["candidates"][0]})
    assert env.wait(sid)["job"]["sampling"]["reviewed"] == 26
    assert all("后续保留角色口癖" in str(req["payload"]) for req in transport.captured)


def test_resize_preserves_expansion_until_general_check_needs_it(tmp_path, monkeypatch):
    from transoria.workflows.assistant import sampling

    monkeypatch.setattr(sampling, "draw", lambda chapters, rate: (
        sampling.BookSample(30, {"1/0:0"}), {"1/0:0", "1/0:1"}))
    rows = [(f"0:{i}", "선생님!", "老师！") if i < 4 else (f"0:{i}", "비", "雨") for i in range(30)]
    edit = {"id": "1/0:0", "old": "老师", "new": "先生", "issue": "address", "reason": "此处为求救敬称"}
    transport = QueuedTransport([_text_reply(json.dumps(edit) + '\n{"done":true,"unfinished":[]}'),
                                 *[_text_reply("OK") for _ in range(10)]])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["sampling"]["checked"] == 2
    env.send_with("抽检改为 50%", session_id=sid)
    report = env.wait(sid)["job"]["sampling"]
    assert report["checked"] == 2 and report["reviewed"] == 15
    first = [sid for call in _requests(tmp_path) for sid in call["targets"]]
    assert len(set(first)) == len(first) == 17
    env.send_with("提高抽检比例到 100%", session_id=sid)
    report = env.wait(sid)["job"]["sampling"]
    assert report["checked"] == 0 and report["reviewed"] == 30
    assert "已专项核查" in str(transport.captured[-1]["payload"])
    assert len(env.proposals(sid)) == 1


def test_rate_phrases_and_questions_stay_distinct():
    from transoria.workflows.assistant.sampling import sample_request, sample_update

    before = "抽检比例：30%\n保留叙事视角"
    for text in ["把抽检比例从30%改成40%", "抽检改到 40%", "Sample rate: 40%", "改成４０％"]:
        assert sample_request(sample_update(text, before)) == sample_request("抽检比例：40%\n保留叙事视角")
    for question in ["是否要改成40%？", "这本书有40%是对话", "后续先暂停", "只看前30%可以吗？"]:
        assert not sample_update(question, before, paused=True)
