"""One AI review request over a few segments of a book, with neighbouring context and matched glossary terms."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from transoria.domain import Language
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig
from transoria.llm.usage import TokenUsage
from transoria.llm.decoders import _parse_json_line
from transoria.workflows.translation.review import (
    GlossaryTerm,
    ReviewItem,
    ReviewProposal,
    ReviewRejection,
    ReviewSuggestion,
    build_review_user_prompt,
    cited_candidate,
    gate_proposal,
    parse_review_reply,
)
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
            expanded.append(json.dumps(dict(id=p.segment_id, old=p.old, new=p.new, issue=p.issue,
                                            term=p.term, term_to=p.new if p.term else "", reason=reason),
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
            if item.src and term in item.src and item.dst.count(old) == 1:
                expanded.append(json.dumps({**row, "id": sid}, ensure_ascii=False))
            else:
                expanded.append(json.dumps({"id": sid}))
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
    defer_widen: bool = False,
    collect_cast: bool = False,
    picks: Sequence[ReviewPick] = (),
) -> ReviewBatchOutcome:
    items = [book[position] for position in positions]
    reviewed = {item.segment_id for item in items}
    context = context_items(book, positions, reviewed, min(max(0, context_size), MAX_CONTEXT))
    terms = matched_terms(glossary, [*items, *context])
    base_prompt = system_prompt
    if strict_reply:
        if collect_cast:
            system_prompt = system_prompt.removesuffix(" Output nothing else.")
            system_prompt += "\nIf no edits or questions, start with OK."
        else:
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
    if strict_reply and len(items) > 1 and (not allowed_issues or "name" in allowed_issues) and any(item.src for item in items):
        system_prompt += (
            "\nFor identical name fixes with the same evidence, use one record with ids instead of id. "
            "List only verified IDs, each with the term in src and the old name exactly once in dst. "
            "Use the full old and new names, new equal to term_to. Exclude aliases and exceptions."
        )
    if strict_reply and collect_cast:
        system_prompt += (
            "\nPreserve intentional misnamings, dialect, nicknames and temporary identities. Check the speaker and scene. "
            "Never normalize these to the legal name. Only for explicit new core identities or relationships, "
            'append at most two JSON lines {"cast":["id","name","translation","relation","related"]} AFTER edits or OK. '
            "Copy names verbatim from the same target paragraph's src (dst if no src), translation from dst. "
            "Relation describes name relative to related in a few words (alias first for a nickname or pseudonym). "
            "Leave unknown fields empty. "
            "No inference from co-occurrence. Skip routine mentions."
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
    cast: list[tuple[str, ...]] = []
    if strict_reply and collect_cast and '"cast"' in edit_reply:
        # Metadata alone cannot satisfy the review contract. Keep mixed/malformed edit records for validation.
        findings = []
        for line in edit_reply.splitlines():
            try:
                record = json.loads(line) if '"cast"' in line else None
            except ValueError:
                record = None
            if not isinstance(record, dict) or set(record) != {"cast"}:
                findings.append(line)
                continue
            fields = record["cast"]
            if (len(cast) < 2 and isinstance(fields, list) and len(fields) == 5
                    and all(isinstance(v, str) and len(v) <= 64 for v in fields) and fields[0] in by_id):
                cast.append(tuple(v.strip() for v in fields))
        edit_reply = "\n".join(findings).strip()
    questions: list[ContextQuestion] = []
    widen: dict[str, int] = {}
    dropped = 0
    unresolved: set[str] = set()
    fragments = []
    if strict_reply and edit_reply.strip() != "OK":
        lines = [line for line in edit_reply.splitlines() if line.strip()]
        if any(line.lstrip().startswith("{") for line in lines):
            lines = [line for line in lines if line.strip() != "OK"]
        supplied = {item.segment_id: item.dst for item in [*context, *items]}

        if not lines:
            raise LlmRequestError("Invalid review reply: expected edit records or OK", code="review.invalid_reply")
        for line in _expand_name_groups(_expand_picks(lines, picks), by_id):
            parsed = parse_review_reply(line, items=translations)
            if parsed:
                if allowed_issues and parsed[0].issue not in allowed_issues:
                    continue
                proposal = parsed[0]
                item = by_id[proposal.segment_id]
                ref_id = ""
                if item.candidates:
                    record = _parse_json_line(line)
                    ref_id = cited_candidate(record, proposal.issue, dict(item.candidates)) if isinstance(record, Mapping) else None
                    if ref_id is None:
                        unresolved.add(item.segment_id)
                        dropped += 1
                        continue
                fragments.append((proposal, ref_id))
                continue
            try:
                record = json.loads(line)
            except ValueError:
                record = None
            if not isinstance(record, dict) or str(record.get("id", "")).strip() not in by_id:
                raise LlmRequestError("Invalid review reply: expected edit records or OK", code="review.invalid_reply")
            wanted = record.get("more_context")
            if "more_context" in record and str(record.get("id", "")).strip() in by_id:
                if not can_widen:
                    unresolved.add(str(record["id"]).strip())
                else:
                    widen[str(record["id"]).strip()] = wanted if type(wanted) is int and wanted > 0 else MAX_CONTEXT
                continue
            fields = ("id", "question", "reason", "evidence", "context_segment_id", "context_quote")
            if not all(isinstance(record.get(key), str) and record[key].strip() for key in fields):
                unresolved.add(str(record["id"]).strip())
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
                unresolved.add(item.segment_id)
                dropped += 1
                continue
            questions.append(finding)
        fragments = _link_role_swaps(fragments, translations)
    elif not strict_reply:
        fragments = [(proposal, "") for proposal in parse_review_reply(edit_reply, items=translations)]
    for proposal, ref_id in fragments:
        item = by_id[proposal.segment_id]
        if ref_id:
            item = replace(item, src=candidates[ref_id])
        outcome = gate_proposal(
            proposal,
            item,
            glossary=matched_terms(glossary, [item]) if ref_id else terms,
            source_language=source_language,
            target_language=target_language,
        )
        if isinstance(outcome, ReviewSuggestion):
            suggestions.append(replace(outcome, reference_id=ref_id))
        elif isinstance(outcome, ReviewRejection):
            if strict_reply and proposal.unplaced:
                unresolved.add(item.segment_id)
            rejections.append(outcome)
    if widen and defer_widen:
        # A conflicting edit and request for more evidence must not produce two decisions.
        suggestions = [s for s in suggestions if s.segment_id not in widen]
        questions = [q for q in questions if q.segment_id not in widen]
        cast = [row for row in cast if row[0] not in widen]
        unresolved.difference_update(widen)
    elif widen:
        local = {item.segment_id: position for item, position in zip(items, positions)}
        wider = await review_positions(
            client=client, model=model, system_prompt=base_prompt, book=book,
            positions=[local[key] for key in widen], glossary=glossary,
            source_language=source_language, target_language=target_language, log_label=log_label,
            review_brief=review_brief, allowed_issues=allowed_issues, strict_reply=strict_reply,
            on_usage=on_usage, context_size=max(context_size, *widen.values()), can_widen=False,
            collect_cast=collect_cast, picks=picks,
        )
        cast.extend(wider.cast)
        suggestions.extend(wider.suggestions)
        rejections.extend(wider.rejections)
        questions.extend(wider.questions)
        dropped += wider.dropped
        unresolved.update(wider.unresolved)
    # The assistant saves completed siblings before paying for wider context.
    pending = widen if defer_widen else {}
    return ReviewBatchOutcome(
        reviewed=tuple(item.segment_id for item in items if item.segment_id not in unresolved and item.segment_id not in pending),
        more_context=pending,
        unresolved=tuple(sorted(unresolved)),
        cast=tuple(row for row in cast if row[0] not in unresolved),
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
    "ReviewPick",
    "context_items",
    "matched_terms",
    "review_positions",
]
