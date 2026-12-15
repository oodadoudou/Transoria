"""Locate a quoted correction without generating another version of it."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace

from transoria.workflows.translation.review import ReviewProposal

_WIDTH = str.maketrans("，！？：；（）", ",!?:;()")
_MAX_CHOICES = 12


def _visible(text: str) -> tuple[str, list[int]]:
    # No case folding, digit folding, quote removal, or matching across line breaks.
    positions = [i for i, c in enumerate(text) if c not in " \t\u3000"]
    return "".join(text[i] for i in positions).translate(_WIDTH), positions


@dataclass(frozen=True)
class Placement:
    proposal: ReviewProposal
    new: str
    reference: str
    spans: tuple[tuple[int, int], ...]

    @property
    def sid(self) -> str:
        return self.proposal.segment_id

    def choose(self, index: int) -> ReviewProposal:
        start, end = self.spans[index - 1]
        before = self.proposal.dst
        old = self.proposal.unplaced
        # Keep the actual punctuation/spacing on the unchanged edges of the quote.
        folded_old, folded_new = old.translate(_WIDTH), self.new.translate(_WIDTH)
        left = 0
        while left < min(len(old), len(self.new)) and folded_old[left] == folded_new[left]:
            left += 1
        right = 0
        while right < min(len(old), len(self.new)) - left and folded_old[-right - 1] == folded_new[-right - 1]:
            right += 1
        _, offsets = _visible(before[start:end])
        first = len(_visible(old[:left])[0])
        last = len(_visible(old[:len(old) - right])[0])
        a = start + offsets[first] if first < len(offsets) else end
        b = start + offsets[last - 1] + 1 if last > first else a
        text = before[:a] + self.new[left:len(self.new) - right] + before[b:]
        return replace(self.proposal, unplaced="", dst=text, quotes=(before[start:end],))

    def prompt_item(self) -> dict:
        text = self.proposal.dst
        return {"id": self.sid, "old": self.proposal.unplaced, "new": self.new, "reason": self.proposal.reason,
                "choices": [[i, text[max(0, a - 24):a], text[a:b], text[b:b + 24]]
                            for i, (a, b) in enumerate(self.spans, 1)]}


def locate(proposal: ReviewProposal, new: str, reference: str) -> Placement:
    old, text = proposal.unplaced, proposal.dst
    needle, _ = _visible(old)
    haystack, offsets = _visible(text)
    spans: list[tuple[int, int]] = []
    if (needle and any(c.isalpha() for c in needle) and old.strip() == old and proposal.reason
            and _safe_space(old) and _visible(new)[0] != needle):
        at = haystack.find(needle)
        while at != -1:
            a, b = offsets[at], offsets[at + len(needle) - 1] + 1
            # Ignore spacing only around punctuation or between CJK characters. Never join words or numbers.
            if len(spans) == _MAX_CHOICES or not _safe_space(text[a:b]):
                return Placement(proposal, new, reference, ())
            spans.append((a, b))
            at = haystack.find(needle, at + 1)
    return Placement(proposal, new, reference, tuple(spans))


def _safe_space(text: str) -> bool:
    def word(c: str) -> bool:
        return c.isalnum() and not "\u3400" <= c <= "\u9fff"
    previous = ""
    space = False
    for char in text:
        if char in " \t\u3000":
            space = True
        else:
            if space and word(previous) and word(char):
                return False
            previous, space = char, False
    return True


def choices(content: str, count: int) -> dict:
    def unique(pairs):
        record = dict(pairs)
        return record if len(record) == len(pairs) else {}

    try:
        values = json.loads(content, object_pairs_hook=unique)
    except ValueError:
        return {}
    if not isinstance(values, dict) or set(values) != {str(i + 1) for i in range(count)}:
        return {}
    return values
