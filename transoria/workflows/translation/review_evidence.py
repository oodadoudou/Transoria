"""Facts the user confirmed, and structural checks on an edit. What the text means is the reviewer's judgement."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from difflib import SequenceMatcher
from os.path import commonprefix


@dataclass(frozen=True)
class CharacterFact:
    # Every name the record gives this person, in either language.
    names: tuple[str, ...]
    pronoun: str
    evidence: str


_TITLES = {"先生": "他", "小姐": "她", "女士": "她", "夫人": "她"}
_TITLE = re.compile("|".join(_TITLES))
_ZH_PRONOUN = re.compile("[他她它祂]")


def confirmed_facts(rows: Iterable[dict[str, str]]) -> tuple[CharacterFact, ...]:
    # Only explicit, user-confirmed attributes. Never derive gender from a relationship's other party.
    tags = {"男": "他", "男性": "他", "男主": "他", "男主角": "他", "남자": "他", "male": "他",
            "女": "她", "女性": "她", "女主": "她", "女主角": "她", "여자": "她", "female": "她"}
    return tuple(CharacterFact(tuple(filter(None, (row["name"], row["translation"]))), tags[row["relation"].lower()], row["relation"])
                 for row in rows if row["kind"] == "person" and row["relation"].lower() in tags)


def contradicts(fact: CharacterFact, before: str, after: str, src: str, reason: str) -> bool:
    """Whether an edit gives a person the gender the user's own record rules out."""
    if any(gender != fact.pronoun and after.count(name + title) > before.count(name + title)
           for name in fact.names for title, gender in _TITLES.items()):
        return True
    old, new = ([_TITLES[title] for title in _TITLE.findall(text)] for text in (before, after))
    wanted = {b for a, b in zip(old, new) if a != b} if len(old) == len(new) else set()
    wanted |= pronoun_swaps(before, after) & {"他", "她"}
    return (bool(wanted) and fact.pronoun not in wanted and any(name in reason for name in fact.names)
            and any(name in src or name in before for name in fact.names))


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
