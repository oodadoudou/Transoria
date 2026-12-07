"""Persistent whole-book job queue, coverage ledger, auto-relay, retry, and recovery."""

from __future__ import annotations

import asyncio
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone

from transoria.llm.client import LlmRequestError
from transoria.llm.tools import ChatMessage
from transoria.workflows.assistant.session import (
    MAX_STEPS_PER_TURN,
    TurnContext,
    TurnResult,
    run_turn,
)
from transoria.workflows.assistant.workspace import Workspace

MAX_UNIT_SEGMENTS = 400
MAX_UNIT_RETRIES = 3
MAX_RELAYS_PER_UNIT = 4
DEFAULT_BACKOFF_SECONDS = 1.5
MAX_BACKOFF_SECONDS = 15.0

_JOB_INTENT_RE = re.compile(
    r"(整本书|整本|全书|全部章节|所有章节|逐章|每一章|所有卷|这几个文件夹|整个文件夹|多个文件夹|"
    r"批量校对|校对小说|校对这本|全面校对|全面检查|通读校对|全本|扫描全书|扫描这|"
    r"whole\s+book|all\s+chapters|all\s+volumes|every\s+chapter|proofread\s+(the\s+)?book|scan\s+(the\s+)?folder)",
    re.IGNORECASE,
)
_QUICK_QA_RE = re.compile(
    r"(出现过?几次|有多少次|第\s*\d+\s*章第\s*\d+\s*段|这一段|这句话|什么意思|为什么|帮我查一下.{1,15}$)",
    re.IGNORECASE,
)
_AUTH_ERROR_RE = re.compile(r"(auth|unauthorized|forbidden|invalid[_ ]?api[_ ]?key|401|403|credential)", re.IGNORECASE)
_TRANSIENT_ERROR_RE = re.compile(r"(rate[_ ]?limit|429|timeout|timed out|502|503|504|500|overload|connection|temporar)", re.IGNORECASE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def should_create_job(text: str, workspace: Workspace, *, explicit_mode: str = "") -> bool:
    """Distinguishes quick Q&A from whole-book/multi-folder persistent jobs."""

    if explicit_mode == "chat":
        return False
    if not workspace.books:
        return False
    if explicit_mode == "job":
        return True
    cleaned = text.strip()
    if not cleaned:
        return False
    if _QUICK_QA_RE.search(cleaned) and not _JOB_INTENT_RE.search(cleaned):
        return False
    return bool(_JOB_INTENT_RE.search(cleaned))


def extract_focus(text: str) -> str:
    """Extracts a concise focus label from the user's request when specified."""

    patterns = (
        (r"人名|姓名|译名", "人名与译名"),
        (r"称呼|敬语|平语", "称呼与敬语"),
        (r"性别|代词|他她", "代词与性别"),
        (r"数字|时间|事实", "数字与事实"),
        (r"术语", "术语核对"),
        (r"残留|外文|韩文|日文", "原文残留"),
        (r"epub|排版|目录|格式", "EPUB 整理"),
    )
    hits = [label for pattern, label in patterns if re.search(pattern, text, re.IGNORECASE)]
    return "、".join(hits) if hits else "全文校对"


@dataclass
class CoverageLedger:
    """Separates whole-book string scans, context reads, and semantic reviews."""

    scanned_books: set[str] = field(default_factory=set)
    read_by_book: dict[str, set[str]] = field(default_factory=dict)
    reviewed_by_check: dict[str, dict[str, set[str]]] = field(default_factory=dict)

    def record(self, kind: str, ids: Sequence[str], check: str = "proofread") -> None:
        if kind == "scan":
            for book_id in ids:
                if book_id:
                    self.scanned_books.add(book_id)
        elif kind == "read":
            for seg_id in ids:
                book_id = seg_id.split("/", 1)[0] if "/" in seg_id else ""
                if book_id:
                    self.read_by_book.setdefault(book_id, set()).add(seg_id)
        elif kind == "review":
            bucket = self.reviewed_by_check.setdefault(check or "proofread", {})
            for seg_id in ids:
                book_id = seg_id.split("/", 1)[0] if "/" in seg_id else ""
                if book_id:
                    bucket.setdefault(book_id, set()).add(seg_id)

    def to_dict(self) -> dict[str, object]:
        return {
            "scanned_books": sorted(self.scanned_books),
            "read_by_book": {book: sorted(ids) for book, ids in self.read_by_book.items()},
            "reviewed_by_check": {
                check: {book: sorted(ids) for book, ids in books.items()}
                for check, books in self.reviewed_by_check.items()
            },
        }

    def summary(self, workspace: Workspace | None = None) -> dict[str, object]:
        totals = {}
        if workspace is not None:
            for info in workspace.target_books():
                totals[info.id] = sum(1 for seg in workspace.segments if seg.book == info.id)
        read_counts = {book: len(ids) for book, ids in self.read_by_book.items()}
        reviewed_counts = {
            check: {book: len(ids) for book, ids in books.items()}
            for check, books in self.reviewed_by_check.items()
        }
        return {
            "scanned_books": sorted(self.scanned_books),
            "read_total": sum(read_counts.values()),
            "read_by_book": read_counts,
            "reviewed_total": sum(sum(books.values()) for books in reviewed_counts.values()),
            "reviewed_by_check": reviewed_counts,
            "target_totals": totals,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object] | None) -> "CoverageLedger":
        if not isinstance(data, Mapping):
            return cls()
        scanned = {str(item) for item in data.get("scanned_books") or [] if item}
        raw_read = data.get("read_by_book") if isinstance(data.get("read_by_book"), Mapping) else {}
        read_by_book = {str(k): {str(x) for x in v or []} for k, v in raw_read.items() if isinstance(v, list)}
        raw_rev = data.get("reviewed_by_check") if isinstance(data.get("reviewed_by_check"), Mapping) else {}
        reviewed_by_check: dict[str, dict[str, set[str]]] = {}
        for check, books in raw_rev.items():
            if isinstance(books, Mapping):
                reviewed_by_check[str(check)] = {
                    str(b): {str(x) for x in ids or []} for b, ids in books.items() if isinstance(ids, list)
                }
        return cls(scanned_books=scanned, read_by_book=read_by_book, reviewed_by_check=reviewed_by_check)


