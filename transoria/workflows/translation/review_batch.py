"""One AI review request over a few segments of a book, with neighbouring context and matched glossary terms."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from transoria.domain import Language
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.llm.usage import TokenUsage
from transoria.workflows.translation.review import (
    GlossaryTerm,
    ReviewItem,
    ReviewRejection,
    ReviewSuggestion,
    build_review_user_prompt,
    gate_proposal,
    parse_review_reply,
)
from transoria.workflows.translation.rules import Glossary

CONTEXT_BEFORE = 8
CONTEXT_AFTER = 3


@dataclass(frozen=True)
class ContextQuestion:
    segment_id: str
    question: str
    reason: str
    evidence: str
    context_segment_id: str
    context_quote: str


@dataclass(frozen=True)
class ReviewBatchOutcome:
    reviewed: tuple[str, ...]
    suggestions: tuple[ReviewSuggestion, ...]
    rejections: tuple[ReviewRejection, ...]
    usage: TokenUsage
    questions: tuple[ContextQuestion, ...] = ()


def _file_of(segment_id: str) -> str:
    return segment_id.split(":", 1)[0]


def context_items(book: Sequence[ReviewItem], positions: Sequence[int], reviewed: set[str]) -> list[ReviewItem]:
    picked: dict[int, ReviewItem] = {}
    for position in positions:
        file_key = _file_of(book[position].segment_id)
        for neighbour in range(position - CONTEXT_BEFORE, position + CONTEXT_AFTER + 1):
            if not 0 <= neighbour < len(book) or neighbour in picked:
                continue
            item = book[neighbour]
            if item.segment_id in reviewed or _file_of(item.segment_id) != file_key:
                continue
            picked[neighbour] = item
    return [picked[index] for index in sorted(picked)]


def matched_terms(glossary: Glossary | None, items: Sequence[ReviewItem]) -> list[GlossaryTerm]:
    if glossary is None:
        return []
    terms: dict[tuple[str, str], GlossaryTerm] = {}
    for item in items:
        for entry in glossary.match(item.src):
            terms[(entry.src, entry.dst)] = GlossaryTerm(src=entry.src, dst=entry.dst, info=entry.info)
    return list(terms.values())


def _unwrap_review_reply(content: str) -> str:
    """Normalize presentation only. Every record still goes through strict validation."""
    content = content.strip()
    lines = content.splitlines()
    if len(lines) >= 3 and lines[0].strip().lower() in {"```", "```json", "```jsonl"} and lines[-1].strip() == "```":
        content = "\n".join(lines[1:-1]).strip()
    if content.startswith("[") or (content.startswith("{") and "\n" in content):
        try:
            records = json.loads(content)
        except ValueError:
            return content  # May already be JSONL.
        if isinstance(records, dict):
            records = [records]
        if isinstance(records, list) and records and all(isinstance(item, dict) for item in records):
            return "\n".join(json.dumps(item, ensure_ascii=False) for item in records)
    return content


async def review_positions(
    *,
    client: LlmClient,
    model: ModelConfig,
    system_prompt: str,
    book: Sequence[ReviewItem],
    positions: Sequence[int],
    glossary: Glossary | None,
    source_language: Language,
    target_language: Language,
    log_label: str = "",
    review_brief: str = "",
    allowed_issues: Sequence[str] = (),
    strict_reply: bool = False,
    on_usage: Callable[[TokenUsage], None] | None = None,
) -> ReviewBatchOutcome:
    items = [book[position] for position in positions]
    reviewed = {item.segment_id for item in items}
    context = context_items(book, positions, reviewed)
    terms = matched_terms(glossary, [*items, *context])
    if strict_reply:
        system_prompt += "\nIf there are no findings, reply exactly OK."
        if allowed_issues:
            system_prompt += "\nFor this task, every edit and question must have an issue from: " + ", ".join(allowed_issues) + ". Skip other findings."
        if any(not item.src.strip() for item in items):
            system_prompt += (
                "\nFor a source-free item with a concrete contextual contradiction and no certain correction, "
                "return a question instead of an edit. Use one JSON line with id, question, reason, evidence "
                "(exact quote from its dst), context_segment_id and context_quote (exact supporting translation "
                "from a supplied paragraph). Explain how the two quotes conflict in the requested language. "
                "Skip speculative questions."
            )
    user_prompt = build_review_user_prompt(items, context=context, glossary=terms)
    if review_brief:
        user_prompt = f"[Review instructions]\n{review_brief}\n\n{user_prompt}"
    response = await client.chat(
        ChatRequest(
            model=model,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            log_label=log_label,
        )
    )
    if on_usage is not None:
        on_usage(response.usage)
    by_id = {item.segment_id: item for item in items}
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    translations = {key: item.dst for key, item in by_id.items()}
    edit_reply = _unwrap_review_reply(response.content) if strict_reply else response.content
    questions: list[ContextQuestion] = []
    if strict_reply and edit_reply.strip() != "OK":
        lines = [line for line in edit_reply.splitlines() if line.strip()]
        supplied = {item.segment_id: item.dst for item in [*context, *items]}
        edits: list[str] = []
        if not lines:
            raise LlmRequestError("Invalid review reply: expected edit records or OK", code="review.invalid_reply")
        for line in lines:
            parsed = parse_review_reply(line, items=translations)
            if parsed:
                if allowed_issues and parsed[0].issue not in allowed_issues:
                    continue
                edits.append(line)
                continue
            try:
                record = json.loads(line)
            except ValueError:
                record = None
            if not isinstance(record, dict):
                raise LlmRequestError("Invalid review reply: expected edit records or OK", code="review.invalid_reply")
            fields = ("id", "question", "reason", "evidence", "context_segment_id", "context_quote")
            if not all(isinstance(record.get(key), str) and record[key].strip() for key in fields):
                raise LlmRequestError("Invalid review reply: expected a grounded question, edit records or OK", code="review.invalid_reply")
            if allowed_issues and record.get("issue") not in allowed_issues:
                continue
            finding = ContextQuestion(
                segment_id=record["id"].strip(), question=record["question"].strip(), reason=record["reason"].strip(),
                evidence=record["evidence"].strip(), context_segment_id=record["context_segment_id"].strip(),
                context_quote=record["context_quote"].strip(),
            )
            item = by_id.get(finding.segment_id)
            if (item is None or item.src.strip() or finding.evidence not in item.dst
                    or finding.context_quote not in supplied.get(finding.context_segment_id, "")):
                raise LlmRequestError("Context question cites unavailable translation evidence; retry this range")
            questions.append(finding)
        edit_reply = "\n".join(edits)
    for proposal in parse_review_reply(edit_reply, items=translations):
        outcome = gate_proposal(
            proposal,
            by_id[proposal.segment_id],
            glossary=terms,
            source_language=source_language,
            target_language=target_language,
        )
        if isinstance(outcome, ReviewSuggestion):
            suggestions.append(outcome)
        elif isinstance(outcome, ReviewRejection):
            rejections.append(outcome)
    return ReviewBatchOutcome(
        reviewed=tuple(item.segment_id for item in items),
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
        usage=response.usage,
        questions=tuple(questions),
    )


__all__ = [
    "CONTEXT_AFTER",
    "CONTEXT_BEFORE",
    "ReviewBatchOutcome",
    "context_items",
    "matched_terms",
    "review_positions",
]
