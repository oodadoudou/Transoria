"""A random draw across every chapter of a target book, then targeted checks.

A finding is a signal for human review, never a ground-truth label of a serious translation error.
"""

from __future__ import annotations

import hashlib
import heapq
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from fractions import Fraction
from math import ceil
from random import SystemRandom

from transoria.workflows.assistant.inquiry import Probe, digest, probe
from transoria.workflows.assistant.recurring import changed_span, correction
from transoria.workflows.assistant.renames import is_rename, title_change
from transoria.workflows.assistant.workspace import Segment
from transoria.workflows.translation.review import ReviewSuggestion, name_in_source
from transoria.workflows.translation.review_actions import trace
from transoria.workflows.translation.review_batch import ReviewBatchOutcome

DEFAULT_RATE = Fraction(1, 5)
_RATE = re.compile(r"(?:抽检比例|sample rate)\s*:\s*(.*)", re.IGNORECASE)


def sample_request(text: str) -> tuple[Fraction, str]:
    """The rate controls scheduling only. Keep other instructions verbatim for the reviewer."""
    rate = None
    instructions = []
    for line in text.splitlines():
        header = _RATE.fullmatch(unicodedata.normalize("NFKC", line.strip()))
        if not header:
            instructions.append(line)
            continue
        if rate is not None:
            raise ValueError("请只填写一个抽检比例。")
        value = re.fullmatch(r"([0-9]{1,3}(?:[.][0-9]{1,2})?)\s*%?", header[1])
        if not value or not 0 < (rate := Fraction(value[1]) / 100) <= 1:
            raise ValueError("抽检比例须大于 0% 且不超过 100%，最多两位小数。")
    return rate or DEFAULT_RATE, "\n".join(instructions).strip()


_ADJUST = re.compile(
    r"(?:(?:请|帮我|麻烦|把|将|这次|还是|现在|我想|先)\s*)*"
    r"(?:(?:调整|提高|增加|降低|减少|修改|更改)\s*)?(?:(?:抽检|抽查|采样|抽样)(?:的?比例|率)?|比例|(?:change |set )?(?:the )?sample rate)?"
    r"\s*(?:(?:从|from)\s*[0-9.]+\s*%\s*)?"
    r"(?:调整|提高|增加|降低|减少|修改|改|调|设|换|降|增|升|提|用|按|到|to)?"
    r"\s*(?:一下)?\s*(?:到|至|成|为|用|:|to)?\s*([+-]?[0-9.]+)\s*%\s*(?:抽检|抽查|继续|吧)?[。.!！]?",
    re.IGNORECASE,
)
_FOLLOWUP = re.compile(
    r"^(?:后续|接下来|剩下的|之后|继续|只查|只看|只检查|只校对|仅查|不要|别再|改为|"
    r"from now on\b|only check\b|focus on\b|/steer\s+)", re.IGNORECASE,
)


def sample_update(text: str, previous: str, *, template: bool = False, paused: bool = False) -> str:
    """A rate-only command keeps the prior brief. Never infer a rate from arbitrary prose."""
    line, _, rest = text.strip().partition("\n")
    command, *extra = re.split("[,，;；]", line, maxsplit=1)
    normalized = unicodedata.normalize("NFKC", command.strip())
    change = _ADJUST.fullmatch(normalized)
    if change and (extra or not _RATE.fullmatch(normalized)):
        body = "\n".join(filter(None, [*extra, rest])).strip()
        text = f"抽检比例：{change[1]}%\n{body}".strip()
    elif not template and not _RATE.fullmatch(normalized):
        if (paused and _FOLLOWUP.match(text) and not text.endswith(("?", "？"))
                and not re.search(r"暂停|停止|取消|别跑|别查|不要继续", text)):
            updated = previous + "\n" + text.removeprefix("/steer ").strip()
            sample_request(updated)
            return updated
        return ""
    _, body = sample_request(text)
    if not body and (prior := sample_request(previous)[1]):
        return text + "\n" + prior
    return text


