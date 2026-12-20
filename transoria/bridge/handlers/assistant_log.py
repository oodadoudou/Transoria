"""Session-local request history. Only the local inspector reads blocked passage snapshots."""

from __future__ import annotations

import json
import re
import sys
import threading
import uuid
from collections.abc import Mapping, Sequence
from pathlib import Path

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.app import _read_app_version
from transoria.bridge.handlers.assistant_store import (
    JOB_FILE,
    REVIEW_LOG_FILE,
    Session,
    now,
)
from transoria.runtime.request_log import request_log_scope
from transoria.workflows.assistant.workspace import Segment, Workspace
from transoria.workflows.translation.review import ReviewRejection

_REQUESTS = "request-events.jsonl"
_PASSAGES = "blocked-passages.jsonl"
_LOCK = threading.Lock()
_PAGE = 50
# No provider error strings, responses, prompts, tool arguments, keys, file names or URLs.
_FIELDS = {
    "request_id", "timestamp", "status", "model_id", "provider_format", "provider_attempt", "duration_seconds",
    "http_status", "input_tokens", "output_tokens", "cached_input_tokens", "response_chars", "usage_estimated",
}
_REVIEW = {
    "targets", "context", "reason", "parent", "job", "reviewed", "unresolved", "more_context",
    "cast_evidence", "note_evidence",
    "suggestions", "rejected", "questions", "format", "code", "reasoning_tokens", "block", "checks",
}


def _append(session: Session, filename: str, data: dict) -> None:
    try:
        line = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
        with _LOCK, (session.directory / filename).open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        # Diagnostics must not interrupt a request, especially on storage failures.
        pass


class SessionLog:
    def __init__(self, session: Session, kind: str, review: str = "", *, stage: str = "") -> None:
        self.session = session
        self.kind = kind
        self.review = review
        self.stage = stage
        self.live = session.live_requests if kind != "discussion" else None

    def append_request_event(self, task_id: str, event: Mapping[str, object]) -> None:
        if event.get("status") == "running" and event.get("phase") != "sent":
            return
        if self.live is not None and event.get("request_id"):
            with self.session.lock:
                self.live.observe(str(event["request_id"]), str(event.get("status")), self.stage)
        row = {key: event[key] for key in _FIELDS if key in event}
        if match := re.match(r"^\[(llm\.[a-z_]+)\]", str(event.get("error", ""))):
            row["code"] = match[1]
        _append(self.session, _REQUESTS, {**row, "kind": self.kind, "review": self.review})

    def scope(self):
        return request_log_scope(self, task_id=self.session.id, subtask_id=self.kind, subtask_attempt=1)


def record_storage_error(session: Session, exc: OSError) -> None:
    cause = exc.__cause__ or exc
    _append(session, _REQUESTS, {
        "request_id": uuid.uuid4().hex, "timestamp": now(), "kind": "storage", "status": "failed",
        "errno": getattr(cause, "errno", None), "winerror": getattr(cause, "winerror", None),
    })


def record_passages(session: Session, request: str, segments: Sequence[Segment],
                    checks: Sequence[ReviewRejection] = ()) -> None:
    by_id = {s.segment_id: s for s in segments}
    details = []
    for rejected in checks:
        edit = rejected.suggestion
        seg = by_id.get(edit.segment_id)
        details.append({"segment_id": edit.segment_id, "src": seg.src if seg else "", "dst": edit.original_dst,
                        "suggested": edit.suggested_dst, "reason": edit.reason, "failed": list(rejected.failed),
                        "term": rejected.dropped_term})
    if not checks:
        details = [{"segment_id": s.segment_id, "src": s.src, "dst": s.dst} for s in segments]
    _append(session, _PASSAGES, {"id": request, "details": details})


def record_checks(session: Session, workspace: Workspace, checks: Sequence[ReviewRejection]) -> None:
    if not checks:
        return
    key = uuid.uuid4().hex
    record_passages(session, key, [seg for r in checks if (seg := workspace.get(r.segment_id))], checks)
    _append(session, _REQUESTS, {"request_id": key, "timestamp": now(), "kind": "tool", "status": "completed",
                                "targets": [r.segment_id for r in checks], "rejected": len(checks),
                                "checks": [tag for r in checks for tag in r.failed]})


def _records(path: Path):
    # A writer can be appending the last line. Do not lock out the worker for a long history.
    try:
        with path.open("rb") as stream:
            for line in stream:
                try:
                    row = json.loads(line)
                except (ValueError, UnicodeError):
                    continue
                if isinstance(row, dict):
                    yield row
    except FileNotFoundError:
        return


