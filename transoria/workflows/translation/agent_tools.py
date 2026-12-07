"""What the proofreading agent can do with a book: look things up and propose edits.

The book never enters the conversation; every tool returns a short, bounded
answer, and edits go through the same gate as AI review.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from transoria.domain import Language
from transoria.llm.tools import ToolCall, ToolSpec
from transoria.workflows.translation.review import (
    ISSUE_TYPES,
    GlossaryTerm,
    ReviewItem,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
    gate_proposal,
)
from transoria.workflows.translation.rules import Glossary

MAX_RESULT_CHARS = 8000
SNIPPET_CHARS = 160
MAX_LIST = 50
MAX_READ_AROUND = 20
MAX_EDITS_PER_CALL = 20
MAX_BATCH_REVIEW = 1000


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
            "source term and in how many the translation lacks the glossary translation. Worst terms first."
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
            "Propose corrected translations. Each edit gives the whole corrected translation of one segment, "
            "changing only what is wrong. Edits are checked (line count, source residue, glossary) and only "
            "passing edits are shown to the user, who decides whether to apply them."
        ),
        parameters=_object(
            {
                "edits": {
                    "type": "array",
                    "items": _object(
                        {
                            "segment_id": _STR,
                            "dst": _STR,
                            "issue": {"type": "string", "enum": list(ISSUE_TYPES)},
                            "reason": _STR,
                        },
                        ["segment_id", "dst", "issue", "reason"],
                    ),
                }
            },
            ["edits"],
        ),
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
    raw_variants = arguments.get("variants")
    variants = [str(item) for item in raw_variants if str(item)] if isinstance(raw_variants, list) else []
    if not variants:
        variants = [
            str(record.get("dst", ""))
            for record in index.glossary_records
            if str(record.get("src", "")).strip() == term and record.get("dst")
        ]
    hits = [segment for segment in index.segments if term in segment.src]
    lines = [f"segments whose source contains {term!r}: {len(hits)}"]
    for variant in variants:
        lines.append(f"translation contains {variant!r}: {sum(variant in segment.dst for segment in hits)}")
    if not variants:
        lines.append("no glossary translation; pass variants to count")
    none = [segment for segment in hits if not any(variant in segment.dst for variant in variants)]
    if variants:
        lines.append(f"using none of these: {len(none)}")
        lines.extend(
            f"{segment.segment_id} | {_snippet(segment.src)} | {_snippet(segment.dst)}" for segment in none[:30]
        )
    return ToolOutcome(text=_bounded(lines), summary=f"{len(hits)}")


def _propose_edits(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    raw_edits = arguments.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValueError("edits must be a non-empty list")
    if len(raw_edits) > MAX_EDITS_PER_CALL:
        raise ValueError(f"at most {MAX_EDITS_PER_CALL} edits per call")
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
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
        issue = str(raw.get("issue") or "other")
        outcome = gate_proposal(
            ReviewProposal(
                segment_id=segment_id,
                dst=str(raw.get("dst", "")),
                issue=issue if issue in ISSUE_TYPES else "other",
                reason=str(raw.get("reason", "")),
            ),
            ReviewItem(segment_id=segment_id, src=segment.src, dst=segment.dst),
            glossary=index.matched_terms(segment.src),
            source_language=index.source_language,
            target_language=index.target_language,
        )
        if outcome is None:
            lines.append(f"{segment_id}: unchanged, dropped")
        elif isinstance(outcome, ReviewRejection):
            rejections.append(outcome)
            detail = f" (dropped glossary term {outcome.dropped_term!r})" if outcome.dropped_term else ""
            lines.append(f"{segment_id}: rejected by checks: {', '.join(outcome.failed)}{detail}")
        else:
            suggestions.append(outcome)
            lines.append(f"{segment_id}: proposed")
    return ToolOutcome(
        text="\n".join(lines),
        summary=f"{len(suggestions)}/{len(raw_edits)}",
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
    )


def _glossary_check(index: BookIndex, arguments: Mapping[str, object]) -> ToolOutcome:
    if index.glossary is None or not index.glossary_records:
        return ToolOutcome(text="the glossary is empty", summary="0")
    found: Counter[tuple[str, str]] = Counter()
    missing: dict[tuple[str, str], list[str]] = {}
    for segment in index.segments:
        for entry in index.glossary.match(segment.src):
            key = (entry.src, entry.dst)
            found[key] += 1
            if entry.dst and entry.dst not in segment.dst:
                missing.setdefault(key, []).append(segment.segment_id)
    ranked = sorted(missing.items(), key=lambda item: (-len(item[1]), -len(item[1]) / found[item[0]]))
    limit = _int(arguments, "limit", 30, low=1, high=MAX_LIST)
    lines = [
        f"{src} -> {dst}: in {found[(src, dst)]} segments, translation lacks it in {len(ids)} "
        f"(e.g. {', '.join(ids[:3])})"
        for (src, dst), ids in ranked[:limit]
    ]
    tail = f"terms found in the book: {len(found)}, with gaps: {len(ranked)}"
    return ToolOutcome(text=_bounded(lines, tail), summary=f"{len(ranked)}/{len(found)}")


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
}


def describe_arguments(call: ToolCall) -> str:
    if call.name == "propose_edits":
        edits = call.arguments.get("edits")
        return str(len(edits)) if isinstance(edits, list) else ""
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
    "run_tool",
]