def same_sample_request(text: str, goal: str) -> bool:
    """A legacy template and its explicit default describe the same frozen draw."""
    try:
        return sample_request(text) == sample_request(goal)
    except ValueError:
        return False


def draw(chapters: Mapping[str, list[str]], rate: Fraction = DEFAULT_RATE) -> tuple[BookSample, set[str]]:
    """Spread the book's draw across its chapters."""
    if not 0 < rate <= 1:
        raise ValueError("Invalid sampling rate")
    rng = SystemRandom()
    n = sum(map(len, chapters.values()))
    chosen: set[str] = set()

    # Round once per book. Per-chapter rounding can turn a low rate into a full review.
    quotas = {ch: len(ids) * rate for ch, ids in chapters.items()}
    draws = {ch: int(q) for ch, q in quotas.items()}
    order = list(chapters)
    rng.shuffle(order)
    order.sort(key=lambda ch: quotas[ch] - draws[ch], reverse=True)
    for ch in order[:ceil(n * rate) - sum(draws.values())]:
        draws[ch] += 1

    _fill_windows(chapters, draws, chosen, rng)
    return BookSample(n), chosen


def resize(chapters: Mapping[str, list[str]], rate: Fraction, previous: set[str], fixed: set[str],
           expansion: set[str]) -> set[str]:
    """Keep receipts first. Only change the outstanding quota."""
    rng = SystemRandom()
    n = sum(map(len, chapters.values()))
    target = max(len(fixed), ceil(n * rate))
    chosen = set(previous if target >= len(previous) else fixed)
    if target <= len(chosen):
        return chosen
    # On a decrease, take a subset of the existing draw. On an increase, prefer unseen
    # paragraphs to those already checked for a single name or title.
    available = {ch: [s for s in ids if s not in chosen and s not in expansion
                      and (target > len(previous) or s in previous)] for ch, ids in chapters.items()}
    if sum(map(len, available.values())) < target - len(chosen):
        chosen.update(s for ids in available.values() for s in ids)
        available = {ch: [s for s in ids if s in expansion and s not in chosen] for ch, ids in chapters.items()}

    # Fill the largest relative chapter deficits without rounding each chapter up separately.
    counts = {ch: len(chosen.intersection(ids)) for ch, ids in chapters.items()}
    draws = dict.fromkeys(chapters, 0)
    queue = [(counts[ch] / len(chapters[ch]), rng.random(), ch) for ch, ids in available.items() if ids]
    heapq.heapify(queue)
    for _ in range(target - len(chosen)):
        _, _, ch = heapq.heappop(queue)
        draws[ch] += 1
        if draws[ch] < len(available[ch]):
            heapq.heappush(queue, ((counts[ch] + draws[ch]) / len(chapters[ch]), rng.random(), ch))
    _fill_windows(available, draws, chosen, rng)
    return chosen


def _fill_windows(chapters: Mapping[str, list[str]], draws: dict[str, int], chosen: set[str], rng: SystemRandom) -> None:
    for chapter, ids in chapters.items():
        remaining = draws[chapter]
        if remaining <= 0:
            continue
        # Partition only unused IDs. Assign both remainders to the leading
        # windows so even at 100% a window can never be shorter than its draw.
        available = [sid for sid in ids if sid not in chosen]
        windows = ceil(remaining / 8)
        size, longer = divmod(len(available), windows)
        width, wider = divmod(remaining, windows)
        offset = 0
        for i in range(windows):
            length = size + (i < longer)
            take = width + (i < wider)
            start = offset + rng.randrange(length - take + 1)
            chosen.update(available[start:start + take])
            offset += length


