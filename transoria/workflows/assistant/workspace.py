"""What one assistant session works on: books split into segments, and tables."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from transoria.domain import Language
from transoria.workflows.assistant.holds import confirms, decided
from transoria.workflows.assistant.relations import pending_cast, relation_lines, relation_rows
from transoria.workflows.assistant.tables import TableData
from transoria.workflows.translation.review import GlossaryTerm
from transoria.workflows.translation.rules import Glossary, rule_flag

if TYPE_CHECKING:
    from transoria.workflows.assistant.sample_index import SampleIndex


@dataclass(frozen=True)
class Segment:
    """``segment_id`` is ``<book>/<local id>``; the local id is ``<file or chapter>:<index>``."""

    segment_id: str
    src: str
    dst: str
    tags: tuple[str, ...] = ()
    ref_segment_id: str = ""
    alignment_reliable: bool = True
    source_candidates: tuple[str, ...] = ()

    @property
    def book(self) -> str:
        return self.segment_id.split("/", 1)[0]

    @property
    def chapter(self) -> str:
        local = self.segment_id.split("/", 1)[1] if "/" in self.segment_id else self.segment_id
        return local.split(":", 1)[0] if ":" in local else "0"


@dataclass(frozen=True)
class BookInfo:
    id: str
    label: str
    kind: str
    source_language: Language | None
    target_language: Language | None
    path: Path | None = None
    role: str = "target"
    work: str = ""
    volume: str = ""
    pair_with: str = ""
    content_hash: str = ""
    bilingual: bool = False
    aligned_matched: int = 0
    aligned_unreliable: int = 0
    core_relations: tuple[str, ...] = ()
    core_names: tuple[tuple[str, str], ...] = ()
    # Source name and translation as reviewers recorded them, not yet confirmed by the user.
    draft_names: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ChapterSpan:
    book: str
    chapter: str
    start_id: str
    end_id: str
    count: int


@dataclass(frozen=True)
class TableInfo:
    id: str
    label: str
    kind: str
    data: TableData
    path: Path | None = None
    role: str = "glossary"
    work: str = ""
    content_hash: str = ""


@dataclass
class Workspace:
    segments: tuple[Segment, ...]
    books: Mapping[str, BookInfo]
    tables: Mapping[str, TableInfo]
    glossary_records: tuple[Mapping[str, object], ...]
    position: Mapping[str, int] = field(default_factory=dict, compare=False)
    glossary: Glossary | None = field(default=None, compare=False)

    spelling_cache: dict[tuple[str, str, str], int] = field(default_factory=dict, compare=False)
    scan_cache: dict[tuple[str, str], list[tuple[str, str]]] = field(default_factory=dict, compare=False)
    term_cache: dict[tuple[str, str], list[Segment]] = field(default_factory=dict, compare=False)
    book_glossaries: dict[str, Glossary] = field(default_factory=dict, compare=False)
    book_records: dict[str, tuple[Mapping[str, object], ...]] = field(default_factory=dict, compare=False)
    # The user's term decisions, set by the session that loaded this workspace.
    decisions: tuple[Mapping[str, object], ...] = field(default=(), compare=False)
    consistency_terms: dict[str, set[str]] = field(default_factory=dict, compare=False)

    review_indexes: dict[str, SampleIndex] = field(default_factory=dict, compare=False)

    def review_index(self, book: str) -> SampleIndex:
        from transoria.workflows.assistant.sample_index import SampleIndex

        if book not in self.review_indexes:
            self.review_indexes[book] = SampleIndex(self.book_segments(book))
        return self.review_indexes[book]

    @classmethod
    def build(
        cls,
        books: Sequence[tuple[BookInfo, Sequence[Mapping[str, object]]]],
        tables: Sequence[TableInfo] = (),
        glossary: Sequence[Mapping[str, object]] = (),
        scoped: Mapping[str, Sequence[Mapping[str, object]]] | None = None,
    ) -> "Workspace":
        """Each book comes with items ``{segment_id, src, dst, tags}`` whose ids are local to the book."""

        segments = tuple(
            Segment(
                segment_id=f"{info.id}/{item['segment_id']}",
                src=str(item.get("src", "")),
                dst=str(item.get("dst", "")),
                tags=tuple(str(tag) for tag in item.get("tags") or ()),
                ref_segment_id=str(item.get("ref_segment_id", "")),
                source_candidates=tuple(item.get("source_candidates") or ()),
                alignment_reliable=bool(item.get("alignment_reliable", True)),
            )
            for info, items in books
            for item in items
            if isinstance(item, Mapping) and "segment_id" in item
        )
        records = tuple(dict(entry) for entry in glossary if isinstance(entry, Mapping))

        def term_key(row: Mapping[str, object]) -> tuple[str, bool, bool]:
            term = str(row.get("src") or "").strip()
            regex = rule_flag(row.get("regex", False))
            sensitive = rule_flag(row.get("case_sensitive", False))
            return (term if regex or sensitive else term.casefold(), regex, sensitive)

        by_book = {}
        for bid, items in (scoped or {}).items():
            local_keys = {term_key(item) for item in items}
            by_book[bid] = (*items, *(row for row in records if term_key(row) not in local_keys))
        all_records = (*records, *(item for items in (scoped or {}).values() for item in items))
        return cls(
            segments=segments,
            books={info.id: info for info, _ in books},
            tables={table.id: table for table in tables},
            glossary_records=all_records,
            book_records={book.id: by_book.get(book.id, records) for book, _ in books},
            book_glossaries={bid: Glossary.from_records(rows) for bid, rows in by_book.items()},
            position={segment.segment_id: index for index, segment in enumerate(segments)},
            glossary=Glossary.from_records(list(records)),
        )

    def sync_relations(self, sources: Sequence[Mapping[str, object]]) -> None:
        """Only the worker refreshes its index. Keep evidence, alignment and coverage intact."""
        for source in sources:
            bid = str(source.get("id") or "")
            info = self.books.get(bid)
            if info is None or info.role != "target":
                continue
            rows = relation_rows(source.get("core_relations"))
            lines = relation_lines(rows)
            names = tuple((row["name"], row["translation"]) for row in rows if row["translation"])
            drafts = tuple(dict.fromkeys((row["name"], row["translation"]) for row in pending_cast(source)
                                         if row["basis"] == "src" and row["translation"]))
            if (lines, names, drafts) != (info.core_relations, info.core_names, info.draft_names):
                self.books = {**self.books, bid: replace(info, core_relations=lines, core_names=names, draft_names=drafts)}

    def apply_revision(self, book: str, before: str, after: str, edits: Mapping[str, str]) -> None:
        """Publish only a known text-only successor. Keep the existing alignment and index."""
        info = self.books.get(book)
        if not info or info.content_hash != before:
            return
        segments = list(self.segments)
        for local, value in edits.items():
            pos = self.position.get(f"{book}/{local}")
            if pos is None:
                return
            segments[pos] = replace(segments[pos], dst=value)
        self.scan_cache.clear()
        self.spelling_cache.clear()
        self.term_cache.clear()
        self.review_indexes.pop(book, None)
        self.segments = tuple(segments)
        self.books = {**self.books, book: replace(info, content_hash=after)}

    def get(self, segment_id: str) -> Segment | None:
        index = self.position.get(segment_id)
        return None if index is None else self.segments[index]

    def languages(self, segment: Segment) -> tuple[Language | None, Language | None]:
        info = self.books.get(segment.book)
        return (info.source_language, info.target_language) if info else (None, None)

    def records_for(self, book: str) -> Sequence[Mapping[str, object]]:
        if book and book not in self.books:
            raise ValueError(f"unknown book {book!r}")
        return self.book_records.get(book, self.glossary_records)

    def glossary_for(self, book: str) -> Glossary | None:
        return self.book_glossaries.get(book, self.glossary)

    def spelling_count(self, book: str, term: str, spelling: str) -> int:
        """Count reliable aligned paragraphs, never treating a popular translation as confirmed."""
        key = book, term, spelling
        if key not in self.spelling_cache:
            self.spelling_cache[key] = sum(
                1 for row in self.segments if row.book == book and row.alignment_reliable and not row.source_candidates
                and term in row.src and spelling in row.dst
            )
        return self.spelling_cache[key]

    def name_basis(self, book: str, src: str, dst: str, old: str) -> str:
        """"decision" when the user's decision for ``src`` is ``dst`` and they said ``old`` is the same person.

        Core relations and the glossary name a word, never which person a paragraph's spelling means.
        """
        info = self.books.get(book)
        if info is None or not src or not dst or not confirms(self.decisions, (info.work, src, dst, old)):
            return ""
        return "decision" if decided(self.decisions, info.work, src) == dst else ""

    def review_names(self, book: str) -> tuple[tuple[str, str], ...]:
        """Possible spellings for evidence checks, never a new confirmation."""
        info = self.books.get(book)
        if not info:
            return ()
        terms = {str(d["src"]) for d in self.decisions if d.get("src")}
        chosen = [(term, name) for term in sorted(terms) if (name := decided(self.decisions, info.work, term))]
        return tuple(dict.fromkeys((*info.core_names, *chosen)))

    def confirmed_name(self, book: str, src: str) -> str:
        """The one translation the user's records give ``src``: a decision, else core relations, else the glossary."""
        info = self.books.get(book)
        if info is None or not src:
            return ""
        if choice := decided(self.decisions, info.work, src):
            return choice
        for names in ({dst for name, dst in info.core_names if name == src},
                      {term.dst for term in self.matched_terms(src, book) if term.src == src}):
            if names:
                return next(iter(names)) if len(names) == 1 else ""
        return ""

    def matched_terms(self, src: str, book: str = "") -> list[GlossaryTerm]:
        glossary = self.glossary_for(book)
        if glossary is None or not src:
            return []
        return [GlossaryTerm(src=entry.src, dst=entry.dst, info=entry.info) for entry in glossary.match(src)]

    def book_segments(self, book: str) -> list[Segment]:
        if not book:
            return list(self.segments)
        if book not in self.books:
            raise ValueError(f"unknown book {book!r}; books: {', '.join(self.books) or 'none'}")
        return [segment for segment in self.segments if segment.book == book]

    def book_chapters(self, book: str) -> list[ChapterSpan]:
        segs = self.book_segments(book)
        spans: list[ChapterSpan] = []
        current: list[Segment] = []
        current_chap = ""
        for seg in segs:
            if current and seg.chapter != current_chap:
                spans.append(
                    ChapterSpan(
                        book=book,
                        chapter=current_chap,
                        start_id=current[0].segment_id,
                        end_id=current[-1].segment_id,
                        count=len(current),
                    )
                )
                current = []
            current_chap = seg.chapter
            current.append(seg)
        if current:
            spans.append(
                ChapterSpan(
                    book=book,
                    chapter=current_chap,
                    start_id=current[0].segment_id,
                    end_id=current[-1].segment_id,
                    count=len(current),
                )
            )
        return spans

    def target_books(self) -> list[BookInfo]:
        explicit = [info for info in self.books.values() if info.role == "target"]
        return explicit if explicit else list(self.books.values())

    def is_editable_book(self, book_id: str) -> bool:
        info = self.books.get(book_id)
        return info is not None and info.role == "target"

    def readonly_book_reason(self, book_id: str) -> str:
        info = self.books.get(book_id)
        if info is None or info.role == "target":
            return ""
        paired = ""
        if info.pair_with and info.pair_with in self.books and self.books[info.pair_with].role == "target":
            paired = info.pair_with
        else:
            paired = next(
                (other.id for other in self.books.values() if other.role == "target" and other.pair_with == book_id),
                "",
            )
        hint = f"; propose edits on target book {paired} instead" if paired else ""
        return f"book {book_id} ({info.label}) has role {info.role!r} and is read-only{hint}"


__all__ = ["BookInfo", "ChapterSpan", "Segment", "TableInfo", "Workspace"]
