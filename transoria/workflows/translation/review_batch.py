"""One AI review request over a few segments of a book, with neighbouring context and matched glossary terms."""

from __future__ import annotations

import json
import hashlib
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace

from transoria.domain import Language
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.llm.usage import TokenUsage, reasoning_tokens
from transoria.llm.decoders import _parse_json_line
from transoria.workflows.translation import review_actions
from transoria.workflows.translation.review import (
    GlossaryTerm,
    ReviewItem,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
    build_review_user_prompt,
    cited_candidate,
    gate_proposal,
    name_in_source,
    parse_review_reply,
)
from transoria.workflows.translation.review_placement import Placement, choices, locate
from transoria.workflows.translation.review_evidence import CAST_GUIDANCE, person_shift, recorded_gender
from transoria.workflows.translation.rules import Glossary

CONTEXT_BEFORE = 8
CONTEXT_AFTER = 3
MAX_CONTEXT = 120


@dataclass(frozen=True)
class ReviewPick:
    segment_id: str
    old: str
    new: str
    issue: str
    term: str = ""


@dataclass(frozen=True)
class ContextQuestion:
    segment_id: str
    question: str
    reason: str
    evidence: str
    context_segment_id: str
    context_quote: str


# Most severe first: whole-reply problems, then problems with single lines, then what the model itself left open.
FORMAT_ISSUES = ("no_receipt", "receipt_conflict", "unplaced_line", "syntax", "missing_fields", "unfinished")


@dataclass(frozen=True)
class ReviewBatchOutcome:
    reviewed: tuple[str, ...]
    suggestions: tuple[ReviewSuggestion, ...]
    rejections: tuple[ReviewRejection, ...]
    usage: TokenUsage
    questions: tuple[ContextQuestion, ...] = ()
    # Malformed or unverifiable findings about reviewed items, discarded without failing the group.
    dropped: int = 0
    unresolved: tuple[str, ...] = ()
    cast: tuple[tuple[str, ...], ...] = ()
    more_context: Mapping[str, int] = field(default_factory=dict)
    reasoning_tokens: int | None = None
    reply_chars: int = 0
    # Why each unresolved item is not reviewed: a format reason, or "evidence" for findings that failed checks.
    gaps: Mapping[str, str] = field(default_factory=dict)
    # A complete review can leave a correction whose quoted wording cannot be located.
    placements: tuple[Placement, ...] = ()
    context_names: Mapping[str, str] = field(default_factory=dict)

    actions: Mapping[str, dict] = field(default_factory=dict)
    notes: tuple[tuple[str, ...], ...] = ()
    narration: tuple[tuple[str, ...], ...] = ()

    @property
    def format_gaps(self) -> tuple[str, ...]:
        return tuple(sid for sid, why in self.gaps.items() if why in FORMAT_ISSUES)

    @property
    def format_issue(self) -> str:
        """The most severe format problem in the reply, for metrics and the request log."""
        return next((why for why in FORMAT_ISSUES if why in self.gaps.values()), "")


def _file_of(segment_id: str) -> str:
    return segment_id.split(":", 1)[0]


def context_items(
    book: Sequence[ReviewItem], positions: Sequence[int], reviewed: set[str], size: int = 0,
    hidden: Collection[str] = (), *, names: Mapping[str, str] | None = None, continuous: bool = False,
) -> list[ReviewItem]:
    """Agent book snapshots can follow a scene across chapter files even on the first read."""

    before, after = (size, size) if size else (CONTEXT_BEFORE, CONTEXT_AFTER)
    picked: dict[int, ReviewItem] = {}
    for position in positions:
        file_key = _file_of(book[position].segment_id)
        window = range(max(0, position - before), min(len(book), position + after + 1))
        name = (names or {}).get(book[position].segment_id, "")
        excerpts = set()
        # Opt-in entity lookup only. Preserve continuous context for scene, speaker or ambiguous requests.
        use_src = bool(book[position].src.strip())
        if size > 20 and len(name) >= 2 and name in (book[position].src if use_src else book[position].dst):
            for index in window:
                item = book[index]
                if (abs(index - position) > 20 and item.segment_id not in hidden
                        and item.segment_id not in reviewed and name in (item.src if use_src else item.dst)):
                    excerpts.update(range(index - 2, index + 3))
        for neighbour in window:
            if excerpts and abs(neighbour - position) > 20 and neighbour not in excerpts:
                continue
            if neighbour in picked:
                continue
            item = book[neighbour]
            if (item.segment_id in reviewed or item.segment_id in hidden
                    or (not continuous and not size and _file_of(item.segment_id) != file_key)):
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


