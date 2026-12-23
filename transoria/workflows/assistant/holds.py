"""A rename repeated across paragraphs waits for one user decision instead of many separate reviews."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from difflib import SequenceMatcher

from transoria.workflows.assistant.merge import merge
from transoria.workflows.assistant.renames import is_rename
from transoria.workflows.translation.review import name_in_source

# Paragraphs carrying the same unconfirmed rename that turn it into one decision.
BULK = 2


def rename_key(entry: Mapping[str, object]) -> tuple[str, str, str, str] | None:
    """(work, source word, new name, replaced translation) of a stated name mapping."""
    if not is_rename(entry):
        return None
    return str(entry.get("work") or "").casefold(), str(entry["term"]), str(entry["term_to"]), old_name(entry)


def old_name(entry: Mapping[str, object]) -> str:
    """The translation the edit swaps for its stated name; empty unless every change lies inside that name."""
    new = str(entry.get("term_to") or "")
    before, after = str(entry.get("original_dst") or ""), str(entry.get("suggested_dst") or "")
    if not new:
        return ""
    ops = SequenceMatcher(None, before, after, autojunk=False).get_opcodes()

    def back(pos: int) -> int | None:
        for tag, i1, _i2, j1, j2 in ops:
            if tag == "equal" and j1 <= pos <= j2:
                return i1 + pos - j1
        for _tag, i1, i2, j1, j2 in ops:
            if pos in (j1, j2):
                return i1 if pos == j1 else i2
        return None

    spans = []
    start = after.find(new)
    while start >= 0:
        spans.append((start, start + len(new)))
        start = after.find(new, start + 1)
    olds = set()
    for tag, _i1, _i2, j1, j2 in ops:
        if tag == "equal":
            continue
        span = next(((a, b) for a, b in spans if a <= j1 and j2 <= b), None)
        if span is None:
            return ""
        a, b = back(span[0]), back(span[1])
        if a is None or b is None:
            return ""
        olds.add(before[a:b])
    old = olds.pop() if len(olds) == 1 else ""
    return old if old != new else ""


def name_variants(entries: Sequence[Mapping[str, object]]) -> dict[str, set[tuple[str, str]]]:
    """Work -> unconfirmed source/name pairs. No paragraph diff is needed for this index."""
    variants: dict[str, set[tuple[str, str]]] = {}
    for entry in entries:
        if not entry.get("basis") and is_rename(entry):
            work = str(entry.get("work") or "").casefold()
            variants.setdefault(work, set()).add((str(entry["term"]), str(entry["term_to"])))
    return variants


def introduced(
    entry: Mapping[str, object], variants: Mapping[str, set[tuple[str, str]]],
) -> Iterator[tuple[str, str]]:
    """Unconfirmed spellings added outside the rename that declared them."""
    if entry.get("kind") != "text":
        return
    before, after = str(entry.get("original_dst") or ""), str(entry.get("suggested_dst") or "")
    work = str(entry.get("work") or "").casefold()
    for term, name in variants.get(work, ()):
        if len(name) <= 1 or after.count(name) <= before.count(name):
            continue
        if entry.get("term") == term and entry.get("term_to") == name and is_rename(entry):
            continue
        yield term, name


def decision_lines(decisions: Sequence[Mapping[str, object]], work: str) -> list[str]:
    """The user's name decisions that apply to this work, one per source word."""
    words = dict.fromkeys(str(item.get("src") or "").strip() for item in decisions)
    lines = []
    for word in filter(None, words):
        if found := decision_for(decisions, work, word):
            note = str(found.get("note") or "")
            lines.append(f"{word} → {found['dst']}" + (f"（{note}）" if note else ""))
    return lines


def supports(entry: Mapping[str, object], term: str) -> bool:
    """Whether this paragraph itself still shows ``term``: in its source, or in the old translation without one."""
    src = str(entry.get("src") or "")
    return name_in_source(term, src) if src else term in str(entry.get("original_dst") or "")


