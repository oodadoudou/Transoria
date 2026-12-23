"""Bridge surface for the assistant: chat sessions over a workspace of tasks, files and tables."""

from __future__ import annotations

import json
import logging

import asyncio
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from transoria.llm.client import ChatRequest
from transoria.workflows.assistant.inquiry import CLARIFY_PROMPT, EXTRACT_PROMPT, PLAN_PROMPT, digest, excerpt
from transoria.bridge.call_lock import released
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.handlers.assistant_apply import (
    Applier,
    ApplyResult,
    TaskAccess,
    alternatives,
    follow_texts,
    language,
    load_workspace,
    mark_alternatives,
    operation_detail,
    rebase_edit,
    reconcile_pending,
    restore_superseded,
    undone_texts,
    warm_books,
)
from transoria.bridge.handlers.assistant_discussion import build_discussion_handler
from transoria.bridge.handlers.assistant_log import (
    SessionLog, record_checks, record_passages, record_storage_error, request_log,
)
from transoria.bridge.handlers.assistant_refusals import handle_refusal, reopen_refusals
from transoria.bridge.handlers.assistant_store import (
    RECHECKS_FILE, LiveRequests, Session, SessionStore, gender_conflict, now, recorded_genders, visible_uncertainties,
)
from transoria.llm.client import LlmRequestError
from transoria.bridge.handlers.model_profiles import detect_context_window, proxy_aware_http_client_factory
from transoria.llm.config import ModelConfig, effective_concurrency_limit
from transoria.llm.context_window import DEFAULT_CONTEXT_WINDOW, known_context_window
from transoria.llm.tools import ChatMessage, ToolCall
from transoria.llm.usage import TokenUsage
from transoria.prompts import PromptKind
from transoria.settings import AssistantSettings
from transoria.workflows.assistant.align import (
    VALID_ROLES,
    file_sha256,
    inspect_file_source,
    suggest_workspace_roles,
)
from transoria.workflows.assistant.books import BOOK_SUFFIXES
from transoria.workflows.assistant.discussion import SharedClient
from transoria.workflows.assistant.job import (
    JobState,
    changed_versions,
    build_job,
    run_job,
)
from transoria.workflows.assistant.discussion import checked_edit
from transoria.workflows.assistant.holds import (
    BULK, implicit_rename, card_olds, confirms, decided, decision_for, introduced, makes, name_variants, narrows, next_place, old_name, redirect,
    rename_key, supports,
)
from transoria.workflows.assistant.recheck import Rechecks, certain_rename
from transoria.workflows.assistant.prompt import DEFAULT_INSTRUCTIONS, build_agent_review_prompt, build_system_prompt
from transoria.workflows.assistant.relations import (
    draft_relations, gender_conflicts, grounded_cast, is_gender, merge_cast, merge_records, pending_cast, record_lines, relation_rows,
    same_person,
)
from transoria.workflows.assistant.survey import survey_cast
from transoria.workflows.translation.review_evidence import mentions, recorded_names
from transoria.workflows.assistant.recurring import RecurringEdits
from transoria.workflows.assistant.sample_index import paired, protected_term
from transoria.workflows.assistant.renames import is_rename, name_conflict, name_renames, title_change
from transoria.workflows.assistant.sampling import same_sample_request, sample_request, sample_update
from transoria.workflows.assistant.session import (
    MAX_STEPS_PER_TURN,
    SUMMARY_LEAD,
    Reviewer,
    Saved,
    TurnContext,
    TurnUsage,
    compact_messages,
    quota_hint,
    review_key,
    run_turn,
    summary_history,
    summarize_partial_turn,
)
from transoria.workflows.assistant.storage import StorageError
from transoria.workflows.assistant.tools import (
    WORKSPACE_TOOL_SPECS, OpProposal, Proposal, RowProposal, UncertaintyProposal, run_tool, describe_arguments, user_revision,
)
from transoria.workflows.assistant.workspace import Workspace
from transoria.workflows.assistant.merge import Edit, marks, merge, quoted, rivals
from transoria.workflows.translation.review import ReviewItem, ReviewSuggestion, duplicates_translated_sentence
from transoria.workflows.translation.review_placement import Placement
from transoria.workflows.translation.review_batch import ReviewBatchOutcome, context_items, review_positions, role_swap_parts

if TYPE_CHECKING:
    from transoria.bridge.task_service import TaskService

ASSISTANT_DIRNAME = "assistant"
MAX_MESSAGE_CHARS = 20_000
TITLE_CHARS = 40
MAX_IDENTITY_CHARS = 4_000
MAX_REPORTED = 30
MAX_BRIEF_RECORDS = 8
SHORT_CHARS = 80
TABLE_SUFFIXES = (".xlsx",)

Handler = Callable[[Mapping[str, object]], dict[str, object]]


def _chat_event(event: dict) -> dict:
    """Keep warnings uniform for new events and replay, without rewriting old sessions."""
    if event.get("kind") != "warning":
        return event
    result = dict(event)
    message = result.pop("message", None)
    messages = result.get("messages")
    if isinstance(messages, str):
        messages = [messages]
    lines = [text for text in messages if isinstance(text, str) and text.strip()] if isinstance(messages, list) else []
    if not lines and isinstance(message, str) and message.strip():
        lines.append(message)
    result["messages"] = lines
    return result


def _replay_events(events: Sequence[dict], after: int) -> list[dict]:
    """Omit obsolete trace notices without changing the saved sequence or cursor."""
    visible = []
    for event in events:
        if int(event.get("seq", 0)) <= after:
            continue
        row = _chat_event(event)
        if row.get("kind") == "warning" and row["messages"]:
            row["messages"] = [line for line in row["messages"]
                               if line.strip().partition(" ")[2] != "未取得可验证的检索词，保留原建议。"]
            if not row["messages"]:
                continue
        visible.append(row)
    return visible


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
            **({"basis": basis} if (basis := workspace.name_basis(book, proposal.term, proposal.term_to, old_name({
                "term_to": proposal.term_to, "original_dst": proposal.original_dst,
                "suggested_dst": proposal.suggested_dst}))) else {}),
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


def _joined_residue(proposals: Sequence[Proposal]) -> list[Proposal]:
    """Untranslated bits of one paragraph, reported one by one, are a single edit to the reader."""
    joined: list[Proposal] = []
    at: dict[str, int] = {}
    for item in proposals:
        if not isinstance(item, ReviewSuggestion) or item.issue != "residue" or item.term or item.group or item.reference_id:
            joined.append(item)
            continue
        index = at.setdefault(item.segment_id, len(joined))
        if index == len(joined):
            joined.append(item)
            continue
        first = joined[index]
        both = (merge(first.original_dst, [Edit(first.suggested_dst, first.quotes), Edit(item.suggested_dst, item.quotes)])
                if item.original_dst == first.original_dst else None)
        if both is None:
            joined.append(item)
            continue
        joined[index] = replace(first, suggested_dst=both, quotes=tuple(dict.fromkeys((*first.quotes, *item.quotes))),
                                reason="\n".join(dict.fromkeys((*first.reason.split("\n"), item.reason))))
    return joined


def _same_change(entry: Mapping[str, object], other: Mapping[str, object]) -> bool:
    """Whether two proposal entries make the same change, so a rejected one is not proposed again."""

    if entry.get("kind") != other.get("kind") or entry.get("source") != other.get("source"):
        return False
    if entry.get("kind") == "text":
        if entry.get("segment_id") != other.get("segment_id"):
            return False
        new, prior = entry.get("suggested_dst"), other.get("suggested_dst")
        if entry.get("original_dst") != other.get("original_dst"):
            # Only a change the user turned down is looked for on later text; one they took is in that text already.
            if other.get("status") != "rejected" or not all(
                    isinstance(text, str) for text in (new, prior, entry.get("original_dst"), other.get("original_dst"))):
                return False
            # The paragraph moved on; a version the user passed over is still that version over the one they took.
            retired = bool(other.get("superseded_by"))
            mine = marks(entry["original_dst"], new, results=retired)
            return bool(mine) and mine == marks(other["original_dst"], prior, results=retired)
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


def _steps(entry: Mapping[str, object], ledger: Sequence[Mapping[str, object]]) -> dict[str, Mapping[str, object]]:
    local = str(entry["segment_id"]).split("/", 1)[-1]
    return {str(item["before"]): item for change in ledger
            if change.get("kind") == "text" and change.get("source") == entry.get("source")
            for item in change["items"] if item.get("local_id") == local and not item.get("undone")}


def _settled(entry: Mapping[str, object], ledger: Sequence[Mapping[str, object]]) -> str:
    """What the suggestion's paragraph reads after the edits accepted in this session since its text."""
    steps, latest, seen = _steps(entry, ledger), str(entry["original_dst"]), set()
    while latest in steps and latest not in seen:
        seen.add(latest)
        latest = str(steps[latest]["after"])
    return latest


