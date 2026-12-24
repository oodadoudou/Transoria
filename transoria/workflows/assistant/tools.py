"""What the assistant can do with the workspace: look things up and propose edits.

Books never enter the conversation; every tool returns a short, bounded
answer. Edits are only proposed here; the user decides whether to apply them.
"""

from __future__ import annotations

import json
import re
import unicodedata
import zipfile
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace

from transoria.domain import LATIN_SOURCE_LANGUAGES, Language
from transoria.llm.tools import ToolCall, ToolSpec
from transoria.tools.replacement import ReplacementRule, apply_rules
from transoria.workflows.assistant import epub_ops, exports
from transoria.workflows.assistant.workspace import Segment, Workspace
from transoria.workflows.translation.review_evidence import pronoun_swaps
from transoria.workflows.translation.review import (
    ISSUE_TYPES,
    ReviewItem,
    cited_candidate,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
    apply_fragment,
    gate_proposal,
)

MAX_RESULT_CHARS = 8000
SNIPPET_CHARS = 160
MAX_LIST = 50
MAX_READ_AROUND = 20
MAX_EDITS_PER_CALL = 20
MAX_BATCH_REVIEW = 1000
MAX_REPLACE = 2000
MAX_SAMPLES = 10
MAX_OPTIONS = 3
MAX_ROW_EDITS = 200
MAX_TABLE_ROWS = 100


@dataclass(frozen=True)
class RowProposal:
    """``before`` is None for a new row, ``after`` is None for a deleted one."""

    table: str
    before: tuple[str, ...] | None
    after: tuple[str, ...] | None
    reason: str
    group: str = ""


@dataclass(frozen=True)
class OpProposal:
    book: str
    operation: str
    options: Mapping[str, object]
    count: int
    files: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class UncertaintyProposal:
    segment_id: str
    question: str
    reason: str
    missing_evidence: str = ""
    candidates: tuple[str, ...] = ()
    context_segment_id: str = ""
    context_quote: str = ""
    model_reply: str = ""
    evidence: str = ""
    replacements: tuple[str, ...] = ()
    # The translation the replacements were written against.
    base: str = ""
    # The source word a name question is about, so the user's answer records it.
    term: str = ""
    consistency: bool = False
    # For a spelling question: how often the book uses each candidate, and one place that does.
    usages: tuple[Mapping[str, object], ...] = ()
    # The other paragraphs the same spelling question is about.
    others: tuple[str, ...] = ()
    # The same rewording doubted in several places shares one card.
    claim: str = ""
    # For a question about a character: the records that disagree, one of which the user confirms.
    relations: tuple[Mapping[str, object], ...] = ()


Proposal = ReviewSuggestion | RowProposal | OpProposal


@dataclass(frozen=True)
class ToolOutcome:
    text: str
    summary: str
    ok: bool = True
    proposals: tuple[Proposal, ...] = ()
    rejections: tuple[ReviewRejection, ...] = ()
    uncertainties: tuple[UncertaintyProposal, ...] = ()
    read_ids: tuple[str, ...] = ()
    scanned_books: tuple[str, ...] = ()
    sample_ids: tuple[str, ...] = ()
    fragment: tuple[str, int, int, int] | None = None
    partial: bool = False
    batch: dict[str, int | str] | None = None


def _object(properties: Mapping[str, object], required: Sequence[str] = ()) -> dict[str, object]:
    schema: dict[str, object] = {"type": "object", "properties": dict(properties)}
    if required:
        schema["required"] = list(required)
    return schema


