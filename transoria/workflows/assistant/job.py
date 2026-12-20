"""Persistent whole-book job queue, coverage ledger, auto-relay, retry, and recovery."""

from __future__ import annotations

import asyncio
import logging
import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from transoria.llm.client import LlmRequestError
from transoria.llm.retry import is_transient_llm_error
from transoria.llm.usage import TokenUsage
from transoria.llm.tools import ChatMessage
from transoria.runtime.rate_limit import RequestGuard, request_guard
from transoria.workflows.assistant import inquiry, sampling
from transoria.workflows.assistant.holds import decision_lines
from transoria.workflows.assistant.sample_index import SampleIndex, paired
from transoria.workflows.assistant.session import (
    TurnUsage,
    MAX_STEPS_PER_TURN,
    RecheckHooks,
    ReviewPool,
    TurnContext,
    message_from_dict,
    message_to_dict,
    auth_error,
    quota_hint,
    run_batch_unit,
    run_recheck,
    run_turn,
)
from transoria.workflows.assistant.recheck import RecheckRequest, Rechecks
from transoria.workflows.assistant.tools import MAX_BATCH_REVIEW, OpProposal
from transoria.workflows.translation.review import ReviewSuggestion
from transoria.workflows.translation.review_actions import trace
from transoria.workflows.assistant.workspace import Workspace

MAX_PARALLEL_UNITS = 8
MAX_UNIT_SEGMENTS = 400
MAX_UNIT_RETRIES = 3
# A shorter review does not repay reading up on the characters first.
SURVEY_MIN_SEGMENTS = 200
MAX_PROVIDER_ERRORS = 20
MAX_RELAYS_PER_UNIT = 4
MAX_NO_PROGRESS_ROUNDS = 2
DEFAULT_BACKOFF_SECONDS = 1.5
MAX_BACKOFF_SECONDS = 15.0

