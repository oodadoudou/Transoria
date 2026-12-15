"""Local bilingual evidence for a spot check. Frequencies never authorize an edit."""

from __future__ import annotations

import re
from collections.abc import Sequence

from transoria.workflows.assistant.recurring import changed_span
from transoria.workflows.assistant.renames import title_change
from transoria.workflows.assistant.tools import UncertaintyProposal
from transoria.workflows.assistant.workspace import Segment
from transoria.workflows.translation.review import ReviewSuggestion


def paired(row: Segment) -> bool:
    return bool(row.src and row.alignment_reliable and not row.source_candidates)


# Look up earlier explicit forms of address and family roles, not inferred relationships.
_ROLES = (("아저씨",), ("삼촌",), ("아비", "애비", "아버지"), ("어미", "어머니", "엄마"))
_ADDRESS = re.compile(r"(?:라|라고)\s*(?:부르|불러|불렀)")
_FAMILY = re.compile(r"爸爸|老爸|父亲|妈妈|母亲|老妈|大叔|叔叔")
_WORD = re.compile(r"[가-힣]{2,20}|[A-Za-z]{3,24}|[ァ-ヺー]{2,20}")


class SampleIndex:
    """Lazy occurrence lists for the current text revision, scoped to one target book."""

    def __init__(self, rows: Sequence[Segment]):
        self.rows = [row for row in rows if paired(row)]
        self._sources: dict[str, list[Segment]] = {}
        self._counts: dict[str, int] = {}

    def sources(self, term: str) -> list[Segment]:
        if term not in self._sources:
            self._sources[term] = [row for row in self.rows if term in row.src]
        return self._sources[term]

    def count(self, text: str) -> int:
        if text not in self._counts:
            self._counts[text] = sum(text in row.dst for row in self.rows)
        return self._counts[text]

    def common(self, term: str, forms: set[str]) -> str:
        # Without user confirmation only prune unambiguous, well-attested spellings.
        if len(forms) != 1:
            return ""
        form = next(iter(forms))
        hits = self.sources(term)
        matches = sum(row.dst.count(form) == row.src.count(term) for row in hits)
        return form if matches >= 8 and matches * 10 >= 9 * len(hits) else ""

    def hints(self, rows: Sequence[Segment], hidden: frozenset[str]) -> tuple[str, list[str]]:
        """At most one short, earlier original quote per role, never from a refused row."""
        quotes, ids = [], []
        for role in _ROLES:
            target = next((r for r in rows if paired(r) and any(t in r.src for t in role)), None)
            if not target:
                continue
            prior = []
            for item in self.rows:
                if item.segment_id == target.segment_id:
                    break
                if item.segment_id in hidden or item.chapter == target.chapter:
                    continue
                if any(t in item.src for t in role) and (len(role) > 1 or _ADDRESS.search(item.src)):
                    prior.append(item)
            if prior:
                source = max(reversed(prior[-6:]), key=lambda r: ("불러라" in r.src, sum(r.src.count(t) for t in role)))
                ids.append(source.segment_id)
                src = source.src
                end = max(src.rfind(t) for t in role)
                quotes.append(src[max(0, end - 32):end + 40])
            if len(quotes) == 2:
                break
        if not quotes:
            return "", []
        return "\n前文原句仅供对照，先核实是否同一人，区分亲属与称呼、动作尝试与结果。\n" + "\n".join(quotes), ids

    def question(self, edit: ReviewSuggestion, row: Segment) -> UncertaintyProposal | None:
        if (not paired(row) or edit.reference_id or edit.original_dst != row.dst
                or edit.issue not in {"name", "mistranslation", "address"}):
            return None
        after = edit.suggested_dst
        # A local role change is a question about this speaker alone, never a global term choice.
        if any(t in row.src for role in _ROLES for t in role):
            for match in _FAMILY.finditer(row.dst):
                old = match.group()
                if after.count(old) < row.dst.count(old):
                    return UncertaintyProposal(
                        edit.segment_id, f"「{old}」在这里指谁？", edit.reason,
                        missing_evidence="称谓或亲属关系有变化，请结合前文核对。",
                        candidates=(after,), base=row.dst,
                    )
        if edit.issue == "address" or title_change(row.dst, after):
            return None
        start, end, new = changed_span(row.dst, after)
        old = row.dst[start:end]
        if edit.term_to and after.count(edit.term_to) == 1 and edit.term_to not in row.dst:
            start = after.index(edit.term_to)
            new = edit.term_to
            old = row.dst[start:start + len(row.dst) - len(after) + len(new)]
        if (not all(2 <= len(t) <= 16 and t.isalpha() for t in (old, new))
                or old in after or row.dst.replace(old, new, 1) != after):
            return None
        if edit.term:
            terms = [edit.term] if edit.term in row.src else []
        else:
            # Require a quoted source word. Allow particles on a Korean word, then
            # require strong support in BOTH directions before treating it as a term.
            terms = sorted({t for word in _WORD.findall(edit.reason)
                            for t in (word, re.sub(r"들?(?:[이가은는을를의와과도만]|에게|한테|에서|으로|로)$|들$", "", word))
                            if len(t) >= 2 and t in row.src},
                           key=lambda t: (-len(t), t))
        if not terms or self.count(old) < 8:
            return None
        for term in terms:
            hits = self.sources(term)
            both = sum(old in r.dst for r in hits)
            if both < 8 or both * 10 < 9 * max(len(hits), self.count(old)):
                continue
            candidate = new.strip("的") if not edit.term_to and len(new.strip("的")) >= 2 else new
            return UncertaintyProposal(
                row.segment_id, f"「{term}」是否沿用「{old}」？",
                f"可靠对照中，原文含「{term}」的 {len(hits)} 段有 {both} 段使用「{old}」。{edit.reason}",
                term=term, candidates=(old, candidate), base=row.dst, consistency=True,
            )
        return None
