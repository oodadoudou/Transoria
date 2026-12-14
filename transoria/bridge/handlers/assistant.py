"""Bridge surface for the assistant: chat sessions over a workspace of tasks, files and tables."""

from __future__ import annotations

import asyncio
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.handlers.assistant_apply import (
    Applier,
    ApplyResult,
    TaskAccess,
    alternatives,
    language,
    load_workspace,
    mark_alternatives,
    operation_detail,
    reconcile_pending,
)
from transoria.bridge.handlers.assistant_store import Session, SessionStore, now, visible_uncertainties
from transoria.llm.client import LlmRequestError
from transoria.bridge.handlers.model_profiles import detect_context_window, proxy_aware_http_client_factory
from transoria.llm.config import ModelConfig, effective_concurrency_limit
from transoria.llm.context_window import DEFAULT_CONTEXT_WINDOW, known_context_window
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.prompts import PromptKind
from transoria.settings import AssistantSettings
from transoria.workflows.assistant.align import (
    VALID_ROLES,
    file_sha256,
    inspect_file_source,
    suggest_workspace_roles,
)
from transoria.workflows.assistant.books import BOOK_SUFFIXES
from transoria.workflows.assistant.job import (
    JobState,
    build_job,
    run_job,
)
from transoria.workflows.assistant.prompt import DEFAULT_INSTRUCTIONS, build_agent_review_prompt, build_system_prompt
from transoria.workflows.assistant.relations import draft_relations, grounded_cast, merge_cast, pending_cast, relation_lines
from transoria.workflows.assistant.recurring import RecurringEdits
from transoria.workflows.assistant.renames import describe_renames, name_conflict, name_renames, title_change
from transoria.workflows.assistant.session import (
    MAX_STEPS_PER_TURN,
    SUMMARY_LEAD,
    Reviewer,
    TurnContext,
    TurnUsage,
    compact_messages,
    quota_hint,
    review_key,
    run_turn,
    summary_history,
    summarize_partial_turn,
)
from transoria.workflows.assistant.tools import (
    WORKSPACE_TOOL_SPECS, OpProposal, Proposal, RowProposal, UncertaintyProposal, run_tool, describe_arguments,
)
from transoria.workflows.assistant.workspace import Workspace
from transoria.workflows.translation.review import ReviewItem, ReviewSuggestion
from transoria.workflows.translation.review_batch import ReviewBatchOutcome, review_positions, role_swap_parts

if TYPE_CHECKING:
    from transoria.bridge.task_service import TaskService

ASSISTANT_DIRNAME = "assistant"
MAX_MESSAGE_CHARS = 20_000
TITLE_CHARS = 40
MAX_IDENTITY_CHARS = 4_000
MAX_REPORTED = 30
SHORT_CHARS = 80
TABLE_SUFFIXES = (".xlsx",)

Handler = Callable[[Mapping[str, object]], dict[str, object]]


def _short(value: object) -> str:
    text = str(value or "").replace("\n", " / ")
    return text if len(text) <= SHORT_CHARS else text[: SHORT_CHARS - 1] + "…"


def _file_source(path: Path, folder: str = "") -> dict[str, object]:
    return inspect_file_source(path, folder=folder)


def resolve_paths(paths: Sequence[str]) -> tuple[list[dict[str, object]], list[str]]:
    """Files and folders the user picked, as source records; folders expand recursively and deduplicate by content hash."""

    records: list[dict[str, object]] = []
    errors: list[str] = []
    seen_paths: set[str] = set()
    seen_hashes: set[str] = set()
    for raw in paths:
        path = Path(raw).expanduser()
        if path.is_dir():
            found = sorted(
                item for item in path.rglob("*")
                if item.suffix.lower() in (*BOOK_SUFFIXES, *TABLE_SUFFIXES)
                and not any(part.startswith((".", "~$")) for part in item.relative_to(path).parts)
                and ".backup" not in item.stem and item.is_file()
            )
            if not found:
                errors.append(f"{path.name}: no EPUB, TXT or XLSX files")
                continue
            for item in found:
                resolved_key = str(item.resolve(strict=False))
                if resolved_key in seen_paths:
                    continue
                seen_paths.add(resolved_key)
                rec = _file_source(item, str(path))
                digest = str(rec.get("content_hash") or "")
                if digest and digest in seen_hashes:
                    continue
                if digest:
                    seen_hashes.add(digest)
                records.append(rec)
        elif path.is_file() and path.suffix.lower() in (*BOOK_SUFFIXES, *TABLE_SUFFIXES):
            resolved_key = str(path.resolve(strict=False))
            if resolved_key in seen_paths:
                continue
            seen_paths.add(resolved_key)
            rec = _file_source(path)
            digest = str(rec.get("content_hash") or "")
            if digest and digest in seen_hashes:
                continue
            if digest:
                seen_hashes.add(digest)
            records.append(rec)
        else:
            errors.append(f"{path.name or raw}: not an EPUB, TXT or XLSX file")
    records, _ambiguous = suggest_workspace_roles(records)
    return records, errors


def _proposal_entry(proposal: Proposal, workspace: Workspace) -> dict[str, object]:
    base = {"id": uuid.uuid4().hex[:12], "status": "pending", "at": now()}
    if isinstance(proposal, ReviewSuggestion):
        segment = workspace.get(proposal.segment_id)
        book = proposal.segment_id.split("/", 1)[0]
        info = workspace.books.get(book)
        reference = workspace.get(proposal.reference_id) if segment and proposal.reference_id in segment.source_candidates else None
        ref_id = reference.segment_id if reference else (segment.ref_segment_id if segment else "")
        ref_book_id = ref_id.split("/", 1)[0]
        ref_info = workspace.books.get(ref_book_id) if ref_book_id else None
        return {
            **base,
            "kind": "text",
            "source": book,
            "source_label": info.label if info else "",
            "work": info.work if info else "",
            "target_hash": info.content_hash if info else "",
            "target_segment_id": proposal.segment_id,
            "ref_segment_id": ref_id,
            "ref_source_label": ref_info.label if ref_info else "",
            "src": reference.dst if reference else (segment.src if segment else ""),
            **({"reference_kind": "candidate"} if reference else {}),
            **proposal.to_dict(),
        }
    if isinstance(proposal, RowProposal):
        table = workspace.tables.get(proposal.table)
        return {
            **base,
            "kind": "row",
            "source": proposal.table,
            "source_label": table.label if table else "",
            "work": table.work if table else "",
            "target_hash": table.content_hash if table else "",
            "headers": list(table.data.headers) if table else [],
            "before": list(proposal.before) if proposal.before is not None else None,
            "after": list(proposal.after) if proposal.after is not None else None,
            "reason": proposal.reason,
            "group": proposal.group,
        }
    assert isinstance(proposal, OpProposal)
    info = workspace.books.get(proposal.book)
    return {
        **base,
        "kind": "op",
        "source": proposal.book,
        "source_label": info.label if info else "",
        "work": info.work if info else "",
        "target_hash": info.content_hash if info else "",
        "operation": proposal.operation,
        "options": dict(proposal.options),
        "count": proposal.count,
        "files": list(proposal.files),
        "reason": proposal.reason,
    }


def _same_change(entry: Mapping[str, object], other: Mapping[str, object]) -> bool:
    """Whether two proposal entries make the same change, so a rejected one is not proposed again."""

    if entry.get("kind") != other.get("kind") or entry.get("source") != other.get("source"):
        return False
    if entry.get("kind") == "text":
        if entry.get("segment_id") != other.get("segment_id") or entry.get("original_dst") != other.get("original_dst"):
            return False
        new, prior = entry.get("suggested_dst"), other.get("suggested_dst")
        if new == prior:
            return True
        # A previous decision on either half must also protect against a later linked swap.
        before = entry.get("original_dst")
        if (entry.get("issue") in {"pronoun", "gender"} and other.get("issue") in {"pronoun", "gender"}
                and isinstance(before, str) and isinstance(new, str) and isinstance(prior, str)
                and len(before) == len(new) == len(prior)):
            return prior in role_swap_parts(before, new) or new in role_swap_parts(before, prior)
        return False
    if entry.get("kind") == "row":
        return entry.get("before") == other.get("before") and entry.get("after") == other.get("after")
    return entry.get("operation") == other.get("operation") and entry.get("options") == other.get("options")


def _replaces(entry: Mapping[str, object], pending: Mapping[str, object]) -> bool:
    """A newer pending proposal for the same target supersedes the older one."""

    if entry.get("kind") != pending.get("kind") or entry.get("source") != pending.get("source"):
        return False
    if entry.get("kind") == "text":
        return _same_change(entry, pending)
    if entry.get("kind") == "row":
        return entry.get("before") is not None and entry.get("before") == pending.get("before")
    return _same_change(entry, pending)


_CONTINUE_REQUESTS = {"继续", "续查", "继续检查", "接着查", "resume", "continue", "keep going"}

def _name_conflict(
    proposal: Proposal, entry: Mapping[str, object], known: dict[tuple[str, str], str]
) -> UncertaintyProposal | None:
    if not isinstance(proposal, ReviewSuggestion) or not (proposal.term and proposal.term_to):
        return None
    if title_change(proposal.original_dst, proposal.suggested_dst) and (entry.get("work"), proposal.term) not in known:
        return None
    found = name_conflict(proposal.term, proposal.term_to, proposal.suggested_dst, str(entry.get("work", "")), known)
    if found is None:
        return None
    settled, aligned = found
    return UncertaintyProposal(
        segment_id=proposal.segment_id,
        question=f"{proposal.term}: {settled} / {proposal.term_to}",
        reason=proposal.reason,
        candidates=(settled, proposal.term_to),
        replacements=tuple(text for text in (aligned, proposal.suggested_dst) if text),
    )