_TRANSIENT_ERROR_RE = re.compile(r"(rate[_ ]?limit|429|timeout|timed out|502|503|504|500|overload|connection|temporar)", re.IGNORECASE)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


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

    def clear_book(self, book_id: str) -> None:
        self.scanned_books.discard(book_id)
        self.read_by_book.pop(book_id, None)
        for books in self.reviewed_by_check.values():
            books.pop(book_id, None)

    def reviewed_for(self, check: str, book_id: str) -> set[str]:
        return set(self.reviewed_by_check.get(check or "proofread", {}).get(book_id, ()))

    def read_for(self, book_id: str) -> set[str]:
        return set(self.read_by_book.get(book_id, ()))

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
    chapter_title: str = ""
    status: str = "pending"
    attempts: int = 0
    relays: int = 0
    error: str = ""
    proposals: int = 0
    uncertainties: int = 0
    uncovered_ranges: list[dict[str, object]] = field(default_factory=list)

    # Sparse targets are persisted only in job.json. Context and intervening paragraphs never earn receipts.
    selected: list[str] = field(default_factory=list)
    expansion: bool = False

    def label(self) -> str:
        if not self.start_id:
            return self.target_label or self.work or "工作区"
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
            "chapter_title": self.chapter_title,
            "start_id": self.start_id,
            "end_id": self.end_id,
            "segment_count": self.segment_count,
            **({"expansion": True} if self.expansion else {}),
            "status": self.status,
            "attempts": self.attempts,
            "relays": self.relays,
            "error": self.error,
            "proposals": self.proposals,
            "uncertainties": self.uncertainties,
            "uncovered_ranges": [dict(r) for r in self.uncovered_ranges],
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
            chapter_title=str(data.get("chapter_title") or ""),
            start_id=str(data.get("start_id", "")),
            end_id=str(data.get("end_id", "")),
            segment_count=int(data.get("segment_count") or 0),
            selected=list(data.get("selected") or []), expansion=bool(data.get("expansion")),
            status=str(data.get("status", "pending")),
            attempts=int(data.get("attempts") or 0),
            relays=int(data.get("relays") or 0),
            error=str(data.get("error", "")),
            proposals=int(data.get("proposals") or 0),
            uncertainties=int(data.get("uncertainties") or 0),
            uncovered_ranges=[dict(r) for r in data.get("uncovered_ranges") or [] if isinstance(r, Mapping)],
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
    # Pending targets that had no source at the last start; None in jobs saved before this was recorded.
    unsourced: list[str] | None = None
    # Books whose pending targets had any source at the last start.
    sourced_books: list[str] = field(default_factory=list)
    # Paragraphs the provider refused in this run are not dispatched again until the user retries them.
    refused: list[str] = field(default_factory=list)
    # Keep these IDs refused even after local resolution: they must stay out of context and review receipts.
    refusal_resolutions: dict[str, str] = field(default_factory=dict)
    retrying: list[str] = field(default_factory=list)
    # Paragraphs whose wider context the provider refused; not proof the paragraph itself was blocked.
    context_unavailable: list[str] = field(default_factory=list)
    changed_sources: list[str] = field(default_factory=list)
    units: list[WorkUnit] = field(default_factory=list)
    coverage: CoverageLedger = field(default_factory=CoverageLedger)
    budget_tokens: int = 0
    tokens_used: int = 0
    ranges: list[dict[str, str]] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    delegated_request: str = ""
    metrics: dict[str, int] = field(default_factory=dict)
    # Probe stamps include the request, book evidence and current decisions.
    investigations: dict[str, list[str]] = field(default_factory=dict)
    investigation_log: dict[str, dict] = field(default_factory=dict)
    # Only the unfinished single-model tool exchange. Never included in poll snapshots.
    pending_turn: dict[str, object] = field(default_factory=dict)
    created_at: str = field(default_factory=_now)
    updated_at: str = field(default_factory=_now)

    samples: dict[str, sampling.BookSample] | None = None

    inherited: dict[str, int] = field(default_factory=dict)
    checked_terms: dict[str, list[str]] = field(default_factory=dict)

    def inherit_sample(self, earlier: JobState, workspace: Workspace) -> None:
        """A deep review credits completed general checks, never neighbours or name-only searches."""
        if not earlier.samples or not set(self.issues) <= set(earlier.issues):
            return
        for bid, sample in earlier.samples.items():
            info = workspace.books.get(bid)
            if (not info or info.role != "target" or not info.content_hash
                    or earlier.pinned_hashes.get(bid) != info.content_hash or info.pair_with != sample.reference):
                continue
            if sample.reference:
                ref = workspace.books.get(sample.reference)
                if not ref or not ref.content_hash or earlier.pinned_hashes.get(ref.id) != ref.content_hash:
                    continue
            verified = earlier.coverage.reviewed_for(earlier.focus, bid)
            valid = {sid for sid in verified if (row := workspace.get(sid))
                     and sample.evidence.get(sid) == sampling.evidence_key(row)}
            full = valid.difference(sample.focus)
            self.inherited[bid] = len(full)
            self.coverage.record("review", sorted(full), self.focus)
            self.checked_terms.update({sid: sample.focus[sid] for sid in valid - full})
            self.checked_terms.update({sid: terms for sid, terms in earlier.checked_terms.items()
                                       if sid.startswith(bid + "/") and (row := workspace.get(sid))
                                       and sample.evidence.get(sid) == sampling.evidence_key(row)})
            self.refused.extend(sid for sid in earlier.refused if sid.startswith(bid + "/"))
            self.refusal_resolutions.update({sid: earlier.refusal_resolutions[sid] for sid in self.refused
                                             if sid in earlier.refusal_resolutions})
            self.context_unavailable.extend(sid for sid in earlier.context_unavailable if sid.startswith(bid + "/"))
        for unit in self.units:
            ids = _unit_segment_ids(unit, workspace)
            if ids and not _uncovered_ids(self, unit, ids):
                unit.status = "done"

    def sampling_report(self) -> dict:
        if self.samples is None:
            return {"inherited": sum(self.inherited.values())} if self.inherited else {}
        reviewed = self.coverage.reviewed_by_check.get(self.focus, {})
        planned = sum(u.segment_count for u in self.units if not u.expansion)
        report = sampling.summary(self.samples, reviewed, planned)
        report["rate"] = float(sampling.sample_request(self.goal)[0] * 100)
        return {"sampling": report}

    def next_pending(self) -> WorkUnit | None:
        return next((unit for unit in self.units if unit.status == "pending"), None)

    def counts(self) -> dict[str, int]:
        done = sum(1 for unit in self.units if unit.status in {"done", "uncertain"})
        failed = sum(1 for unit in self.units if unit.status == "failed")
        running = sum(1 for unit in self.units if unit.status == "running")
        pending = sum(1 for unit in self.units if unit.status == "pending")
        return {"done": done, "failed": failed, "running": running, "pending": pending, "total": len(self.units)}

    def open_refusals(self) -> list[str]:
        return [sid for sid in self.refused if sid not in self.refusal_resolutions]

    def retryable(self) -> bool:
        failed = [u for u in self.units if u.status == "failed"]
        if not failed or not self.refused:
            return bool(failed)
        if any(not u.start_id or not u.uncovered_ranges for u in failed):
            return True
        gaps = sum(int(r.get("count") or 0) for u in failed for r in u.uncovered_ranges)
        return not gaps or gaps > len(self.open_refusals())

    def prepare_retry(self, workspace: Workspace, *, refused_only: bool = False) -> None:
        if refused_only:
            self.retrying = self.open_refusals()
            self.context_unavailable = [sid for sid in self.context_unavailable if sid not in self.retrying]
        else:
            for bid in {unit.book_id for unit in self.units if unit.status == "failed" and not unit.start_id}:
                if bid in workspace.books:
                    self.invalidate_book(bid, workspace.books[bid].content_hash, workspace)
            self.context_unavailable.clear()
        excluded = set(self.refused)
        for unit in self.units:
            if unit.status != "failed" or not unit.start_id:
                continue
            ids = _unit_segment_ids(unit, workspace)
            if not refused_only and ids and excluded and set(_uncovered_ids(self, unit, ids)) <= excluded:
                continue
            unit.status = "pending"
            unit.attempts = unit.relays = 0
            unit.error = ""

    def update_refusal(self, workspace: Workspace, sid: str, resolution: str) -> None:
        if resolution:
            self.refusal_resolutions[sid] = resolution
        else:
            self.refusal_resolutions.pop(sid, None)
        pos = workspace.position.get(sid)
        for unit in self.units:
            if unit.selected and sid not in unit.selected:
                continue
            start = workspace.position.get(unit.start_id)
            end = workspace.position.get(unit.end_id)
            if pos is None or start is None or end is None or not start <= pos <= end:
                continue
            missing = _uncovered_ids(self, unit, _unit_segment_ids(unit, workspace))
            unit.uncovered_ranges = _contiguous_ranges(missing, workspace)
            if not missing:
                unit.status, unit.error = "done", ""
                if self.pending_turn.get("unit_id") == unit.id:
                    self.pending_turn.clear()
            elif all(key in self.refused for key in missing):
                unit.status, unit.error = "failed", f"服务商拒绝处理 {len(missing)} 段。"
        counts = self.counts()
        if not counts["running"] and not counts["pending"] and self.status in {"partial", "completed", "paused"}:
            self.status = "partial" if counts["failed"] else "completed"
            self.pause_reason = self.recovery_hint = ""
        self.updated_at = _now()

    def plan_steps(self) -> list[dict[str, str]]:
        steps: list[dict[str, str]] = []
        for unit in self.units[:30]:
            mapped = "done" if unit.status in {"done", "uncertain"} else ("doing" if unit.status == "running" else "pending")
            suffix = "（未审完）" if unit.status == "failed" else ""
            steps.append({"text": f"{unit.label()}{suffix}", "status": mapped})
        return steps

    def invalidate_book(self, book_id: str, new_hash: str, workspace: Workspace) -> None:
        """Resets only the affected book's units and coverage when its file version changes."""

        if any(u.id == self.pending_turn.get("unit_id") and u.book_id == book_id for u in self.units):
            self.pending_turn.clear()
        self.coverage.clear_book(book_id)
        # Records about paragraphs of the old edition do not carry over to the new one.
        prefix = f"{book_id}/"
        self.inherited.pop(book_id, None)
        self.checked_terms = {sid: keys for sid, keys in self.checked_terms.items() if not sid.startswith(prefix)}
        for name in ("refused", "retrying", "context_unavailable"):
            setattr(self, name, [sid for sid in getattr(self, name) if not sid.startswith(prefix)])
        self.refusal_resolutions = {sid: value for sid, value in self.refusal_resolutions.items()
                                    if not sid.startswith(prefix)}
        if self.unsourced is not None:
            self.unsourced = [sid for sid in self.unsourced if not sid.startswith(prefix)]
        self.sourced_books = [book for book in self.sourced_books if book != book_id]
        if new_hash:
            self.pinned_hashes[book_id] = new_hash
        # Chapter boundaries and segment IDs belong to a specific edition.
        fresh = build_job(workspace, goal=self.goal, focus=self.focus, ranges=self.ranges, issues=self.issues,
                          sampled=self.samples is not None)
        if self.samples is not None:
            self.samples.pop(book_id, None)
            if fresh.samples and book_id in fresh.samples:
                self.samples[book_id] = fresh.samples[book_id]
        replacement = [unit for unit in fresh.units if unit.book_id == book_id]
        other_units = [unit for unit in self.units if unit.book_id != book_id]
        for unit in replacement:
            unit.id = uuid.uuid4().hex[:12]
        if replacement:
            self.units = other_units + replacement
        else:
            for unit in self.units:
                if unit.book_id == book_id:
                    unit.status = "failed"
                    unit.error = "目标文件无法读取，请重新定位后重试。"
        self.changed_sources = [sid for sid in self.changed_sources if sid != book_id]
        self.updated_at = _now()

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
            "issues": list(self.issues),
            "status": self.status,
            "pause_reason": self.pause_reason,
            "recovery_hint": self.recovery_hint,
            "rounds": self.rounds,
            "counts": counts,
            "retryable": self.retryable(),
            "refusals": {
                "open": len(self.open_refusals()),
                "skipped": sum(value == "skipped" for value in self.refusal_resolutions.values()),
                "edited": sum(value != "skipped" for value in self.refusal_resolutions.values()),
            },
            "changed_sources": list(self.changed_sources),
            "current_unit": active.to_dict() if active else None,
            "units": [unit.to_dict() for unit in self.units],
            "coverage": self.coverage.summary(workspace),
            **self.sampling_report(),
            "budget_tokens": self.budget_tokens,
            "tokens_used": self.tokens_used,
            "metrics": dict(self.metrics),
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
            "pending_turn": self.pending_turn,
            "investigations": self.investigations,
            "investigation_log": self.investigation_log,
            "delegated_request": self.delegated_request,
            "pinned_hashes": dict(self.pinned_hashes),
            "unsourced": self.unsourced,
            "sourced_books": list(self.sourced_books),
            "refused": list(self.refused),
            "refusal_resolutions": dict(self.refusal_resolutions),
            "retrying": list(self.retrying),
            "context_unavailable": list(self.context_unavailable),
            "changed_sources": list(self.changed_sources),
            "units": [{**u.to_dict(), **({"selected": u.selected} if u.selected else {})} for u in self.units],
            **({"samples": {bid: sample.to_dict() for bid, sample in self.samples.items()}}
               if self.samples is not None else {}),
            **({"inherited": self.inherited, "checked_terms": self.checked_terms} if self.inherited else {}),
            "coverage": self.coverage.to_dict(),
            "budget_tokens": self.budget_tokens,
            "tokens_used": self.tokens_used,
            "ranges": [dict(item) for item in self.ranges],
            "issues": list(self.issues),
            "metrics": dict(self.metrics),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> "JobState":
        refused = dict.fromkeys(str(sid) for sid in data.get("refused") or [])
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
            unsourced=None if data.get("unsourced") is None else [str(item) for item in data["unsourced"]],
            sourced_books=[str(item) for item in data.get("sourced_books") or []],
            refused=list(refused),
            refusal_resolutions={sid: value for sid, value in (data.get("refusal_resolutions") or {}).items()
                                 if sid in refused and isinstance(value, str) and value},
            retrying=[str(item) for item in data.get("retrying") or []],
            context_unavailable=[str(item) for item in data.get("context_unavailable") or []],
            changed_sources=[str(item) for item in data.get("changed_sources") or []],
            units=[WorkUnit.from_dict(item) for item in data.get("units") or [] if isinstance(item, Mapping)],
            inherited=dict(data.get("inherited") or {}), checked_terms=dict(data.get("checked_terms") or {}),
            samples={bid: sampling.BookSample.from_dict(sample) for bid, sample in data["samples"].items()}
                    if "samples" in data else None,
            coverage=CoverageLedger.from_dict(data.get("coverage") if isinstance(data.get("coverage"), Mapping) else None),
            budget_tokens=int(data.get("budget_tokens") or 0),
            tokens_used=int(data.get("tokens_used") or 0),
            ranges=[{"start_id": str(r.get("start_id", "")), "end_id": str(r.get("end_id", ""))}
                    for r in data.get("ranges") or [] if isinstance(r, Mapping)],
            issues=[str(item) for item in data.get("issues") or []],
            delegated_request=str(data.get("delegated_request") or ""),
            metrics=dict(data.get("metrics") or {}),
            investigations=dict(data.get("investigations") or {}),
            investigation_log=dict(data.get("investigation_log") or {}),
            pending_turn=dict(data["pending_turn"]) if isinstance(data.get("pending_turn"), Mapping) else {},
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
    sources: Sequence[Mapping[str, object]] = (),
    ranges: Sequence[Mapping[str, str]] = (),
    issues: Sequence[str] = (),
    sampled: bool = False,
    selections: Mapping[str, set[str]] | None = None,
) -> JobState:
    """Builds an ordered work-unit queue: work -> target book -> chapter/segment range."""

    check = focus or ",".join(issues) or "proofread"
    samples = {} if sampled else None
    rate = sampling.sample_request(goal)[0] if sampled else None
    units: list[WorkUnit] = []
    pinned: dict[str, str] = {}
    counter = 1
    wanted: set[str] | None = None
    if ranges:
        wanted = set()
        for item in ranges:
            if item["start_id"] in workspace.position and item["end_id"] in workspace.position:
                start, end = sorted((workspace.position[item["start_id"]], workspace.position[item["end_id"]]))
                wanted.update(seg.segment_id for seg in workspace.segments[start : end + 1])

    def add_gap(book_id: str, label: str, work: str, error: str) -> None:
        units.append(WorkUnit(
            id=f"gap-{book_id}", book_id=book_id, work=work, target_label=label,
            check=check, chapter="?", start_id="", end_id="", segment_count=0, status="failed", error=error,
        ))

    for source in sources:
        sid = str(source.get("id") or "")
        if source.get("kind") in {"epub", "txt", "task"} and source.get("role", "target") == "target" and sid not in workspace.books:
            add_gap(sid, str(source.get("label") or sid), str(source.get("work") or ""), "目标文件无法读取，请重新定位后重试。")
    for info in workspace.books.values():
        if info.role != "target":
            continue
        if info.content_hash:
            pinned[info.id] = info.content_hash
        ref = workspace.books.get(info.pair_with)
        if ref and ref.role in {"bilingual_ref", "source_ref"} and ref.content_hash:
            pinned[ref.id] = ref.content_hash
        by_chapter: dict[str, list[str]] = {}
        headings: dict[str, str] = {}
        for seg in workspace.book_segments(info.id):
            if seg.chapter not in headings and seg.dst.strip():
                first = seg.dst.strip()
                headings[seg.chapter] = first if len(first) <= 38 and not re.search(r'[。！？“”\n]', first) else ""
            if wanted is None or seg.segment_id in wanted:
                by_chapter.setdefault(seg.chapter, []).append(seg.segment_id)
        if wanted is not None and not by_chapter:
            continue
        if not by_chapter:
            add_gap(info.id, info.label, info.work, "目标文件没有可审段落。")
            continue
        if selections is not None:
            if info.id not in selections:
                continue
            selected = selections[info.id]
        elif samples is not None and rate is not None:
            samples[info.id], selected = sampling.draw(by_chapter, rate)
            samples[info.id].reference = info.pair_with
        for chap, seg_ids in by_chapter.items():
            # Disjoint ranges in a chapter must never include the intervening text.
            chunks: list[list[str]] = []
            for sid in seg_ids:
                if (not chunks or len(chunks[-1]) >= max_unit_segments
                        or workspace.position[sid] != workspace.position[chunks[-1][-1]] + 1):
                    chunks.append([])
                chunks[-1].append(sid)
            for part, chunk in enumerate(chunks, 1):
                if sampled:
                    chunk = [sid for sid in chunk if sid in selected]
                    if not chunk:
                        continue
                suffix = f"#{part}" if len(chunks) > 1 else ""
                units.append(
                    WorkUnit(
                        id=f"u{counter}",
                        book_id=info.id,
                        work=info.work or info.label,
                        target_label=info.label,
                        check=check,
                        chapter=f"{chap}{suffix}",
                        chapter_title=headings.get(chap, ""),
                        start_id=chunk[0],
                        end_id=chunk[-1],
                        segment_count=len(chunk), selected=chunk if sampled else [],
                    )
                )
                counter += 1
    if not units:
        add_gap("", "", "", "工作区内缺少修改目标，请选择要校对的文件。")
    return JobState(
        id=uuid.uuid4().hex[:12],
        goal=goal,
        focus=check,
        status="running",
        max_steps_per_round=max(1, max_steps_per_round),
        pinned_hashes=pinned,
        units=units,
        budget_tokens=max(0, budget_tokens),
        ranges=[dict(item) for item in ranges],
        issues=list(issues),
        unsourced=[], samples=samples,
    )