def _expand_picks(lines: list[str], picks: Sequence[ReviewPick]) -> list[str]:
    """The model may only select offered occurrences, with its own supporting reason."""
    expanded = []
    used = set()
    for line in lines:
        record = _parse_json_line(line) if '"pick"' in line else None
        if not isinstance(record, Mapping) or "pick" not in record:
            expanded.append(line)
            continue
        indices, reason = record.get("pick"), record.get("reason")
        if type(indices) is int:
            indices = [indices]
        if (set(record) != {"pick", "reason"} or not isinstance(reason, str) or not reason.strip()
                or not isinstance(indices, list) or not indices or len(indices) > len(picks)
                or not all(type(i) is int and 1 <= i <= len(picks) for i in indices)):
            raise LlmRequestError("Invalid recurring edit selection", code="review.invalid_reply")
        selected = [picks[i - 1] for i in indices]
        if len({(p.old, p.new, p.issue, p.term) for p in selected}) > 1:
            raise LlmRequestError("Invalid recurring edit group", code="review.invalid_reply")
        for index in indices:
            if index in used:
                continue
            used.add(index)
            p = picks[index - 1]
            # A title pick names no source word; the offered translation is its only evidence.
            term = p.term or (p.old if p.issue == "name" else "")
            expanded.append(json.dumps(dict(id=p.segment_id, old=p.old, new=p.new, issue=p.issue,
                                            term=term, term_to=p.new if term else "", reason=reason),
                                       ensure_ascii=False))
    return expanded


def _expand_name_groups(lines: list[str], items: Mapping[str, ReviewItem]) -> list[str]:
    expanded = []
    for line in lines:
        if '"ids"' not in line:
            expanded.append(line)
            continue
        try:
            row = json.loads(line)
        except ValueError:
            expanded.append(line)
            continue
        if not isinstance(row, dict) or "ids" not in row:
            expanded.append(line)
            continue
        ids = row.pop("ids")
        old, new, term = (row.get(key) for key in ("old", "new", "term"))
        if ("id" in row or not isinstance(ids, list) or not ids or len(ids) > len(items)
                or not all(isinstance(sid, str) and sid in items for sid in ids)):
            raise LlmRequestError("Invalid grouped name edit", code="review.invalid_reply")
        if (row.get("issue") != "name"
                or not all(isinstance(value, str) and value.strip() for value in (old, new, term))
                or row.get("term_to") != new or not 2 <= len(old) <= 24 or not 2 <= len(new) <= 24
                or old == new or not all(char.isalpha() or char in "·・" for char in old + new)):
            # Scope is known. Let the unresolved-ID path retain the other receipts.
            expanded.extend(json.dumps({"id": sid}) for sid in dict.fromkeys(ids))
            continue
        for sid in dict.fromkeys(ids):
            item = items[sid]
            if name_in_source(term, item.src) and item.dst.count(old) == 1:
                expanded.append(json.dumps({**row, "id": sid}, ensure_ascii=False))
            else:
                # A well-formed group member this paragraph does not support: a failed check, not a format fault.
                expanded.append(json.dumps({"id": sid, "gap": "evidence"}))
    return expanded


def role_swap_parts(before: str, after: str) -> tuple[str, ...]:
    """Two reciprocal singular pronouns in one sentence, one of them the narrator."""
    if len(before) != len(after):
        return ()
    changes = [i for i, ch in enumerate(before) if ch != after[i]]
    if len(changes) != 2:
        return ()
    x, y = changes
    if (before[x] != after[y] or before[y] != after[x]
            or before[x] + before[y] not in {"我他", "他我", "我她", "她我", "我你", "你我"}
            or any(c in before[x:y] for c in "。！？!?；;…“”「」\n")
            or any(before[pos + 1:].startswith("们") for pos in changes)):
        return ()
    return tuple(before[:i] + after[i] + before[i + 1:] for i in changes)


def _link_role_swaps(
    fragments: list[tuple[ReviewProposal, str]], translations: Mapping[str, str],
) -> list[tuple[ReviewProposal, str]]:
    """Keep a single subject/object reversal indivisible before applying the normal review gate."""
    indices: dict[str, list[int]] = {}
    for i, (proposal, _) in enumerate(fragments):
        indices.setdefault(proposal.segment_id, []).append(i)
    paired: set[int] = set()
    for sid, slots in indices.items():
        if len(slots) != 2:
            continue
        i, j = slots
        (a, ref), (b, other) = fragments[i], fragments[j]
        original = translations[sid]
        if (ref != other or a.issue != b.issue or a.issue not in {"pronoun", "gender"}
                or a.unplaced or b.unplaced or not a.reason or not b.reason
                or len(a.dst) != len(original) or len(b.dst) != len(original)):
            continue
        left = [k for k, ch in enumerate(original) if ch != a.dst[k]]
        right = [k for k, ch in enumerate(original) if ch != b.dst[k]]
        if len(left) != 1 or len(right) != 1 or left == right:
            continue
        y = right[0]
        result = a.dst[:y] + b.dst[y] + a.dst[y + 1:]
        if not role_swap_parts(original, result):
            continue
        reason = "；".join(dict.fromkeys((a.reason, b.reason)))
        fragments[i] = (replace(a, dst=result, reason=reason), ref)
        paired.add(j)
    return [entry for i, entry in enumerate(fragments) if i not in paired]