def decision_for(decisions: Sequence[Mapping[str, object]], work: str, term: str) -> Mapping[str, object] | None:
    """The decision in force for ``term`` in this work: the work's own first, else a global one."""
    for scoped in (True, False):
        for item in reversed(decisions):
            if str(item.get("src") or "") != term or (item.get("scope") == "global") == scoped or not item.get("dst"):
                continue
            if not scoped or str(item.get("work") or "").casefold() == work.casefold():
                return item
    return None


def decided(decisions: Sequence[Mapping[str, object]], work: str, term: str) -> str:
    """The translation the user chose for ``term``."""
    found = decision_for(decisions, work, term)
    return str(found["dst"]) if found else ""


def confirms(decisions: Sequence[Mapping[str, object]], key: Sequence[str]) -> bool:
    """Whether the user said the old spelling is this word's person: a name chosen before, or one they vouched for.

    An answered card's old spelling alone is not enough: it proves only the paragraphs that card held.
    """
    found = decision_for(decisions, key[0], key[1])
    return bool(found and key[3] and key[3] in {*(found.get("former") or ()), *(found.get("aliases") or ())})


def card_olds(card: Mapping[str, object]) -> set[str]:
    """The old spellings a question card is about: its held rename's, or those its alternatives replace."""
    if hold := card.get("hold"):
        return {str(hold[3])} if len(hold) > 3 and hold[3] else set()
    dst = str(card.get("dst") or "")
    return {old for text in card.get("replacements") or () for name in card.get("candidates") or ()
            if name in str(text) and (old := old_name({"original_dst": dst, "suggested_dst": text, "term_to": name}))}


_ONE_PLACE = frozenset({"resolution", "resolved_by", "evidence", "context_segment_id", "context_quote", "model_reply"})


def _refreshed(place: dict[str, object], card: Mapping[str, object], text: str) -> dict[str, object] | None:
    """A waiting place on its present text, or None when the text no longer holds what the card doubts."""
    if text == place["dst"]:
        return place
    if usages := card.get("usages"):
        return {**place, "dst": text} if any(use["text"] in text for use in usages[1:]) else None
    options = [option for old in place.get("replacements") or ()
               if (option := merge(place["dst"], [text, old])) is not None and option != text]
    return {**place, "dst": text, "replacements": options} if options else None


def spread_places(card: dict[str, object]) -> list[dict[str, object]]:
    """The other places of a shared doubt, each as a doubt of its own."""
    waiting = card.pop("places", None) or []
    rest = {k: v for k, v in card.items() if k not in _ONE_PLACE}
    return [{**rest, "id": uuid.uuid4().hex[:12], **place} for place in waiting]


def next_place(card: dict[str, object], live: Callable[[str], str | None]) -> dict[str, object] | None:
    """After one place of a shared doubt is settled, the same doubt pointed at the next one still in the text."""
    waiting = card.pop("places", None) or []
    changes = [(str(card["dst"]), str(card.get("resolution") or ""))]
    places = []
    for place in waiting:
        text = live(str(place["segment_id"])) or str(place["dst"])
        changes.append((str(place["dst"]), text))
        if kept := _refreshed(place, card, text):
            places.append(kept)
    if not places:
        return None
    rest = {k: v for k, v in card.items() if k not in _ONE_PLACE}
    following = {**rest, "id": uuid.uuid4().hex[:12], "status": "open", **places[0],
                 **({"places": places[1:]} if places[1:] else {})}
    if card.get("usages"):
        usages = [{**use, "count": use["count"] + sum((use["text"] in new) - (use["text"] in old) for old, new in changes),
                   **({"src": following["src"], "dst": following["dst"], "before": "", "after": ""}
                      if use["text"] in following["dst"] else {})} for use in card["usages"]]
        following["usages"] = [use for use in usages if use["count"] > 0]
        following["reason"] = spelling_reason(following["usages"])
        following["candidates"] = [use["text"] for use in following["usages"]]
    return following


def spelling_reason(usages: Sequence[Mapping[str, object]]) -> str:
    counts = "、".join(f"「{use['text']}」{use['count']} 处" for use in usages[1:])
    return f"同一原文姓名还出现了{counts}。确认后逐处生成待审建议。"


