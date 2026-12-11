"""AI review of finished translations: request building, reply parsing and the quality gate.

The model only proposes edits. Every proposal must pass the same checks as a
translation (alignment, residue, glossary) before a person sees it.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from transoria.domain import Language, language_prompt_label
from transoria.llm.decoders import _parse_json_line, _preprocess
from transoria.prompts import PromptContext, PromptPreset, build_prompt
from transoria.workflows.translation.confidence import (
    TAG_FUNCTION_WORD_RESIDUE,
    TAG_LINE_BREAK_DRIFT,
    TAG_MODEL_CHATTER,
    TAG_SOURCE_RESIDUE,
    TAG_TARGET_LANGUAGE_WEAK,
    TAG_TRUNCATED,
    evaluate_segment_confidence,
)

ISSUE_TYPES: tuple[str, ...] = (
    "name",
    "gender",
    "pronoun",
    "omission",
    "mistranslation",
    "address",
    "style",
    "residue",
    "other",
)

_BLOCKING_TAGS = frozenset(
    {
        TAG_SOURCE_RESIDUE,
        TAG_LINE_BREAK_DRIFT,
        TAG_TRUNCATED,
        TAG_MODEL_CHATTER,
        TAG_FUNCTION_WORD_RESIDUE,
        TAG_TARGET_LANGUAGE_WEAK,
    }
)

_OUTPUT_FORMAT = """\
Output format:
- For each finding within the requested review scope in [Review], output one JSON object per line:
  {{"id": "<id>", "old": "<the wrong text, copied exactly from the translation>", "new": "<its correction>", "issue": "<issue>", "reason": "<short reason>"}}
