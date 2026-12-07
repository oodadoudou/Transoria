"""Bridge surface for AI review: run a batch, list suggestions, accept / reject / undo them."""

from __future__ import annotations

import asyncio
import json
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING

from transoria.bridge.call_lock import released
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.domain import Language
from transoria.llm.client import ChatRequest
from transoria.prompts import PromptKind
from transoria.workflows.translation.review import (
    GlossaryTerm,
    ReviewItem,
    ReviewRejection,
    ReviewSuggestion,
    build_review_system_prompt,
    build_review_user_prompt,
    gate_proposal,
    parse_review_reply,
)
from transoria.workflows.translation.rules import Glossary

if TYPE_CHECKING:
    from transoria.bridge.task_service import TaskService

SUGGESTIONS_FILENAME = "review-suggestions.json"
MAX_REVIEW_BATCH = 40
CONTEXT_BEFORE = 8
CONTEXT_AFTER = 3

Handler = Callable[[Mapping[str, object]], dict[str, object]]

# AI review and the proofreading agent write the same store from different threads.
STORE_LOCK = threading.Lock()


def _read_store(service: "TaskService", task_id: str) -> dict[str, dict[str, object]]:
    path = service.cache.task_dir(task_id) / SUGGESTIONS_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    entries = raw.get("suggestions") if isinstance(raw, Mapping) else None
    if not isinstance(entries, Mapping):
        return {}
    return {str(key): dict(value) for key, value in entries.items() if isinstance(value, Mapping)}


def _write_store(service: "TaskService", task_id: str, entries: Mapping[str, Mapping[str, object]]) -> None:
    path = service.cache.task_dir(task_id) / SUGGESTIONS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"suggestions": entries}, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, path)


def store_pending_suggestions(
    service: "TaskService",
    task_id: str,
    suggestions: Sequence[ReviewSuggestion],
    extra: Mapping[str, object] | None = None,
) -> None:
    with STORE_LOCK:
        entries = _read_store(service, task_id)
        for suggestion in suggestions:
            entries[suggestion.segment_id] = {
                **{key: value for key, value in suggestion.to_dict().items() if key != "segment_id"},
                **(extra or {}),
                "status": "pending",
            }
        _write_store(service, task_id, entries)


