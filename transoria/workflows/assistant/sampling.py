"""One fixed random audit per target book, chapter coverage, then targeted checks.

Only the original random draw enters the risk calculation. A finding is a signal
for human review, never a ground-truth label of a serious translation error.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from math import ceil, comb
from random import SystemRandom

from transoria.workflows.assistant.recurring import correction
from transoria.workflows.assistant.renames import is_rename, title_change
from transoria.workflows.assistant.sample_index import SampleIndex, paired
from transoria.workflows.assistant.workspace import Segment
from transoria.workflows.translation.review import ReviewSuggestion, name_in_source
from transoria.workflows.translation.review_batch import ReviewBatchOutcome


def draw(chapters: Mapping[str, list[str]]) -> tuple[BookSample, set[str]]:
    """Freeze a simple random sample before adding nearby passages from every chapter."""
    rng = SystemRandom()
    population = [sid for ids in chapters.values() for sid in ids]
    n = len(population)
    count = min(60, ceil(n / 5), max(14, ceil(n / 20)))
    audit = set(rng.sample(population, count))
    chosen = audit.copy()
    for ids in chapters.values():
        # Spread short, continuous dialogue windows across long chapters.
        remaining = ceil(len(ids) / 5) - len(chosen.intersection(ids))
        if remaining <= 0:
            continue
        windows = ceil(remaining / 8)
        for i in range(windows):
            part = ids[i * len(ids) // windows:(i + 1) * len(ids) // windows]
            width = (i + 1) * remaining // windows - i * remaining // windows
            start = rng.randrange(len(part) - width + 1)
            chosen.update(part[start:start + width])
        deficit = ceil(len(ids) / 5) - len(chosen.intersection(ids))
        if deficit:
            chosen.update(rng.sample([sid for sid in ids if sid not in chosen], deficit))
    return BookSample(n, audit), chosen


def supports_target(total: int, n: int, flagged: int, books: int = 1) -> bool:
    """One-sided exact finite-population test, assuming a fixed detectable signal per passage.

    Under >20% flagged, the chance of observing at most this many flags is
    greatest at the smallest violating population. Control family error across books.
    """
    if not 0 <= flagged <= n <= total or not n:
        return False
    bad = total // 5 + 1
    tail = sum(comb(bad, k) * comb(total - bad, n - k) for k in range(flagged + 1))
    return 20 * books * tail <= comb(total, n)


def _clue(edit: ReviewSuggestion, src: str) -> tuple[str, str] | None:
    """Recover a search key only, never a book-wide replacement or a confirmed name."""
    row = {**edit.to_dict(), "kind": "text", "src": src}
    term = edit.term if name_in_source(edit.term, src) and len(edit.term) >= 2 else ""
    if change := correction(row):
        return change.old, term
    if not is_rename(row):
        return None
    # Anchor both ends on the entire proposed name. A shared surname can otherwise
    # make a diff report just one character, especially when lengths differ.
    before, after, new = edit.original_dst, edit.suggested_dst, edit.term_to
    if after.count(new) != 1 or new in before:
        return None
    start = after.index(new)
    old = before[start:start + len(before) - len(after) + len(new)]
    if (2 <= len(old) <= 24 and old.isalpha() and before.count(old) == 1
            and before.replace(old, new) == after and (term or not src and edit.term == old)):
        return old, term
    return None


def evidence_key(row: Segment) -> str:
    evidence = [row.src, row.alignment_reliable, row.ref_segment_id, row.source_candidates]
    return hashlib.sha256(json.dumps(evidence, ensure_ascii=False).encode()).hexdigest()[:24]


@dataclass
class BookSample:
    total: int
    audit: set[str]
    flagged: set[str] = field(default_factory=set)
    clues: set[tuple[str, str]] = field(default_factory=set)
    # One paragraph may match several clues. Always send it just once.
    focus: dict[str, list[str]] = field(default_factory=dict)

    reference: str = ""
    evidence: dict[str, str] = field(default_factory=dict)

    # Candidate forms are search hints, never confirmed facts.
    forms: dict[str, set[str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"total": self.total, "audit": sorted(self.audit), "flagged": sorted(self.flagged),
                "forms": {term: sorted(values) for term, values in self.forms.items()},
                "clues": sorted(self.clues), "focus": self.focus, "reference": self.reference, "evidence": self.evidence}

    @classmethod
    def from_dict(cls, data: Mapping) -> BookSample:
        return cls(data["total"], set(data["audit"]), set(data["flagged"]),
                   {tuple(pair) for pair in data["clues"]}, dict(data["focus"]), data.get("reference", ""), dict(data.get("evidence", {})),
                   {term: set(values) for term, values in data.get("forms", {}).items()})

    def observe(self, result: ReviewBatchOutcome, rows: Sequence[Segment], *, learn: bool = True) -> None:
        source = {r.segment_id: r.src if r.alignment_reliable and not r.source_candidates else "" for r in rows}
        for item in (*result.questions, *result.rejections, *result.suggestions):
            if item.segment_id in source:
                self.flagged.add(item.segment_id)
        self.flagged.update(p.sid for p in result.placements)
        # Syntax/receipt failures have their own retry metrics. They cannot
        # implicate unrelated audit rows; unresolved targets still lack coverage.
        if learn:
            for edit in result.suggestions:
                if edit.segment_id in source:
                    self.learn(edit, source[edit.segment_id])

    def learn(self, edit: ReviewSuggestion, src: str) -> None:
        if edit.reference_id or not (clue := _clue(edit, src)):
            return
        self.clues.add(clue)
        term = clue[1]
        if term and edit.issue == "name" and edit.term_to and not title_change(edit.original_dst, edit.suggested_dst):
            self.forms.setdefault(term, set()).add(edit.term_to)

    def expand(self, rows: Sequence[Segment], scheduled: set[str],
               confirmed: Mapping[str, str] | None = None) -> list[str]:
        if not self.clues:
            return []
        index = SampleIndex(rows)
        expected = {}
        for term, forms in self.forms.items():
            expected[term] = (confirmed or {}).get(term) or index.common(term, forms)
        # A wrong actor can be a valid frequent name in other scenes.
        # Only narrow the old-spelling side when the pairing itself disproves it.
        old_forms: dict[str, set[str]] = {}
        for old, term in self.clues:
            old_forms.setdefault(old, set()).add(term)
        unrelated = {
            old for old, sources in old_forms.items()
            if all(expected.get(t) for t in sources) and index.count(old) >= 8
            and sum(old in r.dst for t in sources for r in index.sources(t)) * 10 < index.count(old)
        }
        terms = {term for _, term in self.clues if term}
        self.clues.clear()
        hits: dict[str, set[str]] = {}
        consistent: dict[str, list[str]] = {}
        for row in rows:
            sid = row.segment_id
            if sid in scheduled or sid in self.focus:
                continue
            keys = set()
            for old, sources in old_forms.items():
                if old not in row.dst:
                    continue
                if paired(row):
                    if old in unrelated and not any(t in row.src for t in sources):
                        continue
                    # A shorter old spelling may be contained in the correct full name.
                    if all((form := expected.get(t)) and t in row.src and old in form
                           and old not in row.dst.replace(form, "") for t in sources):
                        continue
                keys.add(old)
            if paired(row):
                for term in terms:
                    if term not in row.src:
                        continue
                    form = expected.get(term)
                    if form and row.src.count(term) == row.dst.count(form):
                        consistent.setdefault(term, []).append(sid)
                    else:
                        keys.add(term)
            if keys:
                hits[sid] = keys
        # Audit a stable 1% of apparently matching names (up to eight per
        # name). These are targeted checks and never enlarge the random draw.
        for term, ids in consistent.items():
            pool = [sid for sid in ids if sid not in hits]
            pool.sort(key=lambda sid: hashlib.sha256(f"{term}/{sid}".encode()).digest())
            for sid in pool[:min(8, ceil(len(ids) / 100))]:
                hits[sid] = {term}
        selected = [r.segment_id for r in rows if r.segment_id in hits]
        self.focus.update({sid: sorted(hits[sid]) for sid in selected})
        return selected

    def instruction(self, rows: Sequence[Segment]) -> str:
        terms = {r.segment_id: self.focus[r.segment_id] for r in rows}
        return ("抽检扩查。仅核对下列词对应的人名、译名或称谓，逐处看原文和上下文。"
                "搜索命中不是错误证据，保留同名异人、身份差异及合理称呼。不要报告其他问题。\n"
                + json.dumps(terms, ensure_ascii=False))

    def scoped(self, result: ReviewBatchOutcome, rows: Sequence[Segment]) -> ReviewBatchOutcome:
        scoped = restrict_terms(result, rows, self.focus, checking=True)
        for item in (*scoped.questions, *scoped.rejections, *scoped.suggestions):
            self.flagged.add(item.segment_id)
        return scoped


def restrict_terms(result: ReviewBatchOutcome, rows: Sequence[Segment], focus: Mapping[str, list[str]],
                   *, checking: bool) -> ReviewBatchOutcome:
    """Keep local term fixes during expansion. Exclude those checks on a later deep pass."""
    source = {r.segment_id: r.src for r in rows}

    def include(edit: ReviewSuggestion) -> bool:
        clue = _clue(edit, source.get(edit.segment_id, ""))
        relevant = bool(clue and any(key in clue for key in focus.get(edit.segment_id, ())))
        return relevant == checking

    return replace(result, suggestions=tuple(s for s in result.suggestions if include(s)),
                   rejections=tuple(r for r in result.rejections if include(r.suggestion)),
                   questions=tuple(q for q in result.questions if not checking or any(
                       key in q.evidence or key in q.question for key in focus.get(q.segment_id, ())
                   )), cast=() if checking else result.cast)


def summary(books: Mapping[str, BookSample], reviewed: Mapping[str, set[str]], planned: int, status: str) -> dict:
    checked = base = flags = audit = signals = 0
    supported = bool(books)
    for book, sample in books.items():
        seen = reviewed.get(book, set())
        extra = seen.intersection(sample.focus)
        primary = seen - extra
        checked += len(extra)
        base += len(primary)
        flags += len(primary & sample.flagged)
        audit += len(sample.audit & primary)
        hits = len(sample.audit & sample.flagged)
        signals += hits
        if (not sample.audit <= primary or len(primary & sample.flagged) * 5 > len(primary)
                or len(seen & sample.flagged) * 5 > sample.total
                or not supports_target(sample.total, len(sample.audit), hits, len(books))):
            supported = False
    total = sum(s.total for s in books.values())
    if status != "completed" or base != planned or checked != sum(len(s.focus) for s in books.values()):
        verdict = "incomplete"
    else:
        verdict = "supported" if supported else "insufficient"
    return {"total": total, "planned": planned, "reviewed": base, "checked": checked,
            "flagged": flags, "audit": audit, "signals": signals, "verdict": verdict}