def _stuck(entry: dict[str, object], ledger: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Moved as far as it can go; left beside an accepted edit, it is shown against the text for the user to redo."""
    moved = _advance(entry, ledger)[0]
    latest = _settled(moved, ledger)
    return moved if latest == moved["original_dst"] else {**moved, "conflict_dst": latest}


def _advance(entry: dict[str, object], ledger: Sequence[Mapping[str, object]]) -> tuple[dict[str, object], str]:
    """The suggestion moved along the edits accepted in this session, as far as its own place stays free.

    Also returns the id of the accepted suggestion that rewrote its place, if one did.
    """
    steps = _steps(entry, ledger)
    base, wanted, seen, winner = str(entry["original_dst"]), str(entry["suggested_dst"]), set(), ""
    while base in steps and base not in seen:
        seen.add(base)
        after, by = str(steps[base]["after"]), str(steps[base].get("proposal") or "")
        if rivals(base, after, wanted):
            winner = by
            break
        moved = merge(base, [Edit(after, tuple(steps[base].get("quotes") or ())), quoted(entry, wanted)])
        if moved is None:
            # Beside what the user accepted: it may be the same word, so it is not moved over unseen.
            break
        base, wanted = after, moved
    if base == entry["original_dst"]:
        return entry, winner
    return {**entry, "original_dst": base, "suggested_dst": wanted}, winner


def _carried(entry: dict[str, object], proposal: Proposal, live: str, ledger: Sequence[Mapping[str, object]]):
    """A finding that arrives after edits the user accepted here, moved onto the text they left.

    Returns (entry, proposal, winner): unchanged when the paragraph moved any other way, and with the accepted
    suggestion's id as ``winner`` when the finding rewrites the place that suggestion rewrote.
    One left beside an accepted edit comes back with ``conflict_dst``; the caller never saves an unchanged finding
    as pending, since that would bring the old text back.
    """
    moved, winner = _advance(entry, ledger)
    if winner:
        return moved, proposal, winner
    wanted = str(moved["suggested_dst"])
    if moved["original_dst"] != live and _settled(moved, ledger) == live:
        return {**moved, "conflict_dst": live}, proposal, ""
    if (moved is entry or moved["original_dst"] != live or wanted == live
            or duplicates_translated_sentence(live, wanted, str(entry.get("src") or ""))):
        return entry, proposal, ""
    if isinstance(proposal, ReviewSuggestion):
        proposal = replace(proposal, original_dst=live, suggested_dst=wanted)
    return moved, proposal, ""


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

_RESUME_JOB = {"继续全书校对", "继续整书任务", "断点续查", "从断点继续", "续查未完成区间", "继续未完成", "续查",
               "resume whole-book review"}


def _is_resume(text: str) -> bool:
    return text.strip().rstrip("。.!！").casefold() in _RESUME_JOB


def _name_conflict(
    proposal: Proposal, entry: Mapping[str, object], known: dict[tuple[str, str], str]
) -> UncertaintyProposal | None:
    if not isinstance(proposal, ReviewSuggestion) or not is_rename(entry):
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
        base=proposal.original_dst,
        term=proposal.term,
        claim=f"{proposal.term}/{settled}/{proposal.term_to}",
    )


def _awaiting_mapping(item, questions, decisions, answering: str = "") -> bool:
    """An in-flight response can arrive on either side of the question being saved."""
    for q in questions:
        if (not q.get("consistency") or q.get("status") != "open" or q.get("source") != item.get("source")
                or not (term := q.get("term")) or decided(decisions, q.get("work", ""), term)):
            continue
        if answering and q.get("id") == answering and item.get("segment_id") == q.get("segment_id"):
            continue
        if item.get("term") == term:
            return True
        if term in (item.get("src") or "") and any(
            form and item["original_dst"].count(form) != item["suggested_dst"].count(form)
            for form in q.get("candidates") or ()
        ):
            return True
    return False


def _standards(questions, decisions, book: str) -> dict[str, str]:
    return {q["term"]: decided(decisions, q.get("work", ""), q["term"]) or q["candidates"][0]
            for q in questions if q.get("consistency") and q.get("source") == book and q.get("term")
            and q.get("candidates") and q.get("status") != "edited"}


def _place(segment: Segment) -> dict[str, object]:
    return {"segment_id": segment.segment_id, "ref_segment_id": segment.ref_segment_id, "src": segment.src, "dst": segment.dst}


def _gender_question(first: Mapping[str, object], other: Mapping[str, object]) -> UncertaintyProposal:
    name = first["name"] + (f"（{first['translation']}）" if first["translation"] else "")
    return UncertaintyProposal(
        segment_id=str(first["evidence_id"]), question=f"「{name}」的性别以哪条原文为准？",
        reason="；".join(f"{row['relation']}：「{row['quote']}」" for row in (first, other)), relations=(first, other),
    )


def _close_settled(questions: Sequence[dict[str, object]], source: Mapping[str, object]) -> bool:
    """Close gender questions about a person whose gender the user has just confirmed."""
    confirmed = [row for row in relation_rows(source.get("core_relations")) if is_gender(row)]
    closed = False
    for item in questions:
        if item.get("status") != "open" or not item.get("relations") or item.get("source") != source["id"]:
            continue
        if row := next((row for row in confirmed if any(same_person(row, known) for known in item["relations"])), None):
            item["status"], item["resolution"], closed = "relation_confirmed", f"{row['name']} · {row['relation']}", True
    return closed


def _awaiting_terms(questions, decisions) -> bool:
    return any(q.get("consistency") and q.get("status") == "open" and q.get("term")
               and not decided(decisions, q.get("work", ""), q["term"]) for q in questions)


def _recheckable(job: JobState | None) -> set[str]:
    """Only the job's own reviewed paragraphs are judged again; the rest get a decision in their normal review."""
    if job is None or (job.issues and "name" not in job.issues):
        return set()
    return {sid for books in job.coverage.reviewed_by_check.values() for ids in books.values() for sid in ids}


def _recheck_held(job: JobState | None) -> bool:
    # A paused job or a spent budget waits for the user and never starts model calls on its own.
    return job is not None and (job.status == "paused" or 0 < job.budget_tokens <= job.tokens_used)


def _rechecks(session: Session, store: SessionStore) -> Rechecks:
    def covered() -> set[tuple[str, str, str]]:
        with session.store_lock:
            proposals = store.read_proposals(session)[0]
        return {(str(p["segment_id"]), str(p["term"]), str(p.get("term_to") or "")) for p in proposals
                if p.get("status") == "pending" and not p.get("stale") and p.get("term")}

    return Rechecks(session.directory / RECHECKS_FILE, session.recheck_lock, covered)


def _vouched(workspace: Workspace, book: str, term: str, name: str) -> bool:
    """An existing spelling can be attested even when other sentences use a pronoun.

    This only gates incidental use. It never creates a confirmed decision or schedules a rename.
    """
    target = workspace.confirmed_name(book, term)
    if target:
        return target == name
    index = workspace.review_index(book)
    return index.count(name) > 1 and all(term in row.src for row in index.rows if name in row.dst)


def _unconfirmed_name(
    entry: Mapping[str, object], variants: Mapping[str, set[tuple[str, str]]], workspace: Workspace,
) -> UncertaintyProposal | None:
    for term, name in sorted(introduced(entry, variants)):
        book = str(entry.get("source") or "")
        target = workspace.confirmed_name(book, term)
        if not _vouched(workspace, book, term, name):
            return UncertaintyProposal(
                segment_id=str(entry["segment_id"]), question=f"{term}：未确认的译名「{name}」",
                reason=str(entry.get("reason") or ""), candidates=tuple(dict.fromkeys(filter(None, (target, name)))),
                replacements=(str(entry["suggested_dst"]),), base=str(entry["original_dst"]), term=term,
            )
    return None


def _settle_renames(
    proposals: list[dict[str, object]], questions: list[dict[str, object]], decisions: Sequence[Mapping[str, object]],
    *, answered: dict[str, object], chosen: str, rejected: Sequence[Mapping[str, object]], warnings: list[str],
    ledger: Sequence[Mapping[str, object]] = (),
) -> int:
    """Bring pending and held renames in line with the user's latest name decisions."""
    def release(question: dict[str, object], choice: str) -> int:
        """Release the positions whose own paragraph still shows the decided source word."""
        unsupported = []
        released = 0
        for row in question.pop("held", []):
            moved = redirect(row, choice) if supports(row, str(row.get("term") or "")) else None
            if moved is not None:
                # Edits accepted while it was held changed its paragraph.
                moved = _stuck(moved, ledger)
            if moved is None:
                unsupported.append(row)
            elif not any(_same_change(moved, old) for old in [*rejected, *(
                    old for old in proposals if old.get("status") in {"pending", "accepted"})]):
                proposals.append({**moved, "status": "pending", "basis": "decision"})
                released += 1
        if unsupported:
            _refocus(question, unsupported)
        return released

    outdated = 0
    redundant: list[dict[str, object]] = []
    for item in proposals:
        if item.get("status") != "pending" or item.get("basis") not in (None, "decision") or not (key := rename_key(item)):
            continue
        choice = decided(decisions, key[0], key[1])
        if not choice:
            continue
        moved = redirect(item, choice) if choice != key[2] else dict(item)
        if moved is None:
            # The earlier suggestion can no longer follow the user's choice; never apply it silently.
            item["stale"] = True
            outdated += 1
        elif any(_same_change(moved, old) for old in [*rejected, *(
                old for old in proposals if old is not item and old.get("status") in {"pending", "accepted"})]):
            redundant.append(item)
        else:
            # Only the spelling follows the decision; the claim about who is meant stays the model's until confirmed.
            item.update(moved, basis="decision" if confirms(decisions, key) else item.get("basis"))
    proposals[:] = [item for item in proposals if not any(item is old for old in redundant)]
    if outdated:
        warnings.append(f"{outdated} 条待审改名无法按新译名改写，已标为过期。")
    released = release(answered, chosen)
    for question in questions:
        key = question.get("hold")
        if question is answered or question.get("status") != "open" or not key:
            continue
        if confirms(decisions, key) and (choice := decided(decisions, key[0], key[1])):
            released += release(question, choice)
            if not question.get("held"):
                question["status"] = "term_decided"
                question["resolution"] = f"{key[1]} → {choice}"
    return released


def _refocus(question: dict[str, object], rows: list[dict[str, object]]) -> None:
    """Point a hold question at the positions it still holds, so a manual edit lands on one of them."""
    first = rows[0]
    question.update(
        held=rows, segment_id=first["segment_id"], src=first.get("src", ""), dst=first.get("original_dst", ""),
        source=first.get("source"), source_label=first.get("source_label", ""), reason=first.get("reason", ""),
        missing_evidence=f"{len({row['segment_id'] for row in rows})} 段相同改名，译名对应关系尚未确认。",
    )


def _spelling_warning(item: Mapping[str, object], key: tuple[str, ...], workspace: Workspace) -> str:
    _, term, new, old = key
    book = str(item.get("source") or "")
    if (len(old) < 2 or not item.get("src") or workspace.confirmed_name(book, term) == new
            or item.get("basis") or term == old):
        return ""
    prior = workspace.spelling_count(book, term, old)
    if prior < 5:
        return ""
    proposed = workspace.spelling_count(book, term, new)
    if prior < 3 * max(proposed, 1):
        return ""
    return f"原文含「{term}」的段落中，「{old}」有 {prior} 段，「{new}」有 {proposed} 段。请核对是否指同一对象。"


def _hold_repeated_renames(
    items: list[dict[str, object]], questions: list[dict[str, object]], workspace: Workspace,
) -> tuple[list[dict[str, object]], set[str], int]:
    """Move pending renames the user has not confirmed, once repeated, into one open question per rename."""
    groups: dict[tuple[str, str, str, str], list[dict[str, object]]] = {}
    for item in items:
        if item.get("status") == "pending" and not item.get("basis") and (key := rename_key(item)):
            groups.setdefault(key, []).append(item)
    open_holds = {tuple(q["hold"]): q for q in questions if q.get("status") == "open" and q.get("hold")}
    moved: set[str] = set()
    asked = 0
    for key, rows in groups.items():
        question = open_holds.get(key)
        warning = ""
        if question is None and len({row["segment_id"] for row in rows}) < BULK:
            warning = _spelling_warning(rows[0], key, workspace)
            if not warning:
                continue
        if question is None:
            first = rows[0]
            segment = workspace.get(str(first["segment_id"]))
            question = {
                "id": uuid.uuid4().hex[:12], "status": "open", "at": now(),
                "source": first.get("source"), "source_label": first.get("source_label", ""),
                "work": first.get("work", ""), "segment_id": first["segment_id"],
                "src": segment.src if segment else "", "dst": first.get("original_dst", ""),
                "question": f"{key[1]}：{key[3]} → {key[2]}" if key[3] else f"{key[1]} → {key[2]}",
                "reason": first.get("reason", ""),
                "candidates": [key[2]], "term": key[1], "hold": list(key), "held": [],
            }
            questions.append(question)
            open_holds[key] = question
            asked += 1
        held = question["held"]
        for row in rows:
            if not any(_same_change(row, old) for old in held):
                held.append(row)
            moved.add(str(row["id"]))
        question["missing_evidence"] = warning or f"{len({row['segment_id'] for row in held})} 段相同改名，译名对应关系尚未确认。"
    return [item for item in items if item.get("id") not in moved], moved, asked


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
    store.drop_abandoned()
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
            event = {"seq": len(session.events) + 1, "kind": kind, "at": now(), **data}
            session.events.append(_chat_event(event))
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
        with session.lock:
            workspace.sync_relations(session.sources)
        for update in session.text_updates:
            workspace.apply_revision(*update)
        if consume:
            session.text_updates.clear()

    def refresh(session: Session, workspace: Workspace) -> None:
        with session.store_lock:
            sync_edits(session, workspace)
            # Every request states the user's latest decisions, including ones made during a run.
            questions, decisions = store.read_uncertainties(session)
            workspace.decisions = tuple(decisions)
            workspace.consistency_terms.clear()
            for item in questions:
                if (item.get("consistency") and item.get("term") and item.get("status") == "open"
                        and not decided(decisions, item.get("work", ""), item["term"])):
                    workspace.consistency_terms.setdefault(item["source"], set()).add(item["term"])

    def save(
        session: Session, workspace: Workspace, proposals: Sequence[Proposal], *, worker: bool = True,
        expected_revision: int | None = None, verified_spellings: frozenset[str] = frozenset(),
        user_supplied: bool = False, answering: str = "",
    ) -> Saved:
        conflicts: list[UncertaintyProposal] = []
        with session.store_lock:
            exact = expected_revision is not None
            if exact and expected_revision != session.edit_revision:
                raise BridgeError.invalid_argument("校对期间正文已变动，请再次核对。")
            sync_edits(session, workspace, consume=worker)
            questions, decisions = store.read_uncertainties(session)
            # A decision made while this turn runs must already count for its later batches.
            workspace.decisions = tuple(decisions)
            items, rejected = store.read_proposals(session)
            skipped: list[Proposal] = []
            entry_of: dict[str, Proposal] = {}
            waiting = [row for q in questions if q.get("status") == "open" for row in q.get("held") or []]
            # Held renames are still the current claim for their name; a rival one must conflict.
            known = name_renames([*items, *waiting])
            standards = {book: _standards(questions, decisions, book) for book in workspace.books}
            for proposal in _joined_residue(proposals):
                entry = _proposal_entry(proposal, workspace)
                if exact and isinstance(proposal, ReviewSuggestion):
                    live = workspace.get(proposal.segment_id)
                    if not live or live.dst != proposal.original_dst:
                        raise BridgeError.invalid_argument("译文已变化，请重新生成建议。")
                if user_supplied:
                    entry["user_supplied"] = True
                elif any(_same_change(entry, old) for old in rejected):
                    skipped.append(proposal)
                    continue
                if entry["kind"] == "text":
                    segment = workspace.get(entry["segment_id"])
                    if segment and segment.dst != entry["original_dst"]:
                        entry, proposal, winner = _carried(entry, proposal, segment.dst, store.read_changes(session))
                        if winner and any(old.get("id") == winner and old.get("status") == "accepted" for old in items):
                            # A late version of a place the user already settled: kept as history, back on undo.
                            if not any(_same_change(entry, old) for old in rejected):
                                rejected.append({**entry, "status": "rejected", "superseded_by": winner, "reported": True})
                            skipped.append(proposal)
                            continue
                    if (not segment or segment.dst != entry.get("conflict_dst", entry["original_dst"])
                            or any(_same_change(entry, old) for old in items if old.get("status") in {"accepted", "pending"})
                            or any(_same_change(entry, old) for old in waiting)):
                        # A response can arrive after the translator applied an edit.
                        skipped.append(proposal)
                        continue
                    if not user_supplied and _awaiting_mapping(entry, questions, decisions, answering):
                        # Keep the paid coverage. The decision's targeted recheck owns this name.
                        skipped.append(proposal)
                        continue
                    if (isinstance(proposal, ReviewSuggestion) and not user_supplied and (worker or standards.get(segment.book))
                            and proposal.segment_id not in verified_spellings):
                        before, after = proposal.original_dst, proposal.suggested_dst
                        forms = standards[segment.book]
                        question = workspace.review_index(segment.book).question(proposal, segment, forms)
                        if question:
                            choice = workspace.confirmed_name(segment.book, question.term)
                            if not choice or choice != question.candidates[-1]:
                                if not choice:
                                    conflicts.append(question)
                                skipped.append(proposal)
                                continue
                        if protected_term(before, after, segment.src, forms):
                            skipped.append(proposal)
                            continue
                book = workspace.books.get(str(entry.get("source")))
                if book and isinstance(proposal, ReviewSuggestion) and proposal.segment_id in verified_spellings:
                    if decided(decisions, book.work, proposal.term) != proposal.term_to:
                        skipped.append(proposal)
                        continue
                    entry["basis"] = "decision"
                scoped = known
                if book and isinstance(proposal, ReviewSuggestion) and proposal.term:
                    forms = {dst for src, dst in book.core_names if src == proposal.term}
                    if forms:
                        # Two confirmed variants may be intentional. Never choose by insertion order.
                        scoped = {(book.work, proposal.term): next(iter(forms))} if len(forms) == 1 else {}
                if (entry.get("basis") in (None, "decision") and (key := rename_key(entry))
                        and (choice := decided(decisions, key[0], key[1]))):
                    if exact and choice != key[2]:
                        raise BridgeError.invalid_argument("译名决定已变化，请重新生成建议。")
                    if choice != key[2]:
                        # The user already chose another name for this source word; never offer a rival one.
                        moved = redirect(entry, choice)
                        if moved is None or any(_same_change(moved, old) for old in [*items, *rejected]):
                            skipped.append(proposal)
                            continue
                        entry = moved
                        if isinstance(proposal, ReviewSuggestion):
                            proposal = replace(proposal, suggested_dst=moved["suggested_dst"], term_to=choice,
                                               group=str(moved.get("group") or proposal.group))
                    # Whether this old spelling is the decided role is the user's call, not the model's.
                    entry = {**entry, "basis": "decision" if entry.get("basis") == "decision" or confirms(decisions, key) else None}
                # A user decision outranks any pending or held claim for the same name.
                conflict = None if entry.get("basis") == "decision" else _name_conflict(proposal, entry, scoped)
                if conflict:
                    skipped.append(proposal)
                    conflicts.append(conflict)
                    continue
                items = [item for item in items if not (item.get("status") == "pending" and _replaces(entry, item))]
                items.append(entry)
                entry_of[str(entry["id"])] = proposal
            # Reconcile after validating the whole batch. A later name claim can also affect an earlier pronoun fix.
            variants = name_variants([row for row in [*items, *waiting] if row.get("status") in {"pending", "accepted"}])
            incoming = name_variants([row for row in items if row["id"] in entry_of])
            mappings = None
            kept = []
            for item in items:
                index = variants if item["id"] in entry_of else incoming
                if index and item.get("status") == "pending" and (question := _unconfirmed_name(item, index, workspace)):
                    if mappings is None:
                        mappings = list({key for row in [*items, *waiting] if not row.get("basis")
                                         and not row.get("stale") and "conflict_dst" not in row
                                         and row.get("status") == "pending" and (key := rename_key(row))})
                    if key := implicit_rename(item, mappings):
                        kept.append({**item, "term": key[1], "term_to": key[2]})
                        continue
                    if original := entry_of.pop(item["id"], None):
                        skipped.append(original)
                    conflicts.append(question)
                else:
                    kept.append(item)
            items, moved, asked = _hold_repeated_renames(kept, questions, workspace)
            if moved:
                store.write_uncertainties(session, questions, decisions)
            store.write_proposals(session, items, rejected)
        if conflicts:
            asked += save_uncertainties(session, workspace, conflicts)
        held = tuple(proposal for eid, proposal in entry_of.items() if eid in moved)
        pending = tuple(proposal for eid, proposal in entry_of.items() if eid not in moved)
        if moved:
            emit(session, "uncertainties", {"count": len(moved)})
        emit(session, "proposals", {"count": len(pending)})
        return Saved(pending=pending, skipped=tuple(skipped), held=held, questions=asked)

    def save_uncertainties(
        session: Session, workspace: Workspace, uncertainties: Sequence[UncertaintyProposal]
    ) -> int:
        added = 0
        updated = False
        with session.store_lock:
            sync_edits(session, workspace, consume=False)
            items, decisions = store.read_uncertainties(session)
            existing_keys = {(str(item.get("segment_id", "")), str(item.get("question", ""))) for item in items}
            for item in uncertainties:
                if item.consistency:
                    live = workspace.get(item.segment_id)
                    if not live or live.dst != item.base or not paired(live) or item.term not in live.src:
                        continue
                    # One decision per book and spelling across batches and resumptions.
                    # Keep all alternatives, but never reopen a closed question.
                    book = item.segment_id.split("/", 1)[0]
                    if decision_for(decisions, workspace.books[book].work, item.term):
                        continue
                    previous = next((q for q in reversed(items) if q.get("source") == book and q.get("consistency")
                                     and q.get("term") == item.term), None)
                    if previous:
                        variants = previous["candidates"]
                        if previous["status"] == "open":
                            for candidate in item.candidates:
                                if candidate not in variants:
                                    variants.append(candidate)
                                    updated = True
                        continue
                key = (item.segment_id, item.question)
                if key in existing_keys:
                    continue
                if item.relations:
                    # One question per person, whichever of their records comes first this time.
                    book = item.segment_id.split("/", 1)[0]
                    with session.lock:
                        known = [row for row in relation_rows(session.source(book).get("core_relations")) if is_gender(row)]
                    for q in items:
                        if q.get("source") == book and q.get("status") in {"open", "kept"}:
                            known.extend(q.get("relations") or ())
                    if any(same_person(row, other) for row in item.relations for other in known):
                        continue
                segment = workspace.get(item.segment_id)
                if item.context_quote:
                    neighbor = workspace.get(item.context_segment_id)
                    if (not segment or (item.evidence not in segment.dst and item.evidence not in segment.src)
                            or not neighbor or item.context_quote not in neighbor.dst):
                        continue
                replacements = list(item.replacements)
                if segment and item.base and segment.dst != item.base:
                    # The translator changed this paragraph while the review ran. Carry each option
                    # onto the current text, and drop any that touches what the translator changed.
                    replacements = [text for option in replacements
                                    if (text := rebase_edit(item.base, option, segment.dst)) is not None]
                existing_keys.add(key)
                book = item.segment_id.split("/", 1)[0]
                info = workspace.books.get(book)
                if item.claim:
                    shared = next((q for q in reversed(items) if q.get("source") == book and q.get("claim") == item.claim
                                   and q.get("status") != "edited"), None)
                    if shared:
                        if shared["status"] == "open" and segment and all(
                                place["segment_id"] != item.segment_id for place in [shared, *shared.get("places", [])]):
                            shared.setdefault("places", []).append(
                                {**_place(segment), "replacements": replacements, "reason": item.reason})
                            updated = True
                        continue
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
                        "replacements": replacements,
                        "evidence": item.evidence,
                        "question": item.question,
                        "reason": item.reason,
                        "missing_evidence": item.missing_evidence,
                        "candidates": list(item.candidates),
                        **({"consistency": True} if item.consistency else {}),
                        **({"claim": item.claim} if item.claim else {}),
                        **({"relations": [dict(row) for row in item.relations]} if item.relations else {}),
                        **({"usages": [dict(row) for row in item.usages]} if item.usages else {}),
                        **({"places": [_place(workspace.get(sid)) for sid in item.others]} if item.others else {}),
                        **({"term": item.term} if item.term else {}),
                    }
                )
                added += 1
            if added or updated:
                store.write_uncertainties(session, items, decisions)
        if added or updated:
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
        recurring_versions: dict[str, tuple[object, ...]] = {}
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
                    if (not segment or segment.book != book_id
                            or row["quote"] not in (segment.src if row["basis"] == "src" else segment.dst)):
                        continue
                    if row["translation"] in segment.dst or workspace.spelling_count(book_id, row["name"], row["translation"]):
                        rows.append(row)
                    elif is_gender(row):
                        rows.append({**row, "translation": ""})
                cast[book_id] = rows
                if source.get("relation_drafts"):
                    source["relation_drafts"] = rows

        def publish_cast(changed: set[str]) -> None:
            with session.lock:
                for source in session.sources:
                    key = str(source["id"])
                    if key in changed and (source.get("pair_with") or "") == workspace.books[key].pair_with:
                        source["relation_drafts"] = pending_cast({**source, "relation_drafts": cast[key]})
                        cast[key] = source["relation_drafts"]
            store.persist(session)
            questions = [_gender_question(*pair) for key in sorted(changed) for pair in gender_conflicts(cast[key])]
            if questions:
                save_uncertainties(session, workspace, questions)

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
                publish_cast(changed)

        async def consult(payload: dict, on_usage, request: str) -> str:
            started = time.monotonic()
            extracting = payload.get("phase") == "extract"
            prompt = {"extract": EXTRACT_PROMPT, "clarify": CLARIFY_PROMPT}.get(payload.get("phase"), PLAN_PROMPT)
            evidence = ([c["id"] for c in payload["cases"]] if extracting else
                        list(dict.fromkeys(row[0] for case in payload["cases"]
                                           for examples in case["examples"].values() for row in examples)))
            store.log_review(session, {"id": request, "event": "sent", "job": session.activity.get("job_id", ""),
                                       "reason": "trace" if extracting else "investigation", "targets": [], "context": evidence,
                                       "prompt": digest([prompt, payload])})
            result = {"id": request, "event": "failed"}
            usage = TokenUsage()
            try:
                with SessionLog(session, "review", request, stage="trace" if extracting else "investigation").scope():
                    response = await client.chat(ChatRequest(
                        model=model, system_prompt=prompt, user_prompt=json.dumps(payload, ensure_ascii=False),
                        log_label="assistant investigation"))
                usage = response.usage
                result.update(event="done", reply_chars=len(response.content), reviewed=[])
                return response.content
            except BaseException as exc:
                result["code"] = getattr(exc, "code", "") or type(exc).__name__
                if isinstance(getattr(exc, "usage", None), TokenUsage):
                    usage = exc.usage
                raise
            finally:
                on_usage(usage)
                store.log_review(session, {**result, "seconds": round(time.monotonic() - started, 1), **usage.to_dict()})

        async def survey(book: str, on_usage) -> None:
            with session.lock:
                source = session.source(book)
                if source.get("cast_surveyed") is True:
                    return
                cast[book] = pending_cast(source)
            rows = [row for row in workspace.book_segments(book) if paired(row)]
            if not rows:
                return
            with session.lock:
                # Replacing the book or its pairing removes this mark, and with it the claim to the result.
                source["cast_surveyed"] = "running"
            survey_scope = note_scope(book)

            def observe(row, fact: str, quote: str) -> None:
                with session.lock:
                    if (session.source(book).get("cast_surveyed") != "running" or session.stop.is_set()
                            or survey_scope != note_scope(book) or workspace.get(row.segment_id) != row):
                        return
                    prior = current_notes(book, survey_scope, ())
                    if any(n.get("narration") == "book" for n in prior):
                        return
                    prior.append(frame_note(row, "book", fact, quote, survey_scope))
                    session.review_notes[book] = prior
                store.persist(session)

            baseline = cast[book]
            emit(session, "doing", {"what": "cast", "book": book})

            def publish_progress(done: int, total: int, records: list[dict[str, object]]) -> None:
                with session.store_lock:
                    with session.lock:
                        current = session.source(book)
                        if current.get("cast_surveyed") != "running" or session.stop.is_set():
                            return
                        merged = merge_records([*baseline, *records])
                        # Reapply any decisions made while other groups were still reading.
                        merged = pending_cast({**current, "relation_drafts": merged})
                        changed = merged != pending_cast(current)
                        cast[book] = merged
                    if changed:
                        publish_cast({book})
                emit(session, "doing", {"what": "cast", "book": book, "done": done, "total": total})

            request, started, spent = uuid.uuid4().hex[:12], time.monotonic(), []

            def counted(usage: TokenUsage) -> None:
                spent.append(usage)
                on_usage(usage)

            def finished(event: str, **extra) -> None:
                store.log_review(session, {"id": request, "event": event, "seconds": round(time.monotonic() - started, 1),
                                           **sum(spent, TokenUsage()).to_dict(), **extra})
                with session.lock:
                    if session.doing.get("what") == "cast" and session.doing.get("book") == book:
                        session.doing = {"what": "loading"}

            store.log_review(session, {"id": request, "event": "sent", "job": session.activity.get("job_id", ""),
                                       "reason": "cast", "targets": []})
            try:
                with SessionLog(session, "review", request, stage="cast").scope():
                    await survey_cast(client, model, rows, counted, concurrency=effective_concurrency_limit(model),
                                      stopped=session.stop.is_set, on_progress=publish_progress, on_narration=observe)
            except BaseException as exc:
                finished("failed", code=getattr(exc, "code", "") or type(exc).__name__)
                with session.lock:
                    source = session.source(book)
                    if source.get("cast_surveyed") == "running":
                        if isinstance(exc, ValueError) and not session.stop.is_set():
                            # The model cannot answer in this form; don't ask again on every resume.
                            source["cast_surveyed"] = True
                        else:
                            source.pop("cast_surveyed")
                raise
            finished("done")
            with session.lock:
                source = session.source(book)
                if source.get("cast_surveyed") != "running":
                    return
                source["cast_surveyed"] = True
                cast[book] = pending_cast(source)
            store.persist(session)

        def suggest_attested_names(book: str, outcome: ReviewBatchOutcome) -> None:
            # The proposed edit itself is never evidence. Require independent, already translated occurrences.
            previous = cast[book]
            for edit in outcome.suggestions:
                name, dst = edit.term, edit.term_to
                if (edit.issue != "name" or edit.reference_id or edit.segment_id not in outcome.reviewed
                        or not (2 <= len(name) <= 64 and 2 <= len(dst) <= 64)
                        or dst in edit.original_dst or title_change(edit.original_dst, edit.suggested_dst)
                        or any(r["name"] == name for r in cast[book])
                        or any(n == name for n, _ in workspace.books[book].core_names)
                        or workspace.spelling_count(book, name, dst) < 2):
                    continue
                evidence = next((r for r in workspace.book_segments(book) if r.segment_id != edit.segment_id
                                 and r.alignment_reliable and not r.source_candidates
                                 and name in r.src and dst in r.dst), None)
                if evidence and (row := grounded_cast((evidence.segment_id, name, dst, "", ""), evidence.src, evidence.dst)):
                    cast[book] = merge_cast(cast[book], {**row, "kind": "term"})
            if cast[book] != previous:
                publish_cast({book})

        def note_scope(book: str) -> str:
            info = workspace.books[book]
            ref = workspace.books.get(info.pair_with)
            return digest([info.work, info.content_hash, info.pair_with, ref.content_hash if ref else "",
                           info.core_relations, workspace.decisions, session.identity, session.steering])

        def current_notes(book: str, scope: str, hidden) -> list[dict]:
            return [n for n in session.review_notes.get(book, ()) if n.get("scope") == scope
                    and n["id"] not in hidden and (row := workspace.get(n["id"])) and row.book == book
                    and (n["quote"] in row.dst if n.get("narration") else paired(row) and n["quote"] in row.src)
                    and digest([row.src, row.dst]) == n["stamp"]]

        def frame_note(row, level: str, fact: str, quote: str, scope: str) -> dict:
            return {"id": row.segment_id, "key": "", "fact": fact, "quote": quote, "scope": scope,
                    "narration": "book" if level == "book" else f"chapter:{row.chapter}",
                    "stamp": digest([row.src, row.dst])}

        feedback_by_book = {}

        async def review_group(
            positions: Sequence[int], brief: str, on_usage, *, issues: Sequence[str] = (), context: int = 0,
            can_widen: bool = True, reason: str = "", request: str = "", parent: str = "", bare: bool = False,
            hidden: frozenset[str] = frozenset(), select: Sequence[Placement] = (),
            context_names: Mapping[str, str] | None = None, probes: Mapping[str, dict] | None = None,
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
                    recurring_versions.pop(book, None)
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
            # A context/format follow-up may start after the user edits the graph.
            with session.lock:
                workspace.sync_relations(session.sources)
                cast[first.book] = pending_cast(session.source(first.book))
            info = workspace.books[first.book]
            if info.core_relations:
                brief += "\n本书用户确认的核心关系（优先于人物记录）： " + "；".join(info.core_relations)
            collect = not select and "name" in issues and not session.steering
            relevant, facts = [], []
            frames = {}
            scope = note_scope(first.book)
            identities = list(workspace.review_names(first.book))
            book_rows = snapshots[first.book]
            local_group = [local_positions[position] for position in positions]
            if not select:
                text = "\n".join(f"{workspace.segments[pos].src}\n{workspace.segments[pos].dst}" for pos in positions)
                gendered = {name for row in cast[first.book] if is_gender(row) for name in recorded_names(row)}
                # Dialogue and pronouns can continue across a file boundary.
                # Match nearby actors without treating them as the referent.
                adjacent = [] if bare else context_items(
                    book_rows, local_group, {book_rows[i].segment_id for i in local_group},
                    hidden=hidden, continuous=True,
                )
                scene = "\n".join(f"{r.src}\n{r.dst}" for r in adjacent if not r.candidates)
                direct, nearby, related = [], [], []
                for row in cast[first.book]:
                    sid = row["evidence_id"]
                    origin = workspace.get(sid)
                    if (not origin or origin.book != first.book or sid in hidden
                            or row["quote"] not in (origin.src if row["basis"] == "src" else origin.dst)):
                        continue
                    if row["basis"] == "src" and row["translation"]:
                        identities.append((row["name"], row["translation"]))
                    if bare:
                        # The local identity check can still use the mapping without sending its witness.
                        continue
                    if mentions(text, recorded_names(row), gendered):
                        direct.append(row)
                    elif mentions(scene, recorded_names(row), gendered):
                        nearby.append(row)
                    elif row["related"] and mentions(text, [row["related"]], gendered):
                        related.append(row)
                # A directly named animal/alias is as relevant as a gender. Never displace
                # direct evidence with records in which someone is merely the other party.
                relevant = direct + nearby + related[:max(0, MAX_BRIEF_RECORDS - len(direct))]
                if relevant:
                    brief += ("\n人物记录（用户尚未确认）。只按引文判断，称谓可能指不同对象。"
                              "先检查人物、宠物或绰号是否被当作普通词。别名、视角或指代有冲突时取证，不凭共现改写。\n"
                              + "\n".join(f"[{row['evidence_id']}] {line}" for row, line in zip(relevant, record_lines(relevant))))
                with session.lock:
                    observations = () if bare else current_notes(first.book, scope, hidden)
                    facts = [[n["id"], n["fact"], n["quote"]] for n in observations if not n.get("narration")
                             and (n["key"] in text or n["key"] in scene or any(n["key"] in recorded_names(r) for r in direct))]
                    chapters = {f"chapter:{workspace.segments[pos].chapter}" for pos in positions}
                    frames = {n["narration"]: n for n in observations if n.get("narration") in chapters | {"book"}}
                if frames:
                    brief += "\n叙事观察（未确认，可修正；用户要求和当前场景证据优先，勿套用于对白或其他视角）：" + json.dumps(
                        [[key, n["id"], n["fact"], n["quote"]] for key, n in frames.items()], ensure_ascii=False)
                if facts:
                    brief += "\n同书取证笔记（未确认，逐条比对原文，用户要求优先）：" + json.dumps(
                        facts, ensure_ascii=False)
            request, started, spent = request or uuid.uuid4().hex[:12], time.monotonic(), []
            if recurring:
                with session.store_lock:
                    version = store.proposal_version(session, first.book)
                    rebuild = recurring_versions.get(first.book) != version
                    if rebuild:
                        items, rejected = store.read_proposals(session)
                if rebuild:
                    recurring.refresh(first.book, mark_alternatives(items, include_hunks=False), rejected)
                    recurring_versions[first.book] = version
                    feedback_by_book[first.book] = [
                        [item["segment_id"], item["term"], item["term_to"], status]
                        for group, status in ((items, "采纳"), (rejected, "拒绝")) for item in group
                        if item.get("source") == first.book and item.get("term") and item.get("term_to")
                        and item.get("segment_id") and (status == "拒绝" or item.get("status") == "accepted")]
                if not select and not bare:
                    history = [entry for entry in feedback_by_book.get(first.book, ())
                               if entry[0] not in hidden and entry[1] in text]
                    if history:
                        brief += "\n用户对具体位置的反馈（不代表全书决定）：" + json.dumps(
                            history[-MAX_BRIEF_RECORDS:], ensure_ascii=False)

            sent_alone = False

            def sent(context_ids: Sequence[str], digest: str) -> None:
                nonlocal sent_alone
                sent_alone = (len(positions) == 1 and not context_ids
                              and (bare or not (relevant or facts or frames or passages[0].source_candidates)))
                store.log_review(session, {
                    "id": request, "parent": parent, "event": "sent", "job": session.activity.get("job_id", ""),
                    "reason": reason, "targets": [workspace.segments[pos].segment_id for pos in positions],
                    "context": list(context_ids), "issues": list(issues), "prompt": digest,
                    "cast_evidence": list(dict.fromkeys(r["evidence_id"] for r in relevant)),
                    "note_evidence": list(dict.fromkeys(r[0] for r in facts)),
                    **({"narration_evidence": [n["id"] for n in frames.values()]} if frames else {}),
                    **({"context_radius": context, "name_lookup_ids": list(context_names or {})} if context else {}),
                })

            def counted(usage: TokenUsage) -> None:
                spent.append(usage)
                on_usage(usage)
            try:
                passages = [workspace.segments[pos] for pos in positions]
                with SessionLog(session, "review", request, stage=reason or "review").scope():
                    outcome = await review_positions(
                        client=client,
                        model=model,
                        system_prompt=prompts[key],
                        review_brief=brief,
                        allowed_issues=tuple(issues),
                        context_size=context, context_names=context_names, can_widen=can_widen, defer_widen=True,
                        strict_reply=True, adaptive=True, probes=probes, identities=tuple(dict.fromkeys(identities)),
                        collect_cast=collect,
                        picks=recurring.picks(positions, issues) if recurring and not select else (),
                        select=select,
                        on_usage=counted, on_sent=sent, hidden=hidden, bare=bare,
                        book=book_rows, positions=local_group,
                        glossary=workspace.glossary_for(first.book),
                        source_language=source_language,
                        target_language=target_language,
                        confirmed_names=[name for name, _ in workspace.books[first.book].core_names],
                        log_label="assistant review",
                    )
            except BaseException as exc:
                block = ""
                if isinstance(exc, LlmRequestError) and exc.code == "llm.content_filter":
                    exc.sent_alone = sent_alone
                    block = "context" if reason == "context" else "single" if sent_alone else "batch"
                    record_passages(session, request, passages)
                failed = getattr(exc, "usage", None)
                # A reply that fails validation was already counted through on_usage.
                usage = sum(spent, TokenUsage()) if spent else failed if isinstance(failed, TokenUsage) else TokenUsage()
                store.log_review(session, {
                    **({"block": block} if block else {}),
                    "id": request, "event": "failed", "seconds": round(time.monotonic() - started, 1),
                    "code": getattr(exc, "code", "") or type(exc).__name__, **usage.to_dict(),
                })
                raise
            notes = list(outcome.notes)
            # Store a source witness, never the first reviewer's interpretation, as
            # memory for later batches. The same source can have more than one sense.
            if probes and not bare:
                for sid, case in probes.items():
                    origin = workspace.get(case.get("witness", ""))
                    word = case.get("query", "")
                    if (sid in outcome.reviewed and origin and origin.book == first.book
                            and origin.segment_id not in hidden and paired(origin) and word and word in origin.src):
                        notes.append((origin.segment_id, word, "其他场景的原文用例，需核对是否同一所指",
                                      excerpt(origin.src, [word])))
            narration = () if bare else outcome.narration
            if notes or narration or outcome.actions:
                refresh(session, workspace)
                # A changed premise invalidates unconfirmed observations, not paid receipts.
                live = {r.segment_id: r for r in passages if workspace.get(r.segment_id) == r}
                if scope != note_scope(first.book):
                    live.clear()
                outcome = replace(outcome, actions={sid: item for sid, item in outcome.actions.items()
                                                    if sid in live or sid in outcome.more_context})
                if live and (notes or narration):
                    with session.lock:
                        prior = current_notes(first.book, scope, ())
                        for sid, level, fact, quote in narration:
                            if sid not in live or sid not in outcome.reviewed or quote not in live[sid].dst:
                                continue
                            note = frame_note(live[sid], level, fact, quote, scope)
                            key = note["narration"]
                            previous = next((n for n in prior if n.get("narration") == key), None)
                            # Only revise the observation this batch actually saw. A late
                            # parallel response cannot overwrite a more recent correction.
                            if previous != frames.get(key):
                                continue
                            if previous:
                                prior.remove(previous)
                            prior.append(note)
                        for sid, key, fact, quote in notes:
                            witness = workspace.get(sid)
                            if (witness and witness.book == first.book and paired(witness)
                                    and quote in witness.src and key in quote):
                                note = {"id": sid, "key": key, "fact": fact, "quote": quote, "scope": scope,
                                        "stamp": digest([witness.src, witness.dst])}
                                if note not in prior:
                                    prior.append(note)
                        session.review_notes[first.book] = prior
                    store.persist(session)
            if outcome.rejections:
                record_passages(session, request, passages, outcome.rejections)
            if collect:
                suggest_attested_names(first.book, outcome)
            store.log_review(session, {
                "id": request, "event": "done", "seconds": round(time.monotonic() - started, 1),
                "reviewed": list(outcome.reviewed), "unresolved": list(outcome.unresolved),
                **({"actions": {k: v["action"] for k, v in outcome.actions.items()}} if outcome.actions else {}),
                "more_context": list(outcome.more_context), "suggestions": len(outcome.suggestions),
                **({"checks": [tag for r in outcome.rejections for tag in r.failed]} if outcome.rejections else {}),
                "rejected": len(outcome.rejections), "dropped": outcome.dropped,
                "questions": len(outcome.questions) + sum(sid in outcome.reviewed for sid in outcome.actions),
                **sum(spent, TokenUsage()).to_dict(), "reasoning_tokens": outcome.reasoning_tokens,
                "reply_chars": outcome.reply_chars,
                **({"format": outcome.format_issue} if outcome.format_issue else {}),
                **({"gaps": dict(outcome.gaps)} if outcome.gaps else {}),
                **({"unplaced": len(outcome.placements)} if outcome.placements else {}),
            })
            return outcome

        return Reviewer(review=review_group, concurrency=effective_concurrency_limit(model), save_cast=save_cast, survey=survey, consult=consult)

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

    def term_checkpoint(session: Session, job_id: str) -> JobState | None:
        # Called under command_lock. The last in-flight reply may have raised another question.
        with session.store_lock:
            job = store.read_job(session)
            if (job and job.id == job_id and job.status == "paused" and job.pause_reason == "term_confirmation"
                    and not _awaiting_terms(*store.read_uncertainties(session))):
                return job
        return None

    def start(
        session: Session, target: Callable[[], None], before: Callable[[], None] | None = None,
        *, job_id: str = "", compacting: bool = False,
    ) -> None:
        with session.command_lock, session.lock:
            if session.running:
                raise BridgeError.invalid_argument("this session is still working.", field="session_id")
            session.running = True
            session.recheck_due = False
            if job_id:
                session.bind_job(job_id)
            elif compacting:
                session.activity = {"kind": "compact"}
            else:
                session.activity = {"kind": "chat", "from_seq": len(session.events) + 1}
            owner = session.stop = threading.Event()
            session.doing = {"what": "loading" if job_id else "thinking"}

        def storage_failure(exc: StorageError) -> None:
            record_storage_error(session, exc)
            # Even the final error event may be unwritable. Release this worker without
            # running another recovery write or automatically starting queued work.
            with session.command_lock, session.lock:
                if session.stop is not owner:
                    return
                owner.set()
                session.running = session.recheck_due = False
                session.resume_terms_for = ""
                session.activity = {}
                session.doing = {}
                session.loop = session.task = None
                session.steering = ()
                session.updated_at = now()
                session.events.append({
                    "seq": len(session.events) + 1, "kind": "error", "at": session.updated_at,
                    "code": "assistant.storage",
                    "message": "无法读写会话文件，任务已停止。请解除占用并检查 User Data 文件夹权限和磁盘空间后重试。",
                })

        if before is not None:
            try:
                before()
            except StorageError as exc:
                storage_failure(exc)
                raise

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
                except StorageError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    emit(session, "error", {"code": "assistant.error", "message": f"{type(exc).__name__}: {exc}"[:1000]})
                # Serialize the last input with closing the worker. A send which lands
                # after the final model boundary still receives an answer.
                with session.command_lock:
                    with session.lock:
                        # A discussion rule applies to remaining work only. A late one must never start a new turn.
                        pending = [(seq, text) for seq, text in session.steering if seq > session.steering_seen
                                   and not session.events[seq - 1].get("discussion_instruction")]
                        job_run = session.activity.get("job_id")
                        budget_paused = any(e["kind"] == "turn_report" and e.get("reason") == "budget"
                                            for e in session.events[int(session.activity.get("from_seq", 1)) - 1:])
                        follow_up = bool(pending and completed and not session.stop.is_set() and not budget_paused)
                    if job_run and session.sample_goal and completed and not session.stop.is_set():
                        # An update can arrive between the scheduler's last check and worker shutdown.
                        with session.store_lock:
                            saved = store.read_job(session)
                        if (saved and saved.id == job_run and saved.samples and saved.status in {"completed", "partial"}
                                and saved.goal != session.sample_goal):
                            work = lambda job=saved: _run_job_worker(session, job)
                            continue
                    if pending and job_run and completed and not session.stop.is_set():
                        with session.store_lock:
                            saved = store.read_job(session)
                        follow_up = saved is not None and saved.status in {"completed", "partial"}
                    if job_run and not follow_up:
                        with session.store_lock:
                            store.recover_job(session)
                    resume_id, session.resume_terms_for = session.resume_terms_for, ""
                    if completed and resume_id and resume_id == job_run and not session.stop.is_set():
                        checkpoint = term_checkpoint(session, resume_id)
                        if checkpoint is not None:
                            # Keep running true across the handoff so polling cannot miss the restart.
                            with session.lock:
                                session.loop = session.task = None
                                session.doing = {"what": "loading"}
                                session.recheck_due = False
                            work = lambda job=checkpoint: _run_job_worker(session, job)
                            continue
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
                    resume_for_rechecks(session)
                    return

        def guarded_run() -> None:
            try:
                run()
            except StorageError as exc:
                storage_failure(exc)

        threading.Thread(target=guarded_run, name=f"assistant-{session.id}", daemon=True).start()

    def run_async(session: Session, main) -> None:
        loop = asyncio.new_event_loop()
        with session.lock:
            session.live_requests = LiveRequests()
        try:
            with SessionLog(session, str(session.activity.get("kind") or "chat")).scope():
                task = loop.create_task(main())
            with session.lock:
                session.loop, session.task = loop, task
            loop.run_until_complete(task)
            if session.stop.is_set():
                emit(session, "stopped", {})
        finally:
            with session.lock:
                session.loop = session.task = None
            # A streaming response may finish on [DONE] before the nested HTTP
            # iterators reach EOF. Let their asynchronous close handlers finish.
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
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
            warm_books(sources)
        with session.store_lock:
            if prepared is None:
                workspace, errors = load_workspace(service, sources, tasks)
                workspace.decisions = tuple(store.read_uncertainties(session)[1])
                session.text_updates.clear()
            else:
                workspace, errors = prepared, []
                sync_edits(session, workspace)
            store.reconcile_text_revisions(session, job, workspace)
            workspace.decisions = tuple(store.read_uncertainties(session)[1])
        if errors:
            emit(session, "warning", {"messages": errors})
        client = SharedClient(service.llm_client_factory(), session.slots)

        def persist_job(state: JobState) -> None:
            with session.store_lock:
                if session.stop.is_set():
                    current = store.read_job(session)
                    if current and current.id == state.id and current.status == "cancelled":
                        return
                    if session.unsaved_job is not None:
                        # Sibling requests can settle while the worker is draining.
                        store.defer_job(session, state)
                        raise StorageError("Checkpoint unavailable")
                try:
                    store.write_job(session, state)
                except StorageError:
                    session.stop.set()
                    store.defer_job(session, state)
                    raise

        def job_event(kind: str, data: Mapping[str, object]) -> None:
            if kind == "metric":
                # Counted when they happen, so a paused batch cannot lose them.
                for key, value in data.items():
                    job.metrics[key] = job.metrics.get(key, 0) + int(value)
                persist_job(job)
                return
            emit(session, kind, {**data, "job_id": job.id} if kind == "plan" else data)
            if kind == "tool" and isinstance(data.get("batch"), Mapping) and not data.get("recheck"):
                for key in ("truncations", "truncated_output_tokens", "filter_splits",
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
                        on_rejections=lambda checks: record_checks(session, workspace, checks),
                        reviewer=reviewer(session, workspace, model, client, recurring),
                        refresh=lambda: refresh(session, workspace),
                        steering=lambda: session.steering, steering_seen=session.mark_steering_seen,
                        sample_goal=lambda: session.sample_goal, commit_guard=session.command_lock,
                        instructions=settings.assistant.instructions,
                        identity=identity,
                        context_window=window,
                    ),
                    persist_job=persist_job,
                    get_tokens_used=lambda: job.tokens_used,
                    rechecks=_rechecks(session, store),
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
        except StorageError:
            # A different snapshot (e.g. proposals) may have failed before coverage
            # was recorded. Pause at the last durable receipt in that case.
            with session.store_lock:
                if session.unsaved_job is None:
                    saved = store.read_job(session)
                    if saved and saved.id == job.id and saved.status == "running":
                        store.defer_job(session, saved)
            raise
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
            if saved and (saved.status in {"paused", "partial"} or (saved.refused and saved.status == "completed")):
                request = text.strip().rstrip("。.!！").casefold()
                with session.lock:
                    last_outcome = next((e["kind"] for e in reversed(session.events[:turn_start])
                                         if e["kind"] in {"job_checkpoint", "job_summary", "job_notice", "user", "turn_report", "assistant"}), "")
                repeated = text.strip() in {saved.goal.strip(), saved.delegated_request.strip()}
                if explicit_mode == "sample":
                    repeated = saved.samples is not None and same_sample_request(text, saved.goal)
                elif explicit_mode == "proofread":
                    repeated = repeated and saved.samples is None
                if ((repeated and saved.status != "completed") or _is_resume(text) or
                        (last_outcome in {"job_checkpoint", "job_summary", "job_notice"}
                         and request in {"继续", "续查", "resume", "continue"})):
                    if saved.status != "paused":
                        with session.store_lock:
                            workspace, _ = load_workspace(service, sources, tasks)
                        # The worker stops at once on a moved book and offers the version check.
                        moved = _moved_outside(session, saved, workspace)
                        if not moved and not saved.retryable():
                            with session.lock:
                                session.bind_job(saved.id)
                            emit(session, "job_notice", {"job_id": saved.id, "open": len(saved.open_refusals())})
                            return
                        if not moved:
                            saved.prepare_retry(workspace)
                    with session.lock:
                        session.bind_job(saved.id)
                    _run_job_worker(session, saved, backoff_base=backoff_base)
                    return
        emit(session, "doing", {"what": "loading"})
        warm_books(sources)
        with session.store_lock:
            workspace, errors = load_workspace(service, sources, tasks)
            workspace.decisions = tuple(store.read_uncertainties(session)[1])
            session.text_updates.clear()
            revision = session.edit_revision
        if errors:
            emit(session, "warning", {"messages": errors})

        if explicit_mode in {"", "chat"} and (requested_edit := user_revision(workspace, text)):
            # Use only the user's actual message, never a tool argument or a passage from a book.
            with session.command_lock:
                if not session.steering and not session.stop.is_set():
                    if errors:
                        answer = "部分资料未能读取，请先确认目标文件。"
                    elif isinstance(requested_edit, str):
                        answer = requested_edit
                    else:
                        result = save(session, workspace, [requested_edit], worker=False,
                                      expected_revision=revision, user_supplied=True)
                        answer = ("已按你提供的译文生成一条替换建议，采纳后写入。"
                                  if result.pending else "未新增替换建议，请核对这段已有的建议和存疑。")
                    record(session, ChatMessage(role="user", content=text))
                    record(session, ChatMessage(role="assistant", content=answer))
                    emit(session, "assistant", {"text": answer})
                    return

        def prepare_job(
            goal: str, *, ranges: Sequence[Mapping[str, str]] = (), issues: Sequence[str] = (),
            reviewed: set[str] | None = None, spent: int = 0, delegated_request: str = "",
        ) -> JobState:
            with session.lock:
                updated_sources, ambiguous = suggest_workspace_roles(session.sources)
                session.sources = updated_sources
            job = build_job(workspace, sources=updated_sources, goal=goal, max_steps_per_round=max_steps_per_round,
                            budget_tokens=budget_tokens, ranges=ranges, issues=issues, sampled=explicit_mode == "sample")
            job.delegated_request = delegated_request
            job.tokens_used = spent
            if explicit_mode == "proofread" and not ambiguous:
                with session.store_lock:
                    prior = store.read_job(session)
                    if prior and prior.samples:
                        sync_edits(session, workspace)
                        store.reconcile_text_revisions(session, prior, workspace)
                        job.inherit_sample(prior, workspace)
                        if prior.samples.keys() - job.inherited.keys():
                            raise BridgeError.invalid_argument(
                                "抽检资料或版本已变化，已保留原进度。请检查文件配对，或在新对话中从头校对。", field="sources")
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
        if explicit_mode == "sample" or (explicit_mode == "proofread" and any(
                book.role == "target" for book in workspace.books.values())):
            overview = run_tool(workspace, ToolCall(id="overview", name="overview", arguments={}))
            emit(session, "tool", {"tool": "overview", "call_id": "overview", "arguments": "", "proposed": 0, "rejected": [],
                                   "ok": overview.ok, "summary": overview.summary, "evidence": overview.text[:1600]})
            checks = ("name", "gender", "pronoun", "omission", "mistranslation", "residue")
            job = prepare_job(text, issues=checks + (("address",) if explicit_mode == "sample" else ()),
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
        client = SharedClient(service.llm_client_factory(), session.slots)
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
                saved = save(session, workspace, proposals)
                counts["proposed"] += len(saved.pending)
                counts["doubts"] += saved.questions
                return saved

            def save_doubts(items):
                added = save_uncertainties(session, workspace, items)
                counts["doubts"] += added
                return added

            context = TurnContext(
                client=client, model=model, workspace=workspace, emit=turn_event, save=save_changes,
                save_uncertainties=save_doubts, should_stop=session.stop.is_set,
                on_rejections=lambda checks: record_checks(session, workspace, checks),
                reviewer=reviewer(session, workspace, model, client),
                review_brief=brief, receipts=receipts, refresh=lambda: refresh(session, workspace),
                start_job=request_job, commit_guard=session.command_lock,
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

    def steer_sample(session: Session, text: str, mode: str, backoff: float) -> dict | None:
        """Rate changes are scheduling events, not extra model instructions or a new chat."""
        if mode not in {"", "sample"} or _is_resume(text):
            return None
        with session.store_lock:
            job = store.read_job(session)
        with session.lock:
            running = session.running
            owner = session.activity.get("job_id") or session.activity.get("from_seq")
            if running and isinstance(owner, int):
                # The initial request may still be loading the workspace.
                initial = session.events[owner - 1]
                if not initial.get("sample_start"):
                    return None
                previous = initial["text"]
            elif job and job.samples and (job.id == owner if running else job.status in {"paused", "partial", "completed"}):
                owner, previous = job.id, job.goal
            else:
                return None
            previous = next((e["sample_goal"] for e in reversed(session.events)
                             if e.get("steer_for") == owner and e.get("sample_goal")), previous)
            try:
                goal = sample_update(text, previous, template=mode == "sample",
                                     paused=not running and job.status in {"paused", "partial"})
            except ValueError as exc:
                raise BridgeError.invalid_argument(str(exc), field="message") from exc
            if not goal or (not running and mode == "sample" and same_sample_request(text, previous)):
                return None
            if len(goal) > MAX_MESSAGE_CHARS:
                raise BridgeError.invalid_argument("抽检要求过长，请精简后发送。", field="message")
            session.updated_at = now()
            session.events.append({"seq": len(session.events) + 1, "kind": "user", "at": session.updated_at,
                                   "text": text, "steer_for": owner, "sample_goal": goal})
            session.sample_goal = goal
        store.persist(session)
        if not running:
            start(session, lambda: _run_job_worker(session, job, backoff_base=backoff), job_id=job.id)
        return session.summary()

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
            with session.command_lock:
                changed = steer_sample(session, text, explicit_mode, backoff_base)
                if changed is not None:
                    return changed
        else:
            session = None
        if explicit_mode == "sample":
            try:
                sample_request(text)
            except ValueError as exc:
                raise BridgeError.invalid_argument(str(exc), field="message") from exc
        if session is not None:
            if not session.running and explicit_mode != "chat" and (_is_resume(text) or explicit_mode in {"sample", "job", "proofread"}):
                with session.store_lock:
                    saved = store.read_job(session)
                unfinished = saved is not None and saved.status in {"partial", "paused", "pending_confirm"}
                if saved and (explicit_mode in {"sample", "job", "proofread"} or _is_resume(text)):
                    with session.store_lock:
                        if _awaiting_terms(*store.read_uncertainties(session)):
                            raise BridgeError.invalid_argument("请先处理术语确认，再继续校对。", field="message")
                if _is_resume(text):
                    if not saved or not (saved.status in {"partial", "paused"} or (saved.status == "completed" and saved.refused)):
                        raise BridgeError.invalid_argument("当前对话没有可继续的校对断点。", field="message")
                elif saved and saved.status == "pending_confirm" and explicit_mode == "sample":
                    raise BridgeError.invalid_argument("请先确认修改目标。", field="message")
                elif unfinished and explicit_mode != "proofread" and (saved.samples is not None) != (explicit_mode == "sample"):
                    raise BridgeError.invalid_argument("当前任务尚未完成，请在新对话中切换校对模式。", field="message")
        else:
            if _is_resume(text) and explicit_mode != "chat":
                raise BridgeError.invalid_argument("未找到可继续的校对断点，请从历史对话打开原任务。", field="message")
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
                before=lambda: emit(session, "user", {"text": text, **({"sample_start": True} if explicit_mode == "sample" else {})}),
            )
        return session.summary()

    def unlocked(read: Callable[[Mapping[str, object]], dict[str, object]]) -> Callable[[Mapping[str, object]], dict[str, object]]:
        """Reads wait for store_lock, which a worker can hold for seconds on a long book; other pages must not wait too."""
        def handler(payload: Mapping[str, object]) -> dict[str, object]:
            with released():
                return read(payload)
        return handler

    def poll(payload: Mapping[str, object]) -> dict[str, object]:
        settings = service.settings_store.load_all().assistant
        with released():
            return read_poll(payload, settings)

    def read_poll(payload: Mapping[str, object], settings: AssistantSettings) -> dict[str, object]:
        session = session_of(payload)
        cursor = payload.get("cursor")
        after = cursor if isinstance(cursor, int) and cursor >= 0 else 0
        with session.store_lock:
            with session.lock:
                sources = [dict(item) for item in session.sources]
                snapshot_base = {
                    **session.summary(),
                    "events": _replay_events(session.events, after),
                    "cursor": len(session.events),
                    "doing": {**session.doing, **(session.live_requests.snapshot() if session.running else {}),
                              **({"silent_seconds": quiet} if (quiet := session.slots.silence()) else {}),
                              **({"pending_steering": sum(seq > session.steering_seen for seq, _ in session.steering)}
                                 if session.steering else {})},
                    "activity": dict(session.activity) or None,
                    "stopping": session.running and session.stop.is_set(),
                    "usage": session.usage.to_dict(),
                    "context_tokens": session.context_tokens,
                    "context_window": session.context_window or DEFAULT_CONTEXT_WINDOW,
                    "sources": sources,
                    "backup": session.backup,
                }
            job = store.read_job(session)
            pending, open_questions, decisions = store.review_state(session)
        _, ambiguous = suggest_workspace_roles(sources)
        return {
            **snapshot_base,
            "identity": _effective_identity(settings, session),
            "job": job.snapshot() if job else None,
            "ambiguous_works": ambiguous,
            "pending_proposals": pending,
            "uncertainty_count": open_questions,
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

    def sessions(payload: Mapping[str, object]) -> dict[str, object]:
        summaries = store.summaries()
        sources = payload.get("sources")
        if isinstance(sources, list) and all(isinstance(row, Mapping) for row in sources):
            message = expect_string(payload, "message").strip()
            resume = _is_resume(message)
            checkpoint = store.find_checkpoint(summaries, sources, "" if resume else message, deep=payload.get("mode") == "proofread")
            return {"sessions": summaries, "checkpoint": {**checkpoint, "resume": resume} if checkpoint else None}
        return {"sessions": summaries}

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
            except StorageError:
                # Damaged beyond opening, but it still takes up room.
                with suppress(OSError):
                    store.delete(session_id)
                    deleted.append(session_id)
                continue
            if session.running:
                continue
            # A read still under way would keep its file open, and Windows could not remove it.
            # A worker that just stopped saves once more under command_lock and would bring the chat back.
            with session.discussion_lock, session.command_lock, session.store_lock, session.lock:
                if session.running or session.discussions:
                    continue
                try:
                    store.delete(session_id)
                except OSError:
                    continue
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

    def set_relations(payload: Mapping[str, object]) -> dict[str, object]:
        """Publish only this target's settings; never replace the worker's evolving source list."""
        session = session_of(payload)
        bid = expect_string(payload, "source_id")
        raw, expected = payload.get("rows"), payload.get("expected")
        rows = relation_rows(raw)
        if (not isinstance(raw, list) or len(raw) != len(rows) or not isinstance(expected, list)
                or len(expected) != len(relation_rows(expected))):
            raise BridgeError.invalid_argument("请检查关系表的名称、长度和类型。", field="rows")
        conflicts = gender_conflicts(rows)
        if conflicts:
            name = conflicts[0][0]["name"]
            raise BridgeError.invalid_argument(f"「{name}」有相互矛盾的性别记录，请在关系表中选择一条。", field="rows")
        with session.store_lock:
            items, decisions = store.read_uncertainties(session)
            with session.lock:
                source = session.source(bid)
                if source.get("role") != "target" or source.get("kind") not in {"task", "epub", "txt"}:
                    raise BridgeError.invalid_argument("只能修改目标书的核心关系。", field="source_id")
                if relation_rows(source.get("core_relations")) != relation_rows(expected):
                    raise BridgeError.invalid_argument("核心关系已更新，请重新打开核对。", field="expected")
                if relation_rows(source.get("core_relations")) != rows:
                    session.edit_revision += 1
                source["core_relations"] = rows
                source["relation_drafts"] = pending_cast(source)
                session.updated_at = now()
                result = dict(source)
            if _close_settled(items, result):
                store.write_uncertainties(session, items, decisions)
            store.persist(session)
        return {"source": result}

    def set_sources(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        raw = payload.get("sources")
        if not isinstance(raw, list):
            raise BridgeError.invalid_argument("sources must be a list.", field="sources")
        with session.lock:
            if session.running:
                raise BridgeError.invalid_argument("运行中只能修改核心关系，不能更换文件或配对。", field="sources")
            skipped = session.update_sources([dict(item) for item in raw if isinstance(item, Mapping)])
            sources = [dict(item) for item in session.sources]
        _, ambiguous = suggest_workspace_roles(sources)
        with session.store_lock:
            items, decisions = store.read_uncertainties(session)
            if any([_close_settled(items, source) for source in sources]):
                store.write_uncertainties(session, items, decisions)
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
            if old_hash != new_hash:
                for book in session.sources:
                    if source_id in (book["id"], book.get("pair_with")):
                        book.pop("cast_surveyed", None)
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

    def recheck_decision(session: Session, decision: Mapping[str, object]) -> list[str]:
        """Bring the rest of the book in line with a new name decision: certain places now, ambiguous ones by the model."""
        with session.lock:
            sources = [dict(source) for source in session.sources]
        workspace, _ = load_workspace(service, sources, tasks)
        queue = _rechecks(session, store)
        with session.store_lock:
            workspace.decisions = tuple(store.read_uncertainties(session)[1])
            job = store.read_job(session)
        # Only the job's own reviewed paragraphs are judged again; the rest get the decision in their normal review.
        plan, queued = queue.decide(workspace, decision, _recheckable(job))
        verified = []
        book = decision.get("spelling_book")
        if book in workspace.books and workspace.is_editable_book(book):
            term, name = decision["src"], decision["dst"]
            forms = [(term, form) for form in decision.get("spellings") or ()]
            for original, standard, variants in workspace.review_index(book).spelling_groups(forms):
                if original != term or name != standard:
                    continue
                for old, segments in variants.items():
                    for row in segments:
                        if not certain_rename(workspace, row, term, name, [old]):
                            continue
                        try:
                            verified.append(checked_edit(workspace, row, {
                                "segment_id": row.segment_id, "old": old, "new": name, "issue": "name",
                                "term": term, "term_to": name, "reason": f"本段原文为「{term}」，按已确认姓名核对异写「{old}」。",
                            }))
                        except ValueError:
                            continue
        planned = (*verified, *plan.edits)
        fresh = {edit.segment_id for edit in planned}
        with session.store_lock:
            proposals, rejected = store.read_proposals(session)
            kept = []
            for item in proposals:
                segment = workspace.get(str(item.get("segment_id") or ""))
                if (item.get("status") == "pending" and item.get("term") == decision["src"]
                        and segment is not None and segment.dst != item.get("original_dst")):
                    # Written against text that has changed since; the plan's edit for the current text replaces it.
                    if item["segment_id"] in fresh:
                        continue
                    item["stale"] = True
                kept.append(item)
            store.write_proposals(session, kept, rejected)
        saved = save(session, workspace, planned, worker=False,
                     verified_spellings=frozenset(e.segment_id for e in verified)) if planned else Saved()
        notes = [f"已按新译名生成 {len(saved.pending)} 条统一建议。"] if saved.pending else []
        if queued:
            with session.lock:
                idle = not session.running
                # The running job may already be past its last look at the queue.
                session.recheck_due = session.recheck_due or not idle
            # Waits for the user: a paused job or a spent budget never starts model calls on its own.
            held = _recheck_held(job)
            moved = job is not None and _moved_outside(session, job, workspace)
            with session.store_lock:
                asking = _awaiting_terms(*store.read_uncertainties(session))
            notes.append(f"{queued} 段已审段落需结合上下文判断，已加入专项回查" + (
                "，任务继续后处理。" if held else "，其余译名确认后处理。" if asking and idle else "；目标文本在任务外有改动，确认版本变化后处理。" if moved else "。"))
            if job and idle and not held and not moved and not asking and job.status in {"completed", "partial"}:
                try:
                    job_action({"session_id": session.id, "action": "resume", "job_id": job.id})
                except BridgeError as exc:
                    notes.append(f"专项回查未能启动：{exc}")
        return notes

    def _moved_outside(session: Session, job: JobState, workspace: Workspace) -> bool:
        """Whether resuming would stop at a version change, after counting the assistant's own published edits."""
        probe = JobState.from_dict(job.to_dict())
        with session.store_lock:
            store.reconcile_text_revisions(session, probe, workspace)
        return bool(changed_versions(probe, workspace))

    def resume_for_rechecks(session: Session) -> None:
        """Called once the worker has closed: run rechecks a decision queued after the job last looked."""
        with session.lock:
            due, session.recheck_due = session.recheck_due, False
        if not due:
            return
        with session.store_lock:
            job = store.read_job(session)
        if job is None or _recheck_held(job) or job.status not in {"completed", "partial"}:
            return
        if not set(_rechecks(session, store).pending()) & _recheckable(job):
            return
        with session.lock:
            sources = [dict(source) for source in session.sources]
        if _moved_outside(session, job, load_workspace(service, sources, tasks)[0]):
            return
        try:
            job_action({"session_id": session.id, "action": "resume", "job_id": job.id})
        except BridgeError as exc:
            emit(session, "warning", {"message": f"专项回查未能启动：{exc}"})

    def accept_questions(session: Session, requested: object) -> dict:
        if not isinstance(requested, list) or not requested or not all(
                isinstance(row, dict) and isinstance(row.get("id"), str) for row in requested):
            raise BridgeError.invalid_argument("请选择要采纳的存疑。")
        snapshots = {row["id"]: row for row in requested}
        if len(snapshots) != len(requested):
            raise BridgeError.invalid_argument("存疑不能重复。")
        with session.lock:
            if session.backup is None:
                raise BridgeError.invalid_argument("请先选择是否备份原文件。")
            sources = [dict(s) for s in session.sources]
        revision = session.edit_revision
        workspace, warnings = load_workspace(service, sources, tasks)
        with session.store_lock:
            if revision != session.edit_revision:
                raise BridgeError.invalid_argument("译文已变化，请刷新后重试。")
            questions, decisions = store.read_uncertainties(session)
            workspace.decisions = tuple(decisions)
            proposals, rejected = store.read_proposals(session)
            waiting = [row for q in questions if q.get("status") == "open" for row in q.get("held") or []]
            variants = name_variants([*proposals, *waiting])
            with session.lock:
                genders = {str(source["id"]): recorded_genders(source) for source in session.sources}
            entries = []
            for item in visible_uncertainties(questions):
                row = snapshots.get(item["id"])
                after = item.get("bulk_dst")
                if not after or not row or any(row.get(k) != item.get(k) for k in ("segment_id", "dst", "bulk_dst")):
                    continue
                seg = workspace.get(item["segment_id"])
                if (not seg or seg.book != item["source"] or not workspace.is_editable_book(seg.book)
                        or seg.dst != item["dst"] or seg.src != item.get("src", "")):
                    continue
                try:
                    suggestion = checked_edit(workspace, seg, {
                        "segment_id": seg.segment_id, "old": seg.dst, "new": after,
                        "issue": "other", "reason": item.get("reason") or item["question"],
                    })
                except ValueError:
                    continue
                entry = _proposal_entry(suggestion, workspace)
                term = item.get("term")
                choice = item["candidates"][0] if term else None
                if term and workspace.confirmed_name(seg.book, term) not in ("", choice):
                    continue
                if (entry["suggested_dst"] != after
                        or any(len(dst) >= 2 and (src in seg.src or not seg.src) and seg.dst.count(dst) > after.count(dst)
                               for src, dst in workspace.books[seg.book].core_names)
                        or any((word, name) != (term, choice) and not _vouched(workspace, seg.book, word, name)
                               for word, name in introduced(entry, variants))
                        or gender_conflict(genders[seg.book], entry)
                        or any(_same_change(entry, old) for old in [*waiting, *rejected])):
                    continue
                entry.update(id="unc-" + item["id"], quotes=[])
                entries.append(entry)
            with session.lock:
                seq = len(session.events)
            listed = [dict(entry) for entry in entries]
            result = Applier(service, store, session, tasks).accept(entries, seq)
            applied = {step["proposal"] for change in result.changes for step in change["items"]}
            if applied:
                for item in questions:
                    if "unc-" + item["id"] in applied:
                        item.update(status="edited", resolution=snapshots[item["id"]]["bulk_dst"])
                ledger = store.read_changes(session)
                store.write_changes(session, [*ledger, *result.changes])
                proposals = reconcile_pending(proposals, result.changes, rejected, listed)
                store.write_proposals(session, proposals, rejected)
                store.write_uncertainties(session, questions, decisions)
        store.persist(session)
        return {"uncertainties": visible_uncertainties(questions), "term_decisions": decisions,
                "skipped": [uid for uid in snapshots if "unc-" + uid not in applied],
                "applied": len(applied), "warnings": [*warnings, *result.warnings]}

    def resume_after_confirmation(session: Session) -> None:
        with session.lock:
            if session.stop.is_set():
                return
            if session.running:
                # The worker must settle its receipts before reading the checkpoint again.
                session.resume_terms_for = session.activity.get("job_id", "")
                return
        with session.store_lock:
            job = store.read_job(session)
        if job and job.status == "paused" and job.pause_reason == "term_confirmation":
            dispatch_job_action(session, {"action": "resume", "job_id": job.id})

    def resume_if_settled(session: Session, question: Mapping[str, object]) -> list[str]:
        """Any answer to the last disputed spelling ends the wait, not only a book-wide decision."""
        if not question.get("consistency") or question.get("status") == "open":
            return []
        with session.store_lock:
            if _awaiting_terms(*store.read_uncertainties(session)):
                return []
        try:
            resume_after_confirmation(session)
        except BridgeError as exc:
            return [f"译名已确认，未能自动续查：{exc}"]
        with session.lock:
            # A finished job has nothing to resume but the rechecks earlier answers queued behind this one.
            # A chat turn in progress picks them up when it closes.
            idle, session.recheck_due = not session.running, True
        if idle:
            resume_for_rechecks(session)
        return []

    def discuss(payload: Mapping[str, object]) -> dict[str, object]:
        result = discussion(payload)
        if payload.get("action") == "apply":
            session = session_of(payload)
            with session.command_lock:
                with session.store_lock:
                    questions = store.read_uncertainties(session)[0]
                keys = str(payload.get("key") or "")
                for question in questions:
                    if f"question:{question['id']}:" in keys:
                        for warning in resume_if_settled(session, question):
                            emit(session, "warning", {"message": warning})
        return result

    def resolve_uncertainty(payload: Mapping[str, object]) -> dict[str, object]:
        session = session_of(payload)
        if payload.get("action") == "accept_many":
            return accept_questions(session, payload.get("items"))
        # Serialize confirmation and its local recheck with worker shutdown and manual restarts.
        with session.command_lock:
            return resolve_one(session, payload)

    def resolve_one(session: Session, payload: Mapping[str, object]) -> dict[str, object]:
        uid = expect_string(payload, "id")
        action = str(payload.get("action") or "")
        if action not in {"keep", "edit", "decide_term", "confirm_relation"}:
            raise BridgeError.invalid_argument("action must be keep, edit, decide_term or confirm_relation.", field="action")
        result = ApplyResult()
        released = 0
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
            elif action == "confirm_relation":
                chosen = next((row for row in relation_rows(target_item.get("relations"))
                               if row["relation"] == payload.get("relation")), None)
                if chosen is None:
                    raise BridgeError.invalid_argument("请选择卡片中的一条记录。", field="relation")
                with session.lock:
                    source = session.source(str(target_item["source"]))
                    rows = [row for row in relation_rows(source.get("core_relations"))
                            if not (is_gender(row) and same_person(row, chosen))]
                    session.edit_revision += 1
                    source["core_relations"] = [*rows, chosen]
                    source["relation_drafts"] = pending_cast(source)
                    _close_settled(items, source)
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
                    # The question may be older than an edit accepted since; keep that edit.
                    "rebase": True,
                }
                with session.lock:
                    seq = len(session.events)
                applier = Applier(service, store, session, tasks)
                result = applier.accept([entry], seq, allow_merge=False)
                if entry.get("already_current") or result.changes:
                    target_item["status"] = "edited"
                    target_item["resolution"] = entry["suggested_dst"] if result.changes else new_dst
                    if following := next_place(target_item, lambda sid: result.texts.get(sid.split("/", 1)[1])):
                        items.append(following)
                if result.changes:
                    ledger = store.read_changes(session)
                    ledger.extend(result.changes)
                    store.write_changes(session, ledger)
                    proposals, rejected = store.read_proposals(session)
                    proposals = reconcile_pending(proposals, result.changes, rejected)
                    store.write_proposals(session, proposals, rejected)
            else:
                term_src = str(payload.get("term_src") or "").strip()
                term_dst = str(payload.get("term_dst") or "").strip()
                if not term_dst:
                    raise BridgeError.invalid_argument("term_dst is required for decide_term.", field="term_dst")
                if not term_src:
                    # A name decision without its source word could never be matched or checked.
                    raise BridgeError.invalid_argument("原文不能为空。", field="term_src")
                held = target_item.get("held") or []
                matching = [row for row in held if supports(row, term_src) and not narrows(row, term_src)
                            and redirect(row, term_dst) is not None]
                if target_item.get("hold") and not matching:
                    # Validate before saving anything: a decision no held paragraph supports changes nothing.
                    raise BridgeError.invalid_argument(
                        f"这 {len(held)} 段都无法按「{term_src} → {term_dst}」改写：原文不含该词，或段落已有该译名。",
                        field="term_src")
                note = str(payload.get("note") or "").strip()
                previous = decisions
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
                earlier = decision_for(previous, work, term_src)
                vouched = payload.get("same_person") is True
                if vouched and (scope == "global" or term_src != str(target_item.get("term") or "")):
                    # The card's old spelling was seen only for its own word in its own work.
                    raise BridgeError.invalid_argument("「该旧译名都指此人」只适用于本卡的原文和本作品。", field="same_person")
                # The role's confirmed spellings: this card's old group plus earlier choices, never other cards'.
                former = sorted({*((earlier or {}).get("former") or ()), *([str(earlier["dst"])] if earlier else [])}
                                - {term_dst, ""})
                aliases = sorted({*((earlier or {}).get("aliases") or ()), *(card_olds(target_item) if vouched else ())}
                                 - {term_dst, ""})
                old_forms = card_olds(target_item)
                if (target_item.get("consistency") and term_src == target_item.get("term") and scope == "work"
                        and work == target_item.get("work") and target_item.get("candidates")):
                    old_forms.add(target_item["candidates"][0])
                olds = sorted({*((earlier or {}).get("olds") or ()), *former, *old_forms} - {term_dst, ""})
                decision = {"src": term_src, "dst": term_dst, "note": note, "work": work, "scope": scope,
                            "olds": olds, "former": former, "aliases": aliases, "decided_at": now()}
                if (target_item.get("consistency") and term_src == target_item.get("term") and scope == "work"
                        and work == target_item.get("work")):
                    decision["spelling_book"] = target_item["source"]
                    decision["spellings"] = list(target_item.get("candidates") or ())
                decisions.append(decision)
                card_work = str(target_item.get("work") or "")
                if (overriding := decision_for(decisions, card_work, term_src)) is not decision and overriding:
                    # The card's own work keeps its decision, so a global one would change nothing the user sees.
                    raise BridgeError.invalid_argument(
                        f"本作品已确认「{term_src} → {overriding['dst']}」，全局译名在本作品不生效。", field="scope")
                target_item["status"] = "term_decided"
                target_item.pop("places", None)
                target_item["resolution"] = f"{term_src} → {term_dst}"
                rest = [row for row in held if row not in matching]
                target_item["held"] = [{**row, "term": term_src} for row in matching]
                proposals, rejected = store.read_proposals(session)
                released = _settle_renames(proposals, items, decisions, answered=target_item, chosen=term_dst,
                                           rejected=rejected, warnings=result.warnings,
                                           ledger=store.read_changes(session))
                store.write_proposals(session, proposals, rejected)
                if rest:
                    # Positions the decided source word does not reach stay open, pointed at themselves.
                    _refocus(target_item, [*rest, *(target_item.get("held") or [])])
                    target_item["status"] = "open"
                    target_item.pop("resolution", None)
                    result.warnings.append(f"{len(rest)} 段无法按「{term_src} → {term_dst}」改写，仍待确认。")
                elif target_item.get("held"):
                    _refocus(target_item, target_item["held"])
                    target_item["status"] = "open"
                    target_item.pop("resolution", None)
            if action != "decide_term" and target_item.get("held") and target_item["status"] != "open":
                # Keeping the translation, or editing this paragraph by hand, declines the repeated rename.
                proposals, rejected = store.read_proposals(session)
                rejected.extend({**row, "status": "rejected"} for row in target_item.pop("held"))
                store.write_proposals(session, proposals, rejected)
            store.write_uncertainties(session, items, decisions)
        store.persist(session)
        if action == "decide_term":
            try:
                result.warnings.extend(recheck_decision(session, decision))
            except Exception as exc:  # The decision is saved; a failed follow-up must not hide that.
                logging.getLogger(__name__).exception("recheck after a name decision failed")
                result.warnings.append(f"译名已确认，但统一检查未完成：{str(exc)[:160]}")
            else:
                result.warnings.extend(resume_if_settled(session, target_item))
        else:
            result.warnings.extend(resume_if_settled(session, target_item))
        if released:
            emit(session, "proposals", {"count": released})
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
        if action in {"refusals", "edit_refused", "skip_refused", "restore_refused"}:
            return handle_refusal(service, store, session, tasks, payload)
        if action not in {"resume", "pause", "cancel", "retry_failed", "retry_refused", "confirm_targets", "confirm_version_change"}:
            raise BridgeError.invalid_argument(
                "Unknown job action.",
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
        with session.store_lock:
            if _awaiting_terms(*store.read_uncertainties(session)):
                raise BridgeError.invalid_argument("请先处理术语确认，再继续校对。", field="action")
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
                ranges=job.ranges, sampled=job.samples is not None,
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
            if action in {"retry_failed", "retry_refused"}:
                if job.status == "running":
                    raise BridgeError.invalid_argument("任务正在运行。")
                if action == "retry_failed" and not job.retryable():
                    return {"job": job.snapshot()}
                if action == "retry_refused" and (
                    payload.get("job_id") != job.id or not job.open_refusals() or job.status != "partial" or job.retryable()
                ):
                    raise BridgeError.invalid_argument("请先完成其余区间，再单独重试被拒段落。")
                with session.lock:
                    sources = [dict(src) for src in session.sources]
                workspace, _ = load_workspace(service, sources, tasks)
                # Do not persist one-off permission to retry if the worker never starts.
                job.prepare_retry(workspace, refused_only=action == "retry_refused")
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
        return {"proposals": alternatives(items), "rejected": mark_alternatives(rejected)}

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

    def reopen_questions(session: Session, reverted: Sequence[str]) -> None:
        if not reverted:
            return
        questions, decisions = store.read_uncertainties(session)
        changed = False
        for question in questions:
            if question.get("resolved_by") in reverted and question["status"] == "edited":
                question.update(status="open")
                question.pop("resolution", None)
                question.pop("resolved_by", None)
                changed = True
        if changed:
            store.write_uncertainties(session, questions, decisions)

    def resolve(payload: Mapping[str, object], *, answering: str = "") -> dict[str, object]:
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
                # The cards as listed: their sibling versions are told apart against these.
                listed = [dict(item) for item in picked]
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
                questions, decisions = store.read_uncertainties(session)
                if edited is None or (listed and edited == listed[0].get("suggested_dst")):
                    # Existing cards can predate the shared checks. Never silently apply a contrary spelling.
                    guarded = [item for item in picked if item.get("kind") == "text"
                               and not (len(picked) == 1 and item.get("user_supplied"))
                               and (_awaiting_mapping(item, questions, decisions, answering)
                                    or protected_term(item["original_dst"], item["suggested_dst"], item.get("src", ""),
                                                      _standards(questions, decisions, item["source"])))]
                    if guarded:
                        result.skipped.extend(str(item["id"]) for item in guarded)
                        result.warnings.append(f"{len(guarded)} 条修改涉及术语决定，请单独核对。")
                        picked = [item for item in picked if item not in guarded]
                    # Older sessions and restored alternatives may predate the batch reconciliation.
                    waiting = [row for q in questions if q.get("status") == "open" for row in q.get("held") or []]
                    variants = name_variants([*items, *waiting])
                    suspects = [item for item in picked if item.get("kind") == "text" and (
                        any(introduced(item, variants)) or rename_key(item))]
                    if suspects:
                        with session.lock:
                            sources = [dict(source) for source in session.sources]
                        workspace, _ = load_workspace(service, sources, tasks)
                        workspace.decisions = tuple(decisions)
                        for item in suspects:
                            key = rename_key(item)
                            if (_unconfirmed_name(item, variants, workspace)
                                    or (key and _spelling_warning(item, key, workspace))):
                                item.setdefault("conflict_dst", item["original_dst"])
                                picked.remove(item)
                                result.skipped.append(str(item["id"]))
                        if result.skipped:
                            result.warnings.append(f"{len(result.skipped)} 条建议的译名依据不足，请单独核对。")
                outdated = [item for item in picked if item.get("basis") and (
                    not makes(item, str(item.get("term_to") or ""))
                    or (item["basis"] == "decision"
                        and decided(decisions, str(item.get("work") or ""), str(item.get("term") or "")) != item.get("term_to")))]
                if outdated:
                    result.warnings.append(f"{len(outdated)} 条改名与已确认的译名不一致，未采纳。")
                    result.skipped.extend(str(item["id"]) for item in outdated)
                    picked = [item for item in picked if item not in outdated]
                with session.lock:
                    seq = len(session.events)
                held_back = result
                taken = [dict(item) for item in picked] + [item for item in listed if "conflict_dst" in item]
                result = applier.accept(picked, seq, allow_merge=edited is None)
                result.skipped.extend(held_back.skipped)
                result.warnings.extend(held_back.warnings)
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
                items = reconcile_pending(items, result.changes, rejected, taken)
                ledger.extend(result.changes)
            else:
                targets: dict[str, set[str]] = {}
                for item in items:
                    if item.get("id") in wanted and item.get("status") == "accepted" and item.get("change"):
                        targets.setdefault(str(item["change"]), set()).add(str(item["id"]))
                texts = {}
                for change in reversed(ledger):
                    if str(change.get("id")) in targets:
                        reverted, conflicts = applier.undo(change, targets[str(change["id"])], result)
                        result.skipped.extend(conflicts)
                        for item in items:
                            if item.get("id") in reverted:
                                item["status"] = "pending"
                                item.pop("change", None)
                        reopen_questions(session, reverted)
                        items, rejected = restore_superseded(items, rejected, reverted)
                        texts.update(undone_texts(change, reverted))
                items = follow_texts(items, texts)
            store.write_proposals(session, items, rejected)
            store.write_changes(session, ledger)
        store.persist(session)
        return {
            "proposals": alternatives(items),
            "rejected": mark_alternatives(rejected),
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
            manual = any(str(row.get("proposal", "")).startswith("refused-")
                         for change in targets for row in change.get("items", ()) if not row.get("undone"))
            job = store.read_job(session) if manual else None
            if job and (session.running or job.status == "running"):
                raise BridgeError.invalid_argument("请先暂停校对，再撤销手动修改。")
            reverted_all: list[str] = []
            restored_doubts: dict[str, str] = {}
            texts = {}
            for change in reversed(targets):
                if change.get("undone"):
                    continue
                reverted, conflicts = applier.undo(change, None, result)
                reverted_all.extend(reverted)
                texts.update(undone_texts(change, reverted))
                for entry in change.get("items", []):
                    pid = str(entry.get("proposal", ""))
                    if pid.startswith("unc-") and pid in reverted:
                        restored_doubts[pid[4:]] = str(entry.get("restored", entry["before"]))
                result.skipped.extend(conflicts)
            if job:
                reopen_refusals(service, store, session, tasks, job, reverted_all)
            reopen_questions(session, reverted_all)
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
            items, rejected = restore_superseded(items, rejected, reverted_all)
            items = follow_texts(items, texts)
            store.write_proposals(session, items, rejected)
            store.write_changes(session, ledger)
        store.persist(session)
        return {
            "changes": ledger,
            "proposals": alternatives(items),
            "rejected": mark_alternatives(rejected),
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
        workspace.decisions = tuple(store.read_uncertainties(session)[1])
        call = ToolCall(id=uuid.uuid4().hex[:12], name=name, arguments=dict(arguments))
        outcome = run_tool(workspace, call)
        record_checks(session, workspace, outcome.rejections)
        saved = save(session, workspace, outcome.proposals, worker=False) if outcome.proposals else Saved()
        doubts = save_uncertainties(session, workspace, outcome.uncertainties) if outcome.uncertainties else 0
        data = {"call_id": call.id, "tool": name, "ok": outcome.ok, "summary": outcome.summary,
                "arguments": describe_arguments(call), "proposed": len(saved.pending),
                "held": len(saved.held), "duplicates": len(saved.skipped), "rejected_count": len(outcome.rejections),
                "evidence": outcome.text[:1600], "rejected": [r.to_dict() for r in outcome.rejections[:MAX_REPORTED]]}
        emit(session, "tool", data)
        return {**data, "text": outcome.text, "uncertainties": doubts + saved.questions, "warnings": warnings}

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

    discussion = build_discussion_handler(service, store, tasks, assistant_model, save, _effective_identity, resolve)
    return {
        "assistant.discuss": discuss,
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
        "assistant.resolve_sources": unlocked(resolve_sources),
        "assistant.set_sources": set_sources,
        "assistant.set_relations": set_relations,
        "assistant.relocate_source": relocate_source,
        "assistant.set_backup": set_backup,
        "assistant.set_identity": set_identity,
        "assistant.proposals": unlocked(proposals),
        "assistant.uncertainties": unlocked(uncertainties),
        "assistant.resolve_uncertainty": resolve_uncertainty,
        "assistant.job_action": job_action,
        "assistant.request_log": lambda payload: request_log(session_of(payload), payload),
        "assistant.changes": changes,
        "assistant.resolve": resolve,
        "assistant.undo": undo,
        "assistant.compact": compact,
        "assistant.context": context,
        "assistant.defaults": defaults,
    }


__all__ = ["ASSISTANT_DIRNAME", "build_assistant_handlers", "resolve_paths"]
