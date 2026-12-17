"""Reconcile EPUB text slots without assigning emphasis by translation length."""

import re

_PAIRS = {"“": "”", "‘": "’", "「": "」", "『": "』", "《": "》", "〈": "〉", "【": "】"}
_MARKS = frozenset((*_PAIRS, *_PAIRS.values()))
_CJK_JOIN = re.compile(r"(?<=[一-鿿ぁ-ヿ])\n(?=[一-鿿ぁ-ヿ])")


def repair_boundaries(source: str, translated: str, slots: int) -> str:
    """Only join surplus breaks between CJK characters in a uniquely bounded plain run."""
    if slots < 2 or translated.count("\n") < slots or source.count("\n") + 1 != slots:
        return translated
    expected = source.split("\n")
    actual = translated.split("\n")
    if any(not part.strip() for part in (*expected, *actual)):
        return translated

    def anchor(part: str) -> str:
        if not _MARKS.intersection(part):
            return ""
        if len(part) > 2 and _PAIRS.get(part[0]) == part[-1] and not _MARKS.intersection(part[1:-1]):
            return part[0]
        return "?"

    pattern = [anchor(part) for part in expected]
    if "?" in pattern or not any(pattern):
        return translated
    result: list[str] = []
    pos = 0
    for i, mark in enumerate(pattern):
        if pos == len(actual):
            return translated
        if mark:
            if anchor(actual[pos]) != mark:
                return translated
            result.append(actual[pos])
            pos += 1
            continue
        # Two adjacent unmarked source slots leave the boundary unknowable.
        if i and not pattern[i - 1]:
            return translated
        start = pos
        while pos < len(actual) and not anchor(actual[pos]):
            pos += 1
        joined = _CJK_JOIN.sub("", "\n".join(actual[start:pos]))
        if not joined or "\n" in joined:
            return translated
        result.append(joined)
    return "\n".join(result) if pos == len(actual) else translated


def boundary_mismatch(source: str, translated: str, slots: int) -> bool:
    if slots < 2 or source == translated:
        return False
    parts = translated.split("\n")
    return len(parts) != slots or any(
        bool(a.strip()) != bool(b.strip()) for a, b in zip(source.split("\n"), parts)
    )