def _effective_identity(settings: AssistantSettings, session: Session | None = None) -> str:
    value = settings.default_identity
    # Before the first global save, keep older book-specific prompts local to their chat.
    if value is None and session is not None:
        return session.identity
    return value.strip() if isinstance(value, str) and len(value) <= MAX_IDENTITY_CHARS else ""


def _identity(payload: Mapping[str, object]) -> str:
    raw = payload.get("identity")
    if not isinstance(raw, str) or len(raw) > MAX_IDENTITY_CHARS:
        raise BridgeError.invalid_argument(f"identity must be text of at most {MAX_IDENTITY_CHARS} characters.", field="identity")
    return raw.strip()


def build_assistant_handlers(
    service: "TaskService",
    *,
    load_snapshot: Handler,
    update_segment: Handler,
    regenerate_outputs: Handler,
    http_client_factory: Callable[..., httpx.Client] | None = None,
) -> dict[str, Handler]:
    store = SessionStore(service.prompts_cache_root / ASSISTANT_DIRNAME)
    fetch_client = http_client_factory or proxy_aware_http_client_factory(service.settings_store)
    windows: dict[tuple[str, str], int] = {}
    tasks = TaskAccess(load_snapshot=load_snapshot, update_segment=update_segment, regenerate_outputs=regenerate_outputs)

    def session_of(payload: Mapping[str, object]) -> Session:
        return store.load(expect_string(payload, "session_id"))

    def emit(session: Session, kind: str, data: Mapping[str, object]) -> None:
        with session.lock:
            if kind == "doing":
                session.doing = dict(data)
                return
            if kind == "usage":
                session.usage = session.usage.plus(
                    TurnUsage(
                        input_tokens=int(data.get("input_tokens") or 0),
                        output_tokens=int(data.get("output_tokens") or 0),
                        cached_input_tokens=int(data.get("cached_input_tokens") or 0),
                    )
                )
                if data.get("context_tokens"):
                    session.context_tokens = int(data["context_tokens"])
                return
            if kind == "compacted":
                session.context_tokens = 0
            session.events.append({"seq": len(session.events) + 1, "kind": kind, "at": now(), **data})
            session.updated_at = now()
        store.persist(session)

    def record(session: Session, message: ChatMessage) -> None:
        with session.lock:
            session.history.append(message)

    def rewrite(session: Session, messages: Sequence[ChatMessage]) -> None:
        with session.lock:
            session.history = list(messages)

    def assistant_model() -> ModelConfig:
        settings = service.settings_store.load_all()
        return service._resolve_model_profile(settings.app.active_assistant_model_id, field="active_assistant_model_id")

    def context_window(model: ModelConfig) -> int:
        if model.context_window > 0:
            return model.context_window
        key = (model.base_url, model.model_id)
        if key not in windows:
            windows[key] = (
                detect_context_window(model, fetch_client) or known_context_window(model.model_id) or DEFAULT_CONTEXT_WINDOW
            )
        return windows[key]

    def sync_edits(session: Session, workspace: Workspace, *, consume: bool = True) -> None:
        # Only the worker touches its index. Writers enqueue successful publications.
        for update in session.text_updates:
            workspace.apply_revision(*update)
        if consume:
            session.text_updates.clear()

    def refresh(session: Session, workspace: Workspace) -> None:
        with session.store_lock:
            sync_edits(session, workspace)

    def save(
        session: Session, workspace: Workspace, proposals: Sequence[Proposal], *, worker: bool = True,
    ) -> list[Proposal]:
        conflicts: list[UncertaintyProposal] = []
        with session.store_lock:
            sync_edits(session, workspace, consume=worker)
            items, rejected = store.read_proposals(session)
            known = name_renames(items)
            skipped: list[Proposal] = []
            for proposal in proposals:
                entry = _proposal_entry(proposal, workspace)
                if any(_same_change(entry, old) for old in rejected):
                    skipped.append(proposal)
                    continue
                if entry["kind"] == "text":
                    segment = workspace.get(entry["segment_id"])
                    if (not segment or segment.dst != entry["original_dst"]
                            or any(_same_change(entry, old) for old in items if old.get("status") in {"accepted", "pending"})):
                        # A response can arrive after the translator applied an edit.
                        skipped.append(proposal)
                        continue
                book = workspace.books.get(str(entry.get("source")))
                scoped = known
                if book and isinstance(proposal, ReviewSuggestion) and proposal.term:
                    forms = {dst for src, dst in book.core_names if src == proposal.term}
                    if forms:
                        # Two confirmed variants may be intentional. Never choose by insertion order.
                        scoped = {(book.work, proposal.term): next(iter(forms))} if len(forms) == 1 else {}
                conflict = _name_conflict(proposal, entry, scoped)
                if conflict:
                    skipped.append(proposal)
                    conflicts.append(conflict)
                    continue
                items = [item for item in items if not (item.get("status") == "pending" and _replaces(entry, item))]
                items.append(entry)
            store.write_proposals(session, items, rejected)
        if conflicts:
            save_uncertainties(session, workspace, conflicts)
        emit(session, "proposals", {"count": len(proposals) - len(skipped)})
        return skipped

    def known_renames(
        session: Session, workspace: Workspace, book_id: str, recurring: RecurringEdits | None = None,
    ) -> list[str]:
        with session.store_lock:
            items, rejected = store.read_proposals(session)
        if recurring:
            items = mark_alternatives(items)
            recurring.refresh(book_id, items, rejected)
        book = workspace.books[book_id]
        known = name_renames(items)
        for term, _ in book.core_names:
            known.pop((book.work, term), None)
        return describe_renames(known, book.work)

    def save_uncertainties(
        session: Session, workspace: Workspace, uncertainties: Sequence[UncertaintyProposal]
    ) -> int:
        added = 0
        with session.store_lock:
            sync_edits(session, workspace, consume=False)
            items, decisions = store.read_uncertainties(session)
            existing_keys = {(str(item.get("segment_id", "")), str(item.get("question", ""))) for item in items}
            for item in uncertainties:
                key = (item.segment_id, item.question)
                if key in existing_keys:
                    continue
                segment = workspace.get(item.segment_id)
                if item.context_quote:
                    neighbor = workspace.get(item.context_segment_id)
                    if (not segment or (item.evidence not in segment.dst and item.evidence not in segment.src)
                            or not neighbor or item.context_quote not in neighbor.dst):
                        continue
                existing_keys.add(key)
                book = item.segment_id.split("/", 1)[0]
                info = workspace.books.get(book)
                items.append(
                    {
                        "id": uuid.uuid4().hex[:12],
                        "status": "open",
                        "at": now(),
                        "source": book,
                        "source_label": info.label if info else "",
                        "work": info.work if info else "",
                        "segment_id": item.segment_id,
                        "ref_segment_id": segment.ref_segment_id if segment else "",
                        "src": segment.src if segment else "",
                        "dst": segment.dst if segment else "",
                        "origin": "model",
                        "context_segment_id": item.context_segment_id,
                        "context_quote": item.context_quote,
                        "model_reply": item.model_reply,
                        "replacements": list(item.replacements),
                        "evidence": item.evidence,
                        "question": item.question,
                        "reason": item.reason,
                        "missing_evidence": item.missing_evidence,
                        "candidates": list(item.candidates),
                    }
                )
                added += 1
            if added:
                store.write_uncertainties(session, items, decisions)
        if added:
            emit(session, "uncertainties", {"count": added})
        return added

    def reviewer(
        session: Session, workspace: Workspace, model: ModelConfig, client, recurring: RecurringEdits | None = None,
    ) -> Reviewer:
        settings = service.settings_store.load_all()
        preset = service._resolve_prompt_preset(
            settings.app.active_translation_review_prompt_id, kind=PromptKind.TRANSLATION_REVIEW
        )
        fallback = (language(settings.translation.source_language), language(settings.translation.target_language))
        by_book: dict[str, list[ReviewItem]] = {}
        local_positions: dict[int, int] = {}
        for position, segment in enumerate(workspace.segments):
            book_items = by_book.setdefault(segment.book, [])
            local_positions[position] = len(book_items)
            candidates = tuple((key, ref.dst[:500]) for key in segment.source_candidates if (ref := workspace.get(key)))
            book_items.append(ReviewItem(segment.segment_id, segment.src, segment.dst, candidates))
        indexed = workspace.segments
        snapshots = {book: tuple(rows) for book, rows in by_book.items()}
        prompts: dict[tuple[object, object], str] = {}

        # Revalidate cached quotes on reopen. A target may have changed since the previous turn.
        cast: dict[str, list[dict[str, str]]] = {}
        with session.lock:
            for source in session.sources:
                book_id = str(source["id"])
                rows = []
                for row in pending_cast(source):
                    segment = workspace.get(row["evidence_id"])
                    if (segment and segment.book == book_id and row["quote"] in (segment.src if row["basis"] == "src" else segment.dst)
                            and row["translation"] in segment.dst):
                        rows.append(row)
                cast[book_id] = rows
                if source.get("relation_drafts"):
                    source["relation_drafts"] = rows

        def save_cast(records: Sequence[tuple[str, ...]]) -> None:
            changed = set()
            for fields in records:
                segment = workspace.get(fields[0])
                if not segment or workspace.books[segment.book].role != "target":
                    continue
                row = grounded_cast(fields, segment.src if segment.alignment_reliable else "", segment.dst)
                if row:
                    old = cast[segment.book]
                    merged = merge_cast(old, row)
                    if merged != old:
                        cast[segment.book] = merged
                        changed.add(segment.book)
            if changed:
                with session.lock:
                    for source in session.sources:
                        key = str(source["id"])
                        if key in changed and (source.get("pair_with") or "") == workspace.books[key].pair_with:
                            source["relation_drafts"] = pending_cast({**source, "relation_drafts": cast[key]})
                            cast[key] = source["relation_drafts"]
                store.persist(session)

        async def review_group(
            positions: Sequence[int], brief: str, on_usage, *, issues: Sequence[str] = (), context: int = 0,
            can_widen: bool = True,
        ) -> ReviewBatchOutcome:
            nonlocal indexed
            if indexed is not workspace.segments:
                changed = set()
                for pos, segment in enumerate(workspace.segments):
                    if indexed[pos] is not segment:
                        rows = by_book[segment.book]
                        idx = local_positions[pos]
                        rows[idx] = replace(rows[idx], dst=segment.dst)
                        changed.add(segment.book)
                for book in changed:
                    snapshots[book] = tuple(by_book[book])
                indexed = workspace.segments
            first = workspace.segments[positions[0]]
            source_language, target_language = workspace.languages(first)
            source_language, target_language = source_language or fallback[0], target_language or fallback[1]
            if source_language is None or target_language is None:
                raise LlmRequestError("set the source and target languages in translation settings")
            key = (source_language, target_language)
            if key not in prompts:
                prompts[key] = build_agent_review_prompt(
                    preset, source_language=source_language, target_language=target_language
                )
            collect = "name" in issues and not session.steering
            if collect:
                confirmed = {name for name, _ in workspace.books[first.book].core_names}
                text = "\n".join(workspace.segments[pos].src or workspace.segments[pos].dst for pos in positions)
                relevant = [row for row in cast[first.book] if row["name"] not in confirmed and row["relation"]
                            and (row["name"] in text or row["related"] in text)]
                if relevant:
                    brief += "\n未确认关系线索，仅供核对，勿据此改名或判断性别：" + "；".join(relation_lines(relevant[:4]))
            return await review_positions(
                client=client,
                model=model,
                system_prompt=prompts[key],
                review_brief=brief,
                allowed_issues=tuple(issues),
                context_size=context, can_widen=can_widen, defer_widen=True,
                strict_reply=True,
                collect_cast=collect,
                picks=recurring.picks(positions, issues) if recurring else (),
                on_usage=on_usage,
                book=snapshots[first.book],
                positions=[local_positions[position] for position in positions],
                glossary=workspace.glossary_for(first.book),
                source_language=source_language,
                target_language=target_language,
                log_label="assistant review",
            )

        return Reviewer(review=review_group, concurrency=effective_concurrency_limit(model), save_cast=save_cast)

    def feedback(session: Session) -> str:
        """What the user rejected or undid since the model's last turn, told once."""

        lines: list[str] = []
        with session.store_lock:
            items, rejected = store.read_proposals(session)
            fresh = [item for item in rejected if not item.get("reported")]
            if fresh:
                store.write_proposals(session, items, [{**item, "reported": True} for item in rejected])
            changes = store.read_changes(session)
            undone = [
                item
                for change in changes
                for item in change.get("items") or []
                if isinstance(item, dict) and item.get("undone") and not item.get("reported")
            ]
            for item in undone:
                item["reported"] = True
            if undone:
                store.write_changes(session, changes)
        if fresh:
            groups = Counter(str(item["group"]) for item in fresh if item.get("group"))
            lines.append("[用户拒绝了你提交的这些修改]")
            lines.extend(f"{group} ({count} 处)" for group, count in groups.items())
            for item in [item for item in fresh if not item.get("group")][:MAX_REPORTED]:
                if item.get("kind") == "text":
                    lines.append(
                        f"{item.get('segment_id')} [{item.get('issue')}]: {_short(item.get('original_dst'))} => "
                        f"{_short(item.get('suggested_dst'))}"
                    )
                elif item.get("kind") == "row":
                    lines.append(f"{item.get('source_label')}: {_short(item.get('before'))} => {_short(item.get('after'))}")
                else:
                    lines.append(f"{item.get('source_label')}: {item.get('operation')}")
        if undone:
            lines.append("[用户撤销了这些已应用的修改]")
            lines.extend(
                f"{item.get('local_id', '')} {_short(item.get('after'))} => {_short(item.get('before'))}".strip()
                for item in undone[:MAX_REPORTED]
            )
        return "\n".join(lines)

    def start(
        session: Session, target: Callable[[], None], before: Callable[[], None] | None = None,
        *, job_id: str = "", compacting: bool = False,
    ) -> None:
        with session.command_lock, session.lock:
            if session.running:
                raise BridgeError.invalid_argument("this session is still working.", field="session_id")
            session.running = True
            if job_id:
                session.bind_job(job_id)
            elif compacting:
                session.activity = {"kind": "compact"}
            else:
                session.activity = {"kind": "chat", "from_seq": len(session.events) + 1}
            session.stop = threading.Event()
            session.doing = {"what": "loading" if job_id else "thinking"}
        if before is not None:
            before()

        def run() -> None:
            work = target
            while True:
                completed = False
                try:
                    work()
                    completed = True
                except asyncio.CancelledError:
                    emit(session, "stopped", {})
                except LlmRequestError as exc:
                    hint = quota_hint(exc)
                    emit(session, "error", {"code": "llm.quota_exhausted" if hint else exc.code or "llm.error",
                                            "message": hint or str(exc)[:1000]})
                except BridgeError as exc:
                    emit(session, "error", {"code": exc.code, "message": str(exc)[:1000]})
                except Exception as exc:  # noqa: BLE001
                    emit(session, "error", {"code": "assistant.error", "message": f"{type(exc).__name__}: {exc}"[:1000]})
                # Serialize the last input with closing the worker. A send which lands
                # after the final model boundary still receives an answer.
                with session.command_lock:
                    with session.lock:
                        pending = [(seq, text) for seq, text in session.steering if seq > session.steering_seen]
                        job_run = session.activity.get("job_id")
                        budget_paused = any(e["kind"] == "turn_report" and e.get("reason") == "budget"
                                            for e in session.events[int(session.activity.get("from_seq", 1)) - 1:])
                        follow_up = bool(pending and completed and not session.stop.is_set() and not budget_paused)
                    if pending and job_run and completed and not session.stop.is_set():
                        with session.store_lock:
                            saved = store.read_job(session)
                        follow_up = saved is not None and saved.status in {"completed", "partial"}
                    with session.lock:
                        if follow_up:
                            follow_text = "\n".join(text for _, text in pending)
                            session.activity = {"kind": "chat", "from_seq": pending[0][0]}
                            session.steering_seen = pending[-1][0]
                            session.doing = {"what": "thinking"}
                            work = lambda: turn(session, follow_text, explicit_mode="chat")
                        else:
                            if pending and not job_run:
                                session.retain_chat_steering(pending)
                            session.activity = {}
                            session.running = False
                            session.doing = {}
                        session.steering = ()
                        session.loop = session.task = None
                        session.updated_at = now()
                    store.persist(session)
                if not follow_up:
                    return

        threading.Thread(target=run, name=f"assistant-{session.id}", daemon=True).start()

    def run_async(session: Session, main) -> None:
        loop = asyncio.new_event_loop()
        try:
            task = loop.create_task(main())
            with session.lock:
                session.loop, session.task = loop, task
            loop.run_until_complete(task)
            if session.stop.is_set():
                emit(session, "stopped", {})
        finally:
            with session.lock:
                session.loop = session.task = None
            loop.close()

    def _pending_counts(session: Session) -> tuple[int, int]:
        with session.store_lock:
            prop_items, _ = store.read_proposals(session)
            unc_items, _ = store.read_uncertainties(session)
        return (
            sum(1 for item in prop_items if item.get("status") == "pending"),
            sum(1 for item in visible_uncertainties(unc_items) if item.get("status") == "open"),
        )

    def _run_job_worker(
        session: Session, job: JobState, *, backoff_base: float = 1.5, prepared: Workspace | None = None,
    ) -> None:
        model = assistant_model()
        settings = service.settings_store.load_all()
        window = context_window(model)
        with session.lock:
            sources = [dict(item) for item in session.sources]
            identity = _effective_identity(settings.assistant, session)
            session.context_window = window
            before = session.usage
        if prepared is None:
            emit(session, "doing", {"what": "loading"})
        with session.store_lock:
            if prepared is None:
                workspace, errors = load_workspace(service, sources, tasks)
                session.text_updates.clear()
            else:
                workspace, errors = prepared, []
                sync_edits(session, workspace)
            store.reconcile_text_revisions(session, job, workspace)
            _unc, decisions = store.read_uncertainties(session)
        if errors:
            emit(session, "warning", {"messages": errors})
        client = service.llm_client_factory()

        def persist_job(state: JobState) -> None:
            with session.store_lock:
                if session.stop.is_set():
                    current = store.read_job(session)
                    if current and current.id == state.id and current.status == "cancelled":
                        return
                store.write_job(session, state)

        def job_event(kind: str, data: Mapping[str, object]) -> None:
            emit(session, kind, {**data, "job_id": job.id} if kind == "plan" else data)
            if kind == "tool" and isinstance(data.get("batch"), Mapping):
                for key in ("truncations", "truncated_output_tokens", "format_retries", "filter_splits",
                            "length_splits", "single_retries", "context_requests", "context_segments"):
                    metric = f"review_{key}"
                    job.metrics[metric] = job.metrics.get(metric, 0) + int(data["batch"].get(key) or 0)
                persist_job(job)
            if kind == "usage":
                job.tokens_used += int(data.get("input_tokens") or 0) + int(data.get("output_tokens") or 0)
                for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                    job.metrics[key] = job.metrics.get(key, 0) + int(data.get(key) or 0)
                phase = str(data.get("phase", "agent"))
                for key in ("input_tokens", "output_tokens", "cached_input_tokens"):
                    metric = f"{phase}_{key}"
                    job.metrics[metric] = job.metrics.get(metric, 0) + int(data.get(key) or 0)
                job.metrics["model_responses"] = job.metrics.get("model_responses", 0) + 1
                persist_job(job)

        async def main() -> None:
            try:
                recurring = RecurringEdits(workspace, [(u.start_id, u.end_id) for u in job.units], job.created_at)
                await run_job(
                    job,
                    TurnContext(
                        client=client,
                        model=model,
                        workspace=workspace,
                        emit=job_event,
                        save=lambda proposals: save(session, workspace, proposals),
                        save_uncertainties=lambda items: save_uncertainties(session, workspace, items),
                        should_stop=session.stop.is_set,
                        reviewer=reviewer(session, workspace, model, client, recurring),
                        refresh=lambda: refresh(session, workspace),
                        known_renames=lambda book_id: known_renames(session, workspace, book_id, recurring),
                        steering=lambda: session.steering, steering_seen=session.mark_steering_seen,
                        instructions=settings.assistant.instructions,
                        identity=identity,
                        context_window=window,
                    ),
                    persist_job=persist_job,
                    term_decisions=decisions,
                    get_tokens_used=lambda: job.tokens_used,
                    pending_counts=lambda: _pending_counts(session),
                    backoff_base=backoff_base,
                )
            except asyncio.CancelledError:
                for unit in job.units:
                    if unit.status == "running":
                        unit.status = "pending"
                job.status = "paused"
                job.pause_reason = "user_paused"
                job.recovery_hint = "任务已暂停，可从未完成区间继续。"
                job.updated_at = now()
                persist_job(job)
                raise
            finally:
                await client.aclose()

        try:
            run_async(session, main)
        finally:
            with session.store_lock:
                checkpoint = store.read_job(session)
            if checkpoint and checkpoint.status in {"paused", "cancelled"}:
                counts = checkpoint.counts()
                emit(session, "job_checkpoint", {
                    "reason": checkpoint.pause_reason, "message": checkpoint.recovery_hint,
                    "done": counts["done"], "total": counts["total"],
                    "reviewed": checkpoint.coverage.summary()["reviewed_total"],
                    "segments": sum(unit.segment_count for unit in checkpoint.units),
                })
            with session.lock:
                after = session.usage
            spent = {
                "input_tokens": after.input_tokens - before.input_tokens,
                "output_tokens": after.output_tokens - before.output_tokens,
                "cached_input_tokens": after.cached_input_tokens - before.cached_input_tokens,
            }
            if any(spent.values()):
                emit(session, "tokens", spent)

    def turn(
        session: Session,
        text: str,
        *,
        explicit_mode: str = "",
        max_steps_per_round: int = MAX_STEPS_PER_TURN,
        budget_tokens: int = 0,
        backoff_base: float = 1.5,
    ) -> None:
        model = assistant_model()
        settings = service.settings_store.load_all()
        window = context_window(model)
        with session.lock:
            sources = [dict(item) for item in session.sources]
            identity = _effective_identity(settings.assistant, session)
            session.context_window = window
            before = session.usage
            turn_start = int(session.activity.get("from_seq", len(session.events))) - 1
        # A repeated whole-book request or an explicit continuation uses the original
        # checkpoint and budget. A plain "continue" belongs to the most recent turn.
        if explicit_mode != "chat":
            with session.store_lock:
                saved = store.read_job(session)
            if saved and saved.status == "paused":
                request = text.strip().rstrip("。.!！").casefold()
                with session.lock:
                    last_outcome = next((e["kind"] for e in reversed(session.events[:turn_start])
                                         if e["kind"] in {"job_checkpoint", "user", "turn_report", "assistant"}), "")
                repeated = text.strip() in {saved.goal.strip(), saved.delegated_request.strip()}
                if (repeated or request in {"继续全书校对", "继续整书任务", "断点续查",
                        "从断点继续", "resume whole-book review"} or
                        (last_outcome == "job_checkpoint" and request in {"继续", "续查", "resume", "continue"})):
                    with session.lock:
                        session.bind_job(saved.id)
                    _run_job_worker(session, saved, backoff_base=backoff_base)
                    return
        emit(session, "doing", {"what": "loading"})
        with session.store_lock:
            workspace, errors = load_workspace(service, sources, tasks)
            session.text_updates.clear()
        if errors:
            emit(session, "warning", {"messages": errors})

        def prepare_job(
            goal: str, *, ranges: Sequence[Mapping[str, str]] = (), issues: Sequence[str] = (),
            reviewed: set[str] | None = None, spent: int = 0, delegated_request: str = "",
        ) -> JobState:
            with session.lock:
                updated_sources, ambiguous = suggest_workspace_roles(session.sources)
                session.sources = updated_sources
            job = build_job(workspace, sources=updated_sources, goal=goal, max_steps_per_round=max_steps_per_round,
                            budget_tokens=budget_tokens, ranges=ranges, issues=issues)
            job.delegated_request = delegated_request
            job.tokens_used = spent
            if reviewed:
                for unit in job.units:
                    if not unit.start_id:
                        continue
                    lo, hi = workspace.position[unit.start_id], workspace.position[unit.end_id]
                    covered = [s.segment_id for s in workspace.segments[lo:hi + 1] if s.segment_id in reviewed]
                    job.coverage.record("review", covered, unit.check)
                    if len(covered) == unit.segment_count:
                        unit.status = "done"
            if ambiguous:
                job.status = "pending_confirm"
                job.pause_reason = "ambiguous_targets"
                job.recovery_hint = "同一作品存在多个候选修改目标，请先确认要修改哪一份文件。"
            with session.store_lock:
                store.write_job(session, job)
                with session.lock:
                    session.bind_job(job.id)
            store.persist(session)
            if ambiguous:
                emit(session, "job_confirm", {"job_id": job.id, "ambiguous_works": ambiguous})
            return job

        # The unchanged built-in shortcut has a known scope. Free text still goes to the planner.
        if explicit_mode == "proofread" and any(book.role == "target" for book in workspace.books.values()):
            overview = run_tool(workspace, ToolCall(id="overview", name="overview", arguments={}))
            emit(session, "tool", {"tool": "overview", "call_id": "overview", "arguments": "", "proposed": 0, "rejected": [],
                                   "ok": overview.ok, "summary": overview.summary, "evidence": overview.text[:1600]})
            job = prepare_job(text, issues=("name", "gender", "pronoun", "omission", "mistranslation", "residue"),
                              delegated_request=text)
            if job.status == "running":
                with session.lock:
                    prepared = workspace if sources == session.sources else None
                _run_job_worker(session, job, backoff_base=backoff_base, prepared=prepared)
            return

        if explicit_mode == "job" and (workspace.books or any(src.get("kind") in {"epub", "txt", "task"} for src in sources)):
            job = prepare_job(text)
            if job.status == "running":
                _run_job_worker(session, job, backoff_base=backoff_base)
            return

        notes = feedback(session)
        user_text = "\n\n".join(part for part in (notes, f"[无法读取的来源]\n" + "\n".join(errors) if errors else "", text) if part)
        client = service.llm_client_factory()
        brief = text
        if text.strip().rstrip("。.!！").casefold() in _CONTINUE_REQUESTS:
            with session.lock:
                brief = next((e["text"] for e in reversed(session.events[:turn_start]) if e["kind"] == "user"
                              and e["text"].strip().rstrip("。.!！").casefold() not in _CONTINUE_REQUESTS), text)
        requested: JobState | None = None
        receipts = {}

        def request_job(arguments: Mapping[str, object]) -> str:
            nonlocal requested
            ranges = list(arguments.get("ranges") or [])
            for item in ranges:
                segment = workspace.get(item["start_id"])
                info = workspace.books.get(segment.book) if segment else None
                if info is None or info.role != "target":
                    raise ValueError(f"{item['start_id']} is not in a book being revised")
            focus = str(arguments.get("focus") or "").strip()
            issues = list(arguments.get("issues") or [])
            key = review_key(issues, focus, brief, session.steering)
            with session.lock:
                spent = session.usage.input_tokens - before.input_tokens + session.usage.output_tokens - before.output_tokens
            goal = brief if not focus or focus in brief else f"{brief}\n{focus}"
            requested = prepare_job(goal, ranges=ranges, issues=issues, reviewed=receipts.get(key),
                                    spent=spent, delegated_request=brief)
            return f"Saved background review {requested.id} ({requested.status})."

        async def main() -> None:
            counts = {"calls": 0, "proposed": 0, "doubts": 0}

            def turn_event(kind: str, data: Mapping[str, object]) -> None:
                if kind == "tool":
                    counts["calls"] += 1
                emit(session, kind, data)

            def save_changes(proposals):
                skipped = save(session, workspace, proposals)
                counts["proposed"] += len(proposals) - len(skipped)
                return skipped

            def save_doubts(items):
                added = save_uncertainties(session, workspace, items)
                counts["doubts"] += added
                return added

            context = TurnContext(
                client=client, model=model, workspace=workspace, emit=turn_event, save=save_changes,
                save_uncertainties=save_doubts, should_stop=session.stop.is_set,
                reviewer=reviewer(session, workspace, model, client),
                review_brief=brief, receipts=receipts, refresh=lambda: refresh(session, workspace),
                start_job=request_job, known_renames=lambda book_id: known_renames(session, workspace, book_id),
                steering=lambda: session.steering, steering_seen=session.mark_steering_seen,
                instructions=settings.assistant.instructions, identity=identity, context_window=window, emit_step_limit=False,
                budget_exhausted=lambda: bool(budget_tokens and session.usage.input_tokens - before.input_tokens
                                               + session.usage.output_tokens - before.output_tokens >= budget_tokens),
            )
            reported = False
            try:
                result = await run_turn(
                    context, history=tuple(session.history), user_text=user_text,
                    record=lambda message: record(session, message),
                    rewrite=lambda messages: rewrite(session, messages),
                    context_tokens=session.context_tokens, max_steps=max_steps_per_round,
                )
                if result.stopped or session.stop.is_set():
                    reason = "stopped"
                elif result.budget_exceeded or (
                    context.budget_exhausted() and (result.stalled or result.hit_step_limit or result.empty_reply)
                ):
                    reason = "budget"
                elif result.stalled:
                    reason = "stalled"
                elif result.hit_step_limit:
                    reason = "limit"
                elif result.empty_reply:
                    reason = "empty"
                else:
                    return
                emit(session, "turn_report", {"reason": reason, **counts})
                reported = True
                if reason in {"stalled", "limit", "empty"} and not session.stop.is_set():
                    answer = await summarize_partial_turn(context, text, session.history, counts)
                    if answer and not session.stop.is_set():
                        record(session, ChatMessage(role="assistant", content=answer))
                        emit(session, "assistant", {"text": answer})
            except (asyncio.CancelledError, Exception):
                if not reported and counts["calls"]:
                    emit(session, "turn_report", {"reason": "stopped" if session.stop.is_set() else "error", **counts})
                raise
            finally:
                await client.aclose()

        try:
            run_async(session, main)
        finally:
            with session.lock:
                after = session.usage
            spent = {
                "input_tokens": after.input_tokens - before.input_tokens,
                "output_tokens": after.output_tokens - before.output_tokens,
                "cached_input_tokens": after.cached_input_tokens - before.cached_input_tokens,
            }
            if any(spent.values()):
                emit(session, "tokens", spent)
        if requested is not None and requested.status == "running":
            _run_job_worker(session, requested, backoff_base=backoff_base)

    # A transport replay can arrive before the first response has assigned a session ID.
    sent_requests: dict[str, tuple[str, str, str]] = {}
    send_lock = threading.Lock()

    def send(payload: Mapping[str, object]) -> dict[str, object]:
        key = payload.get("request_id")
        if not key:
            return submit(payload)
        if not isinstance(key, str) or len(key) > 100:
            raise BridgeError.invalid_argument("Invalid request ID", field="request_id")
        owner = str(payload.get("session_id") or "")
        message = expect_string(payload, "message")
        with send_lock:
            if key in sent_requests:
                original, previous, sid = sent_requests[key]
                if owner != original or message != previous:
                    raise BridgeError.invalid_argument("Request ID already used", field="request_id")
                session = store.load(sid)
                with session.lock:
                    return session.summary()
            result = submit(payload)
            sent_requests[key] = (owner, message, str(result["session_id"]))
            if len(sent_requests) > 256:
                del sent_requests[next(iter(sent_requests))]
            return result

    def submit(payload: Mapping[str, object]) -> dict[str, object]:
        text = expect_string(payload, "message").strip()
        if not text or len(text) > MAX_MESSAGE_CHARS:
            raise BridgeError.invalid_argument(f"message must be 1 to {MAX_MESSAGE_CHARS} characters.", field="message")
        assistant_model()
        explicit_mode = str(payload.get("mode") or "")
        raw_steps = payload.get("max_steps_per_round")
        max_steps_per_round = int(raw_steps) if isinstance(raw_steps, int) and raw_steps > 0 else MAX_STEPS_PER_TURN
        raw_budget = payload.get("budget_tokens")
        budget_tokens = int(raw_budget) if isinstance(raw_budget, int) and raw_budget >= 0 else 0
        raw_backoff = payload.get("backoff_base")
        backoff_base = float(raw_backoff) if isinstance(raw_backoff, (int, float)) and raw_backoff >= 0 else 1.5
        raw_session = payload.get("session_id")
        if isinstance(raw_session, str) and raw_session:
            session = store.load(raw_session)
        else:
            identity = _identity(payload) if "identity" in payload else ""
            session = store.create(uuid.uuid4().hex[:12], text[:TITLE_CHARS].replace("\n", " "))
            raw_sources = payload.get("sources")
            session.add_sources([dict(item) for item in raw_sources if isinstance(item, Mapping)] if isinstance(raw_sources, list) else [])
            session.identity = identity
        with session.command_lock:
            with session.lock:
                steering = session.running
                if steering:
                    owner = session.activity.get("job_id") or session.activity.get("from_seq")
                    if not owner or session.stop.is_set():
                        raise BridgeError.invalid_argument("此任务正在结束或整理上下文，请稍后发送。", field="session_id")
                    seq = len(session.events) + 1
                    session.updated_at = now()
                    session.events.append({"seq": seq, "kind": "user", "at": session.updated_at, "text": text, "steer_for": owner})
                    session.steering += ((seq, text),)
            if steering:
                store.persist(session)
                return session.summary()
            start(
                session,
                lambda: turn(
                    session,
                    text,
                    explicit_mode=explicit_mode,
                    max_steps_per_round=max_steps_per_round,
                    budget_tokens=budget_tokens,
                    backoff_base=backoff_base,
                ),
                before=lambda: emit(session, "user", {"text": text}),
            )
        return session.summary()

    def poll(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        cursor = payload.get("cursor")
        after = cursor if isinstance(cursor, int) and cursor >= 0 else 0
        with session.store_lock:
            with session.lock:
                sources = [dict(item) for item in session.sources]
                snapshot_base = {
                    **session.summary(),
                    "events": [event for event in session.events if int(event.get("seq", 0)) > after],
                    "cursor": len(session.events),
                    "doing": {**session.doing, "pending_steering": sum(
                        seq > session.steering_seen for seq, _ in session.steering
                    )} if session.steering else dict(session.doing),
                    "activity": dict(session.activity) or None,
                    "stopping": session.running and session.stop.is_set(),
                    "usage": session.usage.to_dict(),
                    "context_tokens": session.context_tokens,
                    "context_window": session.context_window or DEFAULT_CONTEXT_WINDOW,
                    "sources": sources,
                    "backup": session.backup,
                }
            job = store.read_job(session)
            prop_items, _ = store.read_proposals(session)
            unc_items, decisions = store.read_uncertainties(session)
        _, ambiguous = suggest_workspace_roles(sources)
        return {
            **snapshot_base,
            "identity": _effective_identity(service.settings_store.load_all().assistant, session),
            "job": job.snapshot() if job else None,
            "ambiguous_works": ambiguous,
            "pending_proposals": sum(1 for item in prop_items if item.get("status") == "pending"),
            "uncertainty_count": sum(1 for item in visible_uncertainties(unc_items) if item.get("status") == "open"),
            "term_decisions": decisions,
        }

    def stop(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        with session.lock:
            if "activity" not in payload or payload["activity"] == session.activity:
                signal_stop(session)
            return session.summary()

    def signal_stop(session: Session) -> None:
        session.stop.set()
        if session.loop is not None and session.task is not None:
            session.loop.call_soon_threadsafe(session.task.cancel)

    def sessions(_payload: Mapping[str, object]) -> dict[str, object]:
        return {"sessions": store.summaries()}

    def rename(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        title = expect_string(payload, "title").strip()[:80]
        if not title:
            raise BridgeError.invalid_argument("title is empty.", field="title")
        with session.lock:
            session.title = title
        store.persist(session)
        return session.summary()

    def delete(payload: Mapping[str, object]) -> dict[str, object]:
        raw_ids = payload.get("session_ids")
        if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
            raise BridgeError.invalid_argument("session_ids must be a list of ids.", field="session_ids")
        deleted: list[str] = []
        for session_id in raw_ids:
            try:
                session = store.load(session_id)
            except BridgeError:
                continue
            with session.lock:
                if session.running:
                    continue
            store.delete(session_id)
            deleted.append(session_id)
        return {"deleted": deleted}

    def resolve_sources(payload: Mapping[str, object]) -> dict[str, object]:
        raw_existing = payload.get("existing")
        existing = [dict(item) for item in raw_existing if isinstance(item, Mapping)] if isinstance(raw_existing, list) else []
        raw_paths = payload.get("paths")
        paths = [str(item) for item in raw_paths if isinstance(item, str) and item] if isinstance(raw_paths, list) else []
        records, errors = resolve_paths(paths)
        raw_tasks = payload.get("tasks")
        for item in raw_tasks if isinstance(raw_tasks, list) else []:
            if isinstance(item, Mapping) and item.get("task_id"):
                records.append(
                    {
                        "kind": "task",
                        "task_id": str(item["task_id"]),
                        "label": str(item.get("label") or item["task_id"]),
                        "role": "target",
                    }
                )
        if payload.get("glossary") is True:
            records.append({"kind": "glossary", "label": str(payload.get("glossary_label") or "glossary"), "role": "glossary"})
        if existing:
            known_keys = {(item.get("kind"), item.get("path"), item.get("task_id")) for item in existing}
            known_hashes = {
                str(item.get("content_hash"))
                for item in existing
                if item.get("content_hash") and item.get("kind") in {"epub", "txt", "xlsx"}
            }
            merged = [*existing]
            for rec in records:
                key = (rec.get("kind"), rec.get("path"), rec.get("task_id"))
                digest = str(rec.get("content_hash") or "")
                if key in known_keys or (digest and rec.get("kind") in {"epub", "txt", "xlsx"} and digest in known_hashes):
                    continue
                known_keys.add(key)
                if digest and rec.get("kind") in {"epub", "txt", "xlsx"}:
                    known_hashes.add(digest)
                merged.append(rec)
            merged, ambiguous = suggest_workspace_roles(merged)
            return {"sources": merged, "errors": errors, "ambiguous_works": ambiguous}
        records, ambiguous = suggest_workspace_roles(records)
        return {"sources": records, "errors": errors, "ambiguous_works": ambiguous}

    def set_sources(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        raw = payload.get("sources")
        if not isinstance(raw, list):
            raise BridgeError.invalid_argument("sources must be a list.", field="sources")
        with session.lock:
            skipped = session.update_sources([dict(item) for item in raw if isinstance(item, Mapping)])
            sources = [dict(item) for item in session.sources]
        _, ambiguous = suggest_workspace_roles(sources)
        store.persist(session)
        return {"sources": sources, "skipped_duplicates": skipped, "ambiguous_works": ambiguous}

    def _reverify_book_after_change(session: Session, source_id: str, new_hash: str) -> int:
        """Resets job units/coverage for ``source_id`` and flags pending proposals whose text changed."""

        stale_count = 0
        with session.lock:
            sources = [dict(item) for item in session.sources]
        workspace, _ = load_workspace(service, sources, tasks)
        affected = {source_id} | {info.id for info in workspace.target_books() if info.pair_with == source_id}
        with session.store_lock:
            job = store.read_job(session)
            if job is not None:
                for bid in affected:
                    info = workspace.books.get(bid)
                    if any(unit.book_id == bid for unit in job.units):
                        job.invalidate_book(bid, info.content_hash if info else "", workspace)
                if source_id in job.pinned_hashes and new_hash:
                    job.pinned_hashes[source_id] = new_hash
                store.write_job(session, job)
            items, rejected = store.read_proposals(session)
            changed = False
            for item in items:
                if item.get("status") != "pending" or item.get("source") not in affected or item.get("kind") != "text":
                    continue
                seg = workspace.get(str(item.get("segment_id", "")))
                if seg is None or seg.dst != str(item.get("original_dst", "")) or seg.src != str(item.get("src", "")):
                    item["stale"] = True
                    item["conflict_dst"] = seg.dst if seg else None
                    stale_count += 1
                    changed = True
                elif item.get("stale"):
                    item.pop("stale", None)
                    item.pop("conflict_dst", None)
                    changed = True
            if changed:
                store.write_proposals(session, items, rejected)
        return stale_count

    def relocate_source(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        source_id = expect_string(payload, "source_id")
        new_path_str = expect_string(payload, "path")
        confirm_change = payload.get("confirm_version_change") is True
        new_path = Path(new_path_str).expanduser()
        if not new_path.is_file():
            raise BridgeError.not_found(f"file does not exist: {new_path_str}", details={"path": new_path_str})
        new_hash = file_sha256(new_path)
        with session.lock:
            src = session.source(source_id)
            old_hash = str(src.get("content_hash") or "")
            hash_changed = bool(old_hash and old_hash != new_hash)
            if hash_changed and not confirm_change:
                return {
                    "source": dict(src),
                    "relocated": False,
                    "hash_changed": True,
                    "needs_confirm": True,
                    "candidate_path": str(new_path),
                    "candidate_hash": new_hash,
                }
            candidate = {**src, "path": str(new_path), "label": new_path.name}
            if new_path.suffix.lower() != "." + str(src.get("kind")):
                raise BridgeError.invalid_argument("replacement file type differs from source", field="path")
            loaded, errors = load_workspace(service, [candidate], tasks)
            if source_id not in loaded.books and source_id not in loaded.tables:
                raise BridgeError.invalid_argument("；".join(errors) or "文件无法读取", field="path")
            for target in session.sources:
                for key in ("reference_path", "auto_reference_path"):
                    if target.get(key) and target[key] == src.get("path"):
                        target[key] = str(new_path)
            src["path"] = str(new_path)
            src["label"] = new_path.name
            src["content_hash"] = new_hash
            updated = dict(src)
        store.persist(session)
        stale_proposals = _reverify_book_after_change(session, source_id, new_hash) if hash_changed else 0
        return {
            "source": updated,
            "relocated": True,
            "hash_changed": hash_changed,
            "needs_confirm": False,
            "stale_proposals": stale_proposals,
        }

    def uncertainties(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        with session.store_lock:
            items, decisions = store.read_uncertainties(session)
        return {"uncertainties": visible_uncertainties(items), "term_decisions": decisions}

    def resolve_uncertainty(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        uid = expect_string(payload, "id")
        action = str(payload.get("action") or "")
        if action not in {"keep", "edit", "decide_term"}:
            raise BridgeError.invalid_argument("action must be keep, edit or decide_term.", field="action")
        result = ApplyResult()
        with session.store_lock:
            items, decisions = store.read_uncertainties(session)
            target_item = next((item for item in items if item.get("id") == uid), None)
            if target_item is None:
                raise BridgeError.not_found("uncertainty not found.", details={"id": uid})
            if target_item.get("status") != "open":
                raise BridgeError.invalid_argument("此存疑已处理。", field="id")
            if action == "keep":
                target_item["status"] = "kept"
                target_item["resolution"] = "kept"
            elif action == "edit":
                source_id = str(target_item.get("source") or "")
                with session.lock:
                    src_record = session.source(source_id)
                if src_record.get("kind") in {"epub", "txt", "task"} and str(src_record.get("role") or "target") != "target":
                    raise BridgeError.invalid_argument(
                        "cannot edit a read-only reference source.", field="source"
                    )
                new_dst = payload.get("dst")
                if not isinstance(new_dst, str) or not new_dst.strip():
                    raise BridgeError.invalid_argument("dst is required for edit.", field="dst")
                entry = {
                    "id": f"unc-{uid}",
                    "kind": "text",
                    "source": source_id,
                    "source_label": target_item.get("source_label"),
                    "segment_id": target_item.get("segment_id"),
                    "original_dst": target_item.get("dst", ""),
                    "suggested_dst": new_dst,
                    "issue": "other",
                    "reason": target_item.get("question", ""),
                }
                with session.lock:
                    seq = len(session.events)
                applier = Applier(service, store, session, tasks)
                result = applier.accept([entry], seq, allow_merge=False)
                if entry.get("already_current") or result.changes:
                    target_item["status"] = "edited"
                    target_item["resolution"] = entry["suggested_dst"] if result.changes else new_dst
                if result.changes:
                    ledger = store.read_changes(session)
                    ledger.extend(result.changes)
                    store.write_changes(session, ledger)
                    proposals, rejected = store.read_proposals(session)
                    reconcile_pending(proposals, result.changes)
                    store.write_proposals(session, proposals, rejected)
            else:
                term_src = str(payload.get("term_src") or "").strip()
                term_dst = str(payload.get("term_dst") or "").strip()
                if not term_dst:
                    raise BridgeError.invalid_argument("term_dst is required for decide_term.", field="term_dst")
                note = str(payload.get("note") or "").strip()
                scope = "global" if (payload.get("scope") == "global" or payload.get("global") is True) else "work"
                work = "" if scope == "global" else str(payload.get("work") or target_item.get("work") or "").strip()
                decisions = [
                    d
                    for d in decisions
                    if not (
                        str(d.get("scope") or "work") == scope
                        and str(d.get("work") or "").casefold() == work.casefold()
                        and str(d.get("src") or "") == term_src
                    )
                ]
                decisions.append(
                    {
                        "src": term_src,
                        "dst": term_dst,
                        "note": note,
                        "work": work,
                        "scope": scope,
                        "decided_at": now(),
                    }
                )
                target_item["status"] = "term_decided"
                target_item["resolution"] = f"{term_src} → {term_dst}" if term_src else term_dst
            store.write_uncertainties(session, items, decisions)
        store.persist(session)
        return {
            "uncertainties": visible_uncertainties(items),
            "term_decisions": decisions,
            "skipped": result.skipped,
            "warnings": result.warnings,
        }

    def job_action(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        # Serialize job commands with new turns, including validation and checkpoint writes.
        with session.command_lock:
            return dispatch_job_action(session, payload)

    def dispatch_job_action(session: Session, payload: Mapping[str, object]) -> dict[str, object]:
        action = str(payload.get("action") or "")
        if action not in {"resume", "pause", "cancel", "retry_failed", "confirm_targets", "confirm_version_change"}:
            raise BridgeError.invalid_argument(
                "action must be resume, pause, cancel, retry_failed, confirm_targets or confirm_version_change.",
                field="action",
            )
        raw_backoff = payload.get("backoff_base")
        backoff_base = float(raw_backoff) if isinstance(raw_backoff, (int, float)) and raw_backoff >= 0 else 1.5
        with session.store_lock:
            job = store.read_job(session)
            if payload.get("job_id") and (job is None or job.id != payload["job_id"]):
                raise BridgeError.invalid_argument("the selected job has changed.", field="job_id")
            if action in {"pause", "cancel"}:
                if job and action == "cancel":
                    job.status = "cancelled"
                    job.pause_reason = "user_cancelled"
                    job.recovery_hint = ""
                    store.write_job(session, job)
                with session.lock:
                    if job and session.activity.get("job_id") == job.id:
                        signal_stop(session)
                return {"job": job.snapshot() if job else None}
        with session.lock:
            if session.running:
                raise BridgeError.invalid_argument("this session is still working.", field="session_id")
        if action == "confirm_version_change":
            with session.store_lock:
                job = store.read_job(session)
            if job is None:
                raise BridgeError.not_found("no job exists for this session.", details={"session_id": session.id})
            with session.lock:
                sources = [dict(item) for item in session.sources]
            with session.store_lock:
                workspace, _ = load_workspace(service, sources, tasks)
                store.reconcile_text_revisions(session, job, workspace)
                store.write_job(session, job)
            changed = list(job.changed_sources)
            for book_id, pinned_hash in list(job.pinned_hashes.items()):
                info = workspace.books.get(book_id)
                if info and info.content_hash and info.content_hash != pinned_hash and book_id not in changed:
                    changed.append(book_id)
            for book_id in changed:
                info = workspace.books.get(book_id)
                new_hash = info.content_hash if info else ""
                _reverify_book_after_change(session, book_id, new_hash)
                with session.lock:
                    for src in session.sources:
                        if src.get("id") == book_id and new_hash:
                            src["content_hash"] = new_hash
            store.persist(session)
            with session.store_lock:
                job = store.read_job(session)
            assert job is not None
            assistant_model()
            start(session, lambda: _run_job_worker(session, job, backoff_base=backoff_base), job_id=job.id)
            return {"job": job.snapshot(workspace)}
        if action == "confirm_targets":
            chosen_ids = payload.get("target_ids")
            if not isinstance(chosen_ids, list) or not all(isinstance(item, str) for item in chosen_ids):
                raise BridgeError.invalid_argument("target_ids must be a list of source ids.", field="target_ids")
            chosen = set(chosen_ids)
            with session.lock:
                _, ambiguous = suggest_workspace_roles(session.sources)
                groups = [set(work["candidate_ids"]) for work in ambiguous]
                candidates = set().union(*groups)
                if not groups or chosen - candidates or any(len(chosen & group) != 1 for group in groups):
                    raise BridgeError.invalid_argument("select one target per ambiguous work", field="target_ids")
                for src in session.sources:
                    sid = str(src.get("id") or "")
                    if sid in candidates:
                        src["role"] = "target" if sid in chosen else ("bilingual_ref" if src.get("bilingual") else "reference")
                        src["role_confirmed"] = True
                session.sources, _ = suggest_workspace_roles(session.sources)
                sources = [dict(item) for item in session.sources]
            store.persist(session)
            with session.store_lock:
                job = store.read_job(session)
            if job is None:
                return {"job": None, "sources": sources}
            workspace, _errors = load_workspace(service, sources, tasks)
            rebuilt = build_job(
                workspace, sources=sources,
                goal=job.goal,
                focus=job.focus,
                max_steps_per_round=job.max_steps_per_round,
                budget_tokens=job.budget_tokens,
                ranges=job.ranges,
                issues=job.issues,
            )
            rebuilt.delegated_request = job.delegated_request
            rebuilt.tokens_used = job.tokens_used
            rebuilt.metrics = dict(job.metrics)
            with session.store_lock:
                with session.lock:
                    for event in session.events:
                        if event.get("steer_for") == job.id:
                            event["steer_for"] = rebuilt.id
                store.persist(session)
                store.write_job(session, rebuilt)
            start(session, lambda: _run_job_worker(session, rebuilt, backoff_base=backoff_base), job_id=rebuilt.id)
            return {"job": rebuilt.snapshot(workspace), "sources": sources}

        with session.store_lock:
            job = store.read_job(session)
            if job is None:
                raise BridgeError.not_found("no job exists for this session.", details={"session_id": session.id})
            if action == "resume" and "budget_tokens" in payload:
                limit = payload["budget_tokens"]
                if type(limit) is not int or (limit != 0 and limit <= job.tokens_used):
                    raise BridgeError.invalid_argument("budget must exceed consumed tokens, or be zero", field="budget_tokens")
                job.budget_tokens = limit
                store.write_job(session, job)
            if action == "retry_failed":
                with session.lock:
                    sources = [dict(src) for src in session.sources]
                workspace, _ = load_workspace(service, sources, tasks)
                for bid in {unit.book_id for unit in job.units if unit.status == "failed" and not unit.start_id}:
                    if bid in workspace.books:
                        job.invalidate_book(bid, workspace.books[bid].content_hash, workspace)
                for unit in job.units:
                    if unit.status == "failed" and unit.start_id:
                        unit.status = "pending"
                        unit.attempts = 0
                        unit.relays = 0
                        unit.error = ""
                store.write_job(session, job)
        assistant_model()
        start(session, lambda: _run_job_worker(session, job, backoff_base=backoff_base), job_id=job.id)
        return {"job": job.snapshot()}

    def set_backup(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        value = payload.get("backup")
        if not isinstance(value, bool):
            raise BridgeError.invalid_argument("backup must be true or false.", field="backup")
        with session.lock:
            session.backup = value
        store.persist(session)
        return {"backup": value}

    def set_identity(payload: Mapping[str, object]) -> dict[str, object]:
        identity = _identity(payload)
        service.settings_store.save_partial("assistant", {"default_identity": identity})
        return {"identity": identity}

    def proposals(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        with session.store_lock:
            items, rejected = store.read_proposals(session)
        return {"proposals": alternatives(items), "rejected": rejected}

    def changes(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        with session.store_lock:
            ledger = store.read_changes(session)
            legacy_ops = [item for change in ledger if change.get("kind") == "op"
                          for item in change["items"] if "detail" not in item]
            if legacy_ops:
                items, rejected = store.read_proposals(session)
                by_id = {entry["id"]: entry for entry in [*items, *rejected] if entry.get("kind") == "op"}
                for item in legacy_ops:
                    if entry := by_id.get(item["proposal"]):
                        item["detail"] = operation_detail(entry)
            return {"changes": ledger}

    def resolve(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        action = payload.get("action")
        if action not in {"accept", "reject", "undo"}:
            raise BridgeError.invalid_argument("action must be accept, reject or undo.", field="action")
        raw_ids = payload.get("ids")
        if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
            raise BridgeError.invalid_argument("ids must be a list of proposal ids.", field="ids")
        edited = payload.get("dst")
        if edited is not None and (action != "accept" or len(raw_ids) != 1 or not isinstance(edited, str)):
            raise BridgeError.invalid_argument("dst applies to accepting a single text proposal.", field="dst")
        wanted = set(raw_ids)
        result = ApplyResult()
        with session.store_lock:
            items, rejected = store.read_proposals(session)
            ledger = store.read_changes(session)
            applier = Applier(service, store, session, tasks)
            if action == "reject":
                kept = []
                for item in items:
                    if item.get("id") in wanted and item.get("status") == "pending":
                        rejected.append({**item, "status": "rejected"})
                    else:
                        kept.append(item)
                items = kept
            elif action == "accept":
                picked = [item for item in items if item.get("id") in wanted and item.get("status") == "pending"]
                missing = wanted.difference(item["id"] for item in items)
                if isinstance(edited, str) and picked and picked[0].get("kind") == "text":
                    entry = picked[0]
                    if "conflict_dst" in entry:
                        expected = payload.get("expected_dst")
                        if not isinstance(expected, str) or expected != entry["conflict_dst"] or entry.get("stale"):
                            raise BridgeError.invalid_argument("请重新核对当前译文。", field="expected_dst")
                        # Use a copy so a failed manual resolution keeps the original suggestion.
                        picked = [{**entry, "original_dst": expected, "suggested_dst": edited}]
                        del picked[0]["conflict_dst"]
                    else:
                        picked = [{**entry, "suggested_dst": edited}]
                with session.lock:
                    seq = len(session.events)
                result = applier.accept(picked, seq, allow_merge=edited is None)
                result.skipped.extend(sorted(missing))
                change_of = {
                    str(item["proposal"]): str(change["id"]) for change in result.changes for item in change["items"]
                }
                by_id = {item["id"]: item for item in items}
                for proposal in picked:
                    item = by_id[proposal["id"]]
                    if proposal.get("already_current") or proposal["id"] in change_of:
                        item.update(proposal, status="accepted")
                        item.pop("conflict_dst", None)
                        item.pop("core_conflict", None)
                        if edited is not None and item.get("term_to") and item["term_to"] not in edited:
                            item.pop("term_to", None)
                            item.pop("term", None)
                        if proposal["id"] in change_of:
                            item["change"] = change_of[proposal["id"]]
                    elif "conflict_dst" in proposal:
                        item["conflict_dst"] = proposal["conflict_dst"]
                reconcile_pending(items, result.changes)
                ledger.extend(result.changes)
            else:
                targets: dict[str, set[str]] = {}
                for item in items:
                    if item.get("id") in wanted and item.get("status") == "accepted" and item.get("change"):
                        targets.setdefault(str(item["change"]), set()).add(str(item["id"]))
                for change in reversed(ledger):
                    if str(change.get("id")) in targets:
                        reverted, conflicts = applier.undo(change, targets[str(change["id"])], result)
                        result.skipped.extend(conflicts)
                        for item in items:
                            if item.get("id") in reverted:
                                item["status"] = "pending"
                                item.pop("change", None)
            store.write_proposals(session, items, rejected)
            store.write_changes(session, ledger)
        store.persist(session)
        return {
            "proposals": alternatives(items),
            "rejected": rejected,
            "skipped": result.skipped,
            "warnings": result.warnings,
            "glossary_changed": result.glossary_changed,
        }

    def undo(payload: Mapping[str, object]) -> dict[str, object]:
        """Reverts whole changes: those named, or every change made after the given chat event."""

        session = session_of(payload)
        raw_ids = payload.get("change_ids")
        after_seq = payload.get("after_seq")
        result = ApplyResult()
        with session.store_lock:
            items, rejected = store.read_proposals(session)
            ledger = store.read_changes(session)
            applier = Applier(service, store, session, tasks)
            if isinstance(raw_ids, list):
                targets = [change for change in ledger if change.get("id") in set(raw_ids)]
            elif isinstance(after_seq, int):
                targets = [change for change in ledger if int(change.get("seq") or 0) >= after_seq]
            else:
                raise BridgeError.invalid_argument("give change_ids or after_seq.", field="change_ids")
            reverted_all: list[str] = []
            restored_doubts: dict[str, str] = {}
            for change in reversed(targets):
                if change.get("undone"):
                    continue
                reverted, conflicts = applier.undo(change, None, result)
                reverted_all.extend(reverted)
                for entry in change.get("items", []):
                    pid = str(entry.get("proposal", ""))
                    if pid.startswith("unc-") and pid in reverted:
                        restored_doubts[pid[4:]] = str(entry["before"])
                result.skipped.extend(conflicts)
            if restored_doubts:
                doubts, decisions = store.read_uncertainties(session)
                for doubt in doubts:
                    uid = str(doubt.get("id"))
                    if uid in restored_doubts and doubt.get("status") == "edited":
                        doubt.update(status="open", dst=restored_doubts[uid])
                        doubt.pop("resolution", None)
                store.write_uncertainties(session, doubts, decisions)
            for item in items:
                if item.get("id") in reverted_all:
                    item["status"] = "pending"
                    item.pop("change", None)
            store.write_proposals(session, items, rejected)
            store.write_changes(session, ledger)
        store.persist(session)
        return {
            "changes": ledger,
            "proposals": alternatives(items),
            "rejected": rejected,
            "skipped": result.skipped,
            "warnings": result.warnings,
            "glossary_changed": result.glossary_changed,
        }

    def compact(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        model = assistant_model()

        def work() -> None:
            client = service.llm_client_factory()

            async def main() -> None:
                try:
                    emit(session, "doing", {"what": "compacting"})
                    with session.lock:
                        history = list(session.history)
                        tokens = session.context_tokens
                    if not history:
                        return
                    summary, usage = await compact_messages(client, model, history)
                    emit(session, "usage", usage.to_dict())
                    if summary:
                        rewrite(session, summary_history(summary))
                        emit(session, "compacted", {"summary": summary, "tokens": tokens})
                finally:
                    await client.aclose()

            run_async(session, main)

        start(session, work, compacting=True)
        return session.summary()

    def context(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        settings = service.settings_store.load_all()
        with session.lock:
            sources = [dict(item) for item in session.sources]
            history = list(session.history)
            tokens = session.context_tokens
            identity = _effective_identity(settings.assistant, session)
            window = session.context_window or DEFAULT_CONTEXT_WINDOW
        books = sum(1 for item in sources if item.get("kind") in {"task", "epub", "txt"})
        summary = history[0].content.removeprefix(SUMMARY_LEAD).strip() if history and history[0].content.startswith(SUMMARY_LEAD) else ""
        return {
            "system_prompt": build_system_prompt(
                books=books, tables=len(sources) - books, instructions=settings.assistant.instructions, identity=identity
            ),
            "summary": summary,
            "messages": len(history),
            "context_tokens": tokens,
            "context_window": window,
            "usage": session.usage.to_dict(),
            "sources": sources,
        }

    def list_tools(_payload: Mapping[str, object]) -> dict[str, object]:
        return {"tools": [{"name": t.name, "description": t.description, "parameters": t.parameters} for t in WORKSPACE_TOOL_SPECS]}

    def create_workspace(payload: Mapping[str, object]) -> dict[str, object]:
        # Source IDs are always assigned by the session, just as in the chat UI.
        resolved = resolve_sources({key: payload[key] for key in ("paths", "tasks", "glossary", "glossary_label") if key in payload})
        identity = _identity(payload) if "identity" in payload else ""
        session = store.create(uuid.uuid4().hex[:12], str(payload.get("title") or "Workspace")[:TITLE_CHARS])
        session.identity = identity
        session.add_sources(resolved["sources"])
        store.persist(session)
        return {**session.summary(), "sources": session.sources, "warnings": resolved["errors"]}

    def call_tool(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        name = expect_string(payload, "name")
        arguments = payload.get("arguments", {})
        if not isinstance(arguments, Mapping) or not any(tool.name == name for tool in WORKSPACE_TOOL_SPECS):
            raise BridgeError.invalid_argument("Use a workspace tool from assistant.list_tools and an arguments object")
        with session.lock:
            sources = [dict(source) for source in session.sources]
        workspace, warnings = load_workspace(service, sources, tasks)
        call = ToolCall(id=uuid.uuid4().hex[:12], name=name, arguments=dict(arguments))
        outcome = run_tool(workspace, call)
        skipped = save(session, workspace, outcome.proposals, worker=False) if outcome.proposals else []
        proposed = len(outcome.proposals) - len(skipped)
        doubts = save_uncertainties(session, workspace, outcome.uncertainties) if outcome.uncertainties else 0
        data = {"call_id": call.id, "tool": name, "ok": outcome.ok, "summary": outcome.summary,
                "arguments": describe_arguments(call), "proposed": proposed,
                "evidence": outcome.text[:1600], "rejected": [r.to_dict() for r in outcome.rejections[:MAX_REPORTED]]}
        emit(session, "tool", data)
        return {**data, "text": outcome.text, "uncertainties": doubts, "warnings": warnings}

    def generate_relations(payload: Mapping[str, object]) -> dict[str, object]:
        source = payload.get("source")
        if not isinstance(source, Mapping) or source.get("kind") not in {"epub", "txt", "task"}:
            raise BridgeError.invalid_argument("请选择原文或双语文件。", field="source")
        workspace, errors = load_workspace(service, [{**source, "id": "1"}], tasks)
        if errors:
            raise BridgeError.invalid_argument(errors[0], field="source")
        original = workspace.books["1"].role == "source_ref"
        texts = [seg.src or (seg.dst if original else "") for seg in workspace.segments]
        model = assistant_model()

        async def generate():
            client = service.llm_client_factory()
            try:
                return await draft_relations(client, model, texts)
            finally:
                await client.aclose()

        try:
            rows, usage = asyncio.run(generate())
        except (ValueError, LlmRequestError) as exc:
            raise BridgeError.invalid_argument(str(exc)[:400], field="source") from exc
        return {"rows": rows, "usage": usage.to_dict()}

    def defaults(_payload: Mapping[str, object]) -> dict[str, object]:
        return {
            "instructions": DEFAULT_INSTRUCTIONS,
            "identity": _effective_identity(service.settings_store.load_all().assistant),
            "identity_scope": "global",
        }

    return {
        "assistant.draft_relations": generate_relations,
        "assistant.create_workspace": create_workspace,
        "assistant.list_tools": list_tools,
        "assistant.call_tool": call_tool,
        "assistant.send": send,
        "assistant.poll": poll,
        "assistant.stop": stop,
        "assistant.sessions": sessions,
        "assistant.rename": rename,
        "assistant.delete": delete,
        "assistant.resolve_sources": resolve_sources,
        "assistant.set_sources": set_sources,
        "assistant.relocate_source": relocate_source,
        "assistant.set_backup": set_backup,
        "assistant.set_identity": set_identity,
        "assistant.proposals": proposals,
        "assistant.uncertainties": uncertainties,
        "assistant.resolve_uncertainty": resolve_uncertainty,
        "assistant.job_action": job_action,
        "assistant.changes": changes,
        "assistant.resolve": resolve,
        "assistant.undo": undo,
        "assistant.compact": compact,
        "assistant.context": context,
        "assistant.defaults": defaults,
    }


__all__ = ["ASSISTANT_DIRNAME", "build_assistant_handlers", "resolve_paths"]