def narrows(row: Mapping[str, object], term: str) -> bool:
    """A source word shorter than, and inside, the word the row cited names someone else or a part."""
    cited = str(row.get("term") or "")
    return term != cited and term in cited


def makes(entry: Mapping[str, object], name: str) -> bool:
    """Whether the edit actually writes ``name`` where the old translation did not have it."""
    before, after = str(entry.get("original_dst") or ""), str(entry.get("suggested_dst") or "")
    return bool(name) and after.count(name) > before.count(name)


def redirect(entry: Mapping[str, object], new: str) -> dict[str, object] | None:
    """The entry renamed to ``new`` instead; None when its edit does not exactly make the stated name."""
    old = str(entry.get("term_to") or "")
    before = str(entry.get("original_dst") or "")
    after = str(entry.get("suggested_dst") or "")
    if not makes(entry, old):
        return None
    if old == new:
        return dict(entry)
    if old in before or new in before:
        return None
    group = str(entry.get("group") or "")
    if group.endswith(old):
        group = group[: -len(old)] + new
    return {**entry, "suggested_dst": after.replace(old, new), "term_to": new, **({"group": group} if group else {})}


def _one_replacement(before: str, after: str, old: str, new: str) -> bool:
    if new in before or after.count(new) != 1:
        return False
    start = after.index(new)
    return before == after[:start] + old + after[start + len(new):]


def implicit_rename(entry: Mapping[str, object], keys: Sequence[tuple[str, ...]]) -> tuple[str, ...] | None:
    """Only attach a plain replacement to a mapping already stated for this work and old spelling."""
    if (entry.get("kind") != "text" or entry.get("term") or entry.get("stale") or "conflict_dst" in entry
            or entry.get("issue") in {"pronoun", "gender", "address"} or not entry.get("src")):
        return None
    work = str(entry.get("work") or "").casefold()
    before = str(entry.get("original_dst") or "")
    matches = {key for key in keys if len(key) == 4 and key[0] == work and len(key[3]) >= 2
               and key[3] not in {"他们", "她们", "我们", "你们", "自己", "对方"}
               and _one_replacement(before, str(entry.get("suggested_dst") or ""), key[3], key[2])
               and supports(entry, key[1])}
    return next(iter(matches)) if len(matches) == 1 else None


def group_legacy_questions(questions: list[dict]) -> list[dict]:
    """Project old per-paragraph questions onto their open hold without mutating files on read."""
    cards = {tuple(q["hold"]): q for q in questions if q.get("status") == "open" and q.get("hold") and q.get("held")}
    if not cards:
        return questions
    indexed = {key: {row["segment_id"]: row for row in card["held"]} for key, card in cards.items()}
    kept = []
    for q in questions:
        term = q.get("term")
        options, targets = q.get("replacements") or [], q.get("candidates") or []
        if (q.get("status") != "open" or q.get("hold") or not term or len(options) != 1 or len(targets) != 1
                or q.get("question") != f"{term}：未确认的译名「{targets[0]}」"):
            kept.append(q)
            continue
        row = {field: q.get(field, "") for field in ("at", "source", "source_label", "work", "segment_id",
                                                     "ref_segment_id", "src", "reason")}
        row.update(id="mapped-" + q["id"], target_segment_id=q["segment_id"], kind="text", status="pending",
                   original_dst=q["dst"], suggested_dst=options[0], issue="name")
        key = implicit_rename(row, [k for k in cards if k[1:3] == (term, targets[0])])
        if not key:
            kept.append(q)
            continue
        card = cards[key]
        existing = indexed[key].get(row["segment_id"])
        if existing:
            if existing["original_dst"] != q["dst"] or existing["suggested_dst"] != options[0]:
                kept.append(q)
            continue
        row.update(term=term, term_to=targets[0], quotes=[key[3]])
        card["held"].append(row)
        indexed[key][row["segment_id"]] = row
        card["missing_evidence"] = f"{len(indexed[key])} 段相同改名，译名对应关系尚未确认。"
    return kept