@dataclass
class WorkUnit:
    id: str
    book_id: str
    work: str
    target_label: str
    check: str
    chapter: str
    start_id: str
    end_id: str
    segment_count: int
    status: str = "pending"
    attempts: int = 0
    relays: int = 0
    error: str = ""
    proposals: int = 0
    uncertainties: int = 0

    def label(self) -> str:
        prefix = f"{self.work} · " if self.work else ""
        return f"{prefix}第 {self.chapter} 章（{self.segment_count} 段）"

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "book_id": self.book_id,
            "work": self.work,
            "target_label": self.target_label,
            "check": self.check,
            "chapter": self.chapter,
            "start_id": self.start_id,
            "end_id": self.end_id,
            "segment_count": self.segment_count,
            "status": self.status,
            "attempts": self.attempts,
            "relays": self.relays,
            "error": self.error,
            "proposals": self.proposals,
            "uncertainties": self.uncertainties,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "WorkUnit":
        return cls(
            id=str(data.get("id", "")),
            book_id=str(data.get("book_id", "")),
            work=str(data.get("work", "")),
            target_label=str(data.get("target_label", "")),
            check=str(data.get("check", "proofread")),
            chapter=str(data.get("chapter", "0")),
            start_id=str(data.get("start_id", "")),
            end_id=str(data.get("end_id", "")),
            segment_count=int(data.get("segment_count") or 0),
            status=str(data.get("status", "pending")),
            attempts=int(data.get("attempts") or 0),
            relays=int(data.get("relays") or 0),
            error=str(data.get("error", "")),
            proposals=int(data.get("proposals") or 0),
            uncertainties=int(data.get("uncertainties") or 0),
        )


