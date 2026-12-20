"""Local bilingual evidence shared by spot checks and full reviews. Frequencies never authorize an edit."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence

from transoria.workflows.assistant.holds import spelling_reason
from transoria.workflows.assistant.recurring import changed_span
from transoria.workflows.assistant.renames import is_rename, title_change
from transoria.workflows.assistant.tools import UncertaintyProposal
from transoria.workflows.assistant.workspace import Segment
from transoria.workflows.translation.review import ReviewSuggestion


def paired(row: Segment) -> bool:
    return bool(row.src and row.alignment_reliable and not row.source_candidates)


def protected_term(before: str, after: str, source: str, standards: Mapping[str, str]) -> str:
    """Detect removal even inside a longer rewrite or on a row without model-supplied term fields.

    A form the translation uses more often than the original names the term may go: there it stood for someone else.
    """
    return next((term for term, form in standards.items()
                 if form and term and term in source and before.count(form) > after.count(form) < source.count(term)), "")


MAX_WORD = 16


def cited_words(reason: str, src: str) -> list[str]:
    """Source words the reason quotes, longest first. An ending the quote shares with the source may be no part of
    the word, so each shorter beginning is offered too; only the book's own usage decides which one is a term."""
    found: set[str] = set()
    at = 0
    while at < len(reason):
        end = at + 1
        while end <= len(reason) and reason[at:end].isalpha() and reason[at:end] in src:
            end += 1
        # Longer quotes are sentences, not words.
        if 2 <= end - 1 - at <= MAX_WORD:
            found.update(reason[at:stop] for stop in range(at + 2, end))
        at = max(at + 1, end - 1)
    return sorted(found, key=lambda word: (-len(word), word))


def misspelled(form: str, name: str) -> bool:
    """One letter apart in names long enough for that to be a slip; a nickname or another word is not."""
    return len(form) == len(name) >= 3 and sum(a != b for a, b in zip(form, name)) == 1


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

    def spelling_groups(self, names: Iterable[tuple[str, str]]) -> Iterator[tuple[str, str, dict[str, list[Segment]]]]:
        """Names a person or reviewer paired with several translations, when the book clearly prefers one of them."""
        options: dict[str, list[str]] = {}
        for term, form in names:
            options.setdefault(term, []).append(form)
        for term, forms in options.items():
            forms = [form for form in forms if any(misspelled(form, other) for other in forms)]
            if not forms:
                continue
            hits = self.sources(term)
            name = max(forms, key=lambda form: sum(form in row.dst for row in hits))
            both = sum(name in row.dst for row in hits)
            if both < 8 or both * 10 < 9 * len(hits):
                continue
            variants = {form: [row for row in hits if form in row.dst and name not in row.dst]
                        for form in forms if misspelled(form, name)}
            if variants := {form: rows for form, rows in variants.items() if rows}:
                yield term, name, variants

    def spelling_questions(self, names: Iterable[tuple[str, str]]) -> Iterator[UncertaintyProposal]:
        for term, name, variants in self.spelling_groups(names):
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

    def inside_longer_word(self, term: str, row: Segment) -> bool:
        """Whether the book nearly always writes ``term`` inside one longer word that ``row`` does not use."""
        hits = self.sources(term)
        for side in (lambda src: src[:src.index(term)][-1:], lambda src: src[src.index(term) + len(term):][:1]):
            letter, count = Counter(side(hit.src) for hit in hits).most_common(1)[0]
            if letter.isalpha() and count * 10 >= 9 * len(hits) and side(row.src) != letter:
                return True
        return False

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
            terms = cited_words(edit.reason, row.src)
        if not terms or self.count(old) < 8:
            return None
        other_words: list[str] = []
        for term in terms:
            if any(term in word for word in other_words):
                continue
            # A term the user is deciding is known to be a word, whatever letters usually follow it.
            if not protected and self.inside_longer_word(term, row):
                other_words.append(term)
                continue
            hits = self.sources(term)
            if (after.count(old) >= row.src.count(term) or not self.uniform(term, old)):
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
