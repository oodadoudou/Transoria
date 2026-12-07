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
from transoria.prompts import PromptKind
from transoria.workflows.translation.review import (
    ReviewItem,
    ReviewSuggestion,
    build_review_system_prompt,
)
from transoria.workflows.translation.review_batch import ReviewBatchOutcome, review_positions
from transoria.workflows.translation.rules import Glossary

if TYPE_CHECKING:
    from transoria.bridge.task_service import TaskService

SUGGESTIONS_FILENAME = "review-suggestions.json"
MAX_REVIEW_BATCH = 40

Handler = Callable[[Mapping[str, object]], dict[str, object]]

# AI review and the proofreading agent write the same store from different threads.
STORE_LOCK = threading.Lock()


MAX_REJECTED = 2000


def _read_file(service: "TaskService", task_id: str) -> Mapping[str, object]:
    path = service.cache.task_dir(task_id) / SUGGESTIONS_FILENAME
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, Mapping) else {}


def _read_store(service: "TaskService", task_id: str) -> dict[str, dict[str, object]]:
    entries = _read_file(service, task_id).get("suggestions")
    if not isinstance(entries, Mapping):
        return {}
    return {str(key): dict(value) for key, value in entries.items() if isinstance(value, Mapping)}


def read_rejected(service: "TaskService", task_id: str) -> list[dict[str, object]]:
    """Rejected suggestions, oldest first, kept so the same edit is not proposed again."""

    rejected = _read_file(service, task_id).get("rejected")
    return [dict(item) for item in rejected if isinstance(item, Mapping)] if isinstance(rejected, list) else []


def write_rejected(service: "TaskService", task_id: str, rejected: Sequence[Mapping[str, object]]) -> None:
    _write_store(service, task_id, _read_store(service, task_id), rejected)


def _write_store(
    service: "TaskService",
    task_id: str,
    entries: Mapping[str, Mapping[str, object]],
    rejected: Sequence[Mapping[str, object]] | None = None,
) -> None:
    kept = list(read_rejected(service, task_id) if rejected is None else rejected)[-MAX_REJECTED:]
    path = service.cache.task_dir(task_id) / SUGGESTIONS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps({"suggestions": entries, "rejected": kept}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(temporary, path)


def _rejected_before(suggestion: ReviewSuggestion, rejected: Sequence[Mapping[str, object]]) -> bool:
    return any(
        item.get("segment_id") == suggestion.segment_id
        and item.get("original_dst") == suggestion.original_dst
        and (item.get("suggested_dst") == suggestion.suggested_dst or item.get("issue") == suggestion.issue)
        for item in rejected
    )


def store_pending_suggestions(
    service: "TaskService",
    task_id: str,
    suggestions: Sequence[ReviewSuggestion],
    extra: Mapping[str, object] | None = None,
) -> list[ReviewSuggestion]:
    """Returns the suggestions skipped because the user rejected the same edit of the same text before."""

    with STORE_LOCK:
        entries = _read_store(service, task_id)
        rejected = read_rejected(service, task_id)
        skipped: list[ReviewSuggestion] = []
        for suggestion in suggestions:
            if _rejected_before(suggestion, rejected):
                skipped.append(suggestion)
                continue
            entries[suggestion.segment_id] = {
                **{key: value for key, value in suggestion.to_dict().items() if key != "segment_id"},
                **(extra or {}),
                "status": "pending",
            }
        _write_store(service, task_id, entries, rejected)
        return skipped


def build_review_handlers(
    service: "TaskService",
    *,
    load_snapshot: Handler,
    update_segment: Handler,
) -> dict[str, Handler]:
    store_lock = STORE_LOCK

    def read_store(task_id: str) -> dict[str, dict[str, object]]:
        return _read_store(service, task_id)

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

        raw_glossary = record.metadata.get("glossary")
        glossary = (
            Glossary.from_records([entry for entry in raw_glossary if isinstance(entry, Mapping)])
            if isinstance(raw_glossary, list)
            else None
        )
        client = service.llm_client_factory()

        async def call() -> ReviewBatchOutcome:
            try:
                return await review_positions(
                    client=client,
                    model=model,
                    system_prompt=build_review_system_prompt(
                        preset, source_language=source_language, target_language=target_language
                    ),
                    book=[_review_item(item) for item in items],
                    positions=[position[segment_id] for segment_id in wanted],
                    glossary=glossary,
                    source_language=source_language,
                    target_language=target_language,
                )
            finally:
                await client.aclose()

        with released():
            outcome = asyncio.run(call())
        skipped = store_pending_suggestions(service, task_id, outcome.suggestions)
        suggestions = [suggestion for suggestion in outcome.suggestions if suggestion not in skipped]
        return {
            "task_id": task_id,
            "reviewed": wanted,
            "suggestions": [{**suggestion.to_dict(), "status": "pending"} for suggestion in suggestions],
            "rejected": [item.to_dict() for item in outcome.rejections],
            "usage": {
                "input_tokens": outcome.usage.input_tokens,
                "output_tokens": outcome.usage.output_tokens,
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
            rejected = read_rejected(service, task_id)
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
                    rejected.append({"segment_id": segment_id, **entries.pop(segment_id), "status": "rejected"})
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
            _write_store(service, task_id, entries, rejected)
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


__all__ = [
    "MAX_REVIEW_BATCH",
    "STORE_LOCK",
    "SUGGESTIONS_FILENAME",
    "build_review_handlers",
    "store_pending_suggestions",
]
