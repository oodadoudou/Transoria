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
MAX_CONTEXT = 120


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
    # Malformed or unverifiable findings about reviewed items, discarded without failing the group.
    dropped: int = 0


def _file_of(segment_id: str) -> str:
    return segment_id.split(":", 1)[0]


def context_items(
    book: Sequence[ReviewItem], positions: Sequence[int], reviewed: set[str], size: int = 0
) -> list[ReviewItem]:
    """``size`` widens the window to that many paragraphs on each side, across chapter files."""

    before, after = (size, size) if size else (CONTEXT_BEFORE, CONTEXT_AFTER)
    picked: dict[int, ReviewItem] = {}
    for position in positions:
        file_key = _file_of(book[position].segment_id)
        for neighbour in range(position - before, position + after + 1):
            if not 0 <= neighbour < len(book) or neighbour in picked:
                continue
            item = book[neighbour]
            if item.segment_id in reviewed or (not size and _file_of(item.segment_id) != file_key):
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
    context_size: int = 0,
    can_widen: bool = True,
) -> ReviewBatchOutcome:
    items = [book[position] for position in positions]
    reviewed = {item.segment_id for item in items}
    context = context_items(book, positions, reviewed, min(max(0, context_size), MAX_CONTEXT))
    terms = matched_terms(glossary, [*items, *context])
    base_prompt = system_prompt
    if strict_reply:
        system_prompt += "\nIf there are no findings, reply exactly OK."
        if can_widen:
            system_prompt += (
                "\nIf an item cannot be judged from the supplied paragraphs, output "
                '{"id": "<id>", "more_context": <paragraphs needed on each side>} for it instead of guessing; '
                f"it is sent again once with up to {MAX_CONTEXT} paragraphs on each side."
            )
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
    widen: dict[str, int] = {}
    dropped = 0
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
            if not isinstance(record, dict) or str(record.get("id", "")).strip() not in by_id:
                raise LlmRequestError("Invalid review reply: expected edit records or OK", code="review.invalid_reply")
            wanted = record.get("more_context")
            if "more_context" in record and str(record.get("id", "")).strip() in by_id:
                if can_widen:
                    widen[str(record["id"]).strip()] = wanted if type(wanted) is int and wanted > 0 else MAX_CONTEXT
                continue
            fields = ("id", "question", "reason", "evidence", "context_segment_id", "context_quote")
            if not all(isinstance(record.get(key), str) and record[key].strip() for key in fields):
                dropped += 1
                continue
            if allowed_issues and record.get("issue") not in allowed_issues:
                continue
            finding = ContextQuestion(
                segment_id=record["id"].strip(), question=record["question"].strip(), reason=record["reason"].strip(),
                evidence=record["evidence"].strip(), context_segment_id=record["context_segment_id"].strip(),
                context_quote=record["context_quote"].strip(),
            )
            item = by_id[finding.segment_id]
            if (item.src.strip() or finding.evidence not in item.dst
                    or finding.context_quote not in supplied.get(finding.context_segment_id, "")):
                dropped += 1
                continue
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
    if widen:
        local = {item.segment_id: position for item, position in zip(items, positions)}
        wider = await review_positions(
            client=client, model=model, system_prompt=base_prompt, book=book,
            positions=[local[key] for key in widen], glossary=glossary,
            source_language=source_language, target_language=target_language, log_label=log_label,
            review_brief=review_brief, allowed_issues=allowed_issues, strict_reply=strict_reply,
            on_usage=on_usage, context_size=max(context_size, *widen.values()), can_widen=False,
        )
        suggestions.extend(wider.suggestions)
        rejections.extend(wider.rejections)
        questions.extend(wider.questions)
        dropped += wider.dropped
    return ReviewBatchOutcome(
        reviewed=tuple(item.segment_id for item in items),
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
        usage=response.usage,
        questions=tuple(questions),
        dropped=dropped,
    )


__all__ = [
    "CONTEXT_AFTER",
    "CONTEXT_BEFORE",
    "ReviewBatchOutcome",
    "context_items",
    "matched_terms",
    "review_positions",
]