def _is_transient_error(exc: LlmRequestError) -> bool:
    if getattr(exc, "retryable", False) or is_transient_llm_error(exc):
        return True
    status = getattr(exc, "status_code", None)
    if status in {408, 429, 500, 502, 503, 504}:
        return True
    haystack = f"{getattr(exc, 'code', '') or ''} {exc}"
    return bool(_TRANSIENT_ERROR_RE.search(haystack))


def _unit_segment_ids(unit: WorkUnit, workspace: Workspace) -> list[str]:
    if unit.selected:
        return unit.selected if all(sid in workspace.position for sid in unit.selected) else []
    start_pos = workspace.position.get(unit.start_id)
    end_pos = workspace.position.get(unit.end_id)
    if start_pos is None or end_pos is None:
        return []
    lo, hi = sorted((start_pos, end_pos))
    return [workspace.segments[pos].segment_id for pos in range(lo, hi + 1)]


def _replan_sample(job: JobState, workspace: Workspace, goal: str) -> None:
    """Replace only the unstarted draw. Never treat a targeted expansion as a general receipt."""
    rate = sampling.sample_request(goal)[0]
    if rate == sampling.sample_request(job.goal)[0]:
        job.goal = job.delegated_request = goal
        return
    selections = {}
    blocked = set(job.refused) | set(job.context_unavailable) | set(job.refusal_resolutions)
    for book, sample in job.samples.items():
        chapters = {}
        for row in workspace.book_segments(book):
            chapters.setdefault(row.chapter, []).append(row.segment_id)
        previous = {sid for u in job.units if u.book_id == book and not u.expansion for sid in u.selected}
        fixed = previous & (job.coverage.reviewed_for(job.focus, book) | blocked)
        selections[book] = sampling.resize(chapters, rate, previous, fixed, set(sample.focus))

    plan = build_job(workspace, goal=goal, focus=job.focus, sampled=True, selections=selections)
    old = {(u.book_id, u.chapter): u for u in job.units if not u.expansion and u.start_id}
    for unit in plan.units:
        prior = old.get((unit.book_id, unit.chapter))
        unit.id = prior.id if prior else uuid.uuid4().hex[:12]
        if prior:
            unit.proposals, unit.uncertainties = prior.proposals, prior.uncertainties
    prior_ids = {sid for u in job.units for sid in u.selected}
    for book, selected in selections.items():
        sample = job.samples[book]
        if job.unsourced is not None:
            # Newly admitted passages have no old source baseline to lose.
            job.unsourced.extend(sid for sid in selected - prior_ids if not workspace.get(sid).src)
        reviewed = job.coverage.reviewed_by_check.get(job.focus, {}).get(book, set())
        for sid in selected.intersection(sample.focus):
            terms = sample.focus.pop(sid)
            sample.leads.pop(sid, None)
            if sid in reviewed:
                job.checked_terms[sid] = terms
                reviewed.remove(sid)
    for unit in job.units:
        if not unit.start_id:
            plan.units.append(unit)
        elif unit.expansion:
            ids = [sid for sid in unit.selected if sid not in selections[unit.book_id]]
            if ids:
                plan.units.append(replace(unit, selected=ids, segment_count=len(ids), start_id=ids[0], end_id=ids[-1]))
    for unit in plan.units:
        if unit.selected and not _uncovered_ids(job, unit, unit.selected):
            unit.status = "done"
    job.goal = job.delegated_request = goal
    job.units = plan.units
    job.pending_turn.clear()


def _expand_sample(job: JobState, workspace: Workspace, selected: dict[str, dict[str, set[str]]]) -> set[str]:
    """One local search after the sample drains. A retry can add new clues but never reschedule old hits."""
    added = set()
    for bid, sample in (job.samples or {}).items():
        if not sample.clues or bid not in workspace.books:
            continue
        choices = selected.get(bid, {})
        hits = [r.segment_id for r in workspace.book_segments(bid) if r.segment_id in choices]
        sample.focus.update({sid: sorted(choices[sid]) for sid in hits})
        sample.clues.clear()
        by_chapter = {}
        for sid in hits:
            row = workspace.get(sid)
            by_chapter.setdefault(row.chapter, []).append(sid)
        for chapter, ids in by_chapter.items():
            info = workspace.books[bid]
            title = next((u.chapter_title for u in job.units if u.book_id == bid
                          and u.start_id and workspace.get(u.start_id).chapter == chapter), "")
            for offset in range(0, len(ids), MAX_UNIT_SEGMENTS):
                chunk = ids[offset:offset + MAX_UNIT_SEGMENTS]
                job.units.append(WorkUnit(
                    id=uuid.uuid4().hex[:12], book_id=bid, work=info.work or info.label, target_label=info.label,
                    check=job.focus, chapter=chapter, chapter_title=title,
                    start_id=chunk[0], end_id=chunk[-1], segment_count=len(chunk), selected=chunk, expansion=True,
                ))
                added.update(chunk)
    return added


def _job_scope(job: JobState, workspace: Workspace) -> set[str]:
    books = {unit.book_id for unit in job.units if not unit.start_id}
    ids = {sid for unit in job.units if unit.start_id for sid in _unit_segment_ids(unit, workspace)}
    return ids | {segment.segment_id for segment in workspace.segments if segment.book in books}


def _contiguous_ranges(segment_ids: Sequence[str], workspace: Workspace) -> list[dict[str, object]]:
    """Groups ordered segment ids into compact contiguous ranges for relay prompts and gap reporting."""

    positions = sorted(workspace.position[sid] for sid in segment_ids if sid in workspace.position)
    if not positions:
        return []
    ranges: list[dict[str, object]] = []
    run_start = run_prev = positions[0]
    for pos in positions[1:]:
        if pos == run_prev + 1 and workspace.segments[pos].chapter == workspace.segments[run_start].chapter:
            run_prev = pos
        else:
            ranges.append(
                {
                    "start_id": workspace.segments[run_start].segment_id,
                    "end_id": workspace.segments[run_prev].segment_id,
                    "count": run_prev - run_start + 1,
                }
            )
            run_start = run_prev = pos
    ranges.append(
        {
            "start_id": workspace.segments[run_start].segment_id,
            "end_id": workspace.segments[run_prev].segment_id,
            "count": run_prev - run_start + 1,
        }
    )
    return ranges