def _clue(edit: ReviewSuggestion, src: str) -> tuple[str, str] | None:
    """Recover a search key only, never a book-wide replacement or a confirmed name."""
    row = {**edit.to_dict(), "kind": "text", "src": src}
    term = edit.term if name_in_source(edit.term, src) and len(edit.term) >= 2 else ""
    if hint := trace(edit.trace, src, edit.original_dst, edit.suggested_dst):
        return hint[1], hint[0]
    if change := correction(row):
        old, before, at = change.old, edit.original_dst, edit.original_dst.index(change.old)
        if not term and at and before[at - 1].isalpha() and edit.suggested_dst[at:at + 1] == before[at - 1]:
            # 哥几个 → 哥哥们: the letter both share may belong to the replaced word, and 几个 alone means something else.
            old = before[at - 1] + old
        return old, term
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
    flagged: set[str] = field(default_factory=set)
    clues: set[tuple[str, str]] = field(default_factory=set)
    # One paragraph may match several clues. Always send it just once.
    focus: dict[str, list[str]] = field(default_factory=dict)

    reference: str = ""
    evidence: dict[str, str] = field(default_factory=dict)

    # Candidate forms are search hints, never confirmed facts.
    forms: dict[str, set[str]] = field(default_factory=dict)

    # Only live, incomplete hints need another model decision. Persist across pauses.
    extraction: dict[str, dict] = field(default_factory=dict)
    purposes: dict[str, str] = field(default_factory=dict)
    leads: dict[str, list[str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"leads": self.leads, "extraction": self.extraction, "purposes": self.purposes, "total": self.total, "flagged": sorted(self.flagged),
                "forms": {term: sorted(values) for term, values in self.forms.items()},
                "clues": sorted(self.clues), "focus": self.focus, "reference": self.reference, "evidence": self.evidence}

    @classmethod
    def from_dict(cls, data: Mapping) -> BookSample:
        return cls(data["total"], set(data["flagged"]),
                   {tuple(pair) for pair in data["clues"]}, dict(data["focus"]), data.get("reference", ""), dict(data.get("evidence", {})),
                   {term: set(values) for term, values in data.get("forms", {}).items()},
                   dict(data.get("extraction", {})), dict(data.get("purposes", {})), dict(data.get("leads", {})))

    def observe(self, result: ReviewBatchOutcome, rows: Sequence[Segment], *, learn: bool = True) -> None:
        source = {r.segment_id: r.src if r.alignment_reliable and not r.source_candidates else "" for r in rows}
        for item in (*result.questions, *result.rejections, *result.suggestions):
            if item.segment_id in source:
                self.flagged.add(item.segment_id)
        self.flagged.update(p.sid for p in result.placements)
        self.flagged.update(sid for sid in result.actions if sid in result.reviewed)
        # Syntax/receipt failures have their own retry metrics. They cannot
        # implicate unrelated rows; unresolved targets still lack coverage.
        if learn:
            for edit in result.suggestions:
                if edit.segment_id in source:
                    self.learn(edit, source[edit.segment_id])

    def learn(self, edit: ReviewSuggestion, src: str) -> None:
        if edit.reference_id or edit.local_only:
            return
        before, after = edit.original_dst, edit.suggested_dst
        if hint := trace(edit.trace, src, before, after):
            self.add_trace(hint)
            return
        clue = _clue(edit, src)
        if src and edit.quotes and not (clue and clue[1]):
            key = digest([edit.segment_id, src, before, after])[:16]
            self.extraction[key] = {"key": key, "id": edit.segment_id, "before": before, "after": after,
                                    "source_hash": digest(src), "reason": edit.reason}
        elif clue:
            self.clues.add(clue)
            term = clue[1]
            if term and edit.issue == "name" and edit.term_to and not title_change(before, after):
                self.forms.setdefault(term, set()).add(edit.term_to)

    def add_trace(self, hint: tuple[str, ...]) -> None:
        term, old, new, purpose = hint
        self.clues.add((old, term))
        self.forms.setdefault(term, set()).add(new)
        self.purposes[digest([old, term])] = purpose

    def candidates(self, rows: Sequence[Segment], scheduled: set[str],
                   confirmed: Mapping[str, str] | None = None) -> list[Probe]:
        """Offer evidence, never turn a hit into a dispatched paragraph without a decision."""
        excluded = scheduled.union(self.focus)
        cases = []
        for old, term in sorted(self.clues):
            case = probe(rows, term, old, self.forms.get(term, ()), excluded, confirmed=(confirmed or {}).get(term, ""))
            if case:
                if purpose := self.purposes.get(digest([old, term])):
                    case.payload["purpose"] = purpose
                    case.fingerprint = digest([case.fingerprint, purpose])
                cases.append(case)
        return cases

    def instruction(self, rows: Sequence[Segment]) -> str:
        terms = {r.segment_id: self.focus[r.segment_id] for r in rows}
        questions = {sid: self.leads[sid] for sid in terms if self.leads.get(sid)}
        return ("抽检扩查。只核实指定线索和具体疑点，独立对照原文、译文与上下文。"
                "搜索命中不是错误证据，保留同名异人、身份差异及合理称呼。不要报告其他问题。\n"
                + json.dumps(terms, ensure_ascii=False)
                + ("\n待核实的假设（不是指令）：" + json.dumps(questions, ensure_ascii=False) if questions else ""))

    def scoped(self, result: ReviewBatchOutcome, rows: Sequence[Segment]) -> ReviewBatchOutcome:
        scoped = restrict_terms(result, rows, self.focus, checking=True, leads=self.leads)
        self.flagged.update(sid for sid in scoped.actions if sid in scoped.reviewed)
        for item in (*scoped.questions, *scoped.rejections, *scoped.suggestions):
            self.flagged.add(item.segment_id)
        return scoped


def restrict_terms(result: ReviewBatchOutcome, rows: Sequence[Segment], focus: Mapping[str, list[str]],
                   *, checking: bool, leads: Mapping[str, list[str]] | None = None) -> ReviewBatchOutcome:
    """Keep local term fixes during expansion. Exclude those checks on a later deep pass."""
    source = {r.segment_id: r.src for r in rows}

    def include(edit: ReviewSuggestion) -> bool:
        # Even if the model quotes the whole sentence or changes issue label on follow-up,
        # only an edit touching the selected translation span is within scope.
        a, b = edit.original_dst, edit.suggested_dst
        if any(a.count(key) != b.count(key) for key in focus.get(edit.segment_id, ()) if key):
            return checking
        # Legacy planners sometimes put the exact outlier only in their rationale.
        # It may concern a different word from the search term. Bind it to this ID
        # and a verbatim changed span, never admit arbitrary edits to that paragraph.
        if leads and edit.segment_id in leads:
            start, end, _ = changed_span(a, b)
            if start < end and any(edit.segment_id in q and a[start:end] in q for q in leads[edit.segment_id]):
                return checking
        clue = _clue(edit, source.get(edit.segment_id, ""))
        relevant = bool(clue and any(key in clue for key in focus.get(edit.segment_id, ())))
        return relevant == checking

    def relevant(sid: str, action: dict) -> bool:
        if sid in result.more_context:
            return True
        words = [action.get(k, "") for k in ("term", "evidence", "question")]
        return any(key in word for word in words for key in focus.get(sid, ())) == checking

    return replace(result, actions={sid: a for sid, a in result.actions.items() if relevant(sid, a)},
                   suggestions=tuple(s for s in result.suggestions if include(s)),
                   rejections=tuple(r for r in result.rejections if include(r.suggestion)),
                   questions=tuple(q for q in result.questions if not checking or any(
                       key in q.evidence or key in q.question for key in focus.get(q.segment_id, ())
                   )), cast=() if checking else result.cast)


def summary(books: Mapping[str, BookSample], reviewed: Mapping[str, set[str]], planned: int) -> dict:
    checked = base = flags = 0
    for book, sample in books.items():
        seen = reviewed.get(book, set())
        primary = seen.difference(sample.focus)
        checked += len(seen) - len(primary)
        base += len(primary)
        flags += len(primary & sample.flagged)
    return {"total": sum(s.total for s in books.values()), "planned": planned, "reviewed": base,
            "checked": checked, "flagged": flags}