@dataclass
class JobState:
    id: str
    goal: str
    focus: str
    status: str = "running"
    pause_reason: str = ""
    recovery_hint: str = ""
    rounds: int = 0
    max_steps_per_round: int = MAX_STEPS_PER_TURN
    pinned_hashes: dict[str, str] = field(default_factory=dict)
    units: list[WorkUnit] = field(default_factory=list)
    coverage: CoverageLedger = field(default_factory=CoverageLedger)
    budget_tokens: int = 0
    tokens_used: int = 0
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    def next_pending(self) -> WorkUnit | None:
        return next((unit for unit in self.units if unit.status == "pending"), None)

    def counts(self) -> dict[str, int]:
        done = sum(1 for unit in self.units if unit.status in {"done", "uncertain"})
        failed = sum(1 for unit in self.units if unit.status == "failed")
        running = sum(1 for unit in self.units if unit.status == "running")
        pending = sum(1 for unit in self.units if unit.status == "pending")
        return {"done": done, "failed": failed, "running": running, "pending": pending, "total": len(self.units)}

    def plan_steps(self) -> list[dict[str, str]]:
        steps: list[dict[str, str]] = []
        for unit in self.units[:30]:
            mapped = "done" if unit.status in {"done", "uncertain"} else ("doing" if unit.status == "running" else "pending")
            suffix = "（失败）" if unit.status == "failed" else ""
            steps.append({"text": f"{unit.label()}{suffix}", "status": mapped})
        return steps

    def recover_after_restart(self) -> bool:
        """Converts an interrupted in-flight job into a cleanly resumable paused checkpoint."""

        changed = False
        for unit in self.units:
            if unit.status == "running":
                unit.status = "pending"
                changed = True
        if self.status == "running":
            self.status = "paused"
            self.pause_reason = "interrupted"
            self.recovery_hint = "应用重启后已保留检查点，可从未完成区间继续。"
            self.updated_at = _now()
            changed = True
        return changed

    def snapshot(self, workspace: Workspace | None = None) -> dict[str, object]:
        counts = self.counts()
        active = next((unit for unit in self.units if unit.status == "running"), None)
        return {
            "id": self.id,
            "goal": self.goal,
            "focus": self.focus,
            "status": self.status,
            "pause_reason": self.pause_reason,
            "recovery_hint": self.recovery_hint,
            "rounds": self.rounds,
            "counts": counts,
            "current_unit": active.to_dict() if active else None,
            "units": [unit.to_dict() for unit in self.units],
            "coverage": self.coverage.summary(workspace),
            "budget_tokens": self.budget_tokens,
            "tokens_used": self.tokens_used,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "goal": self.goal,
            "focus": self.focus,
            "status": self.status,
            "pause_reason": self.pause_reason,
            "recovery_hint": self.recovery_hint,
            "rounds": self.rounds,
            "max_steps_per_round": self.max_steps_per_round,
            "pinned_hashes": dict(self.pinned_hashes),
            "units": [unit.to_dict() for unit in self.units],
            "coverage": self.coverage.to_dict(),
            "budget_tokens": self.budget_tokens,
            "tokens_used": self.tokens_used,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "JobState":
        raw_hashes = data.get("pinned_hashes") if isinstance(data.get("pinned_hashes"), Mapping) else {}
        return cls(
            id=str(data.get("id", "")),
            goal=str(data.get("goal", "")),
            focus=str(data.get("focus", "")),
            status=str(data.get("status", "paused")),
            pause_reason=str(data.get("pause_reason", "")),
            recovery_hint=str(data.get("recovery_hint", "")),
            rounds=int(data.get("rounds") or 0),
            max_steps_per_round=int(data.get("max_steps_per_round") or MAX_STEPS_PER_TURN),
            pinned_hashes={str(k): str(v) for k, v in raw_hashes.items()},
            units=[WorkUnit.from_dict(item) for item in data.get("units") or [] if isinstance(item, Mapping)],
            coverage=CoverageLedger.from_dict(data.get("coverage") if isinstance(data.get("coverage"), Mapping) else None),
            budget_tokens=int(data.get("budget_tokens") or 0),
            tokens_used=int(data.get("tokens_used") or 0),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
        )


def build_job(
    workspace: Workspace,
    *,
    goal: str,
    focus: str = "",
    max_steps_per_round: int = MAX_STEPS_PER_TURN,
    budget_tokens: int = 0,
    max_unit_segments: int = MAX_UNIT_SEGMENTS,
) -> JobState:
    """Builds an ordered work-unit queue: work -> target book -> chapter/segment range."""

    check = focus or extract_focus(goal)
    units: list[WorkUnit] = []
    pinned: dict[str, str] = {}
    counter = 1
    for info in workspace.target_books():
        if info.content_hash:
            pinned[info.id] = info.content_hash
        book_segs = workspace.book_segments(info.id)
        by_chapter: dict[str, list[str]] = {}
        for seg in book_segs:
            by_chapter.setdefault(seg.chapter, []).append(seg.segment_id)
        for chap, seg_ids in by_chapter.items():
            for offset in range(0, len(seg_ids), max_unit_segments):
                chunk = seg_ids[offset : offset + max_unit_segments]
                suffix = f"#{offset // max_unit_segments + 1}" if len(seg_ids) > max_unit_segments else ""
                units.append(
                    WorkUnit(
                        id=f"u{counter}",
                        book_id=info.id,
                        work=info.work or info.label,
                        target_label=info.label,
                        check=check,
                        chapter=f"{chap}{suffix}",
                        start_id=chunk[0],
                        end_id=chunk[-1],
                        segment_count=len(chunk),
                    )
                )
                counter += 1
    return JobState(
        id=uuid.uuid4().hex[:12],
        goal=goal,
        focus=check,
        status="running",
        max_steps_per_round=max(1, max_steps_per_round),
        pinned_hashes=pinned,
        units=units,
        budget_tokens=max(0, budget_tokens),
    )


def _is_auth_error(exc: LlmRequestError) -> bool:
    status = getattr(exc, "status_code", None)
    if status in {401, 403}:
        return True
    haystack = f"{getattr(exc, 'code', '') or ''} {exc}"
    return bool(_AUTH_ERROR_RE.search(haystack))


def _is_transient_error(exc: LlmRequestError) -> bool:
    if getattr(exc, "retryable", False):
        return True
    status = getattr(exc, "status_code", None)
    if status in {408, 429, 500, 502, 503, 504}:
        return True
    haystack = f"{getattr(exc, 'code', '') or ''} {exc}"
    return bool(_TRANSIENT_ERROR_RE.search(haystack))


def _unit_prompt(
    job: JobState,
    unit: WorkUnit,
    workspace: Workspace,
    term_decisions: Sequence[Mapping[str, object]],
    *,
    relay_note: str = "",
) -> str:
    info = workspace.books.get(unit.book_id)
    pair_line = ""
    if info and info.pair_with and info.pair_with in workspace.books:
        ref = workspace.books[info.pair_with]
        pair_line = f"参考对照：book {ref.id}（{ref.label}，只读对照，修改一律提交到目标 book {unit.book_id}）"
    counts = job.counts()
    lines = [
        f"[整书任务检查点 · 第 {job.rounds + 1} 轮 | 单元 {unit.id}（已完成 {counts['done']}/{counts['total']}）]",
        f"用户要求：{job.goal}",
        f"本次专项：{job.focus}",
        f"当前修改目标：book {unit.book_id}（{unit.target_label}），范围 {unit.start_id} 到 {unit.end_id}（第 {unit.chapter} 章，共 {unit.segment_count} 段）。",
    ]
    if pair_line:
        lines.append(pair_line)
    if term_decisions:
        terms = "；".join(
            f"{d.get('src', '')}→{d.get('dst', '')}" + (f"({d.get('note')})" if d.get("note") else "")
            for d in term_decisions[:20]
        )
        lines.append(f"已确认本书术语决议：{terms}")
    if relay_note:
        lines.append(relay_note)
    lines.append(
        "请只处理当前范围内的段落：先读取或批审该范围，确认错误后用 propose_edits/replace_text 提交到目标书；"
        "遇到双语对齐不可靠或证据不足的条目，调用 record_uncertainty 记录存疑后继续，不要因为单个疑点停住整个任务；"
        "处理完当前范围后用简短一句话汇报本单元结果即可。"
    )
    return "\n".join(lines)


async def run_job(
    job: JobState,
    context: TurnContext,
    *,
    persist_job: Callable[[JobState], None],
    term_decisions: Sequence[Mapping[str, object]] = (),
    get_tokens_used: Callable[[], int] | None = None,
    pending_counts: Callable[[], tuple[int, int]] | None = None,
    backoff_base: float = DEFAULT_BACKOFF_SECONDS,
) -> JobState:
    """Executes pending work units with auto-relay across step limits, bounded retry, and checkpointing."""

    job.status = "running"
    job.pause_reason = ""
    job.recovery_hint = ""
    persist_job(job)
    context.emit("plan", {"steps": job.plan_steps()})

    # Flag any unreliable bilingual alignments upfront as structured uncertainties (only once on round 0).
    if job.rounds == 0 and context.save_uncertainties is not None:
        from transoria.workflows.assistant.tools import UncertaintyProposal

        unreliable = [
            UncertaintyProposal(
                segment_id=seg.segment_id,
                question="双语对照段落无法可靠匹配，需要人工确认原文对应关系",
                reason="目标版与双语对照版存在章节切分或拆合段差异，自动对齐置信度不足",
                missing_evidence="未能定位可靠的双语对照原文段落",
            )
            for info in workspace_targets(context.workspace)
            for seg in context.workspace.book_segments(info.id)
            if not seg.alignment_reliable
        ]
        if unreliable:
            context.save_uncertainties(unreliable[:50])

    while True:
        if context.should_stop():
            for u in job.units:
                if u.status == "running":
                    u.status = "pending"
            job.status = "paused"
            job.pause_reason = "user_paused"
            job.recovery_hint = "任务已暂停，已生成的结果可立即审阅，或随时从检查点继续。"
            job.updated_at = _now()
            persist_job(job)
            context.emit("plan", {"steps": job.plan_steps()})
            return job

        if get_tokens_used is not None:
            job.tokens_used = get_tokens_used()
        if job.budget_tokens > 0 and job.tokens_used >= job.budget_tokens:
            job.status = "paused"
            job.pause_reason = "budget_exceeded"
            job.recovery_hint = f"已达到设定的 Token 预算（{job.budget_tokens:,}），提高预算后可从未完成区间继续。"
            job.updated_at = _now()
            persist_job(job)
            return job

        unit = job.next_pending()
        if unit is None:
            break

        unit.status = "running"
        unit.error = ""
        job.updated_at = _now()
        persist_job(job)
        counts = job.counts()
        context.emit("plan", {"steps": job.plan_steps()})
        context.emit(
            "doing",
            {
                "what": "job",
                "unit": unit.id,
                "label": unit.label(),
                "done": counts["done"],
                "total": counts["total"],
            },
        )

        # Wrap callbacks so coverage and unit counters update deterministically.
        def on_coverage(kind: str, ids: Sequence[str], check: str) -> None:
            job.coverage.record(kind, ids, check)
            if context.on_coverage is not None:
                context.on_coverage(kind, ids, check)

        def save_proposals(proposals):
            skipped = context.save(proposals)
            unit.proposals += max(0, len(proposals) - len(skipped))
            return skipped

        def save_uncertainties(items):
            added = context.save_uncertainties(items) if context.save_uncertainties is not None else 0
            unit.uncertainties += added
            return added

        unit_context = TurnContext(
            client=context.client,
            model=context.model,
            workspace=context.workspace,
            emit=context.emit,
            save=save_proposals,
            should_stop=context.should_stop,
            reviewer=context.reviewer,
            instructions=context.instructions,
            identity=context.identity,
            context_window=context.context_window,
            save_uncertainties=save_uncertainties,
            on_coverage=on_coverage,
            check_name=unit.check,
            emit_step_limit=False,
        )

        relay_note = ""
        unit_finished = False
        while not unit_finished:
            if context.should_stop():
                unit.status = "pending"
                job.status = "paused"
                job.pause_reason = "user_paused"
                job.recovery_hint = "任务已暂停，可从未完成区间继续。"
                job.updated_at = _now()
                persist_job(job)
                return job

            round_messages: list[ChatMessage] = []
            prompt = _unit_prompt(job, unit, context.workspace, term_decisions, relay_note=relay_note)
            try:
                result: TurnResult = await run_turn(
                    unit_context,
                    history=(),
                    user_text=prompt,
                    record=round_messages.append,
                    rewrite=lambda msgs: (round_messages.clear(), round_messages.extend(msgs)),
                    max_steps=job.max_steps_per_round,
                )
            except LlmRequestError as exc:
                if _is_auth_error(exc):
                    unit.status = "pending"
                    job.status = "paused"
                    job.pause_reason = "auth_failed"
                    job.recovery_hint = f"模型凭证或权限失效（{str(exc)[:160]}），修复配置后可从未完成区间继续。"
                    job.updated_at = _now()
                    persist_job(job)
                    return job
                if _is_transient_error(exc) and unit.attempts < MAX_UNIT_RETRIES:
                    unit.attempts += 1
                    job.updated_at = _now()
                    persist_job(job)
                    delay = min(backoff_base * (2 ** (unit.attempts - 1)), MAX_BACKOFF_SECONDS)
                    await _interruptible_sleep(delay, context.should_stop)
                    continue
                unit.status = "failed"
                unit.error = str(exc)[:300]
                job.updated_at = _now()
                persist_job(job)
                unit_finished = True
                continue

            job.rounds += 1
            if result.stopped:
                unit.status = "pending"
                job.status = "paused"
                job.pause_reason = "user_paused"
                job.recovery_hint = "任务已暂停，可从未完成区间继续。"
                job.updated_at = _now()
                persist_job(job)
                return job

            if result.hit_step_limit:
                unit.relays += 1
                job.updated_at = _now()
                persist_job(job)
                if unit.relays >= MAX_RELAYS_PER_UNIT and result.progress == 0:
                    unit.status = "failed"
                    unit.error = "达到自动接棒上限且无新增进展"
                    persist_job(job)
                    unit_finished = True
                else:
                    relay_note = f"上一轮达到步数上限，后端已自动接棒（本单元第 {unit.relays + 1} 轮），请继续完成剩余未查部分并结束本单元。"
                continue

            if result.stalled:
                unit.status = "failed"
                unit.error = "检测到连续重复或无进展，已跳过本单元继续后续章节"
                persist_job(job)
                unit_finished = True
                continue

            # Unit completed cleanly; record semantic review coverage for its segment range when tools touched it.
            _record_unit_coverage(job, unit, context.workspace)
            unit.status = "uncertain" if (unit.uncertainties > 0 and unit.proposals == 0) else "done"
            job.updated_at = _now()
            persist_job(job)
            context.emit("plan", {"steps": job.plan_steps()})
            unit_finished = True

    counts = job.counts()
    job.status = "partial" if counts["failed"] > 0 else "completed"
    job.updated_at = _now()
    persist_job(job)
    context.emit("plan", {"steps": job.plan_steps()})
    pending_prop, open_unc = pending_counts() if pending_counts is not None else (0, 0)
    failed_ranges = [
        {"unit_id": u.id, "label": u.label(), "start_id": u.start_id, "end_id": u.end_id, "error": u.error}
        for u in job.units
        if u.status == "failed"
    ]
    context.emit(
        "job_summary",
        {
            "job_id": job.id,
            "status": job.status,
            "rounds": job.rounds,
            "done": counts["done"],
            "failed": counts["failed"],
            "total": counts["total"],
            "pending_proposals": pending_prop,
            "open_uncertainties": open_unc,
            "coverage": job.coverage.summary(context.workspace),
            "failed_ranges": failed_ranges,
        },
    )
    return job


def workspace_targets(workspace: Workspace):
    return workspace.target_books()


def _record_unit_coverage(job: JobState, unit: WorkUnit, workspace: Workspace) -> None:
    start_pos = workspace.position.get(unit.start_id)
    end_pos = workspace.position.get(unit.end_id)
    if start_pos is None or end_pos is None:
        return
    lo, hi = sorted((start_pos, end_pos))
    ids = [workspace.segments[pos].segment_id for pos in range(lo, hi + 1)]
    job.coverage.record("review", ids, unit.check)


async def _interruptible_sleep(seconds: float, should_stop: Callable[[], bool]) -> None:
    remaining = max(0.0, seconds)
    while remaining > 0 and not should_stop():
        step = min(0.1, remaining)
        await asyncio.sleep(step)
        remaining -= step


__all__ = [
    "CoverageLedger",
    "JobState",
    "MAX_RELAYS_PER_UNIT",
    "MAX_UNIT_RETRIES",
    "MAX_UNIT_SEGMENTS",
    "WorkUnit",
    "build_job",
    "extract_focus",
    "run_job",
    "should_create_job",
]
