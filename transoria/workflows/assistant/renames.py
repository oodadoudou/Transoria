"""Keeps name corrections consistent across parallel review groups and resumed rounds."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from transoria.workflows.translation.review import name_in_source

# Forms of address depend on who is speaking, even when labelled as name fixes.
_TITLES = {"老师", "先生", "小姐", "女士", "夫人", "教授", "医生", "大夫", "师傅", "师父", "大人", "阁下", "前辈", "后辈"}


def title_change(before: str, after: str) -> tuple[str, str] | None:
    # All titles here have two characters. Match *one* changed occurrence,
    # including pairs sharing a character (师傅 → 师父).
    if len(before) != len(after) or before == after:
        return None
    diff = next(i for i, (left, right) in enumerate(zip(before, after)) if left != right)
    for start in range(max(0, diff - 1), diff + 1):
        old, new = before[start:start + 2], after[start:start + 2]
        if old in _TITLES and new in _TITLES and before[start + 2:] == after[start + 2:]:
            return old, new
    return None


_PRONOUNS = {"他", "她", "它", "祂", "他们", "她们", "它们", "祂们", "你", "您", "我", "咱"}


def is_rename(entry: Mapping[str, object]) -> bool:
    """A stated source word → translation mapping for a name, whatever issue label it carries.

    Titles and pronouns depend on context and punctuation or plain wording is ordinary editing,
    so none of those become book-wide name mappings."""
    term, new = str(entry.get("term") or ""), str(entry.get("term_to") or "")
    before, after = str(entry.get("original_dst") or ""), str(entry.get("suggested_dst") or "")
    if entry.get("kind", "text") != "text" or not (term and new) or entry.get("issue") in {"gender", "pronoun"}:
        return False
    if new in _PRONOUNS or term in _PRONOUNS or not any(char.isalpha() for char in new) or title_change(before, after):
        return False
    # Outside a name label, only a word cited from this paragraph's source claims a name mapping.
    return entry.get("issue") == "name" or name_in_source(term, str(entry.get("src") or ""))


def name_renames(entries: Iterable[Mapping[str, object]]) -> dict[tuple[str, str], str]:
    """(work, source name) -> corrected name, from pending and accepted name fixes."""

    known: dict[tuple[str, str], str] = {}
    for entry in sorted(entries, key=lambda row: row.get("status") != "accepted"):
        if (entry.get("kind") != "text" or entry.get("status") not in {"pending", "accepted"}
                or entry.get("core_conflict") or entry.get("alternative") or entry.get("stale") or "conflict_dst" in entry):
            continue
        if is_rename(entry):
            known.setdefault((str(entry.get("work", "")), str(entry["term"])), str(entry["term_to"]))
    return known


def name_conflict(
    term: str, term_to: str, suggested: str, work: str, known: dict[tuple[str, str], str]
) -> tuple[str, str] | None:
    """(settled form, ``suggested`` using it) when this fix names ``term`` differently; otherwise records it."""

    settled = known.setdefault((work, term), term_to)
    if settled == term_to:
        return None
    aligned = suggested.replace(term_to, settled, 1) if suggested.count(term_to) == 1 else ""
    return settled, aligned


__all__ = ["name_conflict", "name_renames"]
