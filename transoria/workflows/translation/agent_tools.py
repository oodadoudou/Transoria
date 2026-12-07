"""What the proofreading agent can do with a book: look things up and propose edits.

The book never enters the conversation; every tool returns a short, bounded
answer, and edits go through the same gate as AI review.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from transoria.domain import Language
from transoria.llm.tools import ToolCall, ToolSpec
from transoria.tools.replacement import ReplacementRule, apply_rules
from transoria.workflows.translation.review import (
    ISSUE_TYPES,
    GlossaryTerm,
    ReviewItem,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
    apply_fragment,
    gate_proposal,
)
from transoria.workflows.translation.rules import Glossary

MAX_RESULT_CHARS = 8000
SNIPPET_CHARS = 160
MAX_LIST = 50
MAX_READ_AROUND = 20
MAX_EDITS_PER_CALL = 20
MAX_BATCH_REVIEW = 1000
MAX_REPLACE = 2000
MAX_SAMPLES = 10
MAX_OPTIONS = 3


@dataclass(frozen=True)
class Segment:
    segment_id: str
    src: str
    dst: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class BookIndex:
    segments: tuple[Segment, ...]
    glossary_records: tuple[Mapping[str, object], ...]
    source_language: Language | None
    target_language: Language | None
    position: Mapping[str, int] = field(default_factory=dict, compare=False)
    glossary: Glossary | None = field(default=None, compare=False)

    @classmethod
    def from_snapshot(
        cls,
        items: Sequence[Mapping[str, object]],
        glossary: object,
        *,
        source_language: Language | None,
        target_language: Language | None,
    ) -> "BookIndex":
        segments = tuple(
            Segment(
                segment_id=str(item["segment_id"]),
                src=str(item.get("src", "")),
                dst=str(item.get("dst", "")),
                tags=tuple(str(tag) for tag in item.get("tags") or ()),
            )
            for item in items
            if isinstance(item, Mapping) and "segment_id" in item
        )
        records = tuple(
            dict(entry) for entry in glossary or () if isinstance(entry, Mapping)
        ) if isinstance(glossary, (list, tuple)) else ()
        return cls(
            segments=segments,
            glossary_records=records,
            source_language=source_language,
            target_language=target_language,
            position={segment.segment_id: index for index, segment in enumerate(segments)},
            glossary=Glossary.from_records(list(records)),
        )

    def get(self, segment_id: str) -> Segment | None:
        index = self.position.get(segment_id)
        return None if index is None else self.segments[index]

    def matched_terms(self, src: str) -> list[GlossaryTerm]:
        if self.glossary is None:
            return []
        return [GlossaryTerm(src=entry.src, dst=entry.dst, info=entry.info) for entry in self.glossary.match(src)]


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    summary: str
    ok: bool = True
    suggestions: tuple[ReviewSuggestion, ...] = ()
    rejections: tuple[ReviewRejection, ...] = ()


def _object(properties: Mapping[str, object], required: Sequence[str] = ()) -> dict[str, object]:
    schema: dict[str, object] = {"type": "object", "properties": dict(properties)}
    if required:
        schema["required"] = list(required)
    return schema


_INT = {"type": "integer"}
_STR = {"type": "string"}

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="overview",
        description="Book size, files, flagged-segment counts by tag, and glossary size.",
        parameters=_object({}),
    ),
    ToolSpec(
        name="search",
        description=(
            "Find segments whose source and/or translation contain text. Returns matching ids with "
            "short snippets and the total count. Use offset to page."
        ),
        parameters=_object(
            {
                "query": {**_STR, "description": "Text to find, or a regular expression when regex is true."},
                "field": {"type": "string", "enum": ["src", "dst", "both"], "description": "Default both."},
                "regex": {"type": "boolean"},
                "offset": _INT,
                "limit": {**_INT, "description": f"At most {MAX_LIST}."},
            },
            ["query"],
        ),
    ),
    ToolSpec(
        name="read",
        description=(
            "Read full source and translation of segments, with neighbours from the same file. "
            "Give segment_id with before/after, or a list of segment_ids."
        ),
        parameters=_object(
            {
                "segment_id": _STR,
                "before": {**_INT, "description": f"Neighbours before, at most {MAX_READ_AROUND}. Default 3."},
                "after": {**_INT, "description": f"Neighbours after, at most {MAX_READ_AROUND}. Default 3."},
                "segment_ids": {"type": "array", "items": _STR},
            }
        ),
    ),
    ToolSpec(
        name="list_flags",
        description="List segments the automatic checks flagged, optionally only one tag.",
        parameters=_object({"tag": _STR, "offset": _INT, "limit": _INT}),
    ),
    ToolSpec(
        name="glossary",
        description="Glossary entries (source, translation, note), optionally filtered by text.",
        parameters=_object({"query": _STR}),
    ),
    ToolSpec(
        name="term_usage",
        description=(
            "How a source term is translated across the book: segments whose source contains it, how many "
            "translations contain each variant (default: the glossary translation), and segments using none."
        ),
        parameters=_object(
            {"src": _STR, "variants": {"type": "array", "items": _STR}},
            ["src"],
        ),
    ),
    ToolSpec(
        name="glossary_check",
        description=(
            "Check every glossary term across the whole book: for each term, how many segments contain the "
            "source term, and where the translation lacks the glossary translation, whether it uses a near "
            "variant (likely a wrong rendering), keeps the source text, uses part of the name, or none of these "
            "(often a pronoun or omission, not an error). Most suspicious terms first."
        ),
        parameters=_object({"limit": {**_INT, "description": f"At most {MAX_LIST}. Default 30."}}),
    ),
    ToolSpec(
        name="batch_review",
        description=(
            "Have the review model check a range of segments in the background, with neighbouring context, "
            f"at most {MAX_BATCH_REVIEW} segments per call. Give start_id and end_id (inclusive, book order) "
            "or segment_ids; only_flagged keeps only segments the automatic checks flagged. Passing edits "
            "are shown to the user directly; the result summarises them by issue."
        ),
        parameters=_object(
            {
                "start_id": _STR,
                "end_id": _STR,
                "segment_ids": {"type": "array", "items": _STR},
                "only_flagged": {"type": "boolean"},
            }
        ),
    ),
    ToolSpec(
        name="propose_edits",
        description=(
            "Propose corrections to single segments. Each edit replaces old, the wrong text copied exactly from "
            "the current translation, with new; old must occur once in that translation. Several edits may "
            "target one segment. Edits are checked (line count, source residue, glossary) and only passing edits "
            "are shown to the user, who decides whether to apply them."
        ),
        parameters=_object(
            {
                "edits": {
                    "type": "array",
                    "items": _object(
                        {
                            "segment_id": _STR,
                            "old": _STR,
                            "new": _STR,
                            "issue": {"type": "string", "enum": list(ISSUE_TYPES)},
                            "reason": _STR,
                        },
                        ["segment_id", "old", "new", "issue", "reason"],
                    ),
                }
            },
            ["edits"],
        ),
    ),
    ToolSpec(
        name="replace_text",
        description=(
            "Fix the same wrong text in many segments at once, such as a misspelt name, with the replacement "
            "engine. Changes the translations in scope where find matches; src_contains keeps only segments whose "
            "source contains that text, segment_ids limits the scope. preview returns the match count and samples "
            "without proposing. Otherwise every passing change is proposed and shown to the user as one group."
        ),
        parameters=_object(
            {
                "find": {**_STR, "description": "Text to find in translations, or a regular expression when regex is true."},
                "replace": _STR,
                "regex": {"type": "boolean"},
                "src_contains": _STR,
                "segment_ids": {"type": "array", "items": _STR},
                "issue": {"type": "string", "enum": list(ISSUE_TYPES)},
                "reason": _STR,
                "preview": {"type": "boolean"},
            },
            ["find", "replace", "issue", "reason"],
        ),
    ),
    ToolSpec(
        name="ask_user",
        description=(
            "Ask the user a question only they can decide, after gathering the evidence, with up to "
            f"{MAX_OPTIONS} short options, recommended first. The turn ends; the answer comes as the next message."
        ),
        parameters=_object(
            {"question": _STR, "options": {"type": "array", "items": _STR, "maxItems": MAX_OPTIONS}},
            ["question", "options"],
        ),
    ),
    ToolSpec(
        name="propose_note",
        description=(
            "Suggest a lasting rule for the user's proofreading notes, such as how a character addresses another, "
            "or a kind of edit the user keeps rejecting. The user decides whether to add it."
        ),
        parameters=_object({"text": _STR}, ["text"]),
    ),
)


def _snippet(text: str) -> str:
    flat = text.replace("\n", " / ")
    return flat if len(flat) <= SNIPPET_CHARS else flat[: SNIPPET_CHARS - 1] + "…"


def _bounded(lines: Sequence[str], tail: str = "") -> str:
    out: list[str] = []
    used = len(tail)
    for line in lines:
        if used + len(line) + 1 > MAX_RESULT_CHARS:
            out.append("[truncated: narrow the query or use offset]")
            break
        out.append(line)
        used += len(line) + 1
    if tail:
        out.append(tail)
    return "\n".join(out)


def _int(arguments: Mapping[str, object], key: str, default: int, *, low: int, high: int) -> int:
    value = arguments.get(key, default)
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        number = default
    return max(low, min(high, number))


def _file_of(segment_id: str) -> str:
    return segment_id.split(":", 1)[0]


def run_tool(index: BookIndex, call: ToolCall) -> ToolOutcome:
    if call.invalid_arguments:
        return ToolOutcome(
            text=f"Error: arguments were not a JSON object: {call.invalid_arguments[:200]}",
            summary="invalid arguments",
            ok=False,
        )
    handler = _HANDLERS.get(call.name)
    if handler is None:
        return ToolOutcome(text=f"Error: unknown tool {call.name!r}.", summary="unknown tool", ok=False)
    try:
        return handler(index, call.arguments)
    except re.error as exc:
        return ToolOutcome(text=f"Error: invalid regular expression: {exc}", summary="invalid regex", ok=False)
    except ValueError as exc:
        return ToolOutcome(text=f"Error: {exc}", summary=str(exc), ok=False)


def _overview(index: BookIndex, _arguments: Mapping[str, object]) -> ToolOutcome:
    files = Counter(_file_of(segment.segment_id) for segment in index.segments)
    tags = Counter(tag for segment in index.segments for tag in segment.tags)
    lines = [
        f"segments: {len(index.segments)}",
        f"files: {len(files)} ({', '.join(f'{key}: {count}' for key, count in sorted(files.items()))})",
        f"glossary entries: {len(index.glossary_records)}",
        "flags: " + (", ".join(f"{tag} {count}" for tag, count in tags.most_common()) or "none"),
    ]
    return ToolOutcome(text="\n".join(lines), summary=f"{len(index.segments)} segments")


def _search(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    query = str(arguments.get("query", ""))
    if not query:
        raise ValueError("query is empty")
    field_name = str(arguments.get("field") or "both")
    if field_name not in {"src", "dst", "both"}:
        raise ValueError("field must be src, dst or both")
    if arguments.get("regex"):
        pattern = re.compile(query)
        matches = pattern.search
    else:
        def matches(text: str) -> bool:
            return query in text
    hits = [
        segment
        for segment in index.segments
        if (field_name in {"src", "both"} and matches(segment.src))
        or (field_name in {"dst", "both"} and matches(segment.dst))
    ]
    offset = _int(arguments, "offset", 0, low=0, high=max(0, len(hits)))
    limit = _int(arguments, "limit", 20, low=1, high=MAX_LIST)
    page = hits[offset : offset + limit]
    lines = [f"{segment.segment_id} | {_snippet(segment.src)} | {_snippet(segment.dst)}" for segment in page]
    tail = f"total {len(hits)}, showing {offset + 1 if page else 0}-{offset + len(page)}"
    return ToolOutcome(text=_bounded(lines, tail), summary=f"{len(hits)}")


def _read(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    raw_ids = arguments.get("segment_ids")
    picked: list[int] = []
    if isinstance(raw_ids, list) and raw_ids:
        missing = [str(item) for item in raw_ids if str(item) not in index.position]
        if missing:
            raise ValueError(f"unknown segment ids: {', '.join(missing[:10])}")
        picked = sorted({index.position[str(item)] for item in raw_ids[:MAX_LIST]})
    else:
        segment_id = str(arguments.get("segment_id", ""))
        center = index.position.get(segment_id)
        if center is None:
            raise ValueError(f"unknown segment id: {segment_id!r}")
        before = _int(arguments, "before", 3, low=0, high=MAX_READ_AROUND)
        after = _int(arguments, "after", 3, low=0, high=MAX_READ_AROUND)
        file_key = _file_of(segment_id)
        picked = [
            position
            for position in range(center - before, center + after + 1)
            if 0 <= position < len(index.segments)
            and _file_of(index.segments[position].segment_id) == file_key
        ]
    lines = []
    for position in picked:
        segment = index.segments[position]
        lines.append(f"[{segment.segment_id}]\nsrc: {segment.src}\ndst: {segment.dst}")
    return ToolOutcome(text=_bounded(lines), summary=f"{len(picked)}")


def _list_flags(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    tag = str(arguments.get("tag") or "")
    hits = [segment for segment in index.segments if segment.tags and (not tag or tag in segment.tags)]
    offset = _int(arguments, "offset", 0, low=0, high=max(0, len(hits)))
    limit = _int(arguments, "limit", 20, low=1, high=MAX_LIST)
    page = hits[offset : offset + limit]
    lines = [
        f"{segment.segment_id} [{', '.join(segment.tags)}] | {_snippet(segment.src)} | {_snippet(segment.dst)}"
        for segment in page
    ]
    return ToolOutcome(text=_bounded(lines, f"total {len(hits)}"), summary=f"{len(hits)}")


def _glossary(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    query = str(arguments.get("query") or "")
    rows = [
        record
        for record in index.glossary_records
        if record.get("enabled", True) is not False
        and (not query or any(query in str(record.get(key, "")) for key in ("src", "dst", "info")))
    ]
    lines = [
        f"{record.get('src', '')} -> {record.get('dst', '')}" + (f" ({record['info']})" if record.get("info") else "")
        for record in rows[:200]
    ]
    return ToolOutcome(text=_bounded(lines, f"total {len(rows)}"), summary=f"{len(rows)}")


def _term_usage(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    term = str(arguments.get("src", "")).strip()
    if not term:
        raise ValueError("src is empty")
    entries = [record for record in index.glossary_records if str(record.get("src", "")).strip() == term]
    raw_variants = arguments.get("variants")
    variants = [str(item) for item in raw_variants if str(item)] if isinstance(raw_variants, list) else []
    if not variants:
        variants = [str(record.get("dst", "")) for record in entries if record.get("dst")]
    hits = [segment for segment in index.segments if term in segment.src]
    lines = [f"segments whose source contains {term!r}: {len(hits)}"]
    lines.extend(f"glossary note: {record['info']}" for record in entries if record.get("info"))
    for variant in variants:
        lines.append(f"translation contains {variant!r}: {sum(variant in segment.dst for segment in hits)}")
    if not variants:
        lines.append("no glossary translation; pass variants to count")
    none = [segment for segment in hits if not any(variant in segment.dst for variant in variants)]
    if variants:
        near: Counter[str] = Counter()
        for segment in none:
            for variant in variants:
                near.update(near_variants(segment.dst, variant))
        lines.append(f"using none of these: {len(none)}")
        if near:
            lines.append("near variants: " + ", ".join(f"{text} ×{count}" for text, count in near.most_common(10)))
        lines.extend(
            f"{segment.segment_id} | {_snippet(segment.src)} | {_snippet(segment.dst)}" for segment in none[:30]
        )
    return ToolOutcome(text=_bounded(lines), summary=f"{len(hits)}")


def _gated(index: BookIndex, segment: Segment, dst: str, issue: str, reason: str) -> ReviewSuggestion | ReviewRejection | None:
    return gate_proposal(
        ReviewProposal(
            segment_id=segment.segment_id,
            dst=dst,
            issue=issue if issue in ISSUE_TYPES else "other",
            reason=reason,
        ),
        ReviewItem(segment_id=segment.segment_id, src=segment.src, dst=segment.dst),
        glossary=index.matched_terms(segment.src),
        source_language=index.source_language,
        target_language=index.target_language,
    )


def _rejection_text(rejection: ReviewRejection) -> str:
    detail = f" (dropped glossary term {rejection.dropped_term!r})" if rejection.dropped_term else ""
    return f"rejected by checks: {', '.join(rejection.failed)}{detail}"


def _propose_edits(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    raw_edits = arguments.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValueError("edits must be a non-empty list")
    if len(raw_edits) > MAX_EDITS_PER_CALL:
        raise ValueError(f"at most {MAX_EDITS_PER_CALL} edits per call")
    drafts: dict[str, tuple[str, str, list[str]]] = {}
    lines: list[str] = []
    for raw in raw_edits:
        if not isinstance(raw, Mapping):
            lines.append("skipped: edit is not an object")
            continue
        segment_id = str(raw.get("segment_id", ""))
        segment = index.get(segment_id)
        if segment is None:
            lines.append(f"{segment_id}: unknown segment id")
            continue
        text, issue, reasons = drafts.get(segment_id, (segment.dst, str(raw.get("issue") or "other"), []))
        old = str(raw.get("old", ""))
        try:
            text = apply_fragment(text, old, str(raw.get("new", "")))
        except ValueError as exc:
            problem = (
                "old occurs more than once; add neighbouring characters"
                if str(exc) == "fragment_ambiguous"
                else "old is not in the current translation"
            )
            lines.append(f"{segment_id}: {problem}. Current translation: {text}")
            continue
        drafts[segment_id] = (text, issue, [*reasons, str(raw.get("reason", ""))])
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    for segment_id, (text, issue, reasons) in drafts.items():
        segment = index.get(segment_id)
        assert segment is not None
        outcome = _gated(index, segment, text, issue, "；".join(reason for reason in reasons if reason))
        if outcome is None:
            lines.append(f"{segment_id}: unchanged, dropped")
        elif isinstance(outcome, ReviewRejection):
            rejections.append(outcome)
            lines.append(f"{segment_id}: {_rejection_text(outcome)}")
        else:
            suggestions.append(outcome)
            lines.append(f"{segment_id}: proposed")
    return ToolOutcome(
        text="\n".join(lines),
        summary=f"{len(suggestions)}/{len(raw_edits)}",
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
    )


def _change_snippet(before: str, after: str, margin: int = 12) -> str:
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end = 0
    while end < min(len(before), len(after)) - start and before[-1 - end] == after[-1 - end]:
        end += 1
    left = max(0, start - margin)
    return (
        f"{before[left:len(before) - end + margin]} => {after[left:len(after) - end + margin]}".replace("\n", " / ")
    )


def _replace_text(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    find = str(arguments.get("find", ""))
    substitute = str(arguments.get("replace", ""))
    if not find:
        raise ValueError("find is empty")
    if find == substitute and not arguments.get("regex"):
        raise ValueError("find and replace are the same")
    raw_ids = arguments.get("segment_ids")
    if isinstance(raw_ids, list) and raw_ids:
        missing = [str(item) for item in raw_ids if str(item) not in index.position]
        if missing:
            raise ValueError(f"unknown segment ids: {', '.join(missing[:10])}")
        scope = [index.segments[position] for position in sorted({index.position[str(item)] for item in raw_ids})]
    else:
        scope = list(index.segments)
    src_contains = str(arguments.get("src_contains") or "")
    if src_contains:
        scope = [segment for segment in scope if src_contains in segment.src]
    rule = ReplacementRule(src=find, dst=substitute, regex=bool(arguments.get("regex")), case_sensitive=True)
    changes: list[tuple[Segment, str]] = []
    for segment in scope:
        result = apply_rules(segment.dst, [rule])
        if result.errors:
            raise ValueError(result.errors[0])
        if result.replacement_count:
            changes.append((segment, result.text))
    if not changes:
        return ToolOutcome(text=f"no translation in scope ({len(scope)} segments) matches", summary="0")
    if len(changes) > MAX_REPLACE:
        raise ValueError(f"{len(changes)} segments match; at most {MAX_REPLACE}, narrow with src_contains or segment_ids")
    samples = [f"{segment.segment_id}: {_change_snippet(segment.dst, text)}" for segment, text in changes[:MAX_SAMPLES]]
    if arguments.get("preview"):
        lines = [f"{len(changes)} of {len(scope)} segments in scope would change; samples:", *samples]
        return ToolOutcome(text=_bounded(lines), summary=f"{len(changes)}")
    group = f"{find} → {substitute}"
    issue = str(arguments.get("issue") or "other")
    reason = str(arguments.get("reason", ""))
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    for segment, text in changes:
        outcome = _gated(index, segment, text, issue, reason)
        if isinstance(outcome, ReviewSuggestion):
            suggestions.append(replace(outcome, group=group))
        elif isinstance(outcome, ReviewRejection):
            rejections.append(replace(outcome, suggestion=replace(outcome.suggestion, group=group)))
    failed = Counter(check for rejection in rejections for check in rejection.failed)
    lines = [
        f"proposed {len(suggestions)} of {len(changes)} matching segments as one group",
        *([f"rejected by checks: {', '.join(f'{check} {count}' for check, count in failed.most_common())} "
           f"(e.g. {', '.join(rejection.segment_id for rejection in rejections[:5])})"] if rejections else []),
        "samples:",
        *samples,
    ]
    return ToolOutcome(
        text=_bounded(lines),
        summary=f"{len(suggestions)}/{len(changes)}",
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
    )


_PUNCTUATION = re.compile(r"[\s\W_]")
# A name cut short and followed by a particle ("李治的") is not a misspelling.
_FUNCTION_CHARS = frozenset("的了是在和与说对把被也就都着过吗呢吧啊呀哦等们")


def near_variants(text: str, term: str) -> Counter[str]:
    """Same-length spans of ``text`` that differ from ``term`` in one character: likely misspellings of a name."""

    variants: Counter[str] = Counter()
    if len(term) < 3:
        return variants
    for start in range(len(text) - len(term) + 1):
        window = text[start : start + len(term)]
        differing = [position for position in range(len(term)) if window[position] != term[position]]
        changed = window[differing[0]] if len(differing) == 1 else ""
        if changed and not _PUNCTUATION.match(changed) and changed not in _FUNCTION_CHARS:
            variants[window] += 1
    return variants


@dataclass
class _TermGaps:
    found: int = 0
    missing: list[str] = field(default_factory=list)
    variants: Counter[str] = field(default_factory=Counter)
    variant_segments: int = 0
    kept_source: int = 0
    partial: int = 0

    @property
    def suspicious(self) -> int:
        return sum(self.variants.values()) + self.kept_source


def _term_gaps(segments: Sequence[Segment], src: str, dst: str) -> _TermGaps:
    gaps = _TermGaps()
    halves = {dst[index : index + 2] for index in range(len(dst) - 1)} if len(dst) >= 3 else set()
    for segment in segments:
        gaps.found += 1
        if dst in segment.dst:
            continue
        gaps.missing.append(segment.segment_id)
        variants = near_variants(segment.dst, dst)
        if variants:
            gaps.variants.update(variants)
            gaps.variant_segments += 1
        elif src in segment.dst:
            gaps.kept_source += 1
        elif any(half in segment.dst for half in halves):
            gaps.partial += 1
    return gaps


def _describe_gaps(gaps: _TermGaps) -> str:
    parts = []
    if gaps.variants:
        parts.append("near variants " + ", ".join(f"{text} ×{count}" for text, count in gaps.variants.most_common(5)))
    if gaps.kept_source:
        parts.append(f"source text kept {gaps.kept_source}")
    if gaps.partial:
        parts.append(f"part of it {gaps.partial}")
    rest = len(gaps.missing) - gaps.variant_segments - gaps.kept_source - gaps.partial
    if rest:
        parts.append(f"none of these {rest}")
    return "; ".join(parts)


def _glossary_check(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    if index.glossary is None or not index.glossary_records:
        return ToolOutcome(text="the glossary is empty", summary="0")
    segments_by_term: dict[tuple[str, str, str], list[Segment]] = {}
    for segment in index.segments:
        for entry in index.glossary.match(segment.src):
            if entry.dst:
                segments_by_term.setdefault((entry.src, entry.dst, entry.info), []).append(segment)
    report = [(key, _term_gaps(segments, key[0], key[1])) for key, segments in segments_by_term.items()]
    ranked = sorted(
        ((key, gaps) for key, gaps in report if gaps.missing),
        key=lambda item: (-item[1].suspicious, -len(item[1].missing)),
    )
    limit = _int(arguments, "limit", 30, low=1, high=MAX_LIST)
    lines = [
        f"{src} -> {dst}" + (f" ({info})" if info else "")
        + f": in {gaps.found} segments, lacks it in {len(gaps.missing)}: {_describe_gaps(gaps)} "
        f"(e.g. {', '.join(gaps.missing[:3])})"
        for (src, dst, info), gaps in ranked[:limit]
    ]
    tail = f"terms found in the book: {len(report)}, with gaps: {len(ranked)}"
    return ToolOutcome(text=_bounded(lines, tail), summary=f"{len(ranked)}/{len(report)}")


def batch_positions(index: BookIndex, arguments: Mapping[str, object]) -> list[int]:
    raw_ids = arguments.get("segment_ids")
    if isinstance(raw_ids, list) and raw_ids:
        missing = [str(item) for item in raw_ids if str(item) not in index.position]
        if missing:
            raise ValueError(f"unknown segment ids: {', '.join(missing[:10])}")
        positions = sorted({index.position[str(item)] for item in raw_ids})
    else:
        start_id = str(arguments.get("start_id") or "")
        end_id = str(arguments.get("end_id") or start_id)
        if start_id not in index.position or end_id not in index.position:
            raise ValueError("give segment_ids, or start_id and end_id that exist")
        start, end = sorted((index.position[start_id], index.position[end_id]))
        positions = list(range(start, end + 1))
    if arguments.get("only_flagged"):
        positions = [position for position in positions if index.segments[position].tags]
    if not positions:
        raise ValueError("no segments to review")
    if len(positions) > MAX_BATCH_REVIEW:
        raise ValueError(f"{len(positions)} segments; at most {MAX_BATCH_REVIEW} per call, split the range")
    return positions


_HANDLERS = {
    "overview": _overview,
    "search": _search,
    "read": _read,
    "list_flags": _list_flags,
    "glossary": _glossary,
    "term_usage": _term_usage,
    "glossary_check": _glossary_check,
    "propose_edits": _propose_edits,
    "replace_text": _replace_text,
}


def describe_arguments(call: ToolCall) -> str:
    if call.name == "propose_edits":
        edits = call.arguments.get("edits")
        return str(len(edits)) if isinstance(edits, list) else ""
    if call.name == "replace_text":
        return f"{call.arguments.get('find', '')} → {call.arguments.get('replace', '')}"[:200]
    shown = {key: value for key, value in call.arguments.items() if value not in (None, "", [])}
    return json.dumps(shown, ensure_ascii=False)[:200] if shown else ""


__all__ = [
    "BookIndex",
    "MAX_BATCH_REVIEW",
    "MAX_RESULT_CHARS",
    "Segment",
    "TOOL_SPECS",
    "ToolOutcome",
    "batch_positions",
    "describe_arguments",
    "near_variants",
    "run_tool",
]