- <old> must occur exactly once in that translation; add a few neighbouring characters when it would not. Several wrong parts of one item take several lines.
- Before proposing an omission, locate the meaning in the full translation and neighbouring context, including paraphrases, merged sentences and shortened names. Add only a specific missing detail supported by the source. If already expressed, skip it.
- <issue> is one of: {issues}.
- For a name issue (a person, place or title), also give "term": the name as written in the source (without a source, as currently translated) and "term_to": its corrected form.
- Write <reason> in {target_language}.
- Output nothing for items whose translation is correct. Output nothing else."""


_NO_SOURCE_NOTE = (
    "[Note] For each item with empty src, review the translation in context, including adjacent [Review] "
    "and [Context] paragraphs. Use evidence relevant to the request, such as speaker, pronoun, sequence of actions, timeline and names. "
    "Quote translated wording and explain the contradiction in the reason. Preserve plausible readings. "
    "Missing source alone is not a finding; do not infer missing source text or claim a verified mistranslation."
)


@dataclass(frozen=True)
class ReviewItem:
    segment_id: str
    src: str
    dst: str
    candidates: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class GlossaryTerm:
    src: str
    dst: str
    info: str = ""


@dataclass(frozen=True)
class ReviewProposal:
    segment_id: str
    dst: str
    issue: str
    reason: str
    # Set when an old/new fragment could not be placed; the gate rejects the proposal.
    unplaced: str = ""
    term: str = ""
    term_to: str = ""


@dataclass(frozen=True)
class ReviewSuggestion:
    segment_id: str
    original_dst: str
    suggested_dst: str
    issue: str
    reason: str
    # Edits from one book-wide replacement share a group and are shown together.
    group: str = ""
    # For a name fix: the name as written in the source (or the old translation) and its corrected form.
    term: str = ""
    term_to: str = ""

    reference_id: str = ""

    def to_dict(self) -> dict[str, str]:
        data = {
            "segment_id": self.segment_id,
            "original_dst": self.original_dst,
            "suggested_dst": self.suggested_dst,
            "issue": self.issue,
            "reason": self.reason,
        }
        if self.term and self.term_to:
            data = {**data, "term": self.term, "term_to": self.term_to}
        return {**data, "group": self.group} if self.group else data


@dataclass(frozen=True)
class ReviewRejection:
    suggestion: ReviewSuggestion
    failed: tuple[str, ...]
    dropped_term: str = ""

    @property
    def segment_id(self) -> str:
        return self.suggestion.segment_id

    def to_dict(self) -> dict[str, object]:
        return {**self.suggestion.to_dict(), "failed": list(self.failed), "dropped_term": self.dropped_term}


def build_review_system_prompt(
    preset: PromptPreset, *, source_language: Language, target_language: Language
) -> str:
    target_label = language_prompt_label(target_language)
    body = build_prompt(
        preset,
        PromptContext(
            source_language=language_prompt_label(source_language),
            target_language=target_label,
        ),
    )
    output_format = _OUTPUT_FORMAT.format(
        issues=", ".join(ISSUE_TYPES), target_language=target_label
    )
    return f"{body}\n\n{output_format}"


def cited_candidate(record: Mapping[str, object], issue: str, candidates: Mapping[str, str]) -> str | None:
    """An empty ID means context-only. None means a required citation did not validate."""
    ref_id = str(record.get("ref_id") or "").strip()
    quote = str(record.get("ref_quote") or "").strip()
    if not ref_id and not quote and issue not in {"omission", "mistranslation"}:
        return ""
    if ref_id in candidates and len(quote) >= 2 and quote in candidates[ref_id]:
        return ref_id
    return None


def build_review_user_prompt(
    items: Sequence[ReviewItem],
    *,
    context: Sequence[ReviewItem],
    glossary: Sequence[GlossaryTerm],
) -> str:
    sections: list[str] = []
    if glossary:
        lines = [f"{term.src} -> {term.dst}" + (f" ({term.info})" if term.info else "") for term in glossary]
        sections.append("[Glossary]\n" + "\n".join(lines))
    if context:
        sections.append("[Context] read-only\n" + "\n".join(_item_line(item) for item in context))
    sections.append("[Review]\n" + "\n".join(_item_line(item) for item in items))
    if any(not item.src and not item.candidates for item in items):
        sections.append(_NO_SOURCE_NOTE)
    return "\n\n".join(sections)


def _item_line(item: ReviewItem) -> str:
    return json.dumps({"id": item.segment_id, "src": item.src, "dst": item.dst}, ensure_ascii=False)


def apply_fragment(dst: str, old: str, new: str) -> str:
    """Raises ValueError unless ``old`` occurs exactly once in ``dst``."""

    count = dst.count(old) if old else 0
    if count == 0:
        raise ValueError("fragment_not_found")
    if count > 1:
        raise ValueError("fragment_ambiguous")
    return dst.replace(old, new, 1)


def parse_review_reply(raw: str, *, items: Mapping[str, str]) -> list[ReviewProposal]:
    """``items`` maps each reviewable id to its current translation; fragments of one id apply in order."""

    proposals: dict[str, ReviewProposal] = {}
    for line in _preprocess(raw).splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        parsed = _parse_json_line(line)
        if not isinstance(parsed, Mapping):
            continue
        segment_id = str(parsed.get("id", "")).strip()
        if segment_id not in items:
            continue
        issue = str(parsed.get("issue", "")).strip().lower()
        reason = str(parsed.get("reason", "")).strip()
        earlier = proposals.get(segment_id)
        if earlier is not None and earlier.unplaced:
            continue
        old, new, dst = parsed.get("old"), parsed.get("new"), parsed.get("dst")
        if isinstance(old, str) and isinstance(new, str):
            base = earlier.dst if earlier is not None else items[segment_id]
            try:
                text, unplaced = apply_fragment(base, old, new), ""
            except ValueError:
                text, unplaced = base, old
        elif isinstance(dst, str):
            text, unplaced = dst, ""
        else:
            continue
        term, term_to = (str(parsed.get(key) or "").strip() for key in ("term", "term_to"))
        proposals[segment_id] = ReviewProposal(
            segment_id=segment_id,
            dst=text,
            issue=earlier.issue if earlier is not None else (issue if issue in ISSUE_TYPES else "other"),
            reason="；".join(part for part in (earlier.reason if earlier else "", reason) if part),
            unplaced=unplaced,
            term=earlier.term if earlier is not None and earlier.term else term,
            term_to=earlier.term_to if earlier is not None and earlier.term else term_to,
        )
    return list(proposals.values())


def _sentences(text: str) -> list[str]:
    parts = re.split(r"[。!?！？…\n]+|(?<!\d)\.|\.(?!\d)", unicodedata.normalize("NFKC", text))
    return [clean for part in parts if (clean := re.sub(r"""[\s,，、:：;；“”‘’「」『』"']+""", "", part))]


