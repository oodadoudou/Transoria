"""What one assistant session works on: books split into segments, and tables."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from transoria.domain import Language
from transoria.workflows.assistant.tables import TableData
from transoria.workflows.translation.review import GlossaryTerm
from transoria.workflows.translation.rules import Glossary


@dataclass(frozen=True)
class Segment:
    """``segment_id`` is ``<book>/<local id>``; the local id is ``<file or chapter>:<index>``."""

    segment_id: str
    src: str
    dst: str
    tags: tuple[str, ...] = ()

    @property
    def book(self) -> str:
        return self.segment_id.split("/", 1)[0]


@dataclass(frozen=True)
class BookInfo:
    id: str
    label: str
    kind: str
    source_language: Language | None
    target_language: Language | None
    path: Path | None = None


@dataclass(frozen=True)
class TableInfo:
    id: str
    label: str
    kind: str
    data: TableData
    path: Path | None = None


@dataclass(frozen=True)
class Workspace:
    segments: tuple[Segment, ...]
    books: Mapping[str, BookInfo]
    tables: Mapping[str, TableInfo]
    glossary_records: tuple[Mapping[str, object], ...]
    position: Mapping[str, int] = field(default_factory=dict, compare=False)
    glossary: Glossary | None = field(default=None, compare=False)

    @classmethod
    def build(
        cls,
        books: Sequence[tuple[BookInfo, Sequence[Mapping[str, object]]]],
        tables: Sequence[TableInfo] = (),
        glossary: Sequence[Mapping[str, object]] = (),
    ) -> "Workspace":
        """Each book comes with items ``{segment_id, src, dst, tags}`` whose ids are local to the book."""

        segments = tuple(
            Segment(
                segment_id=f"{info.id}/{item['segment_id']}",
                src=str(item.get("src", "")),
                dst=str(item.get("dst", "")),
                tags=tuple(str(tag) for tag in item.get("tags") or ()),
            )
            for info, items in books
            for item in items
            if isinstance(item, Mapping) and "segment_id" in item
        )
        records = tuple(dict(entry) for entry in glossary if isinstance(entry, Mapping))
        return cls(
            segments=segments,
            books={info.id: info for info, _items in books},
            tables={table.id: table for table in tables},
            glossary_records=records,
            position={segment.segment_id: index for index, segment in enumerate(segments)},
            glossary=Glossary.from_records(list(records)),
        )

    def get(self, segment_id: str) -> Segment | None:
        index = self.position.get(segment_id)
        return None if index is None else self.segments[index]

    def languages(self, segment: Segment) -> tuple[Language | None, Language | None]:
        info = self.books.get(segment.book)
        return (info.source_language, info.target_language) if info else (None, None)

    def matched_terms(self, src: str) -> list[GlossaryTerm]:
        if self.glossary is None or not src:
            return []
        return [GlossaryTerm(src=entry.src, dst=entry.dst, info=entry.info) for entry in self.glossary.match(src)]

    def book_segments(self, book: str) -> list[Segment]:
        if not book:
            return list(self.segments)
        if book not in self.books:
            raise ValueError(f"unknown book {book!r}; books: {', '.join(self.books) or 'none'}")
        return [segment for segment in self.segments if segment.book == book]


__all__ = ["BookInfo", "Segment", "TableInfo", "Workspace"]
