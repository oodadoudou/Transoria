"""Cross-chapter dispatch and per-passage receipts, without network access."""

import asyncio
import json
import os
from collections import Counter
from dataclasses import replace

import pytest

from transoria.llm.client import LlmRequestError
from transoria.llm.config import ModelConfig, ProviderFormat, ThinkingLevel
from transoria.llm.usage import TokenUsage
from transoria.bridge.handlers.assistant_store import Session, SessionStore
from transoria.workflows.assistant.job import MAX_PARALLEL_UNITS, JobState, build_job, run_job
from transoria.workflows.assistant.session import Reviewer, TurnContext, TurnResult
from transoria.workflows.assistant.workspace import BookInfo, Workspace
from transoria.workflows.translation.review_batch import ReviewBatchOutcome


MODEL = ModelConfig(id="m", display_name="m", provider_format=ProviderFormat.OPENAI, base_url="http://x",
                    model_id="m", thinking_level=ThinkingLevel.MEDIUM)


def _workspace(chapters=5, size=16):
    rows = [{"segment_id": f"{i // size}:{i}", "dst": f"译文{i}"} for i in range(chapters * size)]
    return Workspace.build([(BookInfo("1", "book", "txt", None, None), rows)])


def _ok(ws, group, **kwargs):
    return ReviewBatchOutcome(tuple(ws.segments[i].segment_id for i in group), (), (), TokenUsage(), **kwargs)


def _context(ws, review, limit=3, stop=lambda: False, emit=lambda *_: None):
    return TurnContext(None, MODEL, ws, emit, lambda _: [], stop, Reviewer(review, limit))


def test_free_slots_move_past_slow_chapter_with_one_limit():
    ws = _workspace()
    job = build_job(ws, goal="只查性别", issues=["gender"])
    live = peak = 0
    calls, progress = [], []

    def emit(kind, data):
        if kind == "doing" and data.get("tool") == "batch_review" and "total" in data:
            progress.append((data["done"], data["total"]))

    async def main():
        later = asyncio.Event()

        async def review(group, brief, on_usage, **options):
            nonlocal live, peak
            assert options["issues"] == ("gender",) and job.goal in brief
            assert job.counts()["running"] <= MAX_PARALLEL_UNITS
            live += 1
            peak = max(peak, live)
            calls.extend(group)
            if group[0] == 0:
                await asyncio.wait_for(later.wait(), timeout=2)
            if group[0] >= 48:
                later.set()
            await asyncio.sleep(0)
            live -= 1
            return _ok(ws, group)

        await run_job(job, _context(ws, review, emit=emit), persist_job=lambda _: None)

    asyncio.run(main())
    assert peak == 3 and sorted(calls) == list(range(80))
    assert progress == sorted(progress) and progress[-1] == (80, 80)
    assert job.status == "completed" and job.counts()["done"] == 5


