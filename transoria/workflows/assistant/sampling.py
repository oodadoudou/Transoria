"""One fixed random audit per target book, chapter coverage, then targeted checks.

Only the original random draw enters the risk calculation. A finding is a signal
for human review, never a ground-truth label of a serious translation error.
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
from math import ceil, comb
from random import SystemRandom

from transoria.workflows.assistant.recurring import correction
from transoria.workflows.assistant.renames import is_rename, title_change
from transoria.workflows.assistant.sample_index import SampleIndex, paired
from transoria.workflows.assistant.workspace import Segment
from transoria.workflows.translation.review import ReviewSuggestion, name_in_source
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
    """Reserve a uniform audit, then spread the remaining book budget across chapters."""
    if not 0 < rate <= 1:
        raise ValueError("Invalid sampling rate")
    rng = SystemRandom()
    population = [sid for ids in chapters.values() for sid in ids]
    n = len(population)
    target = ceil(n * rate)
    count = min(60, target, max(14, ceil(n / 20)))
    audit = set(rng.sample(population, count))
    chosen = audit.copy()

    # Round once per book. Per-chapter rounding can turn a low rate into a full review.
    quotas = {ch: len(ids) * rate - len(audit.intersection(ids)) for ch, ids in chapters.items()}
    draws = {ch: max(0, int(q)) for ch, q in quotas.items()}
    delta = target - count - sum(draws.values())
    order = list(chapters)
    rng.shuffle(order)
    if delta > 0:
        order.sort(key=lambda ch: quotas[ch] - draws[ch], reverse=True)
        for ch in order[:delta]:
            draws[ch] += 1
    elif delta < 0:
        # The random audit can already exceed a chapter's share. Only remove extra draws.
        for _ in range(-delta):
            ch = min((k for k in order if draws[k]), key=lambda k: quotas[k] - draws[k])
            draws[ch] -= 1

    _fill_windows(chapters, draws, chosen, rng)
    return BookSample(n, audit), chosen


def resize(chapters: Mapping[str, list[str]], rate: Fraction, previous: set[str], fixed: set[str],
           audit: set[str], expansion: set[str]) -> set[str]:
    """Keep receipts first, then the original random audit. Only change the outstanding quota."""
    rng = SystemRandom()
    n = sum(map(len, chapters.values()))
    target = max(len(fixed), ceil(n * rate))
    chosen = set(previous if target >= len(previous) else fixed)
    if target <= len(chosen):
        return chosen
    # Keep the independent audit intact when possible. A partial audit can never support a verdict.
    remaining_audit = sorted(audit - chosen)
    chosen.update(rng.sample(remaining_audit, min(len(remaining_audit), target - len(chosen))))
    if target == len(chosen):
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
    audit: set[str]
    flagged: set[str] = field(default_factory=set)
    clues: set[tuple[str, str]] = field(default_factory=set)
    # One paragraph may match several clues. Always send it just once.
    focus: dict[str, list[str]] = field(default_factory=dict)

    reference: str = ""
    evidence: dict[str, str] = field(default_factory=dict)

    # Candidate forms are search hints, never confirmed facts.
    forms: dict[str, set[str]] = field(default_factory=dict)
    mixed_brief: bool = False

    def to_dict(self) -> dict:
        return {"total": self.total, "audit": sorted(self.audit), "flagged": sorted(self.flagged),
                "mixed_brief": self.mixed_brief,
                "forms": {term: sorted(values) for term, values in self.forms.items()},
                "clues": sorted(self.clues), "focus": self.focus, "reference": self.reference, "evidence": self.evidence}

    @classmethod
    def from_dict(cls, data: Mapping) -> BookSample:
        return cls(data["total"], set(data["audit"]), set(data["flagged"]),
                   {tuple(pair) for pair in data["clues"]}, dict(data["focus"]), data.get("reference", ""), dict(data.get("evidence", {})),
                   {term: set(values) for term, values in data.get("forms", {}).items()}, bool(data.get("mixed_brief")))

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
        if (sample.mixed_brief or not sample.audit <= primary or len(primary & sample.flagged) * 5 > len(primary)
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