def _format_ranges(ranges: Sequence[Mapping[str, object]]) -> str:
    parts = []
    for item in ranges[:8]:
        start_id = str(item.get("start_id", ""))
        end_id = str(item.get("end_id", ""))
        count = int(item.get("count") or 0)
        parts.append(f"{start_id}..{end_id}（{count}段）" if start_id != end_id else f"{start_id}（1段）")
    if len(ranges) > 8:
        parts.append(f"等共 {len(ranges)} 段区间")
    return "、".join(parts)


def _unit_prompt(
    job: JobState,
    unit: WorkUnit,
    workspace: Workspace,
    remaining_ranges: Sequence[Mapping[str, object]],
    *,
    relay_note: str = "",
) -> str:
    info = workspace.books.get(unit.book_id)
    pair_line = ""
    if info and info.pair_with and info.pair_with in workspace.books:
        ref = workspace.books[info.pair_with]
        pair_line = f"参考对照：book {ref.id}（{ref.label}，只读对照，严禁对其提交修改；所有修改一律提交到目标 book {unit.book_id}）"
    counts = job.counts()
    remaining_count = sum(int(item.get("count") or 0) for item in remaining_ranges)
    remaining_text = _format_ranges(remaining_ranges) or f"{unit.start_id}..{unit.end_id}（{unit.segment_count}段）"
    lines = [
        f"用户要求：{job.goal}",
        f"进度分类：{job.focus}（检查范围以用户要求为准）",
        *([f"只保留的问题类别：{', '.join(job.issues)}（batch_review 已自动限定）"] if job.issues else []),
        f"当前修改目标：{unit.target_label}（book ID {unit.book_id}）。",
    ]
    if pair_line:
        lines.append(pair_line)
    if info and info.core_relations:
        lines.append("本书用户确认的核心关系：" + "；".join(info.core_relations))
    if names := decision_lines(workspace.decisions, unit.work):
        lines.append("用户确认的译名：" + "；".join(names[:30]))
    lines.extend([
        f"[整书任务检查点 · 第 {job.rounds + 1} 轮 | 单元 {unit.id}（已完成 {counts['done']}/{counts['total']}）]",
        f"待审剩余区间（共 {remaining_count} 段）：{remaining_text}",
    ])
    if remaining_ranges:
        first = remaining_ranges[0]
        args = {"start_id": first["start_id"], "end_id": remaining_ranges[-1]["end_id"]}
        lines.append(f"批量审校参数：{json.dumps(args, ensure_ascii=False)}。需要提交修改建议时，"
                     "优先用一次 batch_review 并行核查剩余段落，在 focus 中传递用户的范围和排除项。工具会跳过已审段落。")
        lines.append(f"只需分析或需要单独核实证据时，用 read 从 {first['start_id']} 读取。")
    if relay_note:
        lines.append(relay_note)
    lines.append(
        "只处理上述未覆盖段落。batch_review 会直接保存通过校验的建议和存疑，审过的段落不必再逐段复读；"
        "只在需要跨章核对人名、术语时用 search 或 term_usage，批量审校失败的段落再用 read 自行核查，需要修改时用 propose_edits/replace_text 提交到目标书。"
        "如有需要译者判断的疑点，用 record_uncertainty 指出具体字句、疑点和缺少的依据；缺少可靠原文时继续结合译文前后段核查，只报告能解释的具体矛盾。"
        "必须通过工具实际审校完上述剩余段落，未实际检查的段落不会计为完成。完成后用一句话说明结果。"
    )
    return "\n".join(lines)


def _uncovered_ids(job: JobState, unit: WorkUnit, unit_ids: Sequence[str]) -> list[str]:
    reviewed = job.coverage.reviewed_for(unit.check, unit.book_id)
    return [sid for sid in unit_ids if sid not in reviewed and sid not in job.refusal_resolutions]


def _evidence_lost(job: JobState, workspace: Workspace) -> bool:
    """Pause once when paragraphs still to review lose their paired source, so a run never silently
    becomes translation-only."""
    pending, unsourced, sourced = 0, [], set()
    for unit in job.units:
        # Books without a pairing are checked too: the pairing itself may be what disappeared.
        for sid in _uncovered_ids(job, unit, _unit_segment_ids(unit, workspace)):
            pending += 1
            if (segment := workspace.get(sid)) and segment.src:
                sourced.add(unit.book_id)
            else:
                unsourced.append(sid)
    known, had = job.unsourced, set(job.sourced_books)
    if known is None:
        # Saved before this was recorded; a book that still has source elsewhere had it here too.
        had = {seg.book for seg in workspace.segments if seg.src}
    job.unsourced, job.sourced_books = unsourced, sorted(sourced)
    lost = [sid for sid in unsourced if sid.split("/", 1)[0] in had and sid not in set(known or ())]
    before = "缺少原文" if known is None else "上次有原文、这次没有"
    if not lost:
        return False
    job.status = "paused"
    job.pause_reason = "source_lost"
    job.recovery_hint = (f"待审的 {pending} 段中有 {len(lost)} 段{before}"
                         f"（{_format_ranges(_contiguous_ranges(lost, workspace))}）。再次继续时，这些段落只按译文检查。")
    job.updated_at = _now()
    return True


def _check_budget(job: JobState, get_tokens_used: Callable[[], int] | None) -> bool:
    if get_tokens_used is not None:
        job.tokens_used = get_tokens_used()
    return job.budget_tokens > 0 and job.tokens_used >= job.budget_tokens


def changed_versions(job: JobState, workspace: Workspace) -> list[str]:
    """Books the job and its references pinned whose text has since changed outside the job."""
    target_ids = {unit.book_id for unit in job.units}
    refs = {book.pair_with for book in workspace.target_books() if book.id in target_ids and book.pair_with}
    return [book_id for book_id, pinned in job.pinned_hashes.items()
            if (book_id in target_ids or book_id in refs) and (info := workspace.books.get(book_id))
            and info.content_hash and pinned and info.content_hash != pinned]


