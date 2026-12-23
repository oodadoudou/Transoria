"""On-disk state of assistant sessions: the chat, its proposals and the log of applied changes."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import threading
import time
import zipfile
from collections.abc import Mapping, Sequence
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from transoria.bridge.errors import BridgeError
from transoria.llm.tools import ChatMessage
from transoria.workflows.translation.review import duplicates_translated_sentence
from transoria.workflows.translation.review_evidence import CharacterFact, character_facts, contradicted
from transoria.workflows.assistant.align import VALID_ROLES, suggest_workspace_roles
from transoria.workflows.assistant.books import matches_paired_copy, matches_previous_edition
from transoria.workflows.assistant.discussion import RequestSlots
from transoria.workflows.assistant.holds import card_olds, group_legacy_questions
from transoria.workflows.assistant.job import CoverageLedger, JobState
from transoria.workflows.assistant.sampling import same_sample_request
from transoria.workflows.assistant.relations import is_other_identity, pending_cast, relation_rows
from transoria.workflows.assistant.workspace import Workspace
from transoria.workflows.assistant.storage import StorageError, read_json as _read_json, write_json as _write_json
from transoria.workflows.assistant.tools import generic_uncertainty_reason
from transoria.workflows.assistant.session import TurnUsage, failed_identity_check, message_from_dict, message_to_dict

SESSION_FILE = "session.json"
META_FILE = "meta.json"
PROPOSALS_FILE = "proposals.json"
CHANGES_FILE = "changes.json"
JOB_FILE = "job.json"
TEXT_REVISIONS_FILE = "text-revisions.json"
UNCERTAINTIES_FILE = "uncertainties.json"
RECHECKS_FILE = "rechecks.json"
# One line when a review request is sent and one when it ends, without paragraph text.
REVIEW_LOG_FILE = "review-requests.jsonl"
_REVIEW_LOG_LOCK = threading.Lock()
BLOBS_DIRNAME = "blobs"
_SESSION_ID = re.compile(r"[0-9a-f]{12}")
_ABANDONED_SECONDS = 3600


def _legacy_alignment_end(item: Mapping[str, object]) -> str:
    if item.get("reason") != "目标版与双语对照版存在章节切分或拆合段差异，自动对齐置信度不足":
        return ""
    match = re.fullmatch(r"未对齐范围：(.*?)\.\.(.*?)（(\d+) 段）", str(item.get("missing_evidence", "")))
    if not match:
        return ""
    start, end, count = match.groups()
    if start != item.get("segment_id"):
        return ""
    question = (
        "双语对照段落无法可靠匹配，需要人工确认原文对应关系" if count == "1"
        else f"双语对照区间 {start} 到 {end}（共 {count} 段）无法可靠匹配，需要人工确认对应关系"
    )
    return end if question == item.get("question") else ""


def _bulk_choice(item: Mapping[str, object]) -> str:
    if item.get("status") != "open" or item.get("hold") or item.get("alignment_end_id"):
        return ""
    if item.get("term") and "未确认的译名" in str(item.get("question") or ""):
        return ""
    if failed_identity_check(str(item.get("missing_evidence") or "")):
        return ""
    options = {text for text in item.get("replacements") or ()
               if isinstance(text, str) and text.strip() and text != item.get("dst")}
    if len(options) != 1:
        return ""
    choice = options.pop()
    candidates = item.get("candidates") or []
    if item.get("term"):
        # A single local edit is not consent to decide the name for other passages.
        if len(candidates) != 1 or not candidates[0] or choice.count(candidates[0]) <= item["dst"].count(candidates[0]):
            return ""
        return choice
    for candidate in candidates:
        if candidate == choice or candidate == item.get("dst"):
            continue
        parts = re.split(r"\s*(?:→|->)\s*", str(candidate))
        if (len(parts) != 2 or not parts[0]
                or str(item.get("dst") or "").replace(parts[0], parts[1], 1) != choice):
            return ""
    return choice


def recorded_genders(source: Mapping[str, object]) -> dict[CharacterFact, str]:
    """Each gender on record for a book, with the quote it rests on when the user has not confirmed it."""
    facts = {fact: "" for fact in character_facts(relation_rows(source.get("core_relations")))}
    for row in pending_cast(source):
        facts.update({fact: row["quote"] for fact in character_facts([row])})
    return facts


def gender_conflict(facts: Mapping[CharacterFact, str], entry: Mapping[str, object]) -> list[str]:
    before, after, src, reason, who = (str(entry.get(key) or "") for key in
                                       ("original_dst", "suggested_dst", "src", "reason", "who"))
    return [" · ".join(filter(None, (fact.names[0], fact.evidence, facts[fact])))
            for fact in contradicted(tuple(facts), before, after, src, reason, who)]


def visible_uncertainties(items: Sequence[dict[str, object]]) -> list[dict[str, object]]:
    model_items = []
    alignment_items = []
    for item in items:
        end = item.get("alignment_end_id")
        if "origin" not in item:
            end = _legacy_alignment_end(item)
            if end:
                item = {**item, "reason": "扫描时未找到能可靠对应的参考段落。", "missing_evidence": ""}
        if not end:
            if item.get("status") == "open" and not item.get("hold") and not item.get("consistency") and (
                item.get("confidence") == "low" or generic_uncertainty_reason(str(item.get("reason") or ""))
            ):
                continue
            olds = sorted(card_olds(item)) if item.get("status") == "open" and item.get("term") else []
            model_items.append({**{k: v for k, v in item.items() if k not in {"held", "bulk_dst", "resolved_by", "places", "claim"}}, "origin": "model",
                                **({"bulk_dst": choice} if (choice := _bulk_choice(item)) else {}),
                                **({"missing_evidence": f"{item['missing_evidence']}另有 {len(places)} 处，保留时一并保留。"}
                                   if (places := item.get("places")) else {}),
                                **({"olds": olds} if olds else {})})
            continue
        if item.get("status") == "open":
            continue
        alignment_items.append({**item, "origin": "alignment", "alignment_end_id": end})
    return model_items + alignment_items


def _alive_elsewhere(pid: object) -> bool:
    if not isinstance(pid, int) or pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        # Signal 0 is CTRL_C_EVENT on Windows; ask for a handle instead.
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(handle)
        return code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class LiveRequests:
    """Physical requests for the current foreground run, guarded by the session lock."""

    active: dict[str, tuple[float, str]] = field(default_factory=dict)
    sent: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0

    def observe(self, key: str, status: str, stage: str) -> None:
        if status == "running":
            if key not in self.active:
                self.active[key] = (time.monotonic(), stage)
                self.sent += 1
        elif self.active.pop(key, None) is not None:
            if status == "completed":
                self.completed += 1
            elif status == "cancelled":
                self.cancelled += 1
            else:
                self.failed += 1

    def snapshot(self) -> dict:
        if not self.sent:
            return {}
        oldest = next(iter(self.active.values()), None)
        return {"requests": {
            "sent": self.sent, "completed": self.completed, "failed": self.failed,
            "cancelled": self.cancelled, "active": len(self.active),
            "oldest_seconds": int(time.monotonic() - oldest[0]) if oldest else 0,
            "stages": list(dict.fromkeys(stage for _, stage in self.active.values() if stage)),
        }}


@dataclass
class Session:
    id: str
    directory: Path
    title: str
    created_at: str
    updated_at: str
    sources: list[dict[str, object]] = field(default_factory=list)
    review_notes: dict[str, list[dict]] = field(default_factory=dict)
    next_source: int = 1
    events: list[dict[str, object]] = field(default_factory=list)
    history: list[ChatMessage] = field(default_factory=list)
    usage: TurnUsage = field(default_factory=TurnUsage)
    context_tokens: int = 0
    context_window: int = 0
    identity: str = ""
    backup: bool | None = None
    backed_up: list[str] = field(default_factory=list)
    running: bool = False
    activity: dict[str, object] = field(default_factory=dict)
    command_lock: threading.RLock = field(default_factory=threading.RLock)
    doing: dict[str, object] = field(default_factory=dict)
    live_requests: LiveRequests = field(default_factory=LiveRequests)
    stop: threading.Event = field(default_factory=threading.Event)
    loop: asyncio.AbstractEventLoop | None = None
    task: "asyncio.Task[None] | None" = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    persist_lock: threading.Lock = field(default_factory=threading.Lock)
    # Proposals and changes are written by the agent thread and by the user's actions.
    # Direct discussion approval uses the same save and accept gates in one critical section.
    store_lock: threading.RLock = field(default_factory=threading.RLock)
    # A worker may have settled receipts that Windows has not let us publish yet.
    # Kept under store_lock until a successful save, never recovered from an arbitrary .tmp.
    unsaved_job: JobState | None = None
    edit_revision: int = 0
    discussion_lock: threading.RLock = field(default_factory=threading.RLock)
    discussions: dict[str, threading.Event] = field(default_factory=dict)
    slots: RequestSlots = field(default_factory=RequestSlots)
    recheck_lock: threading.Lock = field(default_factory=threading.Lock)
    # A name decision queued rechecks while a worker ran; the worker resumes its job once when it closes.
    recheck_due: bool = False
    # One-shot handoff while in-flight reviews drain. Never restart on session load.
    resume_terms_for: str = ""

    # Counts and term decisions for polling, keyed by the files they came from, under store_lock.
    review_state: tuple[object, tuple[int, int, list[dict[str, object]]]] | None = None

    # Published text changes since the active worker loaded its workspace, under store_lock.
    text_updates: list[tuple[str, str, str, dict[str, str]]] = field(default_factory=list)

    # The event log is the durable source. Keep a small immutable snapshot for tool boundaries.
    steering: tuple[tuple[int, str], ...] = ()
    steering_seen: int = 0
    sample_goal: str = ""

    def mark_steering_seen(self, seq: int) -> None:
        with self.lock:
            self.steering_seen = max(self.steering_seen, seq)

    def retain_chat_steering(self, pending: list[tuple[int, str]]) -> None:
        if not pending:
            return
        recorded = {msg.content for msg in self.history if msg.role == "user" and isinstance(msg.content, str)}
        for seq, text in pending:
            content = f"[用户补充 #{seq}]\n{text}"
            if content not in recorded:
                self.history.append(ChatMessage(role="user", content=content))
            self.steering_seen = max(self.steering_seen, seq)

    def bind_job(self, job_id: str) -> None:
        previous = self.activity.get("from_seq")
        for event in self.events:
            if previous and event.get("steer_for") == previous:
                event["steer_for"] = job_id
        self.activity = {"kind": "job", "job_id": job_id}
        updates = [e for e in self.events if e.get("steer_for") == job_id]
        self.sample_goal = next((e["sample_goal"] for e in reversed(updates) if e.get("sample_goal")), "")
        self.steering = tuple((int(e["seq"]), str(e["text"])) for e in updates if not e.get("sample_goal"))

    def summary(self) -> dict[str, object]:
        return {
            "session_id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "running": self.running,
            "sources": len(self.sources),
            "tokens": self.usage.input_tokens + self.usage.output_tokens,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "sources": [dict(source) for source in self.sources],
            "next_source": self.next_source,
            "review_notes": self.review_notes,
            "steering_seen": self.steering_seen,
            "usage": self.usage.to_dict(),
            "context_tokens": self.context_tokens,
            "context_window": self.context_window,
            "identity": self.identity,
            "backup": self.backup,
            "backed_up": list(self.backed_up),
            "events": list(self.events),
            "history": [message_to_dict(message) for message in self.history],
        }

    @classmethod
    def from_dict(cls, directory: Path, data: Mapping[str, object]) -> "Session":
        usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
        backup = data.get("backup")
        session = cls(
            id=str(data.get("id", directory.name)),
            directory=directory,
            title=str(data.get("title", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            sources=[dict(item) for item in data.get("sources") or [] if isinstance(item, Mapping)],
            review_notes=dict(data.get("review_notes") or {}),
            next_source=int(data.get("next_source") or 1),
            events=[dict(event) for event in data.get("events") or [] if isinstance(event, Mapping)],
            history=[message_from_dict(item) for item in data.get("history") or [] if isinstance(item, Mapping)],
            steering_seen=int(data.get("steering_seen") or 0),
            usage=TurnUsage(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
            ),
            context_tokens=int(data.get("context_tokens") or 0),
            context_window=int(data.get("context_window") or 0),
            identity=str(data.get("identity") or ""),
            backup=backup if isinstance(backup, bool) else None,
            backed_up=[str(item) for item in data.get("backed_up") or []],
        )
        for source in session.sources:
            if "relation_drafts" in source:
                source["relation_drafts"] = pending_cast(source)
        session.retain_chat_steering([(int(e["seq"]), str(e["text"])) for e in session.events
                                      if isinstance(e.get("steer_for"), int) and e["seq"] > session.steering_seen])
        return session

    def add_sources(self, records: Sequence[Mapping[str, object]]) -> int:
        """New records get an id; duplicate path/task or identical file content hash are skipped."""

        known = {(item.get("kind"), item.get("path"), item.get("task_id")) for item in self.sources}
        known_hashes = {
            str(item.get("content_hash"))
            for item in self.sources
            if item.get("content_hash") and item.get("kind") in {"epub", "txt", "xlsx"}
        }
        skipped_dups = 0
        for record in records:
            key = (record.get("kind"), record.get("path"), record.get("task_id"))
            digest = str(record.get("content_hash") or "")
            if key in known or (digest and record.get("kind") in {"epub", "txt", "xlsx"} and digest in known_hashes):
                skipped_dups += 1
                continue
            known.add(key)
            if digest and record.get("kind") in {"epub", "txt", "xlsx"}:
                known_hashes.add(digest)
            source = {**record, "id": str(self.next_source)}
            source.pop("relation_drafts", None)
            source.pop("cast_surveyed", None)
            self.sources.append(source)
            self.next_source += 1
        self.sources, _ambiguous = suggest_workspace_roles(self.sources)
        return skipped_dups

    def update_sources(self, raw_sources: Sequence[Mapping[str, object]]) -> int:
        """Reconciles source removals, role/pairing edits on existing sources, and newly added sources."""

        incoming_by_id = {str(item["id"]): item for item in raw_sources if item.get("id")}
        kept: list[dict[str, object]] = []
        for existing in self.sources:
            sid = str(existing.get("id") or "")
            if sid not in incoming_by_id:
                continue
            patch = incoming_by_id[sid]
            updated = dict(existing)
            for field_name in ("work", "volume", "pair_with", "label", "path", "content_hash", "folder", "reference_path", "core_relations"):
                if field_name in patch and patch[field_name] is not None:
                    updated[field_name] = patch[field_name]
            if patch.get("reference_path", False) is None:
                updated.pop("reference_path", None)
                updated.pop("pair_with", None)
            if "role" in patch and str(patch["role"]) in VALID_ROLES:
                if patch["role"] != existing.get("role"):
                    updated["role"] = str(patch["role"])
                    updated["role_confirmed"] = True
            if "role_confirmed" in patch and isinstance(patch["role_confirmed"], bool):
                updated["role_confirmed"] = patch["role_confirmed"]
            kept.append(updated)
        before = {item["id"]: (item.get("pair_with"), item.get("path"), item.get("role")) for item in self.sources}
        self.sources = kept
        fresh = [dict(item) for item in raw_sources if not item.get("id")]
        skipped = self.add_sources(fresh)
        for item in self.sources:
            if before.get(item["id"]) != (item.get("pair_with"), item.get("path"), item.get("role")):
                item.pop("relation_drafts", None)
                item.pop("cast_surveyed", None)
            elif item.get("relation_drafts"):
                item["relation_drafts"] = pending_cast(item)
        return skipped

    def source(self, source_id: str) -> dict[str, object]:
        for item in self.sources:
            if item.get("id") == source_id:
                return item
        raise BridgeError.not_found("source is no longer in the workspace.", details={"source": source_id})


def _source_signature(rows: Sequence[Mapping[str, object]]) -> list[tuple[str, ...]]:
    """Compare local paths, task identities and pairing roles, not per-session source IDs."""
    sources, _ = suggest_workspace_roles([dict(row, id=row.get("id") or str(i)) for i, row in enumerate(rows, 1)])
    keys = {str(r["id"]): str(r.get("path") or r.get("task_id") or "") for r in sources}
    fields = ("kind", "role", "work", "volume", "reference_path")
    return sorted(tuple(str(row.get(k) or "") for k in fields)
                  + (keys[str(row["id"])], keys.get(str(row.get("pair_with")), "")) for row in sources)


class SessionStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._live: dict[str, Session] = {}
        self._lock = threading.Lock()

    def directory(self, session_id: str) -> Path:
        if not session_id or not session_id.isalnum():
            raise BridgeError.invalid_argument("invalid session_id.", field="session_id")
        return self.root / session_id

    def create(self, session_id: str, title: str) -> Session:
        stamp = now()
        session = Session(id=session_id, directory=self.directory(session_id), title=title, created_at=stamp, updated_at=stamp)
        with self._lock:
            self._live[session_id] = session
        return session

    def load(self, session_id: str) -> Session:
        with self._lock:
            session = self._live.get(session_id)
            if session is not None:
                return session
            directory = self.directory(session_id)
            data = _read_json(directory / SESSION_FILE)
            if not data:
                raise BridgeError.not_found("session does not exist.", details={"session_id": session_id})
            session = Session.from_dict(directory, data)
            # This process now owns the session; a job left running belonged to a process that has ended.
            self.recover_job(session)
            self._live[session_id] = session
            return session

    def persist(self, session: Session) -> None:
        with session.persist_lock:
            with session.lock:
                data = session.to_dict()
                meta = {**session.summary(), "running": False}
            _write_json(session.directory / SESSION_FILE, data)
            _write_json(session.directory / META_FILE, meta)

    def summaries(self) -> list[dict[str, object]]:
        """Listing reads the small meta files; live sessions report their own state."""

        found: dict[str, dict[str, object]] = {}
        if self.root.exists():
            for path in self.root.iterdir():
                try:
                    meta = _read_json(path / META_FILE)
                except StorageError:
                    continue
                if meta:
                    found[path.name] = dict(meta)
        with self._lock:
            live = list(self._live.values())
        for session in live:
            with session.lock:
                found[session.id] = session.summary()
        return sorted(found.values(), key=lambda item: str(item.get("updated_at", "")), reverse=True)

    def find_checkpoint(
        self, summaries: Sequence[Mapping[str, object]], sources: Sequence[Mapping[str, object]], goal: str, *, deep: bool = False,
    ) -> dict[str, object] | None:
        """Offer the newest matching job. Never load a session or change its recovery state."""
        if not any(row.get("path") or row.get("task_id") for row in sources):
            return None
        signature = _source_signature(sources)
        for meta in summaries:
            sid = str(meta.get("session_id") or "")
            if not sid.isalnum() or meta.get("sources") != len(sources):
                continue
            directory = self.directory(sid)
            try:
                data = _read_json(directory / JOB_FILE)
            except StorageError:
                continue
            upgrade = deep and bool(data.get("samples")) and data.get("status") in {"completed", "partial", "paused"}
            if not data.get("id") or not upgrade and data.get("status") not in {"running", "paused", "partial"}:
                continue
            if (not upgrade and goal and goal not in (data.get("goal"), data.get("delegated_request"))
                    and not (data.get("samples") and same_sample_request(goal, str(data.get("goal") or "")))):
                continue
            try:
                rows = _read_json(directory / SESSION_FILE).get("sources")
            except StorageError:
                continue
            if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
                continue
            if _source_signature(rows) != signature:
                continue
            coverage = CoverageLedger.from_dict(data.get("coverage"))
            reviewed = {key for books in coverage.reviewed_by_check.values() for ids in books.values() for key in ids}
            if upgrade:
                for sample in data["samples"].values():
                    reviewed.difference_update(sample.get("focus", {}))
            return {"session_id": sid, "title": str(meta.get("title") or data.get("goal") or ""),
                    "reviewed": len(reviewed), "sampled": upgrade}
        return None

    def delete(self, session_id: str) -> None:
        directory = self.directory(session_id)
        listed_by = {META_FILE, SESSION_FILE}
        for path in directory.iterdir() if directory.is_dir() else ():
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            elif path.name not in listed_by:
                with suppress(OSError):
                    path.unlink()
        # A file still in use keeps the chat in the list, or nobody could ever delete the rest.
        if directory.is_dir() and any(path.name not in listed_by for path in directory.iterdir()):
            raise StorageError(f"Cannot delete {session_id}")
        with self._lock:
            self._live.pop(session_id, None)
        if directory.is_dir():
            shutil.rmtree(directory)

    def drop_abandoned(self) -> None:
        """Remains of chats that are in no list, because they were never saved or only deleted in part."""
        for path in self.root.iterdir() if self.root.is_dir() else ():
            with suppress(OSError):
                is_listed = any((path / name).exists() for name in (META_FILE, SESSION_FILE))
                is_old = time.time() - path.stat().st_mtime > _ABANDONED_SECONDS
                if _SESSION_ID.fullmatch(path.name) and path.is_dir() and not is_listed and is_old:
                    shutil.rmtree(path)

    @staticmethod
    def _stamp(path: Path) -> tuple[int, ...] | None:
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def review_state(self, session: Session) -> tuple[int, int, list[dict[str, object]]]:
        """Pending proposals, open questions and term decisions; the caller holds store_lock."""
        stamp = tuple(self._stamp(session.directory / name) for name in (PROPOSALS_FILE, UNCERTAINTIES_FILE))
        if session.review_state is None or session.review_state[0] != stamp:
            items, _ = self.read_proposals(session)
            questions, decisions = self.read_uncertainties(session)
            session.review_state = stamp, (
                sum(item.get("status") == "pending" for item in items),
                sum(item.get("status") == "open" for item in visible_uncertainties(questions)),
                decisions,
            )
        return session.review_state[1]

    def proposal_version(self, session: Session, book: str) -> tuple[object, ...]:
        """Inputs to read_proposals for one book, including live protection of aliases and core names."""
        stamp = self._stamp(session.directory / PROPOSALS_FILE)
        relations = [(source.get("core_relations"), source.get("relation_drafts"))
                     for source in session.sources if str(source["id"]) == book]
        return stamp, json.dumps(relations, ensure_ascii=False)

    def read_proposals(self, session: Session) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        data = _read_json(session.directory / PROPOSALS_FILE)
        items = [dict(item) for item in data.get("items") or [] if isinstance(item, Mapping)]
        rejected = [dict(item) for item in data.get("rejected") or [] if isinstance(item, Mapping)]
        # Apply the current gate to pending suggestions saved by earlier versions.
        items = [item for item in items if not (
            item.get("status") == "pending" and item.get("kind") == "text"
            and duplicates_translated_sentence(str(item.get("original_dst") or ""),
                                               str(item.get("suggested_dst") or ""), str(item.get("src") or ""))
        )]
        for item in items:
            if "conflict_dst" in item and item["conflict_dst"] == item.get("original_dst"):
                # Set against the very text it was made on, as earlier versions could leave it: an ordinary card.
                del item["conflict_dst"]
        # A newly confirmed name must also protect against older pending edits in "accept all".
        confirmed: dict[tuple[str, str], set[str]] = {}
        protected: dict[str, set[str]] = {}
        genders = {str(source["id"]): recorded_genders(source) for source in session.sources}
        for source in session.sources:
            settings, drafts = relation_rows(source.get("core_relations")), pending_cast(source)
            for row in [*settings, *drafts]:
                if is_other_identity(row):
                    protected.setdefault(str(source["id"]), set()).update(filter(None, (row["name"], row["translation"])))
            for row in settings:
                if row["translation"]:
                    confirmed.setdefault((str(source["id"]), row["name"]), set()).add(row["translation"])
        by_book: dict[str, list[tuple[str, str]]] = {}
        for (bid, name), forms in confirmed.items():
            by_book.setdefault(bid, []).extend((name, word) for word in forms)
        for item in items:
            item.pop("core_conflict", None)
            if item.get("status") != "pending" or item.get("kind") != "text":
                continue
            # A proposed normalization can remove an intentional identity even when term is missing.
            before, after = str(item.get("original_dst", "")), str(item.get("suggested_dst", ""))
            removed = {name for name in protected.get(str(item.get("source")), ()) if before.count(name) > after.count(name)}
            # A late reply may label a rename as a wording change, without a term field.
            removed.update(word for name, word in by_book.get(str(item.get("source")), ())
                           if (name in (item.get("src") or "") or not item.get("src"))
                           and len(word) >= 2 and before.count(word) > after.count(word))
            removed.update(gender_conflict(genders.get(str(item.get("source")), {}), item))
            if removed:
                item["core_conflict"] = " / ".join(sorted(removed))
            if not item.get("term_to"):
                continue
            forms = confirmed.get((str(item.get("source")), str(item.get("term"))))
            if forms and (item["term_to"] not in forms or any(before.count(form) > after.count(form) for form in forms)):
                item["core_conflict"] = " / ".join(sorted(forms))
        return items, rejected

    def write_proposals(
        self, session: Session, items: Sequence[Mapping[str, object]], rejected: Sequence[Mapping[str, object]]
    ) -> None:
        _write_json(
            session.directory / PROPOSALS_FILE,
            {"items": list(items), "rejected": list(rejected)},
        )

    def read_changes(self, session: Session) -> list[dict[str, object]]:
        data = _read_json(session.directory / CHANGES_FILE)
        return [dict(item) for item in data.get("changes") or [] if isinstance(item, Mapping)]

    def write_changes(self, session: Session, changes: Sequence[Mapping[str, object]]) -> None:
        session.edit_revision += 1
        _write_json(session.directory / CHANGES_FILE, {"changes": list(changes)})

    def record_text_revision(self, session: Session, source: str, before: str, after: str, ids: list[str]) -> None:
        # Keep these independent of job.json: a running worker still checkpoints its original workspace.
        path = session.directory / TEXT_REVISIONS_FILE
        revisions = dict(_read_json(path))
        revisions.setdefault(source, []).append({"before": before, "after": after, "ids": ids})
        _write_json(path, revisions)

    def _legacy_text_edits(self, session: Session, job: JobState, book: str) -> dict[str, tuple[str, str]]:
        reverse = {}
        for change in reversed(self.read_changes(session)):
            if change.get("source") != book or change.get("undone") or change.get("at", "") < job.created_at:
                continue
            if change.get("kind") != "text":
                return {}
            for item in reversed(change["items"]):
                if item.get("undone"):
                    continue
                sid = item["local_id"]
                latest, expected = reverse.get(sid, (item["after"], item["after"]))
                if expected != item["after"]:
                    return {}
                reverse[sid] = (latest, item["before"])
        return reverse

    def reconcile_text_revisions(self, session: Session, job: JobState, workspace: Workspace) -> None:
        revisions = _read_json(session.directory / TEXT_REVISIONS_FILE)
        for book, pinned in job.pinned_hashes.items():
            info = workspace.books.get(book)
            if not info or info.role != "target" or not info.content_hash:
                continue
            if pinned != info.content_hash:
                # A stale worker can save an older pin. Follow only consecutive known
                # versions, even if an undo or a failed publication forked the history.
                parents = {}
                for revision in revisions.get(book, []):
                    before, after = revision["before"], revision["after"]
                    if after != pinned and after not in parents and (before == pinned or before in parents):
                        parents[after] = revision
                edited = set()
                version = info.content_hash
                if version in parents:
                    while version != pinned:
                        revision = parents[version]
                        edited.update(revision["ids"])
                        version = revision["before"]
                else:
                    if not info.path:
                        continue
                    reverse = self._legacy_text_edits(session, job, book)
                    if not reverse:
                        continue
                    try:
                        ref = workspace.books.get(info.pair_with)
                        kept = ref and ref.role == "bilingual_ref" and ref.path and job.pinned_hashes.get(ref.id) == ref.content_hash
                        if not matches_previous_edition(info.path, version, pinned, reverse) and not (
                                kept and matches_paired_copy(info.path, ref.path, reverse)):
                            continue
                    except (OSError, ValueError, zipfile.BadZipFile):
                        # Missing or unreadable evidence must still take the edition-change path.
                        continue
                    edited.update(reverse)
                job.pinned_hashes[book] = info.content_hash
                saved = job.pending_turn
                cached_ids = set(saved.get("delivered", [])) | set(saved.get("fragments", {}))
                if any(f"{book}/{sid}" in cached_ids for sid in edited):
                    saved.clear()
            if book in job.changed_sources:
                job.changed_sources.remove(book)

    def read_job(self, session: Session) -> JobState | None:
        """Read-only. Another process may be running this job; only its owner recovers it."""
        if session.unsaved_job is not None:
            return deepcopy(session.unsaved_job)
        data = _read_json(session.directory / JOB_FILE)
        if not data or not data.get("id"):
            return None
        return JobState.from_dict(data)

    def recover_job(self, session: Session) -> None:
        """Called by the process that owns the session once no worker of its own runs the job."""
        if session.unsaved_job is not None:
            return
        data = _read_json(session.directory / JOB_FILE)
        if not data.get("id") or _alive_elsewhere(data.get("pid")):
            return
        job = JobState.from_dict(data)
        if job.recover_after_restart():
            try:
                self.write_job(session, job)
            except StorageError:
                self.defer_job(session, job)

    @staticmethod
    def defer_job(session: Session, job: JobState) -> None:
        pending = deepcopy(job)
        pending.recover_after_restart()
        if pending.pause_reason == "interrupted" or pending.status in {"completed", "partial"}:
            pending.status = "paused"
            pending.pause_reason = "checkpoint_write"
            pending.recovery_hint = "进度暂存于本次会话。请解除文件占用，确认 User Data 可写后继续，暂勿退出。"
        session.unsaved_job = pending

    def write_job(self, session: Session, job: JobState | None) -> None:
        path = session.directory / JOB_FILE
        if job is None:
            path.unlink(missing_ok=True)
        else:
            _write_json(path, {**job.to_dict(), "pid": os.getpid()})
        session.unsaved_job = None

    def read_uncertainties(self, session: Session) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
        data = _read_json(session.directory / UNCERTAINTIES_FILE)
        items = [dict(item) for item in data.get("items") or [] if isinstance(item, Mapping)]
        decisions = [dict(item) for item in data.get("term_decisions") or [] if isinstance(item, Mapping)]
        return group_legacy_questions(items), decisions

    def write_uncertainties(
        self,
        session: Session,
        items: Sequence[Mapping[str, object]],
        term_decisions: Sequence[Mapping[str, object]],
    ) -> None:
        _write_json(
            session.directory / UNCERTAINTIES_FILE,
            {"items": list(items), "term_decisions": list(term_decisions)},
        )

    def log_review(self, session: Session, record: Mapping[str, object]) -> None:
        line = json.dumps({"at": now(), **record}, ensure_ascii=False, separators=(",", ":"))
        try:
            with _REVIEW_LOG_LOCK, (session.directory / REVIEW_LOG_FILE).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except OSError:
            pass  # Diagnostics must never fail a paid request.

    def blob(self, session: Session, name: str) -> Path:
        return session.directory / BLOBS_DIRNAME / name


__all__ = ["Session", "SessionStore", "now"]
