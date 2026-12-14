"""Cross-chapter dispatch and per-passage receipts, without network access."""

import asyncio
from collections import Counter
from dataclasses import replace

import pytest

from transoria.llm.client import LlmRequestError
from transoria.llm.config import ModelConfig, ProviderFormat, ThinkingLevel
from transoria.llm.usage import TokenUsage
from transoria.workflows.assistant.job import JobState, build_job, run_job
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
            assert job.counts()["running"] <= 3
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