def test_slow_requests_in_three_chapters_no_longer_hold_back_the_rest_of_the_book():
    ws = _workspace(chapters=12)
    job = build_job(ws, goal="只查性别", issues=["gender"])
    live = peak = open_peak = 0
    finished: list[int] = []

    async def main():
        rest_done = asyncio.Event()

        async def review(group, brief, on_usage, **options):
            nonlocal live, peak, open_peak
            live += 1
            peak, open_peak = max(peak, live), max(open_peak, job.counts()["running"])
            chapter = group[0] // 16
            if chapter < 3 and group[0] % 16 == 8:
                # The last request of each of the first three chapters waits for every later chapter.
                await asyncio.wait_for(rest_done.wait(), timeout=2)
            await asyncio.sleep(0)
            finished.append(group[0])
            if len([first for first in finished if first // 16 >= 3]) == 18:
                rest_done.set()
            live -= 1
            return _ok(ws, group)

        await run_job(job, _context(ws, review, limit=6), persist_job=lambda _: None)

    asyncio.run(main())
    # The user's concurrency limit still bounds the requests; the window bounds the chapters open at once.
    assert peak <= 6 and open_peak == MAX_PARALLEL_UNITS == 8
    assert job.status == "completed" and job.counts()["done"] == 12 and sorted(finished) == list(range(0, 192, 8))
    # Every later chapter finished while the three slow ones were still waiting.
    assert all(first // 16 < 3 for first in finished[-3:])


@pytest.mark.parametrize("reason", ["user_paused", "quota_exhausted", "auth_failed"])
def test_stop_queued_chapters_and_resume_only_missing_targets(reason):
    ws = _workspace()
    job = build_job(ws, goal="检查名字", issues=["name"])
    stop = False
    started, completed = [], []

    async def review(group, brief, on_usage, **kwargs):
        nonlocal stop
        started.extend(group)
        await asyncio.sleep(0)
        if group[0] == 0:
            if reason == "quota_exhausted":
                raise LlmRequestError("insufficient_quota")
            if reason == "auth_failed":
                raise LlmRequestError("invalid api key")
            stop = True
        completed.extend(group)
        return _ok(ws, group)

    asyncio.run(run_job(job, _context(ws, review, stop=lambda: stop), persist_job=lambda _: None))
    assert job.status == "paused" and job.pause_reason == reason
    assert job.counts()["running"] == 0 and len(started) == 24
    restored = JobState.from_dict(job.to_dict())
    assert restored.coverage.summary()["reviewed_total"] == len(completed)

    async def resume(group, *args, **kwargs):
        completed.extend(group)
        return _ok(ws, group)

    asyncio.run(run_job(restored, _context(ws, resume), persist_job=lambda _: None))
    assert sorted(completed) == list(range(80))
    assert restored.status == "completed"


def test_failed_context_expansion_only_retries_the_requested_passage():
    ws = _workspace()
    job = build_job(ws, goal="检查名字", issues=["name"])
    calls = Counter()
    batches = []

    async def review(group, brief, on_usage, **options):
        calls.update(group)
        if 3 in group:
            if calls[3] == 1:
                return _ok(ws, [i for i in group if i != 3], more_context={"1/0:3": 9})
            assert group == [3] and options["context"] == 9 and not options["can_widen"]
            assert "1/0:0" in job.coverage.reviewed_for("name", "1")
            if calls[3] == 2:
                raise LlmRequestError("bad reply", code="review.invalid_reply")
        return _ok(ws, group)

    def emit(kind, data):
        if kind == "tool":
            batches.append(data["batch"])

    asyncio.run(run_job(job, _context(ws, review, emit=emit), persist_job=lambda _: None))
    assert job.status == "completed"
    assert calls == Counter([*range(80), 3, 3])
    for key in ("context_requests", "context_segments", "format_retries"):
        assert sum(b.get(key, 0) for b in batches) == 1


def test_steering_drains_parallel_batches_before_single_planner(monkeypatch):
    ws = _workspace()
    job = build_job(ws, goal="检查名字", issues=["name"])
    updates = ()
    inflight = 0
    remaining = []

    async def review(group, *args, **kwargs):
        nonlocal updates, inflight
        inflight += 1
        await asyncio.sleep(0)
        if group[0] == 8:
            updates = ((1, "只查姓氏"),)
        inflight -= 1
        return _ok(ws, group)

    async def plan(ctx, **kwargs):
        assert not inflight and ctx.steering() == updates
        ids = sorted(ctx.pending_review_ids)
        remaining.extend(ws.position[sid] for sid in ids)
        ctx.on_coverage("review", ids, ctx.check_name)
        return TurnResult()

    monkeypatch.setattr("transoria.workflows.assistant.job.run_turn", plan)
    ctx = replace(_context(ws, review), steering=lambda: updates)
    asyncio.run(run_job(job, ctx, persist_job=lambda _: None))
    assert job.status == "completed" and sorted(remaining) == list(range(8, 80))


def test_resume_pauses_once_when_remaining_targets_lose_their_source():
    def workspace(sourced):
        rows = [{"segment_id": f"0:{i}", "dst": f"译文{i}", "src": f"원문{i}" if sourced(i) else ""} for i in range(100)]
        info = BookInfo("1", "book", "epub", None, None, pair_with="2", aligned_matched=sum(map(sourced, range(100))))
        return Workspace.build([(info, rows), (BookInfo("2", "ref", "epub", None, None, role="reference"), [])])

    calls = []

    async def review(group, brief, on_usage, **options):
        calls.extend(group)
        return _ok(ws, group)

    ws = workspace(lambda i: True)
    job = build_job(ws, goal="全书校对", issues=["name"])
    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    assert job.status == "completed" and job.unsourced == []

    # 95 of 100 were reviewed with source; the last five lose it while the book still aligns at 95%.
    job.coverage.clear_book("1")
    job.coverage.record("review", [f"1/0:{i}" for i in range(95)], job.units[0].check)
    job.units[0].status, job.status = "pending", "paused"
    job = JobState.from_dict(job.to_dict())
    ws, calls[:] = workspace(lambda i: i < 95), []
    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    assert (job.status, job.pause_reason, calls) == ("paused", "source_lost", [])
    assert "待审的 5 段中有 5 段" in job.recovery_hint

    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    assert job.status == "completed" and sorted(calls) == list(range(95, 100))


def test_lost_pairing_and_legacy_checkpoints_also_pause_before_reviewing_without_source():
    def workspace(paired, sourced=lambda i: True):
        rows = [{"segment_id": f"0:{i}", "dst": f"译文{i}", "src": f"원문{i}" if paired and sourced(i) else ""}
                for i in range(10)]
        return Workspace.build([(BookInfo("1", "book", "epub", None, None, pair_with="2" if paired else ""), rows)])

    calls = []

    async def review(group, brief, on_usage, **options):
        calls.extend(group)
        return _ok(ws, group)

    def resume(job, reviewed):
        job.coverage.clear_book("1")
        job.coverage.record("review", [f"1/0:{i}" for i in range(reviewed)], job.units[0].check)
        job.units[0].status, job.status = "pending", "paused"
        return JobState.from_dict(job.to_dict())

    ws = workspace(True)
    job = build_job(ws, goal="全书校对", issues=["name"])
    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    job, ws, calls[:] = resume(job, 5), workspace(False), []
    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    assert (job.status, job.pause_reason, calls) == ("paused", "source_lost", [])

    legacy = resume(build_job(workspace(True), goal="全书校对", issues=["name"]), 5)
    legacy.unsourced = None
    ws = workspace(True, lambda i: i < 5)
    asyncio.run(run_job(legacy, _context(ws, review), persist_job=lambda _: None))
    assert (legacy.status, legacy.pause_reason, calls) == ("paused", "source_lost", [])

    plain = resume(build_job(workspace(False), goal="全书校对", issues=["name"]), 5)
    plain.unsourced = None
    ws = workspace(False)
    asyncio.run(run_job(plain, _context(ws, review), persist_job=lambda _: None))
    assert plain.status == "completed" and sorted(calls) == list(range(5, 10))


def test_refused_paragraph_is_not_resent_until_retry_and_then_goes_alone():
    ws = _workspace(chapters=1)
    job = build_job(ws, goal="检查名字", issues=["name"])
    calls = []

    async def review(group, brief, on_usage, **options):
        calls.append(list(group))
        if 5 in group:
            raise LlmRequestError("blocked", code="llm.content_filter")
        return _ok(ws, group)

    def run():
        calls.clear()
        asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))

    run()
    assert [5] in calls and job.refused == ["1/0:5"]
    assert job.status == "partial" and job.units[0].uncovered_ranges == [{"start_id": "1/0:5", "end_id": "1/0:5", "count": 1}]

    job.units[0].status = "pending"
    run()
    assert calls == [] and job.units[0].status == "failed"

    job.retrying, job.refused = job.refused, []
    job.units[0].status = "pending"
    run()
    assert calls == [[5]] and job.refused == ["1/0:5"] and job.retrying == []


def test_reading_a_running_job_never_changes_it_and_only_a_new_owner_recovers(tmp_path):
    owner = SessionStore(tmp_path)
    session = owner.create("abc", "书")
    session.directory.mkdir(parents=True)
    owner.persist(session)
    job = build_job(_workspace(chapters=1), goal="检查名字", issues=["name"])
    job.units[0].status = "running"
    owner.write_job(session, job)

    observer = SessionStore(tmp_path)
    peek = Session.from_dict(session.directory, json.loads((session.directory / "session.json").read_text()))
    assert observer.read_job(peek).status == "running"
    assert owner.read_job(session).status == "running"

    path = session.directory / "job.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, "pid": os.getppid()}))
    SessionStore(tmp_path).load("abc")
    assert owner.read_job(session).status == "running"

    path.write_text(json.dumps({**data, "pid": 2**22 + 12345}))
    restarted = SessionStore(tmp_path).load("abc")
    recovered = owner.read_job(restarted)
    assert (recovered.status, recovered.pause_reason) == ("paused", "interrupted")


def test_new_job_reviews_unmatched_paragraphs_without_pausing():
    rows = [{"segment_id": f"0:{i}", "dst": f"译文{i}", "src": f"원문{i}" if i < 100 else ""} for i in range(101)]
    ws = Workspace.build([(BookInfo("1", "book", "epub", None, None, pair_with="2"), rows)])
    calls = []

    async def review(group, brief, on_usage, **options):
        calls.extend(group)
        return _ok(ws, group)

    job = JobState.from_dict(build_job(ws, goal="全书校对", issues=["name"]).to_dict())
    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    assert job.status == "completed" and sorted(calls) == list(range(101))


def test_refused_wider_context_is_not_a_refusal_and_new_editions_forget_old_records():
    ws = _workspace(chapters=1, size=8)
    job = build_job(ws, goal="检查名字", issues=["name"])
    wanted = {ws.segments[i].segment_id: 12 for i in (2, 5)}

    async def review(group, brief, on_usage, **options):
        if options.get("can_widen") is False:
            raise LlmRequestError("blocked", code="llm.content_filter")
        ok = _ok(ws, [i for i in group if ws.segments[i].segment_id not in wanted])
        return replace(ok, more_context=wanted)

    asyncio.run(run_job(job, _context(ws, review), persist_job=lambda _: None))
    assert job.refused == [] and sorted(job.context_unavailable) == sorted(wanted)
    assert job.units[0].status == "failed" and "需要更多上下文" in job.units[0].error

    job.refused = ["1/0:6"]
    job.invalidate_book("1", "new", ws)
    assert job.refused == job.context_unavailable == []


def test_short_sample_chapters_share_the_pool_without_resending_targets():
    ws = _workspace(chapters=10, size=5)
    job = build_job(ws, goal="抽检", issues=["name"], sampled=True)
    calls = []
    peak = live = 0

    async def review(group, brief, on_usage, **options):
        nonlocal peak, live
        live += 1
        peak = max(peak, live)
        calls.extend(group)
        await asyncio.sleep(0)
        live -= 1
        return _ok(ws, group)

    asyncio.run(run_job(job, _context(ws, review, limit=3), persist_job=lambda _: None))
    assert 1 < peak <= 3 and job.status == "completed"
    assert sorted(calls) == sorted(ws.position[sid] for unit in job.units for sid in unit.selected)
