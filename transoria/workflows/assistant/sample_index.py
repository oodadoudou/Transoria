"""Local bilingual evidence shared by spot checks and full reviews. Frequencies never authorize an edit."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence

from transoria.workflows.assistant.holds import spelling_reason
from transoria.workflows.assistant.recurring import changed_span
from transoria.workflows.assistant.renames import is_rename, title_change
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
_FULL_FORM = re.compile(r"(?<![가-힣])([가-힣]{3,4}?)(?:에게|한테|이|가|은|는|을|를|의|와|과|도|만|씨|님)?(?![가-힣])")


def literary_risk(before: str, after: str, reason: str) -> str:
    """Escalate perspective changes and wordplay for human judgement, never auto-rewrite."""
    start, end, new = changed_span(before, after)
    old = before[start:end]
    if new in {"我", "我们", "我的", "我们的"} and old in {"自己", "自己的", "他", "她", "他们", "她们", "他的", "她的"}:
        left = before[:start]
        if not any(left.rfind(a) > left.rfind(b) for a, b in (("“", "”"), ("「", "」"), ("『", "』"))) and left.count('"') % 2 == 0:
            return "旁白改为第一人称，请核对叙事视角。"
    if re.search(r"谐音|双关|故意.{0,4}发音|口音|同音|发音.{0,4}模仿", reason):
        return "涉及发音或双关，请结合前后文核对。"
    if old and re.fullmatch(r"[一-龥]{1,6}地", new) and re.fullmatch(r"[“「『…。，！？、！？.?! ]*", before[:start] + before[end:]):
        return "独立口语被改成修饰成分，请核对语气。"
    return ""


def protected_term(before: str, after: str, source: str, standards: Mapping[str, str]) -> str:
    """Detect removal even inside a longer rewrite or on a row without model-supplied term fields.

    A form the translation uses more often than the original names the term may go: there it stood for someone else.
    """
    return next((term for term, form in standards.items()
                 if form and term and term in source and before.count(form) > after.count(form) < source.count(term)), "")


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

    def full_forms(self, row: Segment, text: str, start: int, end: int) -> Iterator[tuple[str, str]]:
        """Strong two-way alignment across a partial edit. Never count the row being judged."""
        if not paired(row) or len(self.rows) < 9 or end - start > 1:
            return
        for term in sorted(set(_FULL_FORM.findall(row.src))):
            width = len(term)
            for left in range(max(0, end - width), min(start, len(text) - width) + 1):
                form = text[left:left + width]
                if not re.fullmatch("[一-龥]+", form) or text.count(form) != 1:
                    continue
                count = self.count(form) - (form in row.dst)
                if count < 8:
                    continue
                hits = self.sources(term)
                matches = [r for r in hits if r.segment_id != row.segment_id and form in r.dst
                           and term in _FULL_FORM.findall(r.src)]
                # Identical sentences also repeat arbitrary fragments spanning two words.
                if (len(matches) >= 8 and len(matches) * 10 >= 9 * max(len(hits) - 1, count)
                        and len({r.dst for r in matches}) > 1 and len({r.src for r in matches}) > 1):
                    yield term, form

    def restored_form(self, row: Segment, after: str, term: str, name: str) -> tuple[str, str] | None:
        start, end, new = changed_span(row.dst, after)
        if new or end != start + 1 or row.dst[start] not in "的地得" or not term:
            return None
        matches = [(full, form) for full, form in self.full_forms(row, after, start, start)
                   if full.endswith(term) and form.endswith(name) and len(form) > len(name)
                   and after.index(form) < start < after.index(form) + len(form) and form not in row.dst]
        return matches[0] if len(matches) == 1 else None

    def broken_form(self, row: Segment, edit: ReviewSuggestion) -> UncertaintyProposal | None:
        if edit.reference_id or edit.original_dst != row.dst:
            return None
        start, end, _ = changed_span(row.dst, edit.suggested_dst)
        for term, form in self.full_forms(row, row.dst, start, end):
            if form not in edit.suggested_dst:
                return UncertaintyProposal(
                    row.segment_id, f"「{term}」在这里是否仍指「{form}」？", edit.reason,
                    missing_evidence="修改拆开了本书对照中稳定出现的完整译名，请核对。",
                    candidates=(edit.suggested_dst,), base=row.dst,
                )
        return None

    def spelling_groups(self) -> Iterator[tuple[str, str, dict[str, list[Segment]]]]:
        """Look for full Korean names with an independently attested Chinese surname variant.

        Require a repeated personal address, a dominant full name, and a shared
        given name. Do not infer identity from a one-character diff alone.
        """
        names = Counter(term for r in self.rows for term in set(
            re.findall(r"(?<![가-힣])([가-힣]{3,4})\s+씨", r.src)
        ))
        for term, count in names.items():
            if count < 2:
                continue
            hits = self.sources(term)
            if len(hits) < 8:
                continue
            width = len(term)
            address = re.compile(r"(?<![가-힣])" + re.escape(term) + r"\s+씨")
            translated = re.compile(rf"[一-龥]{{{width}}}(?=先生|女士|小姐|同学|老师|医生|患者)")
            forms = Counter(word for row in hits if address.search(row.src) for word in set(translated.findall(row.dst)))
            common = [word for word, n in forms.items()
                      if n >= 2 and (matches := sum(word in row.dst for row in hits)) >= 8
                      and matches * 10 >= 9 * len(hits)]
            if len(common) != 1:
                continue
            name = common[0]
            alternatives: dict[str, list[Segment]] = {}
            for row in hits:
                if name in row.dst or row.src.count(term) != 1 or not address.search(row.src):
                    continue
                matches = [word for word in translated.findall(row.dst) if word[1:] == name[1:]]
                if len(matches) == 1 and row.dst.count(matches[0]) == 1:
                    alternatives.setdefault(matches[0], []).append(row)
            if alternatives:
                yield term, name, alternatives

    def spelling_questions(self) -> Iterator[UncertaintyProposal]:
        for term, name, variants in self.spelling_groups():
            first = next(iter(variants.values()))[0]
            common = [row for row in self.sources(term) if name in row.dst]
            usages = tuple(self.usage(text, rows) for text, rows in ((name, common), *variants.items()))
            yield UncertaintyProposal(
                first.segment_id, f"「{term}」是否沿用「{name}」？", spelling_reason(usages),
                term=term, candidates=(name, *variants), base=first.dst, consistency=True, usages=usages,
                others=tuple(row.segment_id for rows in variants.values() for row in rows if row is not first),
            )

    def usage(self, text: str, rows: Sequence[Segment]) -> dict[str, object]:
        row = rows[0]
        at = self.rows.index(row)
        around = [other.dst if other and other.chapter == row.chapter else "" for other in (
            self.rows[at - 1] if at else None, self.rows[at + 1] if at + 1 < len(self.rows) else None)]
        return {"text": text, "count": len(rows), "src": row.src, "dst": row.dst, "before": around[0], "after": around[1]}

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

    def uniform(self, term: str, form: str) -> bool:
        """Whether the book already translates ``term`` as ``form``, counted both ways so a common word never passes."""
        hits = self.sources(term)
        both = sum(form in row.dst for row in hits)
        return both >= 8 and both * 10 >= 9 * max(len(hits), self.count(form))

    def whole_word(self, text: str, start: int, end: int) -> tuple[int, int]:
        """Widen a difference to the word it is part of: the letters that nearly always surround it in this book."""
        # A repeated sentence would otherwise pass for one long word.
        uses = {row.dst for row in self.rows if text[start:end] in row.dst}
        if len(uses) < 8:
            return start, end

        def same_word(left: int, right: int) -> bool:
            return text[left:right].isalpha() and sum(text[left:right] in use for use in uses) * 10 >= 9 * len(uses)

        while start and same_word(start - 1, end):
            start -= 1
        while end < len(text) and same_word(start, end + 1):
            end += 1
        return start, end

    def question(self, edit: ReviewSuggestion, row: Segment,
                 standards: Mapping[str, str] | None = None) -> UncertaintyProposal | None:
        if not paired(row) or edit.reference_id or edit.original_dst != row.dst:
            return None
        after = edit.suggested_dst
        protected = protected_term(row.dst, after, row.src, standards or {})
        if not protected and edit.issue not in {"name", "mistranslation", "address"} and not edit.term:
            return None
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
        # A stated name mapping is gathered into one card with its counts once it is saved.
        if (edit.issue == "address" or title_change(row.dst, after)
                or not protected and is_rename({**edit.to_dict(), "src": row.src})):
            return None
        start, end, new = changed_span(row.dst, after)
        old = row.dst[start:end]
        if edit.term_to and after.count(edit.term_to) == 1 and edit.term_to not in row.dst:
            start = after.index(edit.term_to)
            new = edit.term_to
            old = row.dst[start:start + len(row.dst) - len(after) + len(new)]
        if not old or not new or row.dst[:start] + new + row.dst[start + len(old):] != after:
            return None
        if not edit.term_to and len(new) == len(old) and len(old) <= 16 and (len(old) == 1 or self.count(old) < 8):
            # A change in the modifier can hide a one-character term change
            # sharing a final character. Only consider it with book-wide evidence.
            size = start + len(old)
            if size < len(row.dst) and re.fullmatch("[一-龥]{2}", row.dst[size-1:size+1]):
                old, new = row.dst[size-1:size+1], after[size-1:size+1]
        if not all(2 <= len(t) <= 16 and t.isalpha() for t in (old, new)) or after.count(old) >= row.dst.count(old):
            return None
        if protected:
            terms = [protected]
        elif edit.term:
            terms = [edit.term] if edit.term in row.src else []
        else:
            # Require a quoted source word. Allow particles on a Korean word, then
            # require strong support in BOTH directions before treating it as a term.
            terms = sorted({t for word in _WORD.findall(edit.reason)
                            for t in (word, re.sub(r"하(?:자|는|고|다|며|면|니)$", "", word), re.sub(r"들?(?:[이가은는을를의와과도만]|에게|한테|에서|으로|로)$|들$", "", word))
                            if len(t) >= 2 and t in row.src},
                           key=lambda t: (-len(t), t))
        if not terms or self.count(old) < 8:
            return None
        for term in terms:
            hits = self.sources(term)
            # A common prefix of a compound must not make a different word
            # look uniform (e.g. a homonym alongside many longer compounds).
            if re.fullmatch("[가-힣]+", term):
                suffix = re.compile(re.escape(term) + r"(?:들)?(?:이|가|은|는|을|를|의|와|과|도|만|에게|한테|에서|으로|로|님|씨)?(?![가-힣])")
                if sum(bool(suffix.search(r.src)) for r in hits) * 2 < len(hits):
                    continue
            if after.count(old) >= row.src.count(term) or not self.uniform(term, old):
                continue
            candidate = new.strip("的") if not edit.term_to and len(new.strip("的")) >= 2 else new
            at = row.dst.index(old)
            left, right = self.whole_word(row.dst, at, at + len(old))
            if row.dst.count(old) == 1 and self.uniform(term, row.dst[left:right]):
                candidate = row.dst[left:at] + candidate + row.dst[at + len(old):right]
                old = row.dst[left:right]
            both = sum(old in r.dst for r in hits)
            # About this place alone: the book's own usage is settled and never waits for the user.
            return UncertaintyProposal(
                row.segment_id, f"「{term}」在这里是否不该译作「{old}」？", edit.reason,
                missing_evidence=f"原文含「{term}」的 {len(hits)} 段有 {both} 段使用「{old}」。",
                term=term, candidates=(old, candidate), replacements=(after,), base=row.dst,
                claim=f"{term}/{old}/{candidate}",
            )
        return None