async def run_job(
    job: JobState,
    context: TurnContext,
    *,
    persist_job: Callable[[JobState], None],
    get_tokens_used: Callable[[], int] | None = None,
    rechecks: Rechecks | None = None,
    pending_counts: Callable[[], tuple[int, int]] | None = None,
    backoff_base: float = DEFAULT_BACKOFF_SECONDS,
) -> JobState:
    """Executes pending work units with strict coverage verification, bounded auto-relay, retry, and checkpointing."""

    # Retry permission is for this invocation only. Keep the refusal until a valid receipt arrives.
    isolated = frozenset(job.retrying)
    job.retrying.clear()
    # Verify pinned target file versions before resuming/starting.
    target_ids = {unit.book_id for unit in job.units}
    for book in context.workspace.target_books():
        ref = context.workspace.books.get(book.pair_with) if book.id in target_ids and book.pair_with else None
        if ref and ref.content_hash:
            job.pinned_hashes.setdefault(ref.id, ref.content_hash)
    changed_books = changed_versions(job, context.workspace)
    if changed_books:
        job.status = "paused"
        job.pause_reason = "target_changed"
        job.changed_sources = changed_books
        job.recovery_hint = "目标文件内容已发生变化，请确认版本变更后重新核验受影响的章节与建议。"
        job.updated_at = _now()
        persist_job(job)
        return job

    def new_sample_goal() -> str:
        goal = context.sample_goal() if job.samples else ""
        return goal if goal != job.goal else ""

    if update := new_sample_goal():
        if any((info := context.workspace.books.get(book)) is None or info.role != "target"
               or info.pair_with != sample.reference or (sample.reference and sample.reference not in context.workspace.books)
               or len(context.workspace.book_segments(book)) != sample.total
               for book, sample in job.samples.items()):
            job.status = "paused"
            job.pause_reason = "sample_sources_changed"
            job.recovery_hint = "抽检资料或原文配对已变化。请先核对资料，原抽检进度已保留。"
            persist_job(job)
            return job
        _replan_sample(job, context.workspace, update)

    if _evidence_lost(job, context.workspace):
        persist_job(job)
        return job

    # A previous build may have stopped on a multi-paragraph truncation.
    # Start those gaps small, without reducing throughput for later chapters.
    resume_small = job.next_pending() if job.pause_reason == "output_limit" else None
    if job.status == "paused":
        # Older checkpoints left truncated groups behind as failed units.
        for unit in job.units:
            if unit.status == "failed" and unit.start_id and re.search(
                r"""finish_reason=['"](?:length|max_tokens|model_context_window_exceeded)['"]""", unit.error, re.I
            ):
                unit.status = "pending"
                unit.attempts = unit.relays = 0
                unit.error = ""
    job.status = "running"
    job.pause_reason = ""
    job.recovery_hint = ""
    job.changed_sources = []
    persist_job(job)
    context.emit("plan", {"steps": job.plan_steps()})

    refused_ids = set(job.refused)
    # A name recheck follows the user's task: never when the job excludes name checks.
    names_in_scope = not job.issues or "name" in job.issues
    concurrency = max(1, context.reviewer.concurrency) if context.reviewer else 1
    pool = ReviewPool(asyncio.Semaphore(concurrency))
    stalled: set[str] = set()
    total_segments = sum(u.segment_count for u in job.units)

    review_goal = sampling.sample_request(job.goal)[1] if job.samples is not None else job.goal
    def emit_progress(kind: str, data: Mapping[str, object]) -> None:
        # Concurrent chapters finish out of order. Show one monotonically increasing count.
        if kind == "doing" and data.get("tool") == "batch_review" and "total" in data:
            data = {**data, "done": job.coverage.summary()["reviewed_total"], "total": total_segments}
        context.emit(kind, data)

    def waiting_for_terms() -> bool:
        if job.pause_reason == "provider_errors":
            return True
        context.refresh()
        if not any(context.workspace.consistency_terms.get(u.book_id) for u in job.units):
            return False
        # The in-flight responses still own their receipts. Stop only dispatch,
        # including serial units and follow-ups queued behind the same request.
        pool.halted = True
        job.status = "paused"
        job.pause_reason = "term_confirmation"
        job.recovery_hint = "请先处理术语确认，再继续校对。"
        job.updated_at = _now()
        persist_job(job)
        return True

    async def survey_cast() -> None:
        """A batch sees only its own paragraphs, so a long review first learns who the characters are."""
        survey = context.reviewer.survey if context.reviewer else None
        if survey is None or job.issues and not {"name", "gender", "address"} & set(job.issues):
            return

        def count(usage: TokenUsage) -> None:
            context.emit("usage", {**TurnUsage(usage.input_tokens, usage.output_tokens, usage.cached_input_tokens).to_dict(),
                                   "phase": "cast"})

        for book in sorted(target_ids):
            waiting = sum(len(_uncovered_ids(job, unit, _unit_segment_ids(unit, context.workspace)))
                          for unit in job.units if unit.book_id == book)
            if waiting < SURVEY_MIN_SEGMENTS or context.should_stop() or _check_budget(job, get_tokens_used):
                continue
            try:
                await survey(book, count)
            except (LlmRequestError, ValueError) as exc:
                # The review still works from nearby paragraphs; the next run tries again.
                context.emit("warning", {"message": f"人物关系整理未完成：{str(exc)[:200]}"})

    def save_and_pause(proposals):
        saved = context.save(proposals)
        if saved.questions:
            waiting_for_terms()
        return saved

    # One shared limit for this run, including simultaneous chapters and targeted rechecks.
    failures = {400: 0, 429: 0}
    affected: set[str] = set()

    def before_send() -> None:
        if job.pause_reason == "provider_errors":
            raise LlmRequestError(job.recovery_hint, code="llm.provider_paused")

    def record_error(status: int, unit: WorkUnit | None) -> None:
        if status not in failures or context.should_stop():
            return
        failures[status] += 1
        if unit is not None:
            affected.add(unit.id)
        if sum(failures.values()) <= MAX_PROVIDER_ERRORS:
            return
        pool.halted = True
        job.status = "paused"
        job.pause_reason = "provider_errors"
        job.recovery_hint = (
            f"模型服务可能异常，已暂停校对并保存进度。HTTP 400 共 {failures[400]} 次，"
            f"HTTP 429 共 {failures[429]} 次。请检查模型配置或稍后续查。"
        )
        for failed in job.units:
            if failed.id in affected and failed.status == "failed":
                failed.status = "pending"
                failed.error = ""
                failed.attempts = 0
        job.updated_at = _now()
        persist_job(job)

    async def guarded(unit: WorkUnit | None = None, parallel: bool = False) -> None:
        token = request_guard.set(RequestGuard(before_send, lambda status: record_error(status, unit)))
        try:
            if unit is None:
                await recheck()
            else:
                await process(unit, parallel)
        finally:
            request_guard.reset(token)

    async def process(unit: WorkUnit, parallel: bool) -> None:
        unit_ids = _unit_segment_ids(unit, context.workspace)
        if not unit_ids:
            unit.status = "failed"
            unit.error = "目标文件或原段落区间不可用，请重新定位目标文件后重试。"
            unit.uncovered_ranges = [{"start_id": unit.start_id, "end_id": unit.end_id, "count": unit.segment_count}]
            persist_job(job)
            return
        unit.status = "running"
        unit.error = ""
        unit.uncovered_ranges = []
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

        unit_id_set = set(unit_ids)
        pending_ids = set(_uncovered_ids(job, unit, unit_ids)) - (set(job.refused) - isolated) - set(job.context_unavailable)

        def on_refused(segment_id: str) -> None:
            pending_ids.discard(segment_id)
            job_scope.discard(segment_id)
            if segment_id not in job.refused:
                job.refused.append(segment_id)
                persist_job(job)

        def on_context_unavailable(segment_id: str) -> None:
            pending_ids.discard(segment_id)
            if segment_id not in job.context_unavailable:
                job.context_unavailable.append(segment_id)
                persist_job(job)

        def on_coverage(kind: str, ids: Sequence[str], check: str) -> None:
            if kind == "review":
                ids = [sid for sid in ids if sid in pending_ids]
                if not ids:
                    return
                if job.samples is not None:
                    job.samples[unit.book_id].evidence.update({
                        sid: sampling.evidence_key(context.workspace.get(sid)) for sid in ids
                    })
                pending_ids.difference_update(ids)
                if isolated:
                    verified = isolated.intersection(ids)
                    job.refused = [sid for sid in job.refused if sid not in verified]
                job.pending_turn.clear()
            job.coverage.record(kind, ids, check)
            if kind == "review":
                job.updated_at = _now()
                persist_job(job)
            if context.on_coverage is not None:
                context.on_coverage(kind, ids, check)

        proposal_targets: set[tuple[str, ...]] = set()

        def on_decisions_changed(ids: Sequence[str], launched: tuple[Mapping[str, object], ...]) -> None:
            if rechecks is not None and names_in_scope:
                done = job.coverage.reviewed_for(unit.check, unit.book_id)
                rechecks.follow(context.workspace, [sid for sid in ids if sid in done], launched)

        def save_proposals(proposals):
            saved = save_and_pause(proposals)
            if job.samples is not None and not unit.expansion:
                for edit in (*saved.pending, *saved.held):
                    if (isinstance(edit, ReviewSuggestion) and (row := context.workspace.get(edit.segment_id))
                            and row.dst == edit.original_dst):
                        sample.learn(edit, row.src if paired(row) else "")
            unit.uncertainties += saved.questions
            for proposal in saved.pending:
                if isinstance(proposal, ReviewSuggestion):
                    key = ("text", proposal.segment_id)
                elif isinstance(proposal, OpProposal):
                    key = ("op", proposal.book, proposal.operation)
                else:
                    key = ("row", proposal.table, *(proposal.before or proposal.after or ()))
                if key not in proposal_targets:
                    unit.proposals += 1
                    proposal_targets.add(key)
            return saved

        def save_uncertainties(items):
            added = context.save_uncertainties(items) if context.save_uncertainties is not None else 0
            unit.uncertainties += added
            if any(item.consistency for item in items):
                waiting_for_terms()
            return added

        reviewer = context.reviewer
        if job.samples is not None:
            sample = job.samples[unit.book_id]

            async def sampled_review(positions, brief, on_usage, **options):
                rows = [context.workspace.segments[pos] for pos in positions]
                brief += "\n抽检已完成选段，请逐段核对本批全部目标。段落可能不相邻，不要跨场景连接对话。"
                if not options.get("reason"):
                    options["reason"] = "sample_check" if unit.expansion else "sample"
                if unit.expansion:
                    brief += "\n" + sample.instruction(rows)
                result = await context.reviewer.review(positions, brief, on_usage, **options)
                if unit.expansion:
                    result = sample.scoped(result, rows)
                else:
                    sample.observe(result, rows, learn=False)
                return result

            reviewer = replace(reviewer, review=sampled_review)
        if job.checked_terms:
            underlying = reviewer

            async def remaining_review(positions, brief, on_usage, **options):
                done = {sid: job.checked_terms[sid] for pos in positions
                        if (sid := context.workspace.segments[pos].segment_id) in job.checked_terms}
                if done:
                    brief += "\n下列段落已专项核查对应名称或称谓，跳过这些词，继续检查其他内容：" + json.dumps(done, ensure_ascii=False)
                result = await underlying.review(positions, brief, on_usage, **options)
                if not done:
                    return result
                return sampling.restrict_terms(result, [context.workspace.segments[pos] for pos in positions],
                                               done, checking=False)

            reviewer = replace(reviewer, review=remaining_review)

        unit_context = TurnContext(
            client=context.client,
            model=context.model,
            workspace=context.workspace,
            emit=emit_progress if parallel else context.emit,
            review_pool=pool if parallel else None, commit_guard=context.commit_guard,
            save=save_proposals,
            should_stop=lambda: bool(new_sample_goal()) or job.pause_reason in {"term_confirmation", "provider_errors"} or context.should_stop(),
            reviewer=reviewer,
            scattered=bool(unit.selected or job.inherited.get(unit.book_id)),
            refresh=context.refresh,
            steering=context.steering,
            steering_seen=context.steering_seen,
            instructions=context.instructions,
            identity=context.identity,
            context_window=context.context_window,
            save_uncertainties=save_uncertainties,
            on_coverage=on_coverage, on_rejections=context.on_rejections,
            check_name=unit.check,
            review_scope=unit_id_set,
            issues=tuple(job.issues),
            pending_review_ids=pending_ids,
            review_group_limit=2 if unit is resume_small else context.review_group_limit,
            review_brief=review_goal,
            budget_exhausted=lambda: _check_budget(job, get_tokens_used),
            emit_step_limit=False,
            refused=refused_ids,
            on_refused=on_refused,
            on_context_unavailable=on_context_unavailable,
            isolated=isolated,
            on_decisions_changed=on_decisions_changed,
        )

        previous_round: list[ChatMessage] = []
        delivered: set[str] = set()
        fragments: dict[str, int] = {}
        profile = [context.model.id, context.model.model_id, context.model.provider_format.value]

        target = context.workspace.books[unit.book_id]
        if target.core_relations or target.pair_with:
            profile.extend([target.pair_with, *target.core_relations])

        def checkpoint_tools(messages: Sequence[ChatMessage]) -> None:
            if not pending_ids:
                return
            job.pending_turn = {
                "unit_id": unit.id, "profile": profile,
                "messages": [message_to_dict(message) for message in messages],
                "delivered": sorted(delivered), "fragments": dict(fragments),
            }
            persist_job(job)

        def restore_tools() -> bool:
            saved = job.pending_turn
            if (saved.get("unit_id") != unit.id
                    or saved.get("profile") != profile or not saved.get("messages")):
                return False
            previous_round[:] = [message_from_dict(msg) for msg in saved["messages"]]
            delivered.clear()
            delivered.update(saved["delivered"])
            fragments.clear()
            fragments.update(saved["fragments"])
            return True

        resume_history = restore_tools()
        if not resume_history:
            job.pending_turn.clear()
        relay_note = ""
        unit_finished = False
        consecutive_no_progress = 0

        while not unit_finished:
            if new_sample_goal() or job.pause_reason == "provider_errors" or (parallel and (job.status != "running" or pool.halted or context.steering())):
                unit.status = "pending"
                return
            if context.should_stop():
                unit.status = "pending"
                job.status = "paused"
                job.pause_reason = "user_paused"
                job.recovery_hint = "任务已暂停，可从未完成区间继续。"
                job.updated_at = _now()
                persist_job(job)
                return

            missing_before = _uncovered_ids(job, unit, unit_ids)
            if not missing_before:
                job.pending_turn.clear()
                unit.uncovered_ranges = []
                unit.status = "uncertain" if (unit.uncertainties > 0 and unit.proposals == 0) else "done"
                job.updated_at = _now()
                persist_job(job)
                context.emit("plan", {"steps": job.plan_steps()})
                unit_finished = True
                break

            refused, blind = set(job.refused), set(job.context_unavailable)
            if not pending_ids:
                unit.status = "failed"
                unit.uncovered_ranges = _contiguous_ranges(missing_before, context.workspace)
                unit.error = "；".join(filter(None, [
                    (n := sum(sid in refused for sid in missing_before))
                    and f"服务商拒绝处理 {n} 段，请手动核对或跳过",
                    (m := sum(sid in blind for sid in missing_before))
                    and f"{m} 段需要更多上下文，但带上下文的请求被服务商拒绝，暂时无法判断",
                ])) + f"（{_format_ranges(unit.uncovered_ranges)}）。"
                job.updated_at = _now()
                persist_job(job)
                context.emit("plan", {"steps": job.plan_steps()})
                unit_finished = True
                break

            if _check_budget(job, get_tokens_used):
                unit.status = "pending"
                job.status = "paused"
                job.pause_reason = "budget_exceeded"
                job.recovery_hint = f"已达到设定的 Token 预算（{job.budget_tokens:,}），提高预算后可从未完成区间继续。"
                job.updated_at = _now()
                persist_job(job)
                return

            targets = [sid for sid in missing_before if sid in pending_ids]
            remaining_ranges = _contiguous_ranges(targets, context.workspace)
            reviewed_before = len(unit_ids) - len(missing_before)
            fragment_before = sum(fragments.values())
            read_before = len(job.coverage.read_for(unit.book_id) & unit_id_set)
            props_before = unit.proposals
            uncs_before = unit.uncertainties

            round_messages = list(previous_round)
            try:
                if unit.selected or job.inherited or parallel or ((job.delegated_request or job.issues) and context.reviewer
                                and not resume_history and not context.steering()):
                    result = await run_batch_unit(unit_context, targets[0], targets[-1],
                                                  f"{job.id}-{unit.id}-{job.rounds}-{unit.attempts}")
                else:
                    prompt = _unit_prompt(
                        job,
                        unit,
                        context.workspace,
                        remaining_ranges,
                        relay_note=relay_note,
                    )
                    prompt += "\n直接审校时，阅读工具返回的正文并完成本专项判断后，在结果末尾独占一行写 REVIEWED。无法完成判断时只说明原因。"
                    result = await run_turn(
                        unit_context,
                        history=previous_round,
                        resume_history=resume_history,
                        checkpoint_tools=checkpoint_tools,
                        delivered=delivered,
                        fragments=fragments,
                        user_text=prompt,
                        record=round_messages.append,
                        rewrite=lambda msgs: (round_messages.clear(), round_messages.extend(msgs)),
                        max_steps=job.max_steps_per_round,
                    )
            except LlmRequestError as exc:
                if new_sample_goal() or job.pause_reason in {"term_confirmation", "provider_errors"} or (parallel and job.status != "running"):
                    unit.status = "pending"
                    return
                if (exc.code == "llm.length_truncated" and not quota_hint(exc)
                        and not context.should_stop() and not _check_budget(job, get_tokens_used)):
                    # Preserve isolated gaps for retry. Only a sustained outage should
                    # stop independent chapters from being reviewed.
                    if len(pending_ids) == len(missing_before):
                        stalled.add(unit.id)
                    if not any(a.id in stalled and b.id in stalled for a, b in zip(job.units, job.units[1:])):
                        unit.status = "failed"
                        unit.uncovered_ranges = _contiguous_ranges(_uncovered_ids(job, unit, unit_ids), context.workspace)
                        unit.error = str(exc)[:300]
                        job.updated_at = _now()
                        persist_job(job)
                        context.emit("plan", {"steps": job.plan_steps()})
                        break
                if exc.code == "llm.length_truncated" or quota_hint(exc):
                    unit.status = "pending"
                    unit.uncovered_ranges = _contiguous_ranges(_uncovered_ids(job, unit, unit_ids), context.workspace)
                    pool.halted = True
                    job.status = "paused"
                    if context.should_stop():
                        job.pause_reason = "user_paused"
                        job.recovery_hint = "任务已暂停，可从未完成区间继续。"
                    elif _check_budget(job, get_tokens_used):
                        job.pause_reason = "budget_exceeded"
                        job.recovery_hint = f"已达到设定的 Token 预算（{job.budget_tokens:,}），提高预算后可从未完成区间继续。"
                    elif quota_hint(exc):
                        job.pause_reason = "quota_exhausted"
                        job.recovery_hint = quota_hint(exc) + "已保留进度，可从未完成区间继续。"
                    else:
                        job.pause_reason = "output_limit"
                        job.recovery_hint = "服务商截断了回复，已保存进度。续查将只处理未完成的段落。"
                    job.updated_at = _now()
                    persist_job(job)
                    return
                if auth_error(exc):
                    unit.status = "pending"
                    job.status = "paused"
                    job.pause_reason = "auth_failed"
                    job.recovery_hint = f"模型凭证或权限失效（{str(exc)[:160]}），修复配置后可从未完成区间继续。"
                    job.updated_at = _now()
                    persist_job(job)
                    return
                if _is_transient_error(exc) and unit.attempts < MAX_UNIT_RETRIES:
                    previous_round = []
                    delivered.clear()
                    fragments.clear()
                    resume_history = restore_tools()
                    job.metrics["retries"] = job.metrics.get("retries", 0) + 1
                    unit.attempts += 1
                    job.updated_at = _now()
                    persist_job(job)
                    delay = min(backoff_base * (2 ** (unit.attempts - 1)), MAX_BACKOFF_SECONDS)
                    await _interruptible_sleep(delay, unit_context.should_stop)
                    continue
                unit.uncovered_ranges = _contiguous_ranges(_uncovered_ids(job, unit, unit_ids), context.workspace)
                unit.status = "failed"
                unit.error = str(exc)[:300]
                job.updated_at = _now()
                persist_job(job)
                unit_finished = True
                continue

            resume_history = False
            if not (result.hit_step_limit or result.budget_exceeded or result.stopped):
                job.pending_turn.clear()
            if result.hit_step_limit and (delivered or fragments):
                previous_round = round_messages
            else:
                previous_round = []
                fragments.clear()
                delivered.clear()
            job.rounds += 1
            if new_sample_goal() or job.pause_reason in {"term_confirmation", "provider_errors"} or (parallel and pending_ids and (job.status != "running" or pool.halted or context.steering())):
                unit.status = "pending"
                return
            if result.budget_exceeded:
                continue  # The round budget guard persists the paused checkpoint.
            if result.stopped:
                unit.status = "pending"
                job.status = "paused"
                job.pause_reason = "user_paused"
                job.recovery_hint = "任务已暂停，可从未完成区间继续。"
                job.updated_at = _now()
                persist_job(job)
                return

            missing_after = _uncovered_ids(job, unit, unit_ids)
            reviewed_after = len(unit_ids) - len(missing_after)
            read_after = len(job.coverage.read_for(unit.book_id) & unit_id_set)
            net_delta = (
                (reviewed_after - reviewed_before)
                + max(0, sum(fragments.values()) - fragment_before)
                + (read_after - read_before)
                + (unit.proposals - props_before)
                + (unit.uncertainties - uncs_before)
            )
            if net_delta <= 0:
                consecutive_no_progress += 1
            else:
                consecutive_no_progress = 0

            if not missing_after:
                unit.uncovered_ranges = []
                unit.status = "uncertain" if (unit.uncertainties > 0 and unit.proposals == 0) else "done"
                job.updated_at = _now()
                persist_job(job)
                context.emit("plan", {"steps": job.plan_steps()})
                unit_finished = True
                continue

            # Segments remain uncovered: auto-relay with exact missing ranges, bounded by no-progress and relay caps.
            unit.relays += 1
            next_ranges = _contiguous_ranges(missing_after, context.workspace)
            unit.uncovered_ranges = next_ranges
            job.updated_at = _now()
            persist_job(job)

            relay_limit = 2 * unit.segment_count + MAX_RELAYS_PER_UNIT
            if result.stalled or consecutive_no_progress >= MAX_NO_PROGRESS_ROUNDS or unit.relays >= relay_limit:
                unit.status = "failed"
                unit.error = f"仍有 {len(missing_after)} 段未完成审校（{_format_ranges(next_ranges)}）"
                job.updated_at = _now()
                persist_job(job)
                context.emit("plan", {"steps": job.plan_steps()})
                unit_finished = True
                continue

            if result.hit_step_limit:
                relay_note = f"上一轮达到步数上限，后端已自动接棒（第 {unit.relays + 1} 轮），请继续处理上方列出的待审剩余区间。"
            else:
                relay_note = f"本单元尚有 {len(missing_after)} 段未通过工具实际审校，请针对上方待审剩余区间调用工具完成核查。"

    # Only direct scoped reviews can share a window. A planning turn owns the
    # single tool checkpoint. Budgeted runs retain their original dispatch bounds.
    active: dict[asyncio.Task, WorkUnit] = {}

    def can_share(unit: WorkUnit) -> bool:
        if (concurrency < 2 or not (job.delegated_request or job.issues)
                or job.budget_tokens or job.pending_turn or context.steering()
                or unit is resume_small or (job.samples is None and unit.segment_count <= 8)):
            return False
        pos = context.workspace.position
        return all(other.book_id == unit.book_id and pos.get(other.end_id, len(pos)) < pos.get(unit.start_id, -1)
                   for other in active.values())

    recheck_task: asyncio.Task | None = None
    rechecked = 0
    job_scope = _job_scope(job, context.workspace) - refused_ids if rechecks is not None else set()

    def recheck_halted() -> bool:
        return bool(new_sample_goal()) or job.status != "running" or context.should_stop() or pool.halted or _check_budget(job, get_tokens_used)

    def recheck_ready() -> bool:
        return (rechecks is not None and context.reviewer is not None and names_in_scope
                and not recheck_halted() and rechecks.waiting(job_scope) > 0)

    def pause_for(exc: LlmRequestError) -> None:
        pool.halted = True
        job.status = "paused"
        if quota_hint(exc):
            job.pause_reason = "quota_exhausted"
            job.recovery_hint = quota_hint(exc) + "已保留进度，可从未完成区间继续。"
        else:
            job.pause_reason = "auth_failed"
            job.recovery_hint = f"模型凭证或权限失效（{str(exc)[:160]}），修复配置后可从未完成区间继续。"
        job.updated_at = _now()
        persist_job(job)

    async def recheck() -> None:
        nonlocal rechecked
        context.refresh()
        ids = rechecks.take(context.workspace, job_scope)
        if not ids:
            return
        dispatched: dict[str, RecheckRequest] = {}

        def emit(kind: str, data: Mapping[str, object]) -> None:
            if kind == "doing":
                return  # Progress shows the job's own coverage only.
            if kind == "metric":
                data = {key.replace("review_", "recheck_", 1): value for key, value in data.items()}
            context.emit(kind, {**data, "recheck": True} if kind == "tool" else data)

        def dispatch(request: RecheckRequest, sent: Sequence[str]) -> None:
            for sid in sent:
                dispatched[sid] = request

        def settle(request: RecheckRequest, sent: Sequence[str], judged: Sequence[str], usage: TokenUsage) -> None:
            # Judge against the decisions as they are now; one changed during the request keeps the paragraph queued.
            context.refresh()
            rechecks.settle(context.workspace, request, sent, judged, usage)

        hooks = RecheckHooks(request=lambda group: rechecks.request(context.workspace, group), settle=settle, dispatch=dispatch)
        recheck_context = TurnContext(
            client=context.client, model=context.model, workspace=context.workspace, emit=emit, save=save_and_pause,
            should_stop=lambda: bool(new_sample_goal()) or context.should_stop(),
            reviewer=context.reviewer, refresh=context.refresh,
            steering=context.steering, steering_seen=context.steering_seen, instructions=context.instructions,
            identity=context.identity, context_window=context.context_window,
            save_uncertainties=context.save_uncertainties, review_scope=set(ids), recheck=hooks,
            review_pool=pool, refused=refused_ids, budget_exhausted=lambda: _check_budget(job, get_tokens_used), emit_step_limit=False,
        )
        for start in range(0, len(ids), MAX_BATCH_REVIEW):
            chunk = ids[start:start + MAX_BATCH_REVIEW]
            if recheck_halted():
                break
            dispatched.clear()
            rechecked += 1
            steering, cancelled = context.steering(), False
            try:
                await run_recheck(recheck_context, chunk, f"{job.id}-recheck-{rechecked}")
            except LlmRequestError as exc:
                if quota_hint(exc) or auth_error(exc):
                    pause_for(exc)
                else:
                    # A failed recheck never fails the job; the paragraphs get one more attempt later.
                    context.emit("warning", {"message": f"专项回查未完成：{str(exc)[:200]}"})
            except asyncio.CancelledError:
                cancelled = True
                raise
            except Exception as exc:
                logging.getLogger(__name__).exception("name recheck failed")
                context.emit("warning", {"message": f"专项回查未完成：{str(exc)[:200]}"})
            finally:
                # Judgments were saved per request. A pause, budget stop, cancel or new instruction is not a
                # failed attempt.
                if not (cancelled or recheck_halted() or context.steering() != steering):
                    try:
                        context.refresh()
                        rechecks.give_up(context.workspace, {
                            sid: request.sent[sid] for sid, request in dispatched.items()
                            if request.current(context.workspace, sid)
                        })
                        if not dispatched:
                            # No request at all (e.g. a local failure before dispatch). Leave the queue for resume.
                            job_scope.difference_update(chunk)
                    except Exception:
                        logging.getLogger(__name__).exception("saving recheck results failed")

    async def investigate(expansion: bool = False) -> dict[str, dict[str, set[str]]] | None:
        selected = {}
        consult = context.reviewer.consult if context.reviewer else None
        if not consult or not context.save_uncertainties or job.ranges or not (expansion or names_in_scope and job.issues):
            return selected

        def count(usage: TokenUsage) -> None:
            context.emit("usage", {**TurnUsage(usage.input_tokens, usage.output_tokens, usage.cached_input_tokens).to_dict(),
                                   "phase": "investigation"})

        workspace = context.workspace
        context.refresh()

        async def investigate_book(book: str) -> bool:
            if book not in workspace.books or not workspace.is_editable_book(book):
                return True
            info = workspace.books[book]
            sample = job.samples[book] if expansion else None
            if not sample:
                names = {}
                for term, form in info.draft_names:
                    if term and form:
                        names.setdefault(term, set()).add(form)
                clues = [(term, "", forms) for term, forms in names.items()
                         if len(forms) > 1 and not workspace.confirmed_name(book, term)]
            if not ((sample.clues or sample.extraction) if sample else clues):
                return True
            hidden = set(job.refused + job.context_unavailable).union(isolated)
            rows = [r for r in workspace.book_segments(book) if r.segment_id not in hidden]
            scheduled = {sid for u in job.units if u.book_id == book for sid in u.selected}

            choices = selected.setdefault(book, {})
            index = SampleIndex(rows)

            def preferences() -> dict:
                current = workspace.books[book]
                return {"goal": review_goal, "focus": job.focus, "instructions": context.instructions,
                        "identity": context.identity, "issues": job.issues,
                        "updates": tuple(context.steering()), "relations": current.core_relations,
                        "decisions": list(decision_lines(workspace.decisions, current.work))}

            base = preferences()
            version = workspace.segments

            async def ask(batch: list, phase: str, request_id: str):
                if context.should_stop() or pool.halted:
                    return None
                if _check_budget(job, get_tokens_used):
                    pool.halted = True
                    job.status, job.pause_reason = "paused", "budget_exceeded"
                    job.recovery_hint = f"已达到设定的 Token 预算（{job.budget_tokens:,}），提高预算后可继续取证。"
                    persist_job(job)
                    return None
                token = request_guard.set(RequestGuard(before_send, lambda status: record_error(status, None)))
                try:
                    answers = inquiry.decisions(await consult({"instructions": base, "phase": phase, "cases": batch}, count, request_id))
                except LlmRequestError as exc:
                    if quota_hint(exc) or auth_error(exc):
                        pause_for(exc)
                        return None
                    if pool.halted:
                        return None
                    context.emit("warning", {"message": "取证请求未完成，相关线索未作定论。"})
                    answers = {}
                finally:
                    request_guard.reset(token)
                context.refresh()
                if new_sample_goal() or workspace.segments is not version or preferences() != base:
                    return None
                return answers

            async def dispatch(cases, phase, settle):
                # Await one phase before deriving the next. Workers only share an iterator;
                # a completed chunk is validated and checkpointed without yielding.
                chunks = list(inquiry.chunks(cases))
                remaining = iter(chunks)
                stopped = False

                async def worker():
                    nonlocal stopped
                    for chunk in remaining:
                        async with pool.gate:
                            context.refresh()
                            if (stopped or pool.halted or context.should_stop() or new_sample_goal()
                                    or workspace.segments is not version or preferences() != base):
                                stopped = True
                                return
                            request_id = uuid.uuid4().hex[:12]
                            answers = await ask(chunk, phase, request_id)
                            if answers is None:
                                stopped = True
                                return
                            settle(chunk, answers, request_id)
                            persist_job(job)
                            if waiting_for_terms():
                                stopped = True
                                return

                workers = [asyncio.create_task(worker()) for _ in range(min(concurrency, len(chunks)))]
                try:
                    await asyncio.gather(*workers)
                finally:
                    for task in workers:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                return not stopped

            if sample and sample.extraction:
                # The locator quoted to apply an edit may be a whole sentence. Ask for the
                # semantic search pair separately instead of searching for that sentence.
                queue = []
                for key, item in list(sample.extraction.items()):
                    live = workspace.get(item["id"])
                    if (not live or live.book != book or live.segment_id in hidden or not paired(live)
                            or inquiry.digest(live.src) != item["source_hash"] or live.dst not in (item["before"], item["after"])):
                        del sample.extraction[key]
                        continue
                    queue.append({**item, "src": live.src})

                def extract(chunk, answers, _request_id):
                    for item in chunk:
                        key = item["key"]
                        answer = answers.get(key, {})
                        hint = trace(answer.get("trace"), item["src"], item["before"], item["after"])
                        if hint:
                            sample.add_trace(hint)
                        elif answer.get("action") != "resolve":
                            context.emit("warning", {"message": f"{item['id']} 未取得可验证的检索词，保留原建议。"})
                        del sample.extraction[key]

                if not await dispatch(queue, "extract", extract):
                    return False
            pending = {}
            leads = {}

            def select(case, ids, audit):
                for sid in ids:
                    keys = choices.setdefault(sid, set())
                    keys.update(filter(None, (case.old, case.term)))
                    for old, question in audit.get("leads", {}).get(sid, []):
                        if old:
                            keys.add(old)
                        leads.setdefault(sid, set()).add(question)
                    if purpose := case.payload.get("purpose"):
                        leads.setdefault(sid, set()).add(purpose)

            if sample:
                confirmed = {term: workspace.confirmed_name(book, term) for _, term in sample.clues}
                cases = sample.candidates(rows, scheduled, confirmed)
            else:
                cases = [case for term, old, forms in clues
                         if (case := inquiry.probe(rows, term, old, forms, scheduled))]
            plans, clarifications = [], []
            for case in cases:
                stamp = inquiry.digest([book, info.content_hash, info.pair_with, base, case.fingerprint])
                if stamp in job.investigations:
                    eligible = {r.segment_id for group in case.groups.values() for r in group}
                    select(case, eligible.intersection(job.investigations[stamp]), job.investigation_log.get(stamp, {}))
                else:
                    pending[case.key] = case, stamp
                    saved = job.investigation_log.get(stamp, {}).get("pending_plan")
                    if saved and (query := case.clarification(saved)):
                        clarifications.append(query)
                    else:
                        plans.append(case.payload)

            def plan(chunk, answers, request_id):
                for item in chunk:
                    case, stamp = pending[item["key"]]
                    answer = answers.get(case.key, {})
                    previous = job.investigation_log.get(stamp, {})
                    if "pending_plan" in previous:
                        answer = case.reconcile(previous["pending_plan"], item, answer)
                    elif sample and (query := case.clarification(answer)):
                        # Preserve the paid plan across pauses. No coverage or
                        # selected targets are granted until it has settled.
                        # Only settled decisions carry "request" for the history inspector.
                        job.investigation_log[stamp] = {"plan_request": request_id, "pending_plan": answer}
                        clarifications.append(query)
                        continue
                    ids, audit = case.settle(answer)
                    if "pending_plan" in previous:
                        audit["plan_request"] = previous["plan_request"]
                    if audit["action"] == "defer":
                        question = case.question(answer, index, confirmed=workspace.confirmed_name(book, case.term))
                        context.save_uncertainties([question])
                        if question.consistency:
                            audit["action"] = "ask_user"
                    job.investigation_log[stamp] = {**audit, "book": book, "key": case.key, "request": request_id}
                    job.investigations[stamp] = sorted(ids)
                    select(case, ids, audit)

            if not await dispatch(plans, "plan", plan):
                return False
            if clarifications and not await dispatch(clarifications, "clarify", plan):
                return False
            if sample:
                sample.leads.update({sid: sorted(questions) for sid, questions in leads.items()})
            return True

        for book in sorted(target_ids):
            if not await investigate_book(book):
                return None
        return selected

    if waiting_for_terms():
        return job
    guard = request_guard.set(RequestGuard(before_send, lambda status: record_error(status, None)))
    try:
        await survey_cast()
    finally:
        request_guard.reset(guard)
    await investigate()
    if pool.halted or waiting_for_terms():
        return job

    try:
        while job.status == "running":
            if new_sample_goal() and not context.should_stop():
                # Stop admitting work, but do not discard receipts from calls already paid for.
                if active or recheck_task:
                    await asyncio.gather(*active, *([recheck_task] if recheck_task else []))
                    active.clear()
                    recheck_task = None
                    continue
                context.refresh()
                _replan_sample(job, context.workspace, context.sample_goal())
                total_segments = sum(u.segment_count for u in job.units)
                review_goal = sampling.sample_request(job.goal)[1]
                job_scope = _job_scope(job, context.workspace) - refused_ids if rechecks is not None else set()
                job.updated_at = _now()
                persist_job(job)
                context.emit("plan", {"steps": job.plan_steps()})
                continue
            if recheck_task is None and recheck_ready():
                recheck_task = asyncio.create_task(guarded())
            unit = job.next_pending()
            if unit is not None and not context.should_stop() and not pool.halted:
                if len(active) < MAX_PARALLEL_UNITS and can_share(unit):
                    unit.status = "running"
                    active[asyncio.create_task(guarded(unit, True))] = unit
                    continue
                if not active:
                    await guarded(unit)
                    continue
            waiting = {*active, *([recheck_task] if recheck_task else [])}
            if not waiting:
                if job.samples and not context.should_stop() and not pool.halted and job.next_pending() is None:
                    context.refresh()
                    selected = await investigate(expansion=True)
                    if selected is None or new_sample_goal() or pool.halted or context.should_stop():
                        continue
                    added = _expand_sample(job, context.workspace, selected)
                    if added:
                        job_scope.update(added)
                        total_segments += len(added)
                        persist_job(job)
                        context.emit("plan", {"steps": job.plan_steps()})
                        continue
                break
            finished, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                if task is recheck_task:
                    recheck_task = None
                else:
                    del active[task]
                task.result()
        # A pause stops dispatch. Keep successful replies that are already in flight.
        if active or recheck_task:
            await asyncio.gather(*active, *([recheck_task] if recheck_task else []))
            recheck_task = None
    finally:
        running = [*active, *([recheck_task] if recheck_task else [])]
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)

    if context.should_stop() or job.status == "paused":
        for unit in job.units:
            if unit.status == "running":
                unit.status = "pending"
        if job.status != "paused":
            job.status = "paused"
            job.pause_reason = "user_paused"
            job.recovery_hint = "任务已暂停，已生成的结果可立即审阅，或随时从检查点继续。"
        job.updated_at = _now()
        persist_job(job)
        context.emit("plan", {"steps": job.plan_steps()})
        return job

    # Reviewers record names as they read, so spellings can only be compared book-wide once they are done.
    await investigate()
    if pool.halted and job.pause_reason != "term_confirmation":
        return job
    if job.pause_reason == "term_confirmation":
        # At completion there is no further dispatch to pause.
        job.pause_reason = job.recovery_hint = ""
    counts = job.counts()
    job.status = "partial" if counts["failed"] > 0 else "completed"
    job.updated_at = _now()
    persist_job(job)
    context.emit("plan", {"steps": job.plan_steps()})
    pending_prop, open_unc = pending_counts() if pending_counts is not None else (0, 0)
    failed_ranges = []
    for unit in job.units:
        if unit.status != "failed":
            continue
        ids = _unit_segment_ids(unit, context.workspace)
        missing = _uncovered_ids(job, unit, ids)
        failed_ranges.append({
            "unit_id": unit.id,
            "label": unit.label(),
            "start_id": unit.start_id,
            "end_id": unit.end_id,
            "error": unit.error,
            "uncovered_ranges": _contiguous_ranges(missing, context.workspace) if ids else unit.uncovered_ranges,
            "remaining_count": len(missing) if ids else None,
        })
    context.emit(
        "job_summary",
        {
            "job_id": job.id,
            "status": job.status,
            "rounds": job.rounds,
            "metrics": dict(job.metrics),
            "done": counts["done"],
            "failed": counts["failed"],
            "total": counts["total"],
            "pending_proposals": pending_prop,
            "open_uncertainties": open_unc,
            "coverage": job.coverage.summary(context.workspace),
            **job.sampling_report(),
            "failed_ranges": failed_ranges,
        },
    )
    return job


async def _interruptible_sleep(seconds: float, should_stop: Callable[[], bool]) -> None:
    remaining = max(0.0, seconds)
    while remaining > 0 and not should_stop():
        step = min(0.1, remaining)
        await asyncio.sleep(step)
        remaining -= step


__all__ = [
    "CoverageLedger",
    "JobState",
    "MAX_NO_PROGRESS_ROUNDS",
    "MAX_RELAYS_PER_UNIT",
    "MAX_UNIT_RETRIES",
    "MAX_UNIT_SEGMENTS",
    "WorkUnit",
    "build_job",
    "run_job",
]
