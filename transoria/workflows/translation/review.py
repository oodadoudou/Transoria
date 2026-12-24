"""AI review of finished translations: request building, reply parsing and the quality gate.

The model only proposes edits. Every proposal must pass the same checks as a
translation (alignment, residue, glossary) before a person sees it.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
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
    glossary_characters,
)
from transoria.workflows.translation.review_evidence import (
    added_beside_pronoun,
    pronoun_replacements,
    removes_passage,
)
from transoria.workflows.translation.rules import Glossary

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
- For a gender or pronoun issue, also give "who": the name, as written in the source or the records, of the person the changed words refer to, even when the paragraph leaves it out. Give a role only for someone never named.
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
    quotes: tuple[str, ...] = ()
    who: str = ""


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
    # The fragments the edit says it rewrites, as quoted when it was made.
    quotes: tuple[str, ...] = ()
    # For a gender or pronoun fix: whom the changed words refer to.
    who: str = ""
    # Ephemeral search intent. Never a name decision, a proof of identity or an edit operation.
    trace: tuple[str, ...] = ()
    local_only: bool = False

    def to_dict(self) -> dict[str, object]:
        data = {
            "segment_id": self.segment_id,
            "original_dst": self.original_dst,
            "suggested_dst": self.suggested_dst,
            "issue": self.issue,
            "reason": self.reason,
        }
        if self.term and self.term_to:
            data = {**data, "term": self.term, "term_to": self.term_to}
        if self.who:
            data = {**data, "who": self.who}
        if self.quotes:
            data = {**data, "quotes": list(self.quotes)}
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
        quotes = earlier.quotes if earlier is not None else ()
        if isinstance(old, str) and isinstance(new, str):
            base = earlier.dst if earlier is not None else items[segment_id]
            try:
                text, unplaced, quotes = apply_fragment(base, old, new), "", (*quotes, old)
            except ValueError:
                text, unplaced = base, old
        elif isinstance(dst, str):
            text, unplaced = dst, ""
        else:
            continue
        term, term_to = (str(parsed.get(key) or "").strip() for key in ("term", "term_to"))
        who = str(parsed.get("who") or "").strip()
        proposals[segment_id] = ReviewProposal(
            segment_id=segment_id,
            dst=text,
            issue=earlier.issue if earlier is not None else (issue if issue in ISSUE_TYPES else "other"),
            reason="；".join(part for part in (earlier.reason if earlier else "", reason) if part),
            unplaced=unplaced,
            term=earlier.term if earlier is not None and earlier.term else term,
            term_to=earlier.term_to if earlier is not None and earlier.term else term_to,
            quotes=quotes,
            # Two people changed in one paragraph leave no single person to state.
            who=who if earlier is None or earlier.who == who else "",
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


_PLACEHOLDER = re.compile(r"[�-]|[□■○●◯◇◆△▲☐]{2,}")
_NAME_PAUSES = re.compile(r"[\s…‥·・.,，、\-—~～]+")
_EVIDENCE_TAGS = frozenset({
    "name_unsupported", "name_mismatch", "name_collision", "number_unsupported",
})


def _placeholder_chars(text: str) -> int:
    return sum(len(match) for match in _PLACEHOLDER.findall(text))


def _numbers(text: str) -> Counter[str]:
    return Counter(re.findall(r"\d+", unicodedata.normalize("NFKC", text)))


def _bare(text: str) -> str:
    return _NAME_PAUSES.sub("", text)


def name_in_source(term: str, src: str) -> bool:
    """Spacing and stammer pauses do not change which name the source writes."""
    return bool(_bare(term) and src) and _bare(term) in _bare(src)


def name_count(term: str, src: str) -> int:
    return _bare(src).count(_bare(term)) if _bare(term) else 0


def evidence_failure(rejection: ReviewRejection) -> bool:
    """The edit may be right but its stated evidence does not check out; a person should decide."""
    return bool(_EVIDENCE_TAGS.intersection(rejection.failed))


def _name_tags(suggestion: ReviewSuggestion, src: str, confirmed: Collection[str]) -> tuple[str, ...]:
    term, term_to = suggestion.term, suggestion.term_to
    # Punctuation or spacing alone normalizes to nothing and would match any source.
    if not (_bare(term) and _bare(term_to)):
        return ("name_unsupported",)
    before, after = (_bare(text).count(_bare(term_to)) for text in (suggestion.original_dst, suggestion.suggested_dst))
    if after <= before:
        return ("name_mismatch",)
    # Without a source the old translation, or a user-confirmed name, is the only evidence.
    if not (name_in_source(term, src) if src else term in suggestion.original_dst or term in confirmed):
        return ("name_unsupported",)
    # Another character already carries this name; one source mention cannot rename a second person.
    if before and (not src or after > _bare(src).count(_bare(term))):
        return ("name_collision",)
    return ()


def _unsupported_tags(suggestion: ReviewSuggestion, src: str, confirmed: Collection[str]) -> tuple[str, ...]:
    if _placeholder_chars(suggestion.suggested_dst) < _placeholder_chars(suggestion.original_dst):
        return ("placeholder_filled",)
    suggested, source = _numbers(suggestion.suggested_dst), _numbers(src)
    if any(suggested[number] > source[number] for number in suggested - _numbers(suggestion.original_dst)):
        return ("number_unsupported",)
    if suggestion.issue == "name":
        return _name_tags(suggestion, src, confirmed)
    # A stated mapping under another label must still be the change actually made.
    if suggestion.term and suggestion.term_to:
        before, after = (_bare(text).count(_bare(suggestion.term_to))
                         for text in (suggestion.original_dst, suggestion.suggested_dst))
        if after <= before:
            return ("name_mismatch",)
    return ()


def _unbacked_expansion(edit: ReviewSuggestion, src: str, identities: Sequence[tuple[str, str]],
                        glossary: Sequence[GlossaryTerm]) -> bool:
    """Each added full name needs its own source occurrence. Context-only review has no such count."""
    before, after = edit.original_dst, edit.suggested_dst
    direct = {new: old for old, new in pronoun_replacements(before, after)}
    # Match the entire recorded spelling, not an arbitrary fragment of a word-order edit.
    candidates = set(direct)
    forms = {form for _, form in identities}
    forms.update(term.dst for term in glossary if term.src == edit.who)
    if edit.term and edit.term_to and (edit.who == edit.term or edit.issue == "name"):
        forms.add(edit.term_to)
    for form in forms:
        if form and form in after and after.count(form) > before.count(form) and added_beside_pronoun(before, after, form):
            candidates.add(form)
    for change in candidates:
        names = {name for name, dst in identities if dst == change}
        names.update(term.src for term in glossary if term.dst == change)
        if not names and edit.term_to == change and edit.term and edit.term != direct.get(change):
            names.add(edit.term)
        if not names and edit.who and (change == edit.who or change in before):
            names.add(edit.who)
        count = name_count(change, after)
        if names and count > name_count(change, before) and not any(name_count(name, src) >= count for name in names):
            return True
    return False


def gate_proposal(
    proposal: ReviewProposal,
    item: ReviewItem,
    *,
    glossary: Sequence[GlossaryTerm],
    source_language: Language | None,
    target_language: Language | None,
    confirmed_names: Collection[str] = (),
    identities: Sequence[tuple[str, str]] | None = None,
    whole_glossary: Glossary | None = None,
) -> ReviewSuggestion | ReviewRejection | None:
    """``None`` means the proposal changes nothing and is dropped silently."""

    suggested = proposal.dst
    suggestion = ReviewSuggestion(
        segment_id=item.segment_id,
        original_dst=item.dst,
        suggested_dst=suggested,
        issue=proposal.issue,
        reason=proposal.reason,
        # A stated mapping is kept under any issue label; the save layer decides what it needs.
        term=proposal.term,
        term_to=proposal.term_to,
        quotes=proposal.quotes,
        who=proposal.who,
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
    agreed = [entry.dst for entry in whole_glossary.entries if entry.enabled] if whole_glossary else []
    verdict = evaluate_segment_confidence(
        reference,
        suggested,
        min_length_ratio=0.25,
        max_length_ratio=4.0,
        max_punctuation_delta=12,
        source_language=source_language,
        target_language=target_language,
        agreed_characters=glossary_characters([*agreed, *(term.dst for term in glossary)]),
    )
    blocking = tuple(tag for tag in verdict.tags if tag in _BLOCKING_TAGS)
    if blocking:
        return ReviewRejection(suggestion, blocking)
    for term in glossary:
        if term.src in item.src and term.dst in item.dst and term.dst not in suggested:
            return ReviewRejection(suggestion, ("glossary_dropped",), dropped_term=term.dst)
    if removes_passage(item.dst, suggested):
        return ReviewRejection(suggestion, ("passage_removed",))
    if identities is not None and item.src.strip() and _unbacked_expansion(suggestion, item.src, identities, glossary):
        return ReviewRejection(suggestion, ("pronoun_expansion",))
    unsupported = _unsupported_tags(suggestion, item.src, confirmed_names)
    if unsupported:
        return ReviewRejection(suggestion, unsupported)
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
    "evidence_failure",
    "gate_proposal",
    "name_count",
    "name_in_source",
    "parse_review_reply",
]