def _review_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # JSON's usual last-key-wins behaviour could erase an unfinished ID or change a finding's target.
    # Keep the values for locating the affected paragraphs, but never accept the ambiguous record.
    record = dict(pairs)
    if len(record) != len(pairs):
        return {"duplicate_fields": [value for _, value in pairs]}
    return record


def _unwrap_review_reply(content: str) -> str:
    """Normalize presentation only. Every record still goes through strict validation."""
    content = content.strip()
    lines = content.splitlines()
    if len(lines) >= 3 and lines[0].strip().lower() in {"```", "```json", "```jsonl"} and lines[-1].strip() == "```":
        content = "\n".join(lines[1:-1]).strip()
    # Pretty-printed objects or arrays may sit anywhere among the lines, such as after a lead-in or as the receipt.
    decoder, kept, pos = json.JSONDecoder(object_pairs_hook=_review_object), [], 0
    while pos < len(content):
        end = content.find("\n", pos) % (len(content) + 1)
        start = pos + len(content[pos:end]) - len(content[pos:end].lstrip())
        # A dropped newline is recoverable if *all* values on that line decode
        # exactly. Never split inside a string, repair a receipt or discard a suffix.
        group = []
        while content[start:start + 1] in ("{", "["):
            try:
                value, stop = decoder.raw_decode(content, start)
            except ValueError:
                break
            values = value if isinstance(value, list) else [value]
            if not values or not all(isinstance(item, dict) for item in values):
                break
            group.extend(values)
            line_end = content.find("\n", stop) % (len(content) + 1)
            while stop < line_end and content[stop].isspace():
                stop += 1
            if stop < line_end and content[stop] == ",":
                stop += 1
                while stop < line_end and content[stop].isspace():
                    stop += 1
            if stop == line_end:
                kept.extend(json.dumps(item) for item in group)
                pos = line_end + 1
                break
            start = stop
        if pos > end:
            continue
        kept.append(content[pos:end])
        pos = end + 1
    return "\n".join(kept)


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
    adaptive: bool = False,
    identities: Sequence[tuple[str, str]] = (),
    probes: Mapping[str, dict] | None = None,
    on_usage: Callable[[TokenUsage], None] | None = None,
    context_size: int = 0,
    context_names: Mapping[str, str] | None = None,
    can_widen: bool = True,
    defer_widen: bool = False,
    collect_cast: bool = False,
    picks: Sequence[ReviewPick] = (),
    confirmed_names: Sequence[str] = (),
    hidden: Collection[str] = (),
    bare: bool = False,
    on_sent: Callable[[Sequence[str], str], None] | None = None,
    select: Sequence[Placement] = (),
) -> ReviewBatchOutcome:
    """``hidden`` paragraphs never appear as context; ``bare`` sends the targets with no context at all."""
    items = [book[position] for position in positions]
    reviewed = {item.segment_id for item in items}
    adaptive = adaptive and strict_reply and not select
    context = [] if bare else context_items(
        book, positions, reviewed, min(max(0, context_size), MAX_CONTEXT), hidden,
        names=context_names, continuous=adaptive,
    )
    # Isolate the text, not the editorial checks. Approximate source windows
    # and search witnesses can contain the very passage we just split off.
    if bare:
        items = [replace(item, candidates=()) if item.candidates else item for item in items]
        probes = context_names = None
        can_widen = False
    if adaptive and probes:
        ids = {item.segment_id for item in context}
        context.extend(row for row in review_actions.evidence(book, hidden, probes, reviewed) if row.segment_id not in ids)
    terms = matched_terms(glossary, [*items, *context])
    base_prompt = system_prompt
    if strict_reply:
        system_prompt = system_prompt.removesuffix(
            "- Output nothing for items whose translation is correct. Output nothing else."
        )
        if can_widen and not bare:
            system_prompt += (
                "\nIf an item cannot be judged from the supplied paragraphs, output "
                '{"id": "<id>", "more_context": <paragraphs needed on each side>} for it instead of guessing; '
                f"Use the smallest sufficient radius (up to {MAX_CONTEXT}, one follow-up). "
                'Only for name lookup, add "context_name" copied from src (dst if no src) for nearby dialogue and distant mentions. '
                "Omit it for continuous context, speaker or scene questions."
            )
        else:
            system_prompt += "\nNo more context is available. If still ambiguous, keep the translation."
        if context_names:
            system_prompt += "\n[Context] can include separated excerpts around names. Do not infer adjacency across gaps."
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
    if strict_reply and len(items) > 1 and (not allowed_issues or "name" in allowed_issues) and any(item.src for item in items):
        system_prompt += (
            "\nFor identical name fixes with the same evidence, use one record with ids instead of id. "
            "List only verified IDs, each with the term in src and the old name exactly once in dst. "
            "Use the full old and new names, new equal to term_to. Exclude aliases and exceptions."
        )
    if strict_reply and collect_cast:
        system_prompt += (
            "\nPreserve intentional misnamings, dialect, nicknames and temporary identities. Check the speaker and scene. "
            "Never normalize these to the legal name. "
            f"{CAST_GUIDANCE}"
            "人物记录与修改分开判断。只有译文也可从上下文核实关系，引用译文。"
            '每条在回执前另起一行 {"cast":["id","name","translation","relation","related","quote"],"scope":"book"}。'
            "name 和 related 照抄目标段 src（无原文则用 dst），translation 照抄 dst。relation 简述 name 是 related 的什么人，"
            "别名在前。quote 逐字摘录包含双方并支持关系的短句。仅原文明确性别时可填男性或女性，related 留空，quote 摘录原文依据。"
            "未知字段留空。"
        )
    candidates = {key: text for item in items for key, text in item.candidates}
    if candidates:
        system_prompt += (
            "\n[Original candidates] are approximate windows, not aligned sources. Match meaning and neighbours "
            "before citing. For a source-based edit include ref_id from the item's window and ref_quote "
            "copied verbatim from it. Without a match use translation context only; never infer omissions."
        )
    user_prompt = build_review_user_prompt(items, context=context, glossary=terms)
    if candidates:
        windows = {item.segment_id: [key for key, _ in item.candidates] for item in items if item.candidates}
        user_prompt += "\n\n[Original candidates]\n" + json.dumps(
            {"windows": windows, "passages": candidates}, ensure_ascii=False, separators=(",", ":")
        )
    if strict_reply and picks:
        picks = [p for p in picks if p.segment_id in reviewed and (not allowed_issues or p.issue in allowed_issues)]
        if picks:
            options = [[i, p.segment_id, p.old, p.new, p.issue] for i, p in enumerate(picks, 1)]
            user_prompt += (
                "\n\n[Optional corrections: number,id,old,new,issue] "
                "Verify speaker, referent and role locally. Preserve aliases and literal titles. Skip doubts. "
                'Return {"pick":[1],"reason":"local evidence"} with only verified numbers sharing evidence. Other edits as usual.\n'
                + json.dumps(options, ensure_ascii=False, separators=(",", ":"))
            )
    if select:
        system_prompt = (
            "Locate only the listed corrections. Do not review or rewrite the passage. "
            "Choose a location only when supported by the source, context and instructions. "
            "Each choice is [number,left,quoted text,right]. Return one JSON object mapping each "
            'correction index to a choice number, or 0 if uncertain or incorrect. Example: {"1":2,"2":0}'
        )
        user_prompt += "\n\n[Locations]\n" + json.dumps(
            {str(i): problem.prompt_item() for i, problem in enumerate(select, 1)}, ensure_ascii=False)
    if review_brief:
        user_prompt = f"[Review instructions]\n{review_brief}\n\n{user_prompt}"
    if adaptive:
        system_prompt += review_actions.instruction(can_widen, isolated=bare)
        if probes:
            user_prompt += review_actions.adjudication(probes)
    if strict_reply and not select:
        system_prompt += (
            "\nIf all [Review] items are finished with no records, reply exactly OK and stop. "
            "Otherwise use one JSON object per line, no commentary or fences. Copy exact [Review] IDs. "
            'Finish the JSON reply with a separate line {"done": true, "unfinished": []}. '
            'Put every unfinished target ID in "unfinished". Never count paragraphs or report clean ones individually.'
        )
    if on_sent is not None:
        digest = hashlib.sha256(f"{system_prompt}\0{user_prompt}".encode()).hexdigest()[:16]
        on_sent([item.segment_id for item in context], digest)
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
    cast: list[tuple[str, ...]] = []
    notes = []
    narration = []
    actions = {}
    traces = {}
    views = set()
    local_views = {item.segment_id: book[max(0, pos - CONTEXT_BEFORE):pos + CONTEXT_AFTER + 1]
                   for item, pos in zip(items, positions)} if adaptive else {}
    supplied_ids = reviewed.union(row.segment_id for row in context)
    local_only = set()
    metadata = (['"cast"'] if collect_cast else []) + (['"memory"', '"narration"'] if adaptive else [])
    if strict_reply and any(tag in edit_reply for tag in metadata):
        # Metadata alone cannot satisfy the review contract. Keep mixed/malformed edit records for validation.
        findings = []
        for line in edit_reply.splitlines():
            try:
                record = json.loads(line) if any(tag in line for tag in metadata) else None
            except ValueError:
                record = None
            if adaptive and isinstance(record, dict) and set(record) in ({"memory"}, {"narration"}):
                if bare:
                    continue
                fields = next(iter(record.values()))
                if (isinstance(fields, list) and len(fields) == 4
                        and all(isinstance(v, str) and v.strip() and len(v) <= 200 for v in fields)
                        and (source := by_id.get(fields[0])) and not source.candidates):
                    if "narration" in record:
                        if fields[1] in ("book", "chapter") and fields[3] in source.dst:
                            narration.append(tuple(fields))
                    elif fields[1] in fields[3] and fields[3] in source.src:
                        notes.append(tuple(fields))
                continue
            if not collect_cast or not isinstance(record, dict) or set(record) not in ({"cast"}, {"cast", "scope"}):
                findings.append(line)
                continue
            fields = record["cast"]
            if (record.get("scope", "book") != "book" or not isinstance(fields, list) or len(fields) not in (5, 6)
                    or not all(isinstance(v, str) for v in fields) or max(map(len, fields[:5])) > 64):
                continue
            fact = tuple(v.strip() for v in fields)
            source = by_id.get(fact[0])
            if not source or source.candidates:
                continue
            if "scope" in record:
                # The model chooses relevance. Only the target itself can substantiate a new link.
                quote = fact[5] if len(fact) == 6 else ""
                if fact[4] and not (fact[1] in quote and fact[4] in quote and quote in (source.src or source.dst)):
                    continue
                if recorded_gender(fact[3]) and (not quote or quote not in source.src or fact[4]):
                    continue
            if fact not in cast:
                cast.append(fact)
        edit_reply = "\n".join(findings).strip()
    questions: list[ContextQuestion] = []
    widen: dict[str, int] = {}
    names: dict[str, str] = {}
    dropped = 0
    # Each item this reply cannot count as reviewed, and why; an item has at most one follow-up.
    gaps: dict[str, str] = {}
    fragments = []
    # Items some valid line of this reply is about: read, whatever else the reply got wrong.
    seen: set[str] = set()
    unplaced = False
    placements: list[Placement] = []
    if select:
        answers = choices(response.content, len(select))
        for index, problem in enumerate(select, 1):
            choice = answers.get(str(index))
            if (type(choice) is int and 1 <= choice <= len(problem.spans)
                    and translations.get(problem.sid) == problem.proposal.dst):
                chosen = problem.choose(choice)
                if bare and person_shift(translations[problem.sid], chosen.dst):
                    # The location-only response cannot establish a narrative viewpoint.
                    placements.append(problem)
                else:
                    fragments.append((chosen, problem.reference))
            else:
                placements.append(problem)
    elif strict_reply:
        lines = []
        left: list[str] = []
        clear = 0
        receipt = last_is_receipt = prose = False
        supplied = {item.segment_id: item.dst for item in [*context, *items]}
        for line in edit_reply.splitlines():
            if not line.strip() or line.strip().startswith("```"):
                # A fence around part of the reply is presentation.
                continue
            done = _parse_json_line(line) if '"done"' in line else None
            if isinstance(done, Mapping) and "done" in done and "id" not in done:
                receipt = True
                try:
                    # A closing line cut short is not one: it is read exactly as written, never repaired.
                    done = json.loads(line.strip().rstrip(","))
                except ValueError:
                    done = {}
                # A closing line counts only if it says the review is done and lists what was left.
                last_is_receipt = (done.get("done") is True and set(done) == {"done", "unfinished"}
                                   and isinstance(done["unfinished"], list))
                # Even a non-final receipt can explicitly name work still outstanding.
                if isinstance(done.get("unfinished"), list):
                    left.extend(str(sid).strip() for sid in done["unfinished"])
                continue
            last_is_receipt = False
            if line.strip().strip("\"'`.。").upper() == "OK":
                clear += 1
            elif (lines or clear or receipt or "{" in line or "}" in line
                  or '":' in line and any(f'"{sid}"' in line for sid in supplied)):
                lines.append(line)
            else:
                # A lead-in before anything else is no finding; prose among the records may be one written loosely.
                prose = True
        # Only the last line closes the reply; a bare OK does so only when it is the whole reply.
        closed = last_is_receipt or (clear == 1 and not lines and not receipt and not prose)

        if not lines and not clear and not receipt and not prose:
            raise LlmRequestError("Invalid review reply: expected edit records or OK", code="review.invalid_reply")

        def named(line: str) -> list[str]:
            return [sid for sid in by_id if f'"{sid}"' in line]

        def stray(line: str, continued: bool = False) -> None:
            nonlocal unplaced
            ids = named(line)
            if not ids and closed and not continued:
                # Only narrow the retry. Never infer an edit's ID or accept the edit.
                try:
                    fragment = json.loads(line, object_pairs_hook=_review_object)
                except ValueError:
                    fragment = None
                if (isinstance(fragment, dict) and fragment.get("id") in (None, "")
                        and set(fragment) <= {"old", "new", "issue", "reason", "id", "who", "term", "term_to"}
                        and isinstance(fragment.get("new"), str) and isinstance(fragment.get("old"), str)
                        and (old := fragment["old"]).strip()):
                    matches = [sid for sid, dst in supplied.items() if old in dst]
                    if len(matches) == 1 and matches[0] in by_id:
                        ids = matches
            if len(ids) == 1:
                gaps.setdefault(ids[0], "syntax")
            elif ids or not (continued or any(f'"{sid}"' in line for sid in supplied)):
                unplaced = True
            # Otherwise it is about a context paragraph, or the rest of a record already counted as broken.

        def ended(line: str) -> bool:
            return line.strip().rstrip(",").endswith("}")

        def exact(line: str) -> bool:
            try:
                json.loads(line.strip().rstrip(","))
            except ValueError:
                return False
            return True

        expanded = []
        tail: set[str] = set()
        cut = False
        for position, line in enumerate(lines):
            last = not closed and position == len(lines) - 1
            records = [line]
            continued, cut = cut and not line.lstrip().startswith("{"), not ended(line)
            if continued:
                stray(line, continued=True)
            # An unclosed reply may have broken off in its last record, even one that happens to end in a brace.
            elif not ended(line) or (last and not exact(line)):
                # An unterminated record is a fragment; repairing it would invent the rest.
                stray(line)
            else:
                try:
                    records = _expand_name_groups(_expand_picks([line], picks), by_id)
                    expanded.extend(records)
                except LlmRequestError:
                    stray(line)
            tail = {sid for record in records for sid in named(record)} or tail
        for line in expanded:
            if adaptive and '"action"' in line:
                record = _parse_json_line(line)
                if isinstance(record, dict) and "action" in record:
                    sid = str(record.get("id", ""))
                    if sid not in by_id:
                        stray(line)
                        continue
                    action = review_actions.parse_action(record, by_id[sid], allowed_issues, can_widen)
                    if not action or sid in actions:
                        gaps[sid] = "evidence"
                        continue
                    seen.add(sid)
                    actions[sid] = action
                    if action["action"] in ("investigate", "verify"):
                        widen[sid] = 2
                    continue
            parsed = parse_review_reply(line, items=translations)
            if parsed:
                if allowed_issues and parsed[0].issue not in allowed_issues:
                    continue
                proposal = parsed[0]
                item = by_id[proposal.segment_id]
                seen.add(item.segment_id)
                ref_id = ""
                record = _parse_json_line(line) if item.candidates or not proposal.quotes or adaptive else None
                if adaptive and isinstance(record, Mapping) and not item.candidates:
                    view = record.get("view")
                    if (isinstance(view, list) and len(view) in (2, 3)
                            and all(isinstance(v, str) and v.strip() for v in view) and view[0] in supplied_ids):
                        witness, quote = view[:2]
                        mode = view[2] if len(view) == 3 else "narration"
                        if mode in ("dialogue", "thought") and witness == item.segment_id:
                            if quote in item.src or quote in item.dst:
                                views.add((item.segment_id, proposal.dst))
                        elif mode == "narration" and witness != item.segment_id and any(
                            row.segment_id == witness and quote in row.dst for row in local_views[item.segment_id]
                        ):
                            views.add((item.segment_id, proposal.dst))
                    if record.get("trace") == []:
                        local_only.add((item.segment_id, proposal.dst))
                    traces[(item.segment_id, proposal.dst)] = review_actions.trace(
                        record.get("trace"), item.src, item.dst, proposal.dst)
                if isinstance(record, Mapping) and "old" in record and not str(record["old"] or "").strip():
                    gaps.setdefault(item.segment_id, "missing_fields")
                    dropped += 1
                    continue
                if item.candidates:
                    ref_id = cited_candidate(record, proposal.issue, dict(item.candidates)) if isinstance(record, Mapping) else None
                    if ref_id is None:
                        gaps.setdefault(item.segment_id, "evidence")
                        dropped += 1
                        continue
                if defer_widen and proposal.unplaced:
                    if not isinstance(record, Mapping) or not isinstance(record.get("new"), str):
                        gaps.setdefault(item.segment_id, "missing_fields")
                        dropped += 1
                        continue
                    problem = locate(proposal, record["new"], ref_id)
                    if len(problem.spans) == 1:
                        proposal = problem.choose(1)
                    else:
                        placements.append(problem)
                        continue
                fragments.append((proposal, ref_id))
                continue
            try:
                record = json.loads(line)
            except ValueError:
                record = None
            if not isinstance(record, dict) or str(record.get("id", "")).strip() not in by_id:
                stray(line)
                continue
            sid = str(record["id"]).strip()
            seen.add(sid)
            if "more_context" in record:
                wanted = record.get("more_context")
                if not can_widen:
                    gaps.setdefault(sid, "evidence")
                else:
                    if isinstance(wanted, str) and len(wanted) <= 4 and wanted.isdecimal():
                        wanted = int(wanted)
                    radius = wanted if type(wanted) is int and wanted > 0 else MAX_CONTEXT
                    name = record.get("context_name")
                    basis = by_id[sid].src.strip() or by_id[sid].dst
                    if sid not in widen and isinstance(name, str) and 2 <= len(name) <= 40 and name in basis:
                        names[sid] = name
                    elif name != names.get(sid):
                        names.pop(sid, None)
                    widen[sid] = max(radius, widen.get(sid, 0))
                continue
            if record.get("gap") == "evidence" and set(record) == {"id", "gap"}:
                gaps.setdefault(sid, "evidence")
                dropped += 1
                continue
            fields = ("id", "question", "reason", "evidence", "context_segment_id", "context_quote")
            if "question" not in record or not all(isinstance(record.get(key), str) and record[key].strip()
                                                   for key in fields):
                gaps.setdefault(sid, "missing_fields")
                dropped += 1
                continue
            if allowed_issues and record.get("issue") not in allowed_issues:
                continue
            finding = ContextQuestion(
                segment_id=sid, question=record["question"].strip(), reason=record["reason"].strip(),
                evidence=record["evidence"].strip(), context_segment_id=record["context_segment_id"].strip(),
                context_quote=record["context_quote"].strip(),
            )
            item = by_id[finding.segment_id]
            if (item.src.strip() or finding.evidence not in item.dst
                    or finding.context_quote not in supplied.get(finding.context_segment_id, "")):
                gaps.setdefault(sid, "evidence")
                dropped += 1
                continue
            questions.append(finding)
        # No location choice may turn a missing or explicitly unfinished receipt into coverage.
        for problem in placements:
            if not closed:
                gaps.setdefault(problem.sid, "no_receipt")
        dropped += sum(1 for why in gaps.values() if why == "syntax") + unplaced
        if not closed:
            # The reply may have broken off while still writing about the items it named last.
            seen -= tail
        for sid in left:
            if sid in by_id:
                gaps.setdefault(sid, "unfinished")
        # Without a closing line, with one naming unknown items, or with a line about no single item, nothing
        # proves the items this reply never mentions were read.
        whole = ("no_receipt" if not closed else "receipt_conflict" if any(sid not in supplied for sid in left)
                 else "unplaced_line" if unplaced else "")
        if whole:
            gaps.update({sid: whole for sid in by_id if sid not in widen and sid not in seen and sid not in gaps})
    else:
        fragments = [(proposal, "") for proposal in parse_review_reply(edit_reply, items=translations)]
    if strict_reply:
        fragments = _link_role_swaps(fragments, translations)
    local = {item.segment_id: position for item, position in zip(items, positions)}
    for proposal, ref_id in fragments:
        if proposal.segment_id in actions:
            continue
        item = by_id[proposal.segment_id]
        if ref_id:
            item = replace(item, src=candidates[ref_id])
        outcome = gate_proposal(
            proposal,
            item,
            glossary=matched_terms(glossary, [item]) if ref_id else terms,
            source_language=source_language,
            target_language=target_language,
            confirmed_names=confirmed_names,
            identities=identities if strict_reply else None,
            whole_glossary=glossary,
        )
        if isinstance(outcome, ReviewSuggestion):
            sid = item.segment_id
            if (adaptive and not can_widen and not ref_id and person_shift(item.dst, proposal.dst)
                    and (sid, proposal.dst) not in views
                    and (bare or any(row.segment_id != sid and row.segment_id not in hidden for row in local_views[sid]))):
                actions[sid] = {"action": "defer", "question": "此处应切换到第一人称吗？",
                                "reason": "复核仍缺少对应话语或同一视角的邻段旁白依据。",
                                "term": "", "evidence": item.dst}
                continue
            suggestions.append(replace(outcome, reference_id=ref_id, local_only=(item.segment_id, outcome.suggested_dst) in local_only,
                                       trace=traces.get((item.segment_id, outcome.suggested_dst), ())))
        elif isinstance(outcome, ReviewRejection):
            if strict_reply and proposal.unplaced:
                gaps.setdefault(item.segment_id, "evidence")
            rejections.append(outcome)
    if adaptive and defer_widen:
        for rejection in rejections:
            sid = rejection.segment_id
            if (sid in gaps or sid in widen or "pronoun_expansion" not in rejection.failed
                    or not review_actions.replaced_identity(rejection.suggestion, identities)):
                continue
            # A mistaken name may still need correcting. Ask for a grounded
            # rephrasing once, without ever accepting the unsupported expansion.
            question = "此处原译的人名是否指错对象？请核实指代，依原句保留代词或省略，不要另补全名。"
            if can_widen:
                actions[sid] = {"action": "verify", "query": "", "question": question,
                                "candidate": [by_id[sid].dst], "identity_check": True}
                widen[sid] = max(CONTEXT_BEFORE, CONTEXT_AFTER, context_size)
            else:
                actions[sid] = {"action": "defer", "question": "此处原译的人名是否指错对象？",
                                "reason": "上下文可能指向另一人物，原文不足以支持直接换成另一个全名。",
                                "term": "", "evidence": by_id[sid].dst}
    if adaptive and can_widen and defer_widen:
        excluded = set(hidden) | reviewed | {r.segment_id for r in context}
        for edit in suggestions:
            sid = edit.segment_id
            if sid in widen or sid in gaps or edit.reference_id:
                continue
            check = review_actions.challenge(by_id[sid], edit, book, excluded, identities)
            if (person_shift(edit.original_dst, edit.suggested_dst) and (sid, edit.suggested_dst) not in views
                    and any(row.segment_id != sid and row.segment_id not in hidden for row in local_views[sid])):
                check = check or {"action": "verify", "query": ""}
                check["view_check"] = True
                check["question"] = check.get("question", "") + (
                    "对照同场景前后旁白，谁在叙述？区分对白和内心自指。若仍要改成第一人称，用 view 附原句依据。"
                )
            if check:
                check["candidate"] = [s.suggested_dst for s in suggestions if s.segment_id == sid]
                actions[sid] = check
                widen[sid] = max(CONTEXT_BEFORE, CONTEXT_AFTER, context_size)
    if adaptive and widen:
        # A query may narrow a batch to just one target. Keep the scene that
        # prompted it, including previously reviewed siblings as context only.
        batch = set(positions)
        for sid, requested in widen.items():
            # Scattered samples can be hundreds of paragraphs apart.
            start = end = local[sid]
            while start - 1 in batch:
                start -= 1
            while end + 1 in batch:
                end += 1
            left = max(0, start - (context_size or CONTEXT_BEFORE))
            right = min(len(book) - 1, end + (context_size or CONTEXT_AFTER))
            radius = min(MAX_CONTEXT, max(requested, local[sid] - left, right - local[sid]))
            # A request for more scene context can be smaller than the original
            # batch. Expand past what the reviewer already saw, not just its ID.
            if sid not in actions and sid not in names and len(supplied_ids) < len(book):
                while radius < MAX_CONTEXT:
                    extra = context_items(book, [local[sid]], {sid}, radius, hidden)
                    if any(row.segment_id not in supplied_ids for row in extra):
                        break
                    radius = min(MAX_CONTEXT, radius * 2)
            widen[sid] = radius
    for sid in widen:
        # Wider context re-reads the whole item, so it is that item's only follow-up.
        gaps.pop(sid, None)
    if widen:
        # A requested reread supersedes the answer given without that context.
        suggestions = [s for s in suggestions if s.segment_id not in widen]
        rejections = [r for r in rejections if r.segment_id not in widen]
        questions = [q for q in questions if q.segment_id not in widen]
        cast = [row for row in cast if row[0] not in widen]
    if widen and not defer_widen:
        wider = await review_positions(
            client=client, model=model, system_prompt=base_prompt, book=book,
            positions=[local[key] for key in widen], glossary=glossary,
            source_language=source_language, target_language=target_language, log_label=log_label,
            review_brief=review_brief, allowed_issues=allowed_issues, strict_reply=strict_reply,
            on_usage=on_usage, context_size=max(context_size, *widen.values()), can_widen=False,
            collect_cast=collect_cast, picks=picks, confirmed_names=confirmed_names, hidden=hidden, identities=identities,
            context_names=None if context_size else names, adaptive=adaptive,
            probes={sid: actions[sid] for sid in widen if sid in actions},
        )
        for sid in widen:
            actions.pop(sid, None)
        actions.update(wider.actions)
        cast.extend(wider.cast)
        suggestions.extend(wider.suggestions)
        rejections.extend(wider.rejections)
        questions.extend(wider.questions)
        dropped += wider.dropped
        gaps.update(wider.gaps)
    # The assistant saves completed siblings before paying for wider context.
    pending = widen if defer_widen else {}
    return ReviewBatchOutcome(
        reviewed=() if select else tuple(item.segment_id for item in items if item.segment_id not in gaps and item.segment_id not in pending),
        placements=tuple(p for p in placements if p.sid not in gaps and p.sid not in widen and p.sid not in actions),
        more_context=pending, context_names=names if pending else {},
        actions={sid: action for sid, action in actions.items() if sid not in gaps},
        notes=tuple(row for row in notes if row[0] not in gaps and row[0] not in widen),
        narration=tuple(row for row in narration if row[0] not in gaps and row[0] not in pending and not select),
        unresolved=tuple(sorted(gaps)),
        cast=tuple(row for row in cast if row[0] not in gaps),
        suggestions=tuple(suggestions),
        rejections=tuple(rejections),
        usage=response.usage,
        questions=tuple(questions),
        dropped=dropped,
        reasoning_tokens=reasoning_tokens(response.raw),
        reply_chars=len(response.content),
        gaps=dict(sorted(gaps.items())),
    )


__all__ = [
    "CONTEXT_AFTER",
    "CONTEXT_BEFORE",
    "ReviewBatchOutcome",
    "ReviewPick",
    "context_items",
    "matched_terms",
    "review_positions",
]
