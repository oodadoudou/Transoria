"""Find repeated corrections in the requested translation, never infer an edit from frequency."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from transoria.workflows.assistant.renames import title_change
from transoria.workflows.assistant.workspace import Workspace
from transoria.workflows.translation.review import name_in_source
from transoria.workflows.translation.review_batch import ReviewPick

_PRONOUNS = {"他", "她", "它", "祂", "他们", "她们", "它们", "祂们"}
_ISSUES = {"name", "gender", "pronoun", "address", "mistranslation"}


_TEACHING = re.compile(r"家教|教师|教授|教室|学生|师生|授课|讲课|上课|下课|备课|教书|教学|班主任|教员|课时|가정\s*교사|교사|수업|학생|제자|교실|교직")


def _role_ambiguous(change: Correction, src: str, dst: str) -> bool:
    # A title may also identify an actual occupation. Never use the shortcut for those passages.
    return "老师" in (change.old, change.new) and bool(_TEACHING.search(src) or _TEACHING.search(dst))


def changed_span(before: str, after: str) -> tuple[int, int, str]:
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end, new_end = len(before), len(after)
    while end > start and new_end > start and before[end - 1] == after[new_end - 1]:
        end -= 1
        new_end -= 1
    return start, end, after[start:new_end]


@dataclass(frozen=True)
class Correction:
    old: str
    new: str
    term: str = ""


def correction(row: Mapping[str, object]) -> Correction | None:
    """Recover a single literal edit. Don't learn fragments of a name such as 军 → 俊."""
    issue = row.get("issue")
    if (row.get("kind") != "text" or issue not in _ISSUES or row.get("group")
            or row.get("stale") or row.get("alternative") or row.get("core_conflict")
            or "conflict_dst" in row or row.get("reference_kind") == "candidate"):
        return None
    before, after = str(row.get("original_dst") or ""), str(row.get("suggested_dst") or "")
    if before == after:
        return None
    term = str(row.get("term") or "")
    if issue == "name" and term and term not in (row.get("src") or before):
        return None
    if issue in {"name", "address", "mistranslation"} and (title := title_change(before, after)):
        # Keep the cited source word so later hits are checked against their own source.
        return Correction(*title, term if issue == "name" else "")
    new = str(row.get("term_to") or "")
    if issue == "name" and term and new:
        if after.count(new) != 1 or new in before:
            return None
        start = after.index(new)
        old = before[start:start + len(before) - len(after) + len(new)]
        if not row.get("src") and term != old:
            return None
    else:
        term = ""
        start, end, new = changed_span(before, after)
        old = before[start:end]
    if issue == "name" and (not term or len(old) != len(new)):
        return None
    if before.count(old) != 1 or before.replace(old, new) != after:
        return None
    if old in _PRONOUNS and new in _PRONOUNS:
        return Correction(old, new)
    if issue not in {"name", "address"} or not all(2 <= len(v) <= 16 and v.isalpha() for v in (old, new)):
        return None
    return Correction(old, new, term)


def _shared(change: Correction) -> Correction:
    """A title edit is one decision whichever source word or label the model cited."""
    return Correction(change.old, change.new) if title_change(change.old, change.new) else change


def _category(change: Correction, issue: str) -> str:
    if title_change(change.old, change.new):
        return "address"
    if change.old in _PRONOUNS and change.new in _PRONOUNS:
        return "pronoun"
    return issue


def group_pending(items: Sequence[dict]) -> list[dict]:
    """Only group independent model decisions. Keep each id, reason and undo record."""
    groups = defaultdict(list)
    labels = {}
    for row in items:
        if row.get("status") == "pending" and (change := correction(row)):
            if _role_ambiguous(change, row.get("src") or "", row["original_dst"]):
                labels[row["id"]] = dict(context_sensitive=True)
                continue
            category = _category(change, row["issue"])
            groups[row["source"], category, _shared(change)].append(row)
    for (_, category, change), rows in groups.items():
        if len({(r["segment_id"], r["suggested_dst"]) for r in rows}) < 2:
            continue
        label = f"{change.old} → {change.new}"
        for row in rows:
            labels[row["id"]] = dict(group=label, group_issue=category)
    return [dict(row, **labels[row["id"]]) if row.get("id") in labels else row for row in items]


