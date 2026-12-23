"""Where an edit really changes a paragraph: the one rule display, saving, applying and scoring all share."""

from __future__ import annotations

import re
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
    less than two characters apart with no punctuation between, or inside one Latin word, count as one word, and so do changes every quoted
    stretch around them holds both of.
    """
    for a, a_at in mine.items():
        for b, b_at in theirs.items():
            if a == b:
                continue
            low, high = min(a[0], b[0]), max(a[1], b[1])
            gap = before[min(a[1], b[1]):max(a[0], b[0])]
            if not gap or gap.isalnum() and (len(gap) < 2 or gap.isascii()):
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
    return _written(before, chosen)


def spares(live: str, edit: str, earlier: str) -> bool:
    """Whether ``edit`` of ``live`` leaves alone every place where ``live`` differs from ``earlier``."""
    return merge(live, [earlier, edit]) is not None and not set(hunks(live, earlier)) & set(hunks(live, edit))


def _sentences(text: str) -> list[str]:
    return re.split(r"(?<=[。！？!?\n])", text)


def carry(before: str, edit: Edit, current: str) -> str:
    """``edit`` of ``before`` on the text the paragraph has now, whatever changed there: the edit's own wording wins.

    Other changes stay when they are in other places, or at least in other sentences.
    """
    # Two edits that each delete a different part would leave nothing between them.
    return _carry(before, edit, current) or edit.after


def _carry(before: str, edit: Edit, current: str) -> str:
    if current == before:
        return edit.after
    if (merged := merge(before, [current, edit])) is not None:
        return merged
    mine, theirs = hunks(before, edit.after), hunks(before, current)
    spans = [at for held in _places(before, mine, edit.quotes).values() for at in held or [(0, len(before))]]
    if not clash(mine, theirs) and not any(a[0] < end and start < a[1] for a in theirs for start, end in spans):
        return _written(before, {*mine, *theirs})
    old, new, live = (_sentences(text) for text in (before, edit.after, current))
    wanted, kept = _rewrites(old, new), _rewrites(old, live)
    chosen = [*wanted, *(item for item in kept if item not in wanted and not any(_overlap(item, other) for other in wanted))]
    for start, end, lines in sorted(chosen, key=lambda item: item[:2], reverse=True):
        old[start:end] = lines
    return "".join(old)


def _overlap(one: tuple[int, int, list[str]], other: tuple[int, int, list[str]]) -> bool:
    """A sentence added right before or after a rewritten one is a place of its own."""
    return one[0] < other[1] and other[0] < one[1] or one[:2] == other[:2]


def _rewrites(old: list[str], new: list[str]) -> list[tuple[int, int, list[str]]]:
    found = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        # Neighbouring sentences rewritten one for one are separate places.
        found += ([(i, i + 1, [text]) for i, text in enumerate(new[j1:j2], i1)] if i2 - i1 == j2 - j1
                  else [(i1, i2, new[j1:j2])])
    return found


def _written(before: str, chosen: Iterable[Hunk]) -> str:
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