_INT = {"type": "integer"}
_STR = {"type": "string"}
_BOOK = {"type": "string", "description": "Book id from overview; omit for all books."}
_ISSUE = {"type": "string", "enum": list(ISSUE_TYPES)}

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="overview",
        description="The books (id, kind, size, whether the original text is present) and tables in the workspace, flagged-segment counts and glossary size.",
        parameters=_object({}),
    ),
    ToolSpec(
        name="search",
        description=(
            "Find segments whose original and/or translation contain text. Returns matching ids with short "
            "snippets and the total count. Use offset to page."
        ),
        parameters=_object(
            {
                "query": {**_STR, "description": "Text to find, or a regular expression when regex is true."},
                "field": {"type": "string", "enum": ["src", "dst", "both"], "description": "Default both."},
                "regex": {"type": "boolean"},
                "book": _BOOK,
                "offset": _INT,
                "limit": {**_INT, "description": f"At most {MAX_LIST}."},
            },
            ["query"],
        ),
    ),
    ToolSpec(
        name="read",
        description=(
            "Read full original and translation of segments, with neighbours from the same chapter. "
            "IDs can skip numbers. Choose book + chapter, exact start_id/end_id, or segment_id with neighbours. "
            "For scattered passages copy exact segment_ids from results. Follow pagination cursors."
        ),
        parameters=_object(
            {
                "segment_id": _STR,
                "book": _BOOK, "chapter": {**_STR, "description": "Copy the chapter key between / and : in a returned ID, not the title or list number."}, "char_offset": _INT,
                "before": {**_INT, "description": f"Neighbours before, at most {MAX_READ_AROUND}. Default 3."},
                "after": {**_INT, "description": f"Neighbours after, at most {MAX_READ_AROUND}. Default 3."},
                "segment_ids": {"type": "array", "items": _STR},
                "start_id": _STR,
                "end_id": _STR,
            }
        ),
    ),
    ToolSpec(
        name="list_flags",
        description="List segments the automatic checks of a translation task flagged, optionally only one tag.",
        parameters=_object({"tag": _STR, "book": _BOOK, "offset": _INT, "limit": _INT}),
    ),
    ToolSpec(
        name="glossary",
        description="Glossary entries (original, translation, note) from translation tasks and glossary tables, optionally filtered by text.",
        parameters=_object({"query": _STR, "book": _BOOK}),
    ),
    ToolSpec(
        name="term_usage",
        description=(
            "How a source term is translated: segments whose original contains it, how many translations "
            "contain each variant (default: the glossary translation), and segments using none."
        ),
        parameters=_object({"src": _STR, "variants": {"type": "array", "items": _STR}, "book": _BOOK}, ["src"]),
    ),
    ToolSpec(
        name="scan_translation",
        description="Scan one translation locally for repeated paragraphs, foreign-script fragments, and likely spelling variants near dialogue or address markers. A supplied name also searches unanchored spellings. Findings are candidates; read their context.",
        parameters=_object({"book": _BOOK, "name": _STR, "offset": _INT}, ["book"]),
    ),
    ToolSpec(
        name="glossary_check",
        description=(
            "Check every glossary term across books that have the original text: for each term, how many "
            "segments contain it, and where the translation lacks the glossary translation, whether it uses a "
            "near variant (likely a wrong rendering), keeps the source text, uses part of the name, or none of "
            "these (often a pronoun or omission, not an error). Most suspicious terms first."
        ),
        parameters=_object({"book": _BOOK, "limit": {**_INT, "description": f"At most {MAX_LIST}. Default 30."}}),
    ),
    ToolSpec(
        name="batch_review",
        description=(
            "Check a range of segments in the background, with neighbouring context, "
            f"at most {MAX_BATCH_REVIEW} segments per call. Give start_id and end_id (inclusive, book order) "
            "or segment_ids; only_flagged keeps only flagged segments. Books without the original text get a "
            "check of the translation alone. In focus, carry forward the user's scope and exclusions. "
            "Passing edits are shown to the user; for analysis without suggestions, use read."
        ),
        parameters=_object(
            {
                "start_id": _STR,
                "end_id": _STR,
                "segment_ids": {"type": "array", "items": _STR},
                "focus": _STR,
                "issues": {"type": "array", "items": _ISSUE,
                           "description": "Keep only findings of these kinds; omit to keep all."},
                "context": {**_INT, "description": "Neighbouring paragraphs on each side, up to 120. "
                            "Omit for the default; raise it when the check depends on earlier scenes."},
                "only_flagged": {"type": "boolean"},
            }
        ),
    ),
    ToolSpec(
        name="chapters",
        description="Chapter files of a book in order: first line, start_id..end_id and paragraph count. "
                    "Use it to turn the user's chapters or volumes into ranges.",
        parameters=_object({"book": _BOOK, "offset": {**_INT, "description": "Skip this many chapters."}}),
    ),
    ToolSpec(
        name="review_job",
        description="Hand off immediately to a resumable review. Call alone. It replaces the chat loop. "
                    "Give ranges (omit for every target book), issues to keep only some kinds of findings, "
                    "and focus only for extra user constraints from earlier messages. The current request is "
                    "already included. Do not repeat the plan, findings or the user's prompt.",
        parameters=_object(
            {
                "ranges": {"type": "array", "items": _object({"start_id": _STR, "end_id": _STR}, ("start_id", "end_id"))},
                "issues": {"type": "array", "items": _ISSUE},
                "focus": _STR,
            }
        ),
    ),
    ToolSpec(
        name="propose_edits",
        description=(
            "Propose corrections to single segments. Each edit replaces old, the wrong text copied exactly from "
            "the current translation, with new; old must occur once in that translation. Several edits may "
            "target one segment. Edits are checked (line count, source residue, glossary) and only passing edits "
            f"are shown to the user, who decides whether to apply them. At most {MAX_EDITS_PER_CALL} edits per call."
        ),
        parameters=_object(
            {
                "edits": {
                    "type": "array",
                    "maxItems": MAX_EDITS_PER_CALL,
                    "items": _object(
                        {"segment_id": _STR, "old": _STR, "new": _STR, "issue": _ISSUE, "reason": _STR,
                         "term": {**_STR, "description": "For a name issue: the name as in the source, or as currently translated without one."},
                         "who": {**_STR, "description": "For a gender or pronoun issue: the name, as in the source, of the person the changed words refer to."},
                         "ref_id": {**_STR, "description": "For a source-based fix using a possible original, cite its ID."},
                         "ref_quote": {**_STR, "description": "Exact quote from that candidate, required with ref_id."},
                         "term_to": {**_STR, "description": "For a name issue: the corrected name."}},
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
            "Fix the same wrong text in many segments at once, such as a misspelt name. Changes translations "
            "in scope where find matches; book, src_contains (original contains that text) and segment_ids "
            "narrow the scope; a name fix in books with an original needs src_contains set to the original name. "
            "A replacement repeated in several segments waits for the user to confirm it once. "
            "For pronouns check each referent individually with propose_edits. "
            "preview returns the match count and samples without proposing. Otherwise every "
            "passing change is proposed and shown to the user as one group."
        ),
        parameters=_object(
            {
                "find": {**_STR, "description": "Text to find in translations, or a regular expression when regex is true."},
                "replace": _STR,
                "regex": {"type": "boolean"},
                "book": _BOOK,
                "src_contains": _STR,
                "segment_ids": {"type": "array", "items": _STR},
                "issue": _ISSUE,
                "reason": _STR,
                "exclude_segment_ids": {"type": "array", "items": _STR},
                "preview": {"type": "boolean"},
            },
            ["find", "replace", "issue", "reason"],
        ),
    ),
    ToolSpec(
        name="table_read",
        description=(
            f"Rows of a table with their row numbers, at most {MAX_TABLE_ROWS} per call; query keeps rows where "
            "any cell contains it."
        ),
        parameters=_object({"table": _STR, "query": _STR, "offset": _INT, "limit": _INT}, ["table"]),
    ),
    ToolSpec(
        name="table_edit",
        description=(
            "Propose row changes to a table, shown to the user as one group. update and delete name the row "
            "number from table_read; update and add give values by column name (update changes only the "
            f"columns given). At most {MAX_ROW_EDITS} changes per call."
        ),
        parameters=_object(
            {
                "table": _STR,
                "edits": {
                    "type": "array",
                    "items": _object(
                        {
                            "action": {"type": "string", "enum": ["update", "add", "delete"]},
                            "row": _INT,
                            "values": {"type": "object", "additionalProperties": _STR},
                        },
                        ["action"],
                    ),
                },
                "reason": _STR,
            },
            ["table", "edits", "reason"],
        ),
    ),
    ToolSpec(
        name="epub_check",
        description="Structure report of an EPUB file in the workspace: files, reading order, table of contents, broken links and XML errors.",
        parameters=_object({"book": _STR}, ["book"]),
    ),
    ToolSpec(
        name="book_export",
        description="Propose creating a new file beside the first target. Convert EPUB to TXT or TXT to EPUB, merge books in the given order, or create a compressed or repaired EPUB. Uses local tools. Returns the output name for user approval.",
        parameters=_object({"operation": {"type": "string", "enum": list(exports.OPERATIONS)},
            "books": {"type": "array", "items": _STR}, "reason": _STR}, ["operation", "books", "reason"]),
    ),
    ToolSpec(
        name="epub_inspect",
        description="Inspect EPUB editor tools and arguments, archive resources, source, reading order, navigation or text diagnostics. Page with offset (characters for read, rows otherwise).",
        parameters=_object({
            "book": _STR, "view": {"type": "string", "enum": ["tools", "files", "spine", "toc", "read", "anchors", "references", "split_points", "style_split_points", "text_report", "metadata"]},
            "path": _STR, "offset": _INT,
        }, ["book", "view"]),
    ),
    ToolSpec(
        name="epub_fix",
        description="Propose an EPUB edit for approval. For metadata, use set_metadata with only the requested title, author or description in options_json (JSON encoded as text). For other operations inspect view=tools as needed. preview=true only reports the effect without proposing.",
        parameters=_object(
            {
                "book": _STR,
                "operation": {"type": "string", "enum": list(epub_ops.OPERATIONS)},
                "conversion": _STR,
                "options_json": _STR,
                "reason": _STR,
                "preview": {"type": "boolean"},
            },
            ["book", "operation", "reason"],
        ),
    ),
    ToolSpec(
        name="update_plan",
        description=(
            "Show the user a short checklist for a long job (for example one step per book), and update it as "
            "steps finish. Send the whole list each time."
        ),
        parameters=_object(
            {
                "steps": {
                    "type": "array",
                    "items": _object(
                        {"text": _STR, "status": {"type": "string", "enum": ["pending", "doing", "done"]}},
                        ["text", "status"],
                    ),
                }
            },
            ["steps"],
        ),
    ),
    ToolSpec(
        name="ask_user",
        description=(
            "Clarify an ambiguous task before starting it, or ask a question only the user can decide, with up to "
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
            "Suggest a lasting rule for the user's instructions, such as how a character addresses another, "
            "or a kind of edit the user keeps rejecting. The user decides whether to add it."
        ),
        parameters=_object({"text": _STR}, ["text"]),
    ),
    ToolSpec(
        name="record_uncertainty",
        description=(
            "Record a concrete question about the text. For context-only reasoning explain the conflict and cite the supporting translation using context_segment_id and context_quote. "
            "Quote exact words from this segment in evidence. Rate confidence that a real issue needs a decision, "
            "not confidence in the solution. Skip speculative issues. For usable translation alternatives "
            "supply independent old/new fragments against the current translation; candidates are discussion only."
        ),
        parameters=_object(
            {
                "segment_id": _STR,
                "question": _STR,
                "reason": _STR,
                "missing_evidence": _STR,
                "context_segment_id": _STR,
                "context_quote": _STR,
                "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                "issue": _ISSUE,
                "evidence": _STR,
                "replacements": {"type": "array", "maxItems": MAX_OPTIONS,
                                 "items": _object({"old": _STR, "new": _STR}, ["old", "new"])},
                "candidates": {"type": "array", "items": _STR, "maxItems": MAX_OPTIONS},
            },
            ["segment_id", "question", "reason", "confidence", "evidence"],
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


def _chapter_of(segment_id: str) -> str:
    return segment_id.rsplit(":", 1)[0]


def _line(segment: Segment) -> str:
    if segment.src:
        return f"{segment.segment_id} | {_snippet(segment.src)} | {_snippet(segment.dst)}"
    return f"{segment.segment_id} | {_snippet(segment.dst)}"


def run_tool(workspace: Workspace, call: ToolCall) -> ToolOutcome:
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
        return handler(workspace, _with_book_ids(workspace, call.arguments))
    except re.error as exc:
        return ToolOutcome(text=f"Error: invalid regular expression: {exc}", summary="invalid regex", ok=False)
    except (ValueError, OSError, zipfile.BadZipFile) as exc:
        return ToolOutcome(text=f"Error: {exc}", summary=str(exc)[:80], ok=False)


def _book_id(workspace: Workspace, value: object) -> object:
    if not isinstance(value, str) or value in workspace.books:
        return value
    for info in workspace.books.values():
        if value == info.label:
            return info.id
    match = re.fullmatch(r"book\s+(\d+)", value.strip(), re.IGNORECASE)
    return match[1] if match and match[1] in workspace.books else value


def _segment_id(workspace: Workspace, value: object) -> object:
    if not isinstance(value, str) or value in workspace.position:
        return value
    for info in workspace.books.values():
        if value.startswith(f"{info.label}/"):
            return f"{info.id}/{value[len(info.label) + 1 :]}"
    return value


def _with_book_ids(workspace: Workspace, arguments: Mapping[str, object]) -> dict[str, object]:
    """Models often name a book by its file name instead of its id; accept both."""

    fixed = dict(arguments)
    if "book" in fixed:
        fixed["book"] = _book_id(workspace, fixed["book"])
    for key in ("segment_id", "start_id", "end_id"):
        if key in fixed:
            fixed[key] = _segment_id(workspace, fixed[key])
    for key in ("segment_ids", "exclude_segment_ids"):
        if isinstance(fixed.get(key), list):
            fixed[key] = [_segment_id(workspace, item) for item in fixed[key]]
    if isinstance(fixed.get("edits"), list):
        fixed["edits"] = [
            {**item, "segment_id": _segment_id(workspace, item.get("segment_id"))} if isinstance(item, Mapping) else item
            for item in fixed["edits"]
        ]
    return fixed


def _unknown_id(workspace: Workspace, segment_id: str) -> str:
    chapter = _chapter_of(segment_id)
    ids = [segment.segment_id for segment in workspace.segments if _chapter_of(segment.segment_id) == chapter]
    if ids:
        index = segment_id.rsplit(":", 1)[-1]
        nearby = ids[:1]
        if re.fullmatch(r"[0-9]{1,16}", index):
            target = int(index)
            numbered = [(int(suffix), sid) for sid in ids
                        if re.fullmatch(r"[0-9]{1,16}", suffix := sid.rsplit(":", 1)[-1])]
            before = max((pair for pair in numbered if pair[0] <= target), default=None)
            after = min((pair for pair in numbered if pair[0] > target), default=None)
            nearby = [pair[1] for pair in (before, after) if pair] or nearby
        return (f"unknown segment id {segment_id[:80]!r}; {chapter[:80]} runs from {ids[0]} to {ids[-1]}. "
                f"IDs can skip numbers. Nearby IDs for read: {', '.join(nearby)}.")
    return f"unknown segment id {segment_id[:80]!r}; ids are <book id>/<chapter>:<index>, book ids: {', '.join(workspace.books) or 'none'}"


def _readonly_error(workspace: Workspace, book_id: str) -> str:
    return workspace.readonly_book_reason(book_id)


def _overview(workspace: Workspace, _arguments: Mapping[str, object]) -> ToolOutcome:
    sizes = Counter(segment.book for segment in workspace.segments)
    with_source = {segment.book for segment in workspace.segments if segment.src}
    lines = ["books:" if workspace.books else "books: none"]
    for info in workspace.books.values():
        languages = "→".join(language.value for language in (info.source_language, info.target_language) if language)
        ids = [segment.segment_id for segment in workspace.segments if segment.book == info.id]
        span = f", ids {ids[0]} to {ids[-1]}" if ids else ""
        role_note = f", role={info.role}" if info.role else ""
        work_note = f", work={info.work}" + (f" ({info.volume})" if info.volume else "") if info.work else ""
        pair_note = f", paired_with=book {info.pair_with}" if info.pair_with else ""
        align_note = (
            f", aligned={info.aligned_matched}/{info.aligned_matched + info.aligned_unreliable}"
            + (f" ({info.aligned_unreliable} unreliable)" if info.aligned_unreliable else "")
            if info.aligned_matched or info.aligned_unreliable
            else ""
        )
        lines.append(
            f"  book id {info.id} [{info.kind}] {info.label}: {sizes[info.id]} segments{span}, "
            f"{'with original' if info.id in with_source else 'translation only'}"
            + (f", {languages}" if languages else "")
            + role_note
            + work_note
            + pair_note
            + align_note
        )
        if info.core_relations and info.role == "target":
            lines.append("    confirmed core relations: " + "；".join(info.core_relations))
        chapters = workspace.book_chapters(info.id)
        if chapters:
            lines.append("    chapter starts: " + ", ".join(c.start_id for c in chapters[:12])
                         + (f" (first 12 of {len(chapters)})" if len(chapters) > 12 else ""))
    lines.append("tables:" if workspace.tables else "tables: none")
    for table in workspace.tables.values():
        glossary = " (glossary)" if table.data.glossary_columns() else ""
        lines.append(
            f"  {table.id} [{table.kind}] {table.label}: {len(table.data.rows)} rows{glossary}; "
            f"columns: {', '.join(table.data.headers)}"
        )
    tags = Counter(tag for segment in workspace.segments for tag in segment.tags)
    lines.append(f"glossary entries: {len(workspace.glossary_records)}")
    lines.append("flags: " + (", ".join(f"{tag} {count}" for tag, count in tags.most_common()) or "none"))
    return ToolOutcome(text="\n".join(lines), summary=f"{len(workspace.books)} books, {len(workspace.tables)} tables")


def _search(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    query = str(arguments.get("query", ""))
    if not query:
        raise ValueError("query is empty")
    field_name = str(arguments.get("field") or "both")
    if field_name not in {"src", "dst", "both"}:
        raise ValueError("field must be src, dst or both")
    if arguments.get("regex"):
        matches = re.compile(query).search
    else:
        def matches(text: str) -> bool:
            return query in text
    book_arg = str(arguments.get("book") or "")
    scope = workspace.book_segments(book_arg)
    hits = [
        segment
        for segment in scope
        if (field_name in {"src", "both"} and matches(segment.src))
        or (field_name in {"dst", "both"} and matches(segment.dst))
    ]
    offset = _int(arguments, "offset", 0, low=0, high=max(0, len(hits)))
    limit = _int(arguments, "limit", 20, low=1, high=MAX_LIST)
    page = hits[offset : offset + limit]
    tail = f"total {len(hits)}, showing {offset + 1 if page else 0}-{offset + len(page)}"
    scanned = (book_arg,) if book_arg else tuple(workspace.books.keys())
    return ToolOutcome(text=_bounded([_line(segment) for segment in page], tail), summary=f"{len(hits)}", scanned_books=scanned, sample_ids=tuple(s.segment_id for s in page[:3]))


def _known_ids(workspace: Workspace, raw_ids: list[object]) -> list[int]:
    missing = [str(item) for item in raw_ids if str(item) not in workspace.position]
    if missing:
        raise ValueError(_unknown_id(workspace, missing[0]) + (f" (and {len(missing) - 1} more)" if len(missing) > 1 else ""))
    return sorted({workspace.position[str(item)] for item in raw_ids})


def _read(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    raw_ids = arguments.get("segment_ids")
    start_id = str(arguments.get("start_id") or "")
    end_id = str(arguments.get("end_id") or "")
    skipped = ""
    if isinstance(raw_ids, list) and raw_ids:
        requested = dict.fromkeys(str(item) for item in raw_ids)
        picked = sorted(workspace.position[sid] for sid in requested if sid in workspace.position)
        if "before" in arguments or "after" in arguments:
            before = _int(arguments, "before", 0, low=0, high=MAX_READ_AROUND)
            after = _int(arguments, "after", 0, low=0, high=MAX_READ_AROUND)
            picked = sorted({
                pos for center in picked
                for pos in range(max(0, center - before), min(len(workspace.segments), center + after + 1))
                if _chapter_of(workspace.segments[pos].segment_id) == _chapter_of(workspace.segments[center].segment_id)
            })
        missing = [sid for sid in requested if sid not in workspace.position]
        if not picked:
            raise ValueError(f"No requested IDs found ({len(missing)}). " + _unknown_id(workspace, missing[0]))
        if missing:
            sample = ", ".join(sid[:48] for sid in missing[:4])
            extra = f" (+{len(missing) - 4} more)" if len(missing) > 4 else ""
            skipped = f"[Skipped {len(missing)} unknown IDs: {sample}{extra}. IDs can skip numbers.]"
    elif "chapter" in arguments and not (start_id or arguments.get("segment_id")):
        book = str(arguments.get("book") or "")
        if not book:
            raise ValueError("give book and chapter together")
        picked = [workspace.position[s.segment_id] for s in workspace.book_segments(book) if s.chapter == str(arguments["chapter"])]
        if not picked:
            starts = ", ".join(c.start_id for c in workspace.book_chapters(book)[:12])
            raise ValueError(f"Unknown or empty chapter {arguments['chapter']!r}. Use the checkpoint start_id and end_id; chapter starts: {starts or 'none'}")
    elif start_id:
        end_target = end_id or start_id
        for sid in (start_id, end_target):
            if sid not in workspace.position:
                raise ValueError(_unknown_id(workspace, sid))
        if start_id.split("/", 1)[0] != end_target.split("/", 1)[0]:
            raise ValueError("range endpoints must belong to the same book")
        lo, hi = sorted((workspace.position[start_id], workspace.position[end_target]))
        picked = range(lo, hi + 1)
    else:
        segment_id = str(arguments.get("segment_id", ""))
        center = workspace.position.get(segment_id)
        if center is None:
            raise ValueError(_unknown_id(workspace, segment_id))
        before = _int(arguments, "before", 3, low=0, high=MAX_READ_AROUND)
        after = _int(arguments, "after", 3, low=0, high=MAX_READ_AROUND)
        chapter = _chapter_of(segment_id)
        picked = [
            position
            for position in range(center - before, center + after + 1)
            if 0 <= position < len(workspace.segments)
            and _chapter_of(workspace.segments[position].segment_id) == chapter
        ]
    explicit_book = str(arguments.get("book") or "")
    if explicit_book and any(workspace.segments[pos].book != explicit_book for pos in picked):
        raise ValueError("The supplied IDs do not belong to the selected book; copy their book ID from overview")
    char_offset = _int(arguments, "char_offset", 0, low=0, high=2**31 - 1)
    if char_offset:
        sid = str(arguments.get("segment_id", ""))
        if sid not in workspace.position or start_id or raw_ids:
            raise ValueError("use char_offset with a single segment_id")
        picked = [workspace.position[sid]]
    lines = []
    printed_candidates: set[str] = set()
    remaining = MAX_RESULT_CHARS - 200 - len(skipped)
    fragment = None
    read_ids: list[str] = []
    for position in picked:
        segment = workspace.segments[position]
        ref_note = f" ref={segment.ref_segment_id}" if segment.ref_segment_id else ""
        unreliable_note = " [alignment unreliable]" if not segment.alignment_reliable else ""
        header = f"[{segment.segment_id}{ref_note}{unreliable_note}]"
        body = f"src: {segment.src}\ndst: {segment.dst}" if segment.src else segment.dst
        if segment.source_candidates:
            body += "\nPossible originals (verify meaning): " + ", ".join(segment.source_candidates)
            for key in segment.source_candidates:
                if key not in printed_candidates and (ref := workspace.get(key)):
                    body += f"\n{key} | {ref.dst[:360]}"
                    printed_candidates.add(key)
        if char_offset > len(body):
            raise ValueError("offset exceeds segment length")
        entry = f"{header}\n{body[char_offset:]}"
        if len(lines) >= MAX_LIST or (len(entry) > remaining and lines):
            if isinstance(raw_ids, list) and raw_ids:
                lines.append(f"[continue with the remaining requested segment_ids starting at {segment.segment_id}]")
            else:
                lines.append(f"[next start_id={segment.segment_id} end_id={workspace.segments[picked[-1]].segment_id}]")
            break
        if char_offset or len(entry) > remaining:
            end = min(len(body), char_offset + remaining - len(header) - 1)
            lines.append(f"{header}\n{body[char_offset:end]}")
            fragment = (segment.segment_id, char_offset, end, len(body))
            if end < len(body):
                lines.append(f"[next segment_id={segment.segment_id} char_offset={end}]")
            break
        lines.append(entry)
        read_ids.append(segment.segment_id)
        remaining -= len(entry) + 1
    if skipped:
        lines.insert(0, skipped)
    return ToolOutcome(text="\n".join(lines), summary=str(len(read_ids)), read_ids=tuple(read_ids), fragment=fragment)


def _list_flags(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    tag = str(arguments.get("tag") or "")
    hits = [
        segment
        for segment in workspace.book_segments(str(arguments.get("book") or ""))
        if segment.tags and (not tag or tag in segment.tags)
    ]
    offset = _int(arguments, "offset", 0, low=0, high=max(0, len(hits)))
    limit = _int(arguments, "limit", 20, low=1, high=MAX_LIST)
    lines = [f"{_line(segment)} [{', '.join(segment.tags)}]" for segment in hits[offset : offset + limit]]
    return ToolOutcome(text=_bounded(lines, f"total {len(hits)}"), summary=f"{len(hits)}")


def _glossary(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    query = str(arguments.get("query") or "")
    rows = [
        record
        for record in workspace.records_for(str(arguments.get("book") or ""))
        if record.get("enabled", True) is not False
        and (not query or any(query in str(record.get(key, "")) for key in ("src", "dst", "info")))
    ]
    lines = [
        f"{record.get('src', '')} -> {record.get('dst', '')}" + (f" ({record['info']})" if record.get("info") else "")
        for record in rows[:200]
    ]
    return ToolOutcome(text=_bounded(lines, f"total {len(rows)}"), summary=f"{len(rows)}")


def _term_usage(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    term = str(arguments.get("src", "")).strip()
    if not term:
        raise ValueError("src is empty")
    book = str(arguments.get("book") or "")
    entries = [record for record in workspace.records_for(book) if str(record.get("src", "")).strip() == term]
    if not book and len(workspace.books) > 1:
        variants_by_book = {tuple(sorted({str(r.get("dst", "")) for r in workspace.records_for(bid) if r.get("src") == term}))
                            for bid in workspace.books}
        if len(variants_by_book) > 1:
            return ToolOutcome(text="Glossary decisions differ across books; supply a book ID.", summary="select book", ok=False)
    raw_variants = arguments.get("variants")
    variants = [str(item) for item in raw_variants if str(item)] if isinstance(raw_variants, list) else []
    if not variants:
        variants = [str(record.get("dst", "")) for record in entries if record.get("dst")]
    hits = workspace.term_cache.get((book, term))
    if hits is None:
        hits = [segment for segment in workspace.book_segments(book) if (
            any(t.src == term for t in workspace.matched_terms(segment.src, segment.book)) if entries else term in segment.src
        )]
        if len(workspace.term_cache) >= 32:
            workspace.term_cache.pop(next(iter(workspace.term_cache)))
        workspace.term_cache[book, term] = hits
    lines = [f"segments whose original contains {term!r}: {len(hits)}"]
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
        lines.extend(_line(segment) for segment in none[:30])
    return ToolOutcome(text=_bounded(lines), summary=str(len(hits)),
                       sample_ids=tuple(seg.segment_id for seg in (none or hits)[:3]))


def _gated(
    workspace: Workspace, segment: Segment, dst: str, issue: str, reason: str, term: tuple[str, str] = ("", ""),
    quotes: tuple[str, ...] = (), who: str = "",
) -> ReviewSuggestion | ReviewRejection | None:
    source_language, target_language = workspace.languages(segment)
    return gate_proposal(
        ReviewProposal(
            segment_id=segment.segment_id,
            dst=dst,
            issue=issue if issue in ISSUE_TYPES else "other",
            reason=reason,
            term=term[0].strip(),
            term_to=term[1].strip(),
            quotes=quotes,
            who=who.strip(),
        ),
        ReviewItem(segment_id=segment.segment_id, src=segment.src, dst=segment.dst),
        glossary=workspace.matched_terms(segment.src, segment.book),
        whole_glossary=workspace.glossary_for(segment.book),
        source_language=source_language,
        target_language=target_language,
        confirmed_names=[name for name, _ in info.core_names] if (info := workspace.books.get(segment.book)) else (),
        identities=workspace.review_names(segment.book),
    )


def _rejection_text(rejection: ReviewRejection) -> str:
    detail = f" (dropped glossary term {rejection.dropped_term!r})" if rejection.dropped_term else ""
    return f"rejected by checks: {', '.join(rejection.failed)}{detail}"


def user_revision(workspace: Workspace, message: str) -> ReviewSuggestion | str | None:
    """Only verbatim, single-place requests from the user. Never expose this as a model tool."""
    if not workspace.books:
        return None
    pair = re.fullmatch(
        r"(?:原译文?|当前译文|修改前|原句|before)[:：][ \t]*(.+)\r?\n"
        r"(?:新译文?|改为|改成|修改后|替换为|after)[:：][ \t]*(.+)", message, re.IGNORECASE,
    )
    if not pair and not workspace.tables:
        pair = re.fullmatch(
            r"(?:请|帮我|请帮我)?\s*[把将]\s*[「“\"]([^」”\"\n]+)[」”\"]\s*"
            r"(?:替换为|替换成|改为|改成|换成)\s*[「“\"]([^」”\"\n]+)[」”\"][。.]?", message,
        )
    if not pair:
        return None
    old, new = (value.strip() for value in pair.groups())
    if not old or not new or old == new:
        return "请提供需要替换的原句和不同的新译文。"
    hits = [row for row in workspace.segments if workspace.is_editable_book(row.book) and old in row.dst]
    if not hits:
        return "当前译文中找不到这句。请复制最新译文中的原句和上下文。"
    if len(hits) != 1 or hits[0].dst.find(old, hits[0].dst.find(old) + 1) >= 0:
        return "当前译文中有多处匹配。请补充上下文，提供能唯一定位的原句和对应的新译文。"
    row = hits[0]
    return ReviewSuggestion(row.segment_id, row.dst, apply_fragment(row.dst, old, new),
                            "other", "按你提供的译文替换这一处。", quotes=(old,))


def _propose_edits(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    raw_edits = arguments.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValueError("edits must be a non-empty list")
    if len(raw_edits) > MAX_EDITS_PER_CALL:
        raise ValueError(f"at most {MAX_EDITS_PER_CALL} edits per call")
    drafts: list[tuple[Segment, str, str, str, tuple[str, str], tuple[str, ...], str]] = []
    lines: list[str] = []
    for raw in raw_edits:
        if not isinstance(raw, Mapping):
            lines.append("skipped: edit is not an object")
            continue
        segment_id = str(raw.get("segment_id", ""))
        segment = workspace.get(segment_id)
        if segment is None:
            lines.append(f"{segment_id}: unknown segment id")
            continue
        ro_err = _readonly_error(workspace, segment.book)
        if ro_err:
            lines.append(f"{segment_id}: {ro_err}")
            continue
        if not isinstance(raw.get("new"), str):
            lines.append(f"{segment_id}: new must be text")
            continue
        text = segment.dst
        issue = str(raw.get("issue") or "other")
        if segment.source_candidates:
            windows = {key: ref.dst for key in segment.source_candidates if (ref := workspace.get(key))}
            cited = cited_candidate(raw, issue, windows)
            if cited is None:
                lines.append(f"{segment_id}: cite a possible original with ref_id and a verbatim ref_quote")
                continue
            if cited:
                segment = replace(segment, src=windows[cited], ref_segment_id=cited)
        term = (str(raw.get("term") or ""), str(raw.get("term_to") or ""))
        try:
            text = apply_fragment(text, str(raw.get("old", "")), str(raw.get("new", "")))
        except ValueError as exc:
            problem = (
                f"old occurs more than once ({text.count(str(raw.get('old', '')))} matches); add neighbouring characters"
                if str(exc) == "fragment_ambiguous"
                else "old is not in the current translation"
            )
            lines.append(f"{segment_id}: {problem}. Current translation: {text}")
            continue
        drafts.append((segment, text, issue, str(raw.get("reason", "")), term, (str(raw.get("old", "")),),
                       str(raw.get("who") or "")))
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    for segment, text, issue, reason, term, quotes, who in drafts:
        segment_id = segment.segment_id
        outcome = _gated(workspace, segment, text, issue, reason, term, quotes, who)
        if outcome is None:
            lines.append(f"{segment_id}: unchanged, dropped")
        elif isinstance(outcome, ReviewRejection):
            rejections.append(outcome)
            lines.append(f"{segment_id}: {_rejection_text(outcome)}")
        else:
            if segment.source_candidates and segment.ref_segment_id:
                outcome = replace(outcome, reference_id=segment.ref_segment_id)
            suggestions.append(outcome)
            lines.append(f"{segment_id}: proposed")
    return ToolOutcome(
        text="\n".join(lines),
        summary=f"{len(suggestions)}/{len(raw_edits)}",
        proposals=tuple(suggestions),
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
    return f"{before[left:len(before) - end + margin]} => {after[left:len(after) - end + margin]}".replace("\n", " / ")


def _replace_text(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    find = str(arguments.get("find", ""))
    substitute = str(arguments.get("replace", ""))
    if not find:
        raise ValueError("find is empty")
    if find == substitute and not arguments.get("regex"):
        raise ValueError("find and replace are the same")
    raw_ids = arguments.get("segment_ids")
    readonly_skipped: list[str] = []
    if isinstance(raw_ids, list) and raw_ids:
        all_picked = [workspace.segments[position] for position in _known_ids(workspace, raw_ids)]
        scope = []
        for segment in all_picked:
            ro_err = _readonly_error(workspace, segment.book)
            if ro_err:
                readonly_skipped.append(f"{segment.segment_id} ({ro_err})")
            else:
                scope.append(segment)
        if not scope and readonly_skipped:
            raise ValueError(readonly_skipped[0])
    else:
        book_arg = str(arguments.get("book") or "")
        if book_arg:
            ro_err = _readonly_error(workspace, book_arg)
            if ro_err:
                raise ValueError(ro_err)
            scope = workspace.book_segments(book_arg)
        else:
            editable = {info.id for info in workspace.books.values() if info.role == "target"}
            scope = [seg for seg in workspace.segments if seg.book in editable]
            if not scope and workspace.books:
                raise ValueError("no editable target book in workspace")
    excluded = arguments.get("exclude_segment_ids") or []
    if not isinstance(excluded, list):
        raise ValueError("exclude_segment_ids must be a list")
    excluded_ids = {workspace.segments[pos].segment_id for pos in _known_ids(workspace, excluded)}
    scope = [segment for segment in scope if segment.segment_id not in excluded_ids]
    src_contains = str(arguments.get("src_contains") or "")
    if src_contains:
        scope = [segment for segment in scope if src_contains in segment.src]
    rule = ReplacementRule(src=find, dst=substitute, regex=bool(arguments.get("regex")), case_sensitive=True)
    changes: list[tuple[Segment, str]] = []
    matches = 0
    for segment in scope:
        result = apply_rules(segment.dst, [rule])
        if result.errors:
            raise ValueError(result.errors[0])
        if result.replacement_count:
            matches += result.replacement_count
            changes.append((segment, result.text))
    if not changes:
        return ToolOutcome(text=f"no translation in scope ({len(scope)} segments) matches", summary="0")
    if len(changes) > MAX_REPLACE:
        raise ValueError(f"{len(changes)} segments match; at most {MAX_REPLACE}, narrow the scope")
    samples = [f"{segment.segment_id}: {_change_snippet(segment.dst, text)}" for segment, text in changes[:MAX_SAMPLES]]
    if arguments.get("preview"):
        lines = [f"{len(changes)} of {len(scope)} segments in scope would change; samples:", *samples]
        return ToolOutcome(text=_bounded(lines), summary=f"{len(changes)}", sample_ids=tuple(s.segment_id for s, _ in changes[:3]))
    if matches > 1 and any(pronoun_swaps(segment.dst, text) for segment, text in changes):
        raise ValueError("Check pronoun references individually with propose_edits, not replace_text.")
    group = f"{find} → {substitute}"
    issue = str(arguments.get("issue") or "other")
    reason = str(arguments.get("reason", ""))
    suggestions: list[ReviewSuggestion] = []
    rejections: list[ReviewRejection] = []
    # A name fix cites the source word it is based on; without one, the old translation stands in.
    term = (src_contains or find, substitute)
    for segment, text in changes:
        outcome = _gated(workspace, segment, text, issue, reason, term, () if rule.regex else (find,))
        if isinstance(outcome, ReviewSuggestion):
            # Every replacement is one stated mapping, whatever issue it is filed under.
            suggestions.append(replace(outcome, group=group, term=term[0].strip(), term_to=term[1].strip()))
        elif isinstance(outcome, ReviewRejection):
            rejections.append(replace(outcome, suggestion=replace(outcome.suggestion, group=group)))
    failed = Counter(check for rejection in rejections for check in rejection.failed)
    lines = [
        f"proposed {len(suggestions)} of {len(changes)} matching segments as one group",
        *(
            [f"skipped read-only reference segments: {len(readonly_skipped)} (e.g. {readonly_skipped[0]})"]
            if readonly_skipped
            else []
        ),
        *(
            [
                f"rejected by checks: {', '.join(f'{check} {count}' for check, count in failed.most_common())} "
                f"(e.g. {', '.join(rejection.segment_id for rejection in rejections[:5])})"
            ]
            if rejections
            else []
        ),
        "samples:",
        *samples,
    ]
    return ToolOutcome(
        text=_bounded(lines),
        summary=f"{len(suggestions)}/{len(changes)}",
        proposals=tuple(suggestions),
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


# Dialogue attribution and forms of address provide conservative anchors in unsegmented Chinese.
_NAME_ANCHOR = re.compile(
    r"([金李朴崔郑姜赵尹张林韩吴徐申柳权黄安宋洪梁孙裴白许文池车高沈刘陈王苏周江陆谢顾叶唐方温萧许严贺段][\u4e00-\u9fff]{1,3}?)"
    r"(?=低声说|轻声说|回答道|说道|问道|喊道|先生|女士|小姐|前辈|老师)"
)


def _name_candidates(segments: Sequence[Segment]) -> list[tuple[str, str]]:
    counts: Counter[str] = Counter()
    first: dict[str, str] = {}
    for segment in segments:
        for name in _NAME_ANCHOR.findall(segment.dst):
            counts[name] += 1
            first.setdefault(name, segment.segment_id)
    # Index the more frequent spelling once per masked character. Frequencies are anchored occurrences.
    buckets: dict[str, str] = {}
    hits: list[tuple[str, str]] = []
    for name, count in counts.most_common():
        for index in range(1, len(name)):
            key = name[:index] + "*" + name[index + 1:]
            common = buckets.setdefault(key, name)
            if common != name and counts[common] >= max(3, count * 2):
                hits.append((first[name], f"possible name variant {name} ×{count} / {common} ×{counts[common]} [{first[common]}]"))
    return hits


_TARGET_SCRIPTS: dict[Language | None, frozenset[str]] = {
    Language.CHINESE_SIMPLIFIED: frozenset({"HAN"}),
    Language.CHINESE_TRADITIONAL: frozenset({"HAN"}),
    Language.JAPANESE: frozenset({"HAN", "HIRAGANA", "KATAKANA"}),
    Language.KOREAN: frozenset({"HANGUL", "HAN"}),
    Language.RUSSIAN: frozenset({"CYRILLIC"}),
    Language.ARABIC: frozenset({"ARABIC"}),
    Language.THAI: frozenset({"THAI"}),
    **{language: frozenset({"LATIN"}) for language in LATIN_SOURCE_LANGUAGES},
}


def _script(char: str) -> str:
    name = unicodedata.name(char, "").removeprefix("FULLWIDTH ").removeprefix("HALFWIDTH ")
    return "HAN" if name.startswith(("CJK", "IDEOGRAPHIC")) else name.split(" ", 1)[0].removesuffix("-HIRAGANA")


def _foreign_letters(text: str, target: frozenset[str] | None) -> list[str]:
    if not target:
        return []
    runs: list[tuple[str, str]] = []
    for char in text:
        script = _script(char) if char.isalpha() else ""
        if script and runs and runs[-1][1] == script:
            runs[-1] = (runs[-1][0] + char, script)
        else:
            runs.append((char, script))
    # Capitalised Latin abbreviations (TV, LED) and single letters (U形) are usually intended.
    return [run for run, script in runs if script and script not in target
            and not (run.isascii() and (len(run) == 1 or run.isupper()))]


def _scan_translation(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    book = str(arguments.get("book") or "")
    if book not in workspace.books:
        raise ValueError("choose a book from overview")
    name = str(arguments.get("name") or "")
    hits = workspace.scan_cache.get((book, name))
    if hits is None:
        hits = _translation_hits(workspace, book, name)
        if len(workspace.scan_cache) >= 4:
            workspace.scan_cache.pop(next(iter(workspace.scan_cache)))
        workspace.scan_cache[book, name] = hits
    offset = _int(arguments, "offset", 0, low=0, high=len(hits))
    page = hits[offset:offset + MAX_LIST]
    return ToolOutcome(
        text=_bounded([f"[{sid}] {reason}" for sid, reason in page], f"total {len(hits)}, offset {offset}"),
        summary=str(len(hits)), scanned_books=(book,), sample_ids=tuple(dict.fromkeys(sid for sid, _ in page))[:3],
    )


def _translation_hits(workspace: Workspace, book: str, name: str) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    segments = workspace.book_segments(book)
    info = workspace.books[book]
    hits = [] if name else _name_candidates(segments)
    open_quotes: list[tuple[str, str]] = []
    quote_pairs = {"“": "”", "‘": "’", "「": "」", "『": "』"}
    chapter = None
    for segment in segments:
        if segment.chapter != chapter:
            hits.extend((sid, "unclosed quotation " + quote) for quote, sid in open_quotes)
            open_quotes.clear()
            chapter = segment.chapter
        text = segment.dst.strip()
        for quote in re.findall("[“”‘’「」『』]", text):
            if quote in quote_pairs:
                open_quotes.append((quote, segment.segment_id))
            elif open_quotes and quote_pairs[open_quotes[-1][0]] == quote:
                open_quotes.pop()
            elif quote != "’":
                hits.append((segment.segment_id, "unmatched closing quotation " + quote))
        if not text:
            hits.append((segment.segment_id, "empty translation"))
            continue
        if len(text) >= 12:
            first = seen.setdefault(text, segment.segment_id)
            if first != segment.segment_id:
                hits.append((segment.segment_id, f"duplicate of {first}"))
        for token in dict.fromkeys(_foreign_letters(text, _TARGET_SCRIPTS.get(info.target_language))):
            hits.append((segment.segment_id, f"foreign text {token[:60]}"))
        if name:
            for variant, count in near_variants(text, name).items():
                hits.append((segment.segment_id, f"{variant} ×{count} (compare {name})"))
    hits.extend((sid, "unclosed quotation " + quote) for quote, sid in open_quotes)
    return hits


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


def _glossary_check(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    if workspace.glossary is None or not workspace.glossary_records:
        return ToolOutcome(text="the glossary is empty; add a glossary table or a translation task", summary="0")
    segments_by_term: dict[tuple[str, str, str], list[Segment]] = {}
    book_arg = str(arguments.get("book") or "")
    for segment in workspace.book_segments(book_arg):
        for entry in workspace.matched_terms(segment.src, segment.book):
            if entry.dst:
                segments_by_term.setdefault((entry.src, entry.dst, entry.info), []).append(segment)
    scanned = (book_arg,) if book_arg else tuple(workspace.books.keys())
    if not segments_by_term:
        return ToolOutcome(
            text="no glossary term occurs in the original text; books without the original need search on the translation",
            summary="0",
            scanned_books=scanned,
        )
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
    tail = f"terms found in the books: {len(report)}, with gaps: {len(ranked)}"
    return ToolOutcome(text=_bounded(lines, tail), summary=f"{len(ranked)}/{len(report)}", scanned_books=scanned,
                       sample_ids=tuple(gaps.missing[0] for _, gaps in ranked[:3]))


MAX_CHAPTERS = 200


def _chapters(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    books = [str(arguments["book"])] if arguments.get("book") else [i.id for i in workspace.books.values() if i.role == "target"]
    offset = max(0, int(arguments.get("offset") or 0))
    lines: list[str] = []
    for book in books:
        spans = workspace.book_chapters(book)
        lines.append(f"book {book}: {len(spans)} chapters")
        for index, span in enumerate(spans[offset : offset + MAX_CHAPTERS], start=offset + 1):
            lo = workspace.position[span.start_id]
            hi = workspace.position[span.end_id]
            first = next((workspace.segments[i].dst.strip() for i in range(lo, hi + 1)
                          if workspace.segments[i].dst.strip()), "")
            lines.append(f"  {index}. {first[:40]} | {span.start_id}..{span.end_id} ({span.count})")
        if len(spans) > offset + MAX_CHAPTERS:
            lines.append(f"  more: offset {offset + MAX_CHAPTERS}")
    return ToolOutcome(text="\n".join(lines), summary=f"{len(books)} books")


def job_ranges(workspace: Workspace, arguments: Mapping[str, object]) -> list[dict[str, str]]:
    ranges: list[dict[str, str]] = []
    for item in arguments.get("ranges") or []:
        if not isinstance(item, Mapping):
            raise ValueError("each range needs start_id and end_id")
        start_id = str(item.get("start_id") or "")
        end_id = str(item.get("end_id") or start_id)
        for segment_id in (start_id, end_id):
            if segment_id not in workspace.position:
                raise ValueError(_unknown_id(workspace, segment_id))
        if workspace.get(start_id).book != workspace.get(end_id).book:
            raise ValueError("a range must stay within one book")
        ranges.append({"start_id": start_id, "end_id": end_id})
    return ranges


def batch_positions(workspace: Workspace, arguments: Mapping[str, object]) -> list[int]:
    raw_ids = arguments.get("segment_ids")
    if isinstance(raw_ids, list) and raw_ids:
        positions = _known_ids(workspace, raw_ids)
    else:
        start_id = str(arguments.get("start_id") or "")
        end_id = str(arguments.get("end_id") or start_id)
        if not start_id:
            raise ValueError("give segment_ids, or start_id and end_id")
        for segment_id in (start_id, end_id):
            if segment_id not in workspace.position:
                raise ValueError(_unknown_id(workspace, segment_id))
        start, end = sorted((workspace.position[start_id], workspace.position[end_id]))
        positions = list(range(start, end + 1))
    if arguments.get("only_flagged"):
        positions = [position for position in positions if workspace.segments[position].tags]
    if not positions:
        raise ValueError("no segments to review")
    if len(positions) > MAX_BATCH_REVIEW:
        raise ValueError(f"{len(positions)} segments; at most {MAX_BATCH_REVIEW} per call, split the range")
    for pos in positions:
        ro_err = _readonly_error(workspace, workspace.segments[pos].book)
        if ro_err:
            raise ValueError(ro_err)
    return positions


def _table(workspace: Workspace, arguments: Mapping[str, object]):
    table_id = str(arguments.get("table", ""))
    table = workspace.tables.get(table_id)
    if table is None:
        raise ValueError(f"unknown table {table_id!r}; tables: {', '.join(workspace.tables) or 'none'}")
    return table


def _table_read(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    table = _table(workspace, arguments)
    query = str(arguments.get("query") or "")
    numbered = [
        (number, row)
        for number, row in enumerate(table.data.rows, start=1)
        if not query or any(query in cell for cell in row)
    ]
    offset = _int(arguments, "offset", 0, low=0, high=max(0, len(numbered)))
    limit = _int(arguments, "limit", 50, low=1, high=MAX_TABLE_ROWS)
    page = numbered[offset : offset + limit]
    lines = [f"columns: {' | '.join(table.data.headers)}"]
    lines.extend(f"row {number}: {' | '.join(cell.replace(chr(10), ' / ') for cell in row)}" for number, row in page)
    tail = f"total {len(numbered)}, showing {offset + 1 if page else 0}-{offset + len(page)}"
    return ToolOutcome(text=_bounded(lines, tail), summary=f"{len(numbered)}")


def _table_edit(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    table = _table(workspace, arguments)
    raw_edits = arguments.get("edits")
    if not isinstance(raw_edits, list) or not raw_edits:
        raise ValueError("edits must be a non-empty list")
    if table.role in {"reference", "bilingual_ref", "source_ref"}:
        raise ValueError("Reference table is read-only")
    if len(raw_edits) > MAX_ROW_EDITS:
        raise ValueError(f"at most {MAX_ROW_EDITS} changes per call")
    headers = table.data.headers
    reason = str(arguments.get("reason", ""))
    proposals: list[RowProposal] = []
    lines: list[str] = []
    for position, raw in enumerate(raw_edits, start=1):
        if not isinstance(raw, Mapping):
            lines.append(f"change {position}: not an object")
            continue
        action = str(raw.get("action", ""))
        values = raw.get("values") if isinstance(raw.get("values"), Mapping) else {}
        unknown = [str(key) for key in values if str(key) not in headers]
        if unknown:
            lines.append(f"change {position}: unknown columns {', '.join(unknown)}; columns: {', '.join(headers)}")
            continue
        if action == "add":
            after = tuple(str(values.get(header, "")) for header in headers)
            if not any(cell.strip() for cell in after):
                lines.append(f"change {position}: add needs values")
                continue
            proposals.append(RowProposal(table=table.id, before=None, after=after, reason=reason))
            continue
        number = raw.get("row")
        if not isinstance(number, int) or not 1 <= number <= len(table.data.rows):
            lines.append(f"change {position}: row must be a row number from table_read")
            continue
        before = table.data.rows[number - 1]
        if action == "delete":
            proposals.append(RowProposal(table=table.id, before=before, after=None, reason=reason))
        elif action == "update":
            after = tuple(str(values[header]) if header in values else cell for header, cell in zip(headers, before))
            if after == before:
                lines.append(f"change {position}: row {number} unchanged")
                continue
            proposals.append(RowProposal(table=table.id, before=before, after=after, reason=reason))
        else:
            lines.append(f"change {position}: action must be update, add or delete")
    columns = table.data.glossary_columns()
    if columns:
        src, dst, _ = columns
        valid = [item for item in proposals if item.after is None or (item.after[src].strip() and item.after[dst].strip())]
        if len(valid) != len(proposals):
            lines.append("A glossary row needs both a source term and a translation")
        proposals = valid
    group = f"{table.label} · {reason[:40]}" if len(proposals) > 1 else ""
    proposals = [replace(item, group=group) for item in proposals]
    lines.insert(0, f"proposed {len(proposals)} of {len(raw_edits)} changes" + (" as one group" if group else ""))
    return ToolOutcome(text=_bounded(lines), summary=f"{len(proposals)}/{len(raw_edits)}", proposals=tuple(proposals))


def _epub_book(workspace: Workspace, arguments: Mapping[str, object]):
    book_id = str(arguments.get("book", ""))
    info = workspace.books.get(book_id)
    if info is None or info.kind != "epub" or info.path is None:
        epubs = [item.id for item in workspace.books.values() if item.kind == "epub"]
        raise ValueError(f"book must be an EPUB file in the workspace; EPUB books: {', '.join(epubs) or 'none'}")
    return info


def _epub_check(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    info = _epub_book(workspace, arguments)
    return ToolOutcome(text=_bounded(epub_ops.check(info.path).splitlines()), summary=info.label[:40])


def _book_export(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    ids = arguments.get("books")
    if not isinstance(ids, list) or not ids or not all(isinstance(bid, str) and bid in workspace.books for bid in ids):
        raise ValueError("books must be an ordered list of workspace book IDs")
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate input book")
    books = [workspace.books[bid] for bid in ids]
    if not workspace.is_editable_book(ids[0]) or any(b.path is None or b.kind not in {"epub", "txt"} for b in books):
        raise ValueError("Select workspace book files with a target first")
    operation = str(arguments.get("operation", ""))
    paths = [b.path for b in books]
    base = exports.destination(operation, paths)
    output = base
    index = 1
    while output.exists():
        index += 1
        output = base.with_name(f"{base.stem} ({index}){base.suffix}")
    proposal = OpProposal(book=ids[0], operation=operation,
                          options={"books": ids, "hashes": [b.content_hash for b in books], "output": output.name},
                          count=1, files=tuple(p.name for p in paths), reason=str(arguments.get("reason", "")))
    return ToolOutcome(text=f"Proposed output: {output.name}", summary=output.name, proposals=(proposal,))


def _epub_inspect(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    info = _epub_book(workspace, arguments)
    offset = _int(arguments, "offset", 0, low=0, high=2**31 - 1)
    view = str(arguments.get("view", "files"))
    return ToolOutcome(text=epub_ops.inspect_book(info.path, view, str(arguments.get("path", "")), offset), summary=view)


def _epub_fix(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    info = _epub_book(workspace, arguments)
    ro_err = _readonly_error(workspace, info.id)
    if ro_err:
        raise ValueError(ro_err)
    operation = str(arguments.get("operation", ""))
    raw = arguments.get("options_json", "{}")
    if not isinstance(raw, str):
        raise ValueError("options_json must be JSON text")
    options = json.loads(raw)
    if not isinstance(options, dict):
        raise ValueError("options_json must encode an object")
    if operation == "chinese_script" and "conversion" in arguments:
        options["conversion"] = arguments["conversion"]
    count, files = epub_ops.preview(info.path, operation, options)
    if not count:
        return ToolOutcome(text=f"{operation} changes nothing in {info.label}", summary="0")
    text = f"{operation} would make {count} changes in {len(files)} files: {', '.join(files[:10])}"
    if arguments.get("preview"):
        return ToolOutcome(text=text, summary=str(count))
    proposal = OpProposal(
        book=info.id,
        operation=operation,
        options=options,
        count=count,
        files=tuple(files),
        reason=str(arguments.get("reason", "")),
    )
    return ToolOutcome(text=f"proposed: {text}", summary=str(count), proposals=(proposal,))


def generic_uncertainty_reason(reason: str) -> bool:
    # Only match a bare disclaimer; a reason that explains the ambiguity remains reviewable.
    statement = reason.strip().rstrip("。.!！?？").strip().casefold()
    return statement in {
        "", "不确定", "可能有误", "可能有问题", "缺少原文", "无原文", "证据不足", "依据不足", "无法判断",
        "需人工确认", "需要人工确认", "uncertain", "possibly incorrect", "insufficient evidence", "no source",
    }


def _record_uncertainty(workspace: Workspace, arguments: Mapping[str, object]) -> ToolOutcome:
    segment_id = str(arguments.get("segment_id", ""))
    segment = workspace.get(segment_id)
    if segment is None:
        raise ValueError(_unknown_id(workspace, segment_id))
    question = str(arguments.get("question", "")).strip()
    reason = str(arguments.get("reason", "")).strip()
    if not question or not reason:
        raise ValueError("question and reason are required")
    confidence = arguments.get("confidence")
    if confidence == "low" or generic_uncertainty_reason(reason):
        return ToolOutcome(text="Low-confidence issue omitted. Continue the review.", summary="0")
    quote = arguments.get("evidence")
    evidence = quote.strip() if isinstance(quote, str) else ""
    if confidence not in ("medium", "high") or not evidence or not (evidence in segment.src or evidence in segment.dst):
        raise ValueError("Give medium/high confidence and an exact quote from this segment, or skip the issue.")
    context_id = str(arguments.get("context_segment_id") or "").strip()
    context_quote = str(arguments.get("context_quote") or "").strip()
    if context_id or context_quote:
        neighbour = workspace.get(context_id)
        if not neighbour or neighbour.book != segment.book or not context_quote or context_quote not in neighbour.dst:
            raise ValueError("Quote the exact translation and segment ID from the same book.")
    replacements = []
    options = arguments.get("replacements") or []
    if not isinstance(options, list) or len(options) > MAX_OPTIONS:
        raise ValueError(f"give at most {MAX_OPTIONS} independent replacements")
    if options and _readonly_error(workspace, segment.book):
        raise ValueError("Only target translations can have replacements.")
    for option in options:
        if not isinstance(option, Mapping) or not all(isinstance(option.get(k), str) for k in ("old", "new")):
            raise ValueError("each replacement needs old and new text")
        text = apply_fragment(segment.dst, option["old"], option["new"])
        checked = _gated(workspace, segment, text, "other", reason)
        if isinstance(checked, ReviewRejection):
            raise ValueError(_rejection_text(checked))
        if checked and text.strip() and text not in replacements:
            replacements.append(text)
    missing = str(arguments.get("missing_evidence", "")).strip()
    raw_cands = arguments.get("candidates")
    cands = tuple(str(item).strip() for item in raw_cands if str(item).strip())[:MAX_OPTIONS] if isinstance(raw_cands, list) else ()
    item = UncertaintyProposal(
        segment_id=segment.segment_id,
        question=question,
        reason=reason,
        missing_evidence=missing,
        context_segment_id=context_id,
        context_quote=context_quote,
        candidates=cands,
        evidence=evidence,
        replacements=tuple(replacements),
        base=segment.dst,
    )
    return ToolOutcome(
        text=f"recorded uncertainty for {segment.segment_id}: {question}",
        summary=question[:50],
        uncertainties=(item,),
    )


_HANDLERS = {
    "scan_translation": _scan_translation,
    "overview": _overview,
    "chapters": _chapters,
    "search": _search,
    "read": _read,
    "list_flags": _list_flags,
    "glossary": _glossary,
    "term_usage": _term_usage,
    "glossary_check": _glossary_check,
    "propose_edits": _propose_edits,
    "replace_text": _replace_text,
    "table_read": _table_read,
    "table_edit": _table_edit,
    "epub_check": _epub_check,
    "epub_inspect": _epub_inspect,
    "book_export": _book_export,
    "epub_fix": _epub_fix,
    "record_uncertainty": _record_uncertainty,
}


WORKSPACE_TOOL_SPECS = tuple(tool for tool in TOOL_SPECS if tool.name in _HANDLERS)


def describe_arguments(call: ToolCall) -> str:
    if call.name in {"propose_edits", "table_edit"}:
        edits = call.arguments.get("edits")
        return str(len(edits)) if isinstance(edits, list) else ""
    if call.name == "replace_text":
        return f"{call.arguments.get('find', '')} → {call.arguments.get('replace', '')}"[:200]
    if call.name == "update_plan":
        return ""
    shown = {key: value for key, value in call.arguments.items() if value not in (None, "", [])}
    return json.dumps(shown, ensure_ascii=False)[:200] if shown else ""


__all__ = [
    "MAX_BATCH_REVIEW",
    "MAX_OPTIONS",
    "MAX_RESULT_CHARS",
    "TOOL_SPECS",
    "OpProposal",
    "Proposal",
    "RowProposal",
    "ToolOutcome",
    "UncertaintyProposal",
    "batch_positions",
    "describe_arguments",
    "job_ranges",
    "near_variants",
    "run_tool",
]