def _history(session: Session) -> list[dict]:
    reviews: dict[str, dict] = {}
    for event in _records(session.directory / REVIEW_LOG_FILE):
        key = event.get("id")
        if not isinstance(key, str):
            continue
        row = reviews.setdefault(key, {"request_id": key, "kind": "review", "timestamp": event.get("at")})
        row.update({k: event[k] for k in _REVIEW if k in event})
        row["status"] = {"done": "completed", "failed": "failed"}.get(event.get("event"), "running")
        if "seconds" in event:
            row.update(duration_seconds=event["seconds"], input_tokens=event.get("input_tokens"),
                       output_tokens=event.get("output_tokens"), cached_input_tokens=event.get("cached_input_tokens"))

    requests: dict[str, dict] = {}
    last: dict[str, str] = {}
    for event in _records(session.directory / _REQUESTS):
        key = event.get("request_id")
        if not isinstance(key, str):
            continue
        row = requests.setdefault(key, {})
        stamp = row.get("timestamp") or event.get("timestamp")
        row.update({k: v for k, v in event.items() if k in _FIELDS or k in _REVIEW
                    or k in {"review", "kind", "errno", "winerror"}})
        row["timestamp"] = stamp
        review = event.get("review")
        if isinstance(review, str) and review:
            last[review] = key
    # Match the logical receipt only to the last actual attempt, never charge it twice.
    for key, row in requests.items():
        review = row.get("review")
        if not isinstance(review, str) or review not in reviews:
            continue
        receipt = reviews[review]
        for field in ("job", "reason", "parent", "targets", "context"):
            if field in receipt:
                row[field] = receipt[field]
        # A survey covers independent parallel requests. Its aggregate error
        # cannot be attributed to whichever request happened to be sent last.
        if last[review] == key and receipt.get("reason") != "cast":
            row.update({k: v for k, v in receipt.items() if k in _REVIEW})
            if receipt["status"] == "failed":
                row["status"] = "failed"
    rows = [*requests.values(), *(row for key, row in reviews.items() if key not in last)]
    with session.lock:
        active = session.running or bool(session.discussions)
    for row in rows:
        if row.get("status") == "running" and not active:
            row["status"] = "unknown"
        if row.get("code") == "llm.content_filter" and not row.get("block"):
            row["block"] = "request"
    rows.reverse()
    return sorted(rows, key=lambda row: str(row.get("timestamp") or ""), reverse=True)


# Only internal identifiers, fixed classifications and counters leave the device.
_EXPORT_PATTERNS = {
    "timestamp": r"[0-9T:Z.+-]+", "request_id": r"(?:chat|job|review|discussion|compact):[0-9:]+[a-f0-9]{8}|[a-f0-9]{1,32}",
    "review": r"[a-f0-9]{12}", "job": r"[a-f0-9]{12}", "parent": r"[a-f0-9]{12}",
    "kind": r"chat|job|review|discussion|compact|tool|storage",
    "status": r"running|completed|failed|cancelled|unknown",
    "block": r"single|batch|context|request", "code": r"llm\.[a-z_]+|[A-Za-z]+Error",
    "reason": r"filter_split|length_split|format|single_retry|context|evidence|investigation|trace|cast|sample|sample_check",
    "provider_format": r"[a-z0-9_-]+", "format": r"[a-z_]+",
}


def _diagnostic(row: dict) -> dict:
    result = {}
    for key, value in row.items():
        if (isinstance(value, (float, int)) and key != "model_id"
                or isinstance(value, str) and key in _EXPORT_PATTERNS and re.fullmatch(_EXPORT_PATTERNS[key], value)):
            result[key] = value
        elif isinstance(value, list) and key in {"targets", "context", "reviewed", "unresolved", "more_context", "checks"}:
            pattern = r"[a-z_]+" if key == "checks" else r"[0-9/:.-]+"
            result[key] = [item for item in value if isinstance(item, str) and re.fullmatch(pattern, item)]
    return result


def request_log(session: Session, payload: Mapping[str, object]) -> dict:
    rows = _history(session)
    if "directory" in payload:
        folder = Path(str(payload["directory"]))
        if not folder.is_absolute() or not folder.is_dir():
            raise BridgeError.invalid_argument("请选择导出文件夹。")
        path = folder / f"Transoria-{session.id}-{uuid.uuid4().hex[:8]}.json"
        with path.open("x", encoding="utf-8") as stream:
            json.dump({"version": _read_app_version(), "platform": sys.platform, "session": session.id,
                       "events": [_diagnostic(row) for row in rows]}, stream, ensure_ascii=False, indent=2)
        return {"path": str(path)}
    filters = {"all": rows, "blocked": [row for row in rows if row.get("block")],
               "checks": [row for row in rows if row.get("rejected")],
               "failed": [row for row in rows if row.get("status") == "failed"]}
    mode = str(payload.get("filter", "all"))
    offset = payload.get("offset", 0)
    if mode not in filters or type(offset) is not int or offset < 0:
        raise BridgeError.invalid_argument("Invalid request log filter or offset.")
    page = filters[mode][offset:offset + _PAGE]
    # Private rationale stays on this device. Never serialize it in a diagnostic export.
    if any(row.get("reason") == "investigation" for row in page):
        try:
            job = json.loads((session.directory / JOB_FILE).read_text(encoding="utf-8"))
        except (ValueError, OSError):
            job = {}
        for row in page:
            if row.get("reason") == "investigation" and row.get("job") == job.get("id"):
                row["investigations"] = [
                    {**record, "selected_ids": job.get("investigations", {}).get(stamp, [])}
                    for stamp, record in job.get("investigation_log", {}).items()
                    if record.get("request") == (row.get("review") or row["request_id"])
                ]
    selected = {row.get("review") or row["request_id"]: row for row in page if row.get("block") or row.get("rejected")}
    if selected:
        for record in _records(session.directory / _PASSAGES):
            if record.get("id") in selected:
                selected[record["id"]]["details"] = record.get("details", [])
    return {"rows": page, "counts": {key: len(value) for key, value in filters.items()}, "size": _PAGE}