def _shortened_copy(existing: str, added: str) -> bool:
    # A missing character well inside a long otherwise identical sentence (e.g. a shortened name).
    if len(added) < 16 or len(existing) != len(added) + 1:
        return False
    gap = next((i for i, char in enumerate(added) if char != existing[i]), len(added))
    return (3 <= gap <= len(added) - 3 and "\u4e00" <= existing[gap] <= "\u9fff"
            and existing[gap] not in "不没沒无無未非别別莫零一二两兩三四五六七八九十百千万萬亿億"
            and existing[gap + 1:] == added[gap:])


def duplicates_translated_sentence(original: str, suggested: str, source: str) -> bool:
    if len(suggested) <= len(original) or not original.strip():
        return False
    before, after = _sentences(original), _sentences(suggested)
    if len(after) <= len(before):
        return False
    old, new = Counter(before), Counter(after)
    retained = old & new
    added = new - old
    if not any(len(line) >= 10 and (line in retained or any(_shortened_copy(prior, line) for prior in retained))
               for line in added):
        return False
    # Extra source sentences or repeated dialogue can justify repetition in the translation.
    source_lines = _sentences(source)
    return len(source_lines) < len(after) and len(source_lines) == len(set(source_lines))


def gate_proposal(
    proposal: ReviewProposal,
    item: ReviewItem,
    *,
    glossary: Sequence[GlossaryTerm],
    source_language: Language | None,
    target_language: Language | None,
) -> ReviewSuggestion | ReviewRejection | None:
    """``None`` means the proposal changes nothing and is dropped silently."""

    suggested = proposal.dst
    suggestion = ReviewSuggestion(
        segment_id=item.segment_id,
        original_dst=item.dst,
        suggested_dst=suggested,
        issue=proposal.issue,
        reason=proposal.reason,
        term=proposal.term if proposal.issue == "name" else "",
        term_to=proposal.term_to if proposal.issue == "name" else "",
    )
    if proposal.unplaced:
        return ReviewRejection(suggestion, ("fragment_not_found",))
    if suggested.strip() == item.dst.strip():
        return None
    # A book without its original text is checked against the old translation instead.
    reference = item.src or item.dst
    if suggested.count("\n") != reference.count("\n"):
        return ReviewRejection(suggestion, ("line_count",))
    if duplicates_translated_sentence(item.dst, suggested, item.src):
        return ReviewRejection(suggestion, ("duplicate_translation",))
    verdict = evaluate_segment_confidence(
        reference,
        suggested,
        min_length_ratio=0.25,
        max_length_ratio=4.0,
        max_punctuation_delta=12,
        source_language=source_language,
        target_language=target_language,
    )
    blocking = tuple(tag for tag in verdict.tags if tag in _BLOCKING_TAGS)
    if blocking:
        return ReviewRejection(suggestion, blocking)
    for term in glossary:
        if term.src in item.src and term.dst in item.dst and term.dst not in suggested:
            return ReviewRejection(suggestion, ("glossary_dropped",), dropped_term=term.dst)
    return suggestion


__all__ = [
    "GlossaryTerm",
    "ISSUE_TYPES",
    "ReviewItem",
    "ReviewProposal",
    "ReviewRejection",
    "ReviewSuggestion",
    "apply_fragment",
    "build_review_system_prompt",
    "build_review_user_prompt",
    "gate_proposal",
    "parse_review_reply",
]
