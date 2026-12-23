from __future__ import annotations

import re
from difflib import SequenceMatcher


_NO_SPACES = r"[\u3000-\u30ff\u3400-\u9fff\uff00-\uffef]"
_BREAK = re.compile(r"\s*\n\s*")
_BREAK_WITHOUT_SPACE = re.compile(rf"(?<={_NO_SPACES})\s*\n\s*|\s*\n\s*(?={_NO_SPACES})")
_SPLIT_WORD = re.compile(r"(?<=[A-Za-z]{2})-\n(?=[A-Za-z]{2})")
# A line of its own for a mark that belongs to the line before or after it.
_LOOSE_END = re.compile(r"\n(?=[…⋯.。，、,！？!?—～~）」』】》〉”’)\]]+(?:\n|$))")
_CUT_WORD = re.compile(r"(?<=[A-Za-z])\n(?=[A-Za-z])")
_STILL_THE_SAME = 0.5
_LOOSE_START = re.compile(r"((?:^|\n)[（「『【《〈“‘(\[]+)\n")


def on_one_line(text: str) -> str:
    return _BREAK.sub(" ", _BREAK_WITHOUT_SPACE.sub("", _SPLIT_WORD.sub("", text))).strip()


def tidy(text: str) -> str:
    """No empty lines, no lines of only a mark, and one space at most between words."""
    lines = "\n".join(line for part in text.splitlines() if (line := " ".join(part.split())))
    return _LOOSE_START.sub(r"\1", _LOOSE_END.sub("", lines))


def swapped(text: str, old: str, new: str) -> str:
    """Every `old` replaced, also where a line ends inside it."""
    signs = ("[ \n]" if sign == " " else re.escape(sign) for sign in old)
    return re.sub("\n?".join(signs), lambda _: new, text)


def broken_like(text: str, earlier: str) -> str:
    """A text of one line, broken where its earlier wording was; empty if it is a different text."""
    if "\n" in text or "\n" not in earlier:
        return text if "\n" in text else ""
    before = on_one_line(earlier)
    same = SequenceMatcher(None, before, text, autojunk=False)
    if same.ratio() < _STILL_THE_SAME:
        return ""
    ends = [_moved(len(before) - len(on_one_line(earlier[found.end() :])), same) for found in _BREAK.finditer(earlier)]
    broken = "\n".join(text[start:end] for start, end in zip([0, *ends], [*ends, len(text)], strict=True))
    return tidy(_CUT_WORD.sub("-\n", broken))


def _moved(place: int, same: SequenceMatcher[str]) -> int:
    """Where a place in the earlier wording is now."""
    for _, start, end, new_start, new_end in same.get_opcodes():
        if place <= end:
            return min(new_start + place - start, new_end) if place < end else new_end
    return place
