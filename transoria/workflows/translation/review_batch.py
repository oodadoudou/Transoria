"""One AI review request over a few segments of a book, with neighbouring context and matched glossary terms."""

from __future__ import annotations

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
class ReviewBatchOutcome:
    reviewed: tuple[str, ...]
    suggestions: tuple[ReviewSuggestion, ...]
    rejections: tuple[ReviewRejection, ...]
    usage: TokenUsage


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
    strict_reply: bool = False,
    on_usage: Callable[[TokenUsage], None] | None = None,
) -> ReviewBatchOutcome:
    items = [book[position] for position in positions]
    reviewed = {item.segment_id for item in items}
    context = context_items(book, positions, reviewed)
    terms = matched_terms(glossary, [*items, *context])
    if strict_reply:
        system_prompt += "\nIf the entire batch has no corrections, reply exactly OK."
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
    if strict_reply and response.content.strip() != "OK":
        lines = [line for line in response.content.splitlines() if line.strip()]
        if not lines or any(not parse_review_reply(line, items=translations) for line in lines):
            raise LlmRequestError("Invalid review reply: expected edit records or OK; retry this range")
    for proposal in parse_review_reply(response.content, items=translations):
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
    )


__all__ = [
    "CONTEXT_AFTER",
    "CONTEXT_BEFORE",
    "ReviewBatchOutcome",
    "context_items",
    "matched_terms",
    "review_positions",
]