def build_review_handlers(
    service: "TaskService",
    *,
    load_snapshot: Handler,
    update_segment: Handler,
) -> dict[str, Handler]:
    store_lock = STORE_LOCK

    def read_store(task_id: str) -> dict[str, dict[str, object]]:
        return _read_store(service, task_id)

    def write_store(task_id: str, entries: Mapping[str, Mapping[str, object]]) -> None:
        _write_store(service, task_id, entries)

    def listing(entries: Mapping[str, Mapping[str, object]]) -> list[dict[str, object]]:
        return [{"segment_id": key, **value} for key, value in sorted(entries.items())]

    def review_segments(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        raw_ids = payload.get("segment_ids")
        if (
            not isinstance(raw_ids, list)
            or not 1 <= len(raw_ids) <= MAX_REVIEW_BATCH
            or not all(isinstance(item, str) and item for item in raw_ids)
        ):
            raise BridgeError.invalid_argument(
                f"segment_ids must contain between 1 and {MAX_REVIEW_BATCH} ids.",
                field="segment_ids",
            )
        snapshot = load_snapshot({"task_id": task_id})
        items = [item for item in snapshot["items"] if isinstance(item, Mapping)]
        position = {str(item["segment_id"]): index for index, item in enumerate(items)}
        wanted = [segment_id for segment_id in dict.fromkeys(raw_ids) if segment_id in position]
        if not wanted:
            raise BridgeError.not_found("none of the segments exist in this task.", details={"task_id": task_id})

        record = service.cache.load_record(task_id)
        source_language = _language(record.metadata.get("source_language"))
        target_language = _language(record.metadata.get("target_language"))
        if source_language is None or target_language is None:
            raise BridgeError.invalid_argument("task cache has invalid language metadata.", details={"task_id": task_id})
        settings = service.settings_store.load_all()
        model = service._resolve_model_profile(
            settings.app.active_translation_review_model_id,
            field="active_translation_review_model_id",
        )
        preset = service._resolve_prompt_preset(
            settings.app.active_translation_review_prompt_id, kind=PromptKind.TRANSLATION_REVIEW
        )

        review_items = [_review_item(items[position[segment_id]]) for segment_id in wanted]
        context = _context_items(items, [position[segment_id] for segment_id in wanted], set(wanted))
        glossary = _matched_terms(record.metadata.get("glossary"), [*review_items, *context])
        request = ChatRequest(
            model=model,
            system_prompt=build_review_system_prompt(
                preset, source_language=source_language, target_language=target_language
            ),
            user_prompt=build_review_user_prompt(review_items, context=context, glossary=glossary),
        )
        client = service.llm_client_factory()

        async def call():
            try:
                return await client.chat(request)
            finally:
                await client.aclose()

        with released():
            response = asyncio.run(call())
        by_id = {item.segment_id: item for item in review_items}
        suggestions: list[ReviewSuggestion] = []
        rejected: list[ReviewRejection] = []
        for proposal in parse_review_reply(response.content, allowed_ids=set(by_id)):
            outcome = gate_proposal(
                proposal,
                by_id[proposal.segment_id],
                glossary=glossary,
                source_language=source_language,
                target_language=target_language,
            )
            if isinstance(outcome, ReviewSuggestion):
                suggestions.append(outcome)
            elif isinstance(outcome, ReviewRejection):
                rejected.append(outcome)

        store_pending_suggestions(service, task_id, suggestions)
        return {
            "task_id": task_id,
            "reviewed": wanted,
            "suggestions": [{**suggestion.to_dict(), "status": "pending"} for suggestion in suggestions],
            "rejected": [item.to_dict() for item in rejected],
            "usage": {
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
            },
        }

    def review_suggestions(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        with store_lock:
            return {"task_id": task_id, "suggestions": listing(read_store(task_id))}

    def resolve_review_suggestions(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        action = payload.get("action")
        if action not in {"accept", "reject", "undo"}:
            raise BridgeError.invalid_argument("action must be 'accept', 'reject', or 'undo'.", field="action")
        raw_ids = payload.get("segment_ids")
        if not isinstance(raw_ids, list) or not all(isinstance(item, str) for item in raw_ids):
            raise BridgeError.invalid_argument("segment_ids must be a list of ids.", field="segment_ids")
        edited = payload.get("dst")
        if edited is not None and (action != "accept" or len(raw_ids) != 1 or not isinstance(edited, str)):
            raise BridgeError.invalid_argument("dst applies to accepting a single suggestion.", field="dst")
        with store_lock:
            entries = read_store(task_id)
            current = {
                str(item["segment_id"]): str(item.get("dst", ""))
                for item in load_snapshot({"task_id": task_id})["items"]
                if isinstance(item, Mapping)
            }
            skipped: list[str] = []
            for segment_id in raw_ids:
                entry = entries.get(segment_id)
                if entry is None:
                    continue
                status = entry.get("status")
                original = str(entry.get("original_dst", ""))
                suggested = str(entry.get("suggested_dst", ""))
                if action == "reject" and status == "pending":
                    del entries[segment_id]
                elif action == "accept" and status == "pending":
                    # A hand edit after the review wins; the stale suggestion is left for the user.
                    if current.get(segment_id) != original:
                        skipped.append(segment_id)
                        continue
                    if isinstance(edited, str):
                        suggested = edited
                        entry["suggested_dst"] = edited
                    update_segment({"task_id": task_id, "segment_id": segment_id, "dst": suggested})
                    entry["status"] = "accepted"
                elif action == "undo" and status == "accepted":
                    if current.get(segment_id) != suggested:
                        skipped.append(segment_id)
                        continue
                    update_segment({"task_id": task_id, "segment_id": segment_id, "dst": original})
                    entry["status"] = "pending"
            write_store(task_id, entries)
            return {"task_id": task_id, "suggestions": listing(entries), "skipped": skipped}

    return {
        "proofreading.review_segments": review_segments,
        "proofreading.review_suggestions": review_suggestions,
        "proofreading.resolve_review_suggestions": resolve_review_suggestions,
    }


def _language(value: object) -> Language | None:
    try:
        return Language(str(value))
    except ValueError:
        return None


def _review_item(item: Mapping[str, object]) -> ReviewItem:
    return ReviewItem(
        segment_id=str(item["segment_id"]), src=str(item.get("src", "")), dst=str(item.get("dst", ""))
    )


def _file_of(segment_id: str) -> str:
    return segment_id.split(":", 1)[0]


def _context_items(
    items: list[Mapping[str, object]], positions: list[int], reviewed: set[str]
) -> list[ReviewItem]:
    picked: dict[int, ReviewItem] = {}
    for position in positions:
        file_key = _file_of(str(items[position]["segment_id"]))
        for neighbour in range(position - CONTEXT_BEFORE, position + CONTEXT_AFTER + 1):
            if not 0 <= neighbour < len(items) or neighbour in picked:
                continue
            segment_id = str(items[neighbour]["segment_id"])
            if segment_id in reviewed or _file_of(segment_id) != file_key:
                continue
            picked[neighbour] = _review_item(items[neighbour])
    return [picked[index] for index in sorted(picked)]


def _matched_terms(raw_glossary: object, items: list[ReviewItem]) -> list[GlossaryTerm]:
    if not isinstance(raw_glossary, list):
        return []
    glossary = Glossary.from_records([entry for entry in raw_glossary if isinstance(entry, Mapping)])
    terms: dict[tuple[str, str], GlossaryTerm] = {}
    for item in items:
        for entry in glossary.match(item.src):
            terms[(entry.src, entry.dst)] = GlossaryTerm(src=entry.src, dst=entry.dst, info=entry.info)
    return list(terms.values())


__all__ = [
    "MAX_REVIEW_BATCH",
    "STORE_LOCK",
    "SUGGESTIONS_FILENAME",
    "build_review_handlers",
    "store_pending_suggestions",
]
