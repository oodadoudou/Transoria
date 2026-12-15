"""A rename repeated across paragraphs waits for one user decision instead of many separate reviews."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from difflib import SequenceMatcher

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
