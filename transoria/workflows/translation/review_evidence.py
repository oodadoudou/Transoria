"""Local evidence for high-risk changes. Never learn character facts from proposed edits."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from difflib import SequenceMatcher
from os.path import commonprefix


@dataclass(frozen=True)
class CharacterFact:
    name: str
    pronoun: str
    evidence: str


# Only direct identifications. Proximity to a gendered noun is not an identification.
_IDENTIFICATION = re.compile(
    r"(?<![가-힣])([가-힣]{2,5}?)(?:이?라는|이?란) (남자|여자)(?=[은는이가을를의에와도였]|[^가-힣]|$)"
)
_KOREAN_PRONOUN = re.compile(r"(?<![가-힣])(?:그녀(?:는|가|를|의|에게|도|와)?|그(?:는|가|를|의|에게|도|와))(?![가-힣])")
_ZH_PRONOUN = re.compile("[他她它祂]")
_SUBJECT = re.compile(r"(?<![가-힣])([가-힣]{2,5})[이가은는](?![가-힣])")


def confirmed_facts(rows: Iterable[dict[str, str]]) -> tuple[CharacterFact, ...]:
    # Only explicit, user-confirmed attributes. Never derive gender from a relationship's other party.
    tags = {"男": "他", "男性": "他", "男主": "他", "男主角": "他", "남자": "他", "male": "他",
            "女": "她", "女性": "她", "女主": "她", "女主角": "她", "여자": "她", "female": "她"}
    return tuple(CharacterFact(name, tags[row["relation"].lower()], row["relation"])
                 for row in rows if row["kind"] == "person" and row["relation"].lower() in tags
                 for name in (row["name"], row["translation"]) if name)


def source_facts(lines: Iterable[str]) -> tuple[CharacterFact, ...]:
    facts = {}
    subjects = set()
    for line in lines:
        subjects.update(_SUBJECT.findall(line))
        for match in _IDENTIFICATION.finditer(line):
            name, word = match.groups()
            pronoun = "他" if word == "남자" else "她"
            facts.setdefault((name, pronoun), CharacterFact(name, pronoun, match.group()))
    # Require a separate subject mention. An isolated description can also be a common noun.
    return tuple(fact for fact in facts.values() if fact.name in subjects)


def pronoun_swaps(before: str, after: str) -> set[str]:
    """Compare actual edits, including repeated replacements and edits under other labels."""
    old, new = (_ZH_PRONOUN.findall(text) for text in (before, after))
    if not old or not new:
        return set()
    if len(old) == len(new):
        return {b for a, b in zip(old, new) if a != b}
    # A second insertion or removal must not disguise a substitution.
    if any(old.count(c) > new.count(c) for c in set(old)):
        return {c for c in new if new.count(c) > old.count(c)}
    return set()


def unsupported_gender(before: str, after: str, src: str, reason: str, facts: Sequence[CharacterFact]) -> bool:
    wanted = pronoun_swaps(before, after) & {"他", "她"}
    if not wanted:
        return False
    # A name must occur in this passage and be identified by the reviewer. Conflicts require a human.
    known = {fact.pronoun for fact in facts if fact.name in reason and (
        re.search(r"(?<![가-힣])" + re.escape(fact.name) + r"(?=[은는이가을를의에와도]|[^가-힣]|$)", src)
        or fact.name in before
    )}
    explicit = ["她" if p.startswith("그녀") else "他" for p in _KOREAN_PRONOUN.findall(src)]
    if known or explicit:
        if known.union(explicit) != wanted or len(wanted) != 1:
            return True
        # A pronoun already accounted for cannot by itself identify a second person.
        return not known and _ZH_PRONOUN.findall(after).count(explicit[0]) > len(explicit)
    return bool(re.search("[가-힣]", src))


def removes_passage(before: str, after: str) -> bool:
    """Check the final text, so full-paragraph replies and padded fragments get the same protection."""
    if not after.strip():
        return True
    # Reordering a phrase often looks like a deletion and insertion. Count net loss as well.
    old, new = ("".join(c for c in text if c.isalnum()) for text in (before, after))
    loss = len(old) - len(new)
    if loss <= 0:
        return False
    if loss >= 4:
        # A copy must be adjacent, and the rest of the text must be unchanged.
        end = len(commonprefix([old, new]))
        if end >= loss and old[end - loss:end] == old[end:end + loss] and old[end + loss:] == new[end:]:
            return False
    for op, i, j, a, b in SequenceMatcher(None, before, after).get_opcodes():
        if op not in {"delete", "replace"} or any(c.isalnum() for c in after[a:b]):
            continue
        removed = before[i:j]
        size = sum(c.isalnum() for c in removed)
        if not size:
            continue
        if loss >= 8 and size >= 8:
            return True
        if size > loss:
            continue
        if (i == 0 or before[i - 1] in "。！？!?\n“「") and (
                j == len(before) or before[j] in "。！？!?\n”」" or removed[-1] in "。！？!?\n"):
            return True
    return False
