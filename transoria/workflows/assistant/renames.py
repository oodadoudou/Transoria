"""Keeps name corrections consistent across parallel review groups and resumed rounds."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

MAX_KNOWN = 40


def name_renames(entries: Iterable[Mapping[str, object]]) -> dict[tuple[str, str], str]:
    """(work, source name) -> corrected name, from pending and accepted name fixes."""

    known: dict[tuple[str, str], str] = {}
    for entry in sorted(entries, key=lambda row: row.get("status") != "accepted"):
        if entry.get("kind") != "text" or entry.get("status") not in {"pending", "accepted"} or entry.get("core_conflict"):
            continue
        term, term_to = str(entry.get("term") or ""), str(entry.get("term_to") or "")
        if term and term_to:
            known.setdefault((str(entry.get("work", "")), term), term_to)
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


def describe_renames(known: Mapping[tuple[str, str], str], work: str) -> list[str]:
    return [f"{term} → {new}" for (book, term), new in known.items() if work and book == work][:MAX_KNOWN]


__all__ = ["describe_renames", "name_conflict", "name_renames"]
