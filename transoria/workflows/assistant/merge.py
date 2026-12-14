"""Where an edit really changes a paragraph: the one rule display, saving, applying and scoring all share."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from difflib import SequenceMatcher
from typing import NamedTuple

Hunk = tuple[int, int, str]
Spans = list[tuple[int, int]] | None


class Edit(NamedTuple):
    """An edit with the fragments its suggestion quoted as the text it rewrites."""

    after: str
    quotes: tuple[str, ...] = ()


def quoted(entry: Mapping[str, object], after: str | None = None) -> Edit:
    raw = entry.get("quotes")
    quotes = tuple(str(item) for item in raw) if isinstance(raw, (list, tuple)) else ()
    return Edit(str(entry["suggested_dst"]) if after is None else after, quotes)


def hunks(before: str, after: str) -> tuple[Hunk, ...]:
    """Each place ``after`` rewrites, as (start, end, replacement) in ``before``.

    An insertion or deletion inside a run of equal characters is placed at its leftmost spot, so one change is
    found at one place whatever else the edit changed.
    """
    head = 0
    while head < min(len(before), len(after)) and before[head] == after[head]:
        head += 1
    tail = 0
    while tail < min(len(before), len(after)) - head and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    old, new = before[head:len(before) - tail], after[head:len(after) - tail]
    found: list[Hunk] = []
    floor = 0
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        start, end, text = head + i1, head + i2, new[j1:j2]
        if start == end:
            while start > floor and before[start - 1] == text[-1]:
                start, text = start - 1, text[-1] + text[:-1]
            end = start
        elif not text:
            while start > floor and before[start - 1] == before[end - 1]:
                start, end = start - 1, end - 1
        found.append((start, end, text))
        floor = end
    return tuple(found)


def clash(mine: Sequence[Hunk], theirs: Sequence[Hunk]) -> bool:
    """Whether two edits rewrite one place differently; the same rewrite of the same place is no clash."""
    return any(a != b and (a[0] == b[0] or (a[0] < b[1] and b[0] < a[1])) for a in mine for b in theirs)


def _places(before: str, found: Sequence[Hunk], quotes: Sequence[str]) -> dict[Hunk, Spans]:
    """Per change, the quoted stretches holding it; a change no quote holds may be anywhere, and without quotes nothing is known."""
    if not quotes:
        return dict.fromkeys(found)
    spans = []
    for quote in dict.fromkeys(item for item in quotes if item):
        at = before.find(quote)
        while at >= 0:
            spans.append((at, at + len(quote)))
            at = before.find(quote, at + 1)
    return {hunk: [span for span in spans if span[0] <= hunk[0] and hunk[1] <= span[1]] or [(0, len(before))]
            for hunk in found}


def near(before: str, mine: Mapping[Hunk, Spans], theirs: Mapping[Hunk, Spans]) -> bool:
    """Whether two edits change places that may be one word, which applying both would garble.

    Neither the characters nor the distance tell where a word ends: 愤怒→愤慨 and 愤怒→恼怒 touch like 她→他 beside
    挥手→招手, and 亚历山大→阿历山大 and →亚历山德 are as far apart as a pronoun and the names around it. So changes
    less than two characters apart, or inside one Latin word, count as one word, and so do changes every quoted
    stretch around them holds both of.
    """
    for a, a_at in mine.items():
        for b, b_at in theirs.items():
            if a == b:
                continue
            low, high = min(a[0], b[0]), max(a[1], b[1])
            gap = before[min(a[1], b[1]):max(a[0], b[0])]
            if len(gap) < 2 or gap.isascii() and gap.isalnum():
                return True
            known = [at for at in (a_at, b_at) if at is not None]
            # One suggestion can quote just a changed character while another quotes the
            # entire name. Treat a quote bounded by the two changes as one possible word,
            # without letting a sentence-wide quote swallow a separate change elsewhere.
            if (len(mine) == len(theirs) == 1 and before[low:high].isalnum()
                    and any((low, high) in at for at in known)):
                return True
            if known and all(any(start <= low and high <= end for start, end in at) for at in known):
                return True
    return False


def rivals(before: str, one: str, other: str) -> bool:
    """Two versions of one place: only one of them can be taken."""
    return clash(hunks(before, one), hunks(before, other))


def merge(before: str, edits: Iterable[str | Edit]) -> str | None:
    """Every edit of ``before`` applied together, or None when two of them may change one place or one word."""
    chosen: set[Hunk] = set()
    previous: list[dict[Hunk, Spans]] = []
    for edit in edits:
        after, quotes = (edit, ()) if isinstance(edit, str) else edit
        found = _places(before, hunks(before, after), quotes)
        # Compare whole suggestions, not the running union. A subset adds no new wording,
        # but its quotes still matter when checking a third suggestion.
        for other in previous:
            if found.keys() <= other.keys() or other.keys() <= found.keys():
                continue
            if clash(list(found), list(other)) or near(before, found, other):
                return None
        previous.append(found)
        chosen.update(found)
    text = before
    for start, end, replacement in sorted(chosen, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def marks(before: str, after: str, *, results: bool = False) -> frozenset[tuple[str, str, str, str, int, int]]:
    """What an edit does, told by the character on each side of every change and which such spot it is.

    The spot is counted from both ends, so it is never taken for another one when a spot like it comes or goes.

    Other edits leave those characters alone, so the same change is recognised after the rest of the
    paragraph moved. With ``results`` the replaced text is left out: what the place would read, whatever it reads now.
    """
    found = set()
    for start, end, text in hunks(before, after):
        left, right = before[max(0, start - 1):start], before[end:end + 1]
        spot = left + before[start:end] + right
        found.add((left, "" if results else before[start:end], text, right,
                   before[:start - len(left)].count(spot), before[end + len(right):].count(spot)))
    return frozenset(found)