class RecurringEdits:
    """Per-job local index. Existing batch requests decide only their own unreviewed hits."""

    def __init__(self, workspace: Workspace, ranges: Sequence[tuple[str, str]], since: str):
        self.workspace = workspace
        self.since = since
        self.scope: set[int] = set()
        for start, end in ranges:
            left, right = workspace.position.get(start), workspace.position.get(end)
            if left is not None and right is not None:
                self.scope.update(range(left, right + 1))
        self.hits: dict[tuple[str, str], set[int]] = {}
        self.snapshot = workspace.segments
        self.rules: dict[str, list[tuple[Correction, tuple[str, ...], set[str]]]] = {}

    def refresh(self, book: str, items: Sequence[dict], rejected: Sequence[dict]) -> None:
        segments = self.workspace.segments
        if self.snapshot is not segments:
            # Accepted changes replace just the affected Segment objects.
            for pos in self.scope:
                seg = segments[pos]
                if self.snapshot[pos] is seg:
                    continue
                for (source, old), hits in self.hits.items():
                    if source == seg.book:
                        (hits.add if old in seg.dst else hits.discard)(pos)
            self.snapshot = segments

        examples = defaultdict(dict)
        terms = defaultdict(set)
        destinations = defaultdict(set)
        excluded = defaultdict(set)
        for row in rejected:
            if row.get("source") == book and (change := correction(row)):
                excluded[change.old].add(row["segment_id"])
        for row in items:
            if row.get("source") != book or not (change := correction(row)):
                continue
            sid = row["segment_id"]
            excluded[change.old].add(sid)
            if (row.get("status") not in {"pending", "accepted"} or row.get("at", "") < self.since
                    or self.workspace.position.get(sid) not in self.scope):
                continue
            seg = self.workspace.get(sid)
            if not seg or (row["status"] == "pending" and seg.dst != row["original_dst"]):
                continue
            if _role_ambiguous(change, seg.src, row["original_dst"]):
                continue
            if row["status"] == "accepted" and change.new not in seg.dst:
                continue
            examples[_shared(change), _category(change, row["issue"])][sid] = row["issue"]
            if change.term:
                terms[_shared(change)].add(change.term)
            destinations[change.old].add(change.new)

        rules = []
        for (change, category), evidence in examples.items():
            if len(evidence) < 2 or len(destinations[change.old]) != 1:
                continue
            key = book, change.old
            if key not in self.hits:
                self.hits[key] = {p for p in self.scope if segments[p].book == book and change.old in segments[p].dst}
            counts = Counter(evidence.values())
            choices = tuple(dict.fromkeys([category, *(issue for issue, _ in counts.most_common())]))
            cited = terms[change]
            if not change.term and len(cited) == 1:
                change = Correction(change.old, change.new, next(iter(cited)))
            rules.append((change, choices, excluded[change.old]))
        self.rules[book] = sorted(rules, key=lambda rule: (-len(rule[0].old), -len(rule[0].term)))

    def picks(self, positions: Sequence[int], issues: Sequence[str]) -> list[ReviewPick]:
        picks = []
        for pos in positions:
            seg = self.workspace.segments[pos]
            info = self.workspace.books[seg.book]
            if info.role != "target" or seg.source_candidates:
                continue
            seen: list[tuple[int, int]] = []
            for change, choices, excluded in self.rules.get(seg.book, ()):
                issue = next((v for v in choices if not issues or v in issues), None)
                if (not issue or pos not in self.hits[seg.book, change.old]
                        or seg.segment_id in excluded or seg.dst.count(change.old) != 1):
                    continue
                if _role_ambiguous(change, seg.src, seg.dst):
                    continue
                if issue == "name" and change.term and (not (name_in_source(change.term, seg.src) if seg.src else change.term in seg.dst)
                                    or any(t == change.term and v != change.new for t, v in info.core_names)):
                    continue
                if issue == "name" and not change.term and seg.src:
                    continue  # Nothing would tie this rename to the paragraph's source.
                start = seg.dst.index(change.old)
                end = start + len(change.old)
                if change.old in _PRONOUNS and (
                    seg.dst[end:].startswith("们") or (change.old == "他" and seg.dst[:start].endswith(("其", "吉", "利", "排")))
                ):
                    continue
                if any(start < right and left < end for left, right in seen):
                    continue
                after = seg.dst.replace(change.old, change.new)
                if any(after.count(v) < seg.dst.count(v) for _, v in info.core_names if v):
                    continue
                if any(after.count(t.dst) < seg.dst.count(t.dst)
                       for t in self.workspace.matched_terms(seg.src, seg.book) if t.dst):
                    continue
                seen.append((start, end))
                picks.append(ReviewPick(seg.segment_id, change.old, change.new, issue, change.term))
        return picks
