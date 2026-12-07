"""Tables the assistant edits row by row: XLSX files and the translation glossary."""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from openpyxl import load_workbook

from transoria.workflows.glossary_review.loader import INFO_HEADERS, SOURCE_HEADERS, TARGET_HEADERS

GLOSSARY_HEADERS = ("src", "dst", "info")
MAX_ROWS = 20_000


@dataclass(frozen=True)
class TableData:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]

    def glossary_columns(self) -> tuple[int, int, int | None] | None:
        """Column positions of source, translation and note, when the table looks like a glossary."""

        lowered = [header.strip().lower() for header in self.headers]

        def find(names: frozenset[str]) -> int | None:
            return next((position for position, name in enumerate(lowered) if name in names), None)

        src, dst = find(SOURCE_HEADERS), find(TARGET_HEADERS)
        if src is None or dst is None or src == dst:
            return None
        return src, dst, find(INFO_HEADERS | {"note", "备注", "说明"})

    def glossary_records(self) -> list[dict[str, object]]:
        columns = self.glossary_columns()
        if columns is None:
            return []
        src, dst, info = columns
        return [
            {"src": row[src], "dst": row[dst], "info": row[info] if info is not None else ""}
            for row in self.rows
            if row[src].strip() and row[dst].strip()
        ]


@dataclass(frozen=True)
class RowChange:
    """``before`` is None when adding, ``after`` is None when deleting."""

    before: tuple[str, ...] | None
    after: tuple[str, ...] | None


def cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def load_xlsx(path: Path) -> TableData:
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        if sheet is None:
            return TableData(headers=(), rows=())
        rows = sheet.iter_rows(values_only=True)
        header = next(rows, None)
        if header is None:
            return TableData(headers=(), rows=())
        headers = tuple(cell_text(value).strip() for value in header)
        width = len(headers)
        body = []
        for raw in rows:
            row = tuple(cell_text(value) for value in raw[:width]) + ("",) * max(0, width - len(raw))
            if any(cell.strip() for cell in row):
                body.append(row)
            if len(body) >= MAX_ROWS:
                break
        return TableData(headers=headers, rows=tuple(body))
    finally:
        workbook.close()


def _find_row(sheet, width: int, values: Sequence[str]) -> int | None:
    wanted = tuple(values)
    for row_number in range(2, sheet.max_row + 1):
        current = tuple(cell_text(sheet.cell(row=row_number, column=column).value) for column in range(1, width + 1))
        if current == wanted:
            return row_number
    return None


def write_xlsx(path: Path, changes: Sequence[RowChange]) -> list[int]:
    """Applies changes in order; returns the positions of changes whose row no longer matches."""

    workbook = load_workbook(path)
    sheet = workbook.active
    width = sheet.max_column
    stale: list[int] = []
    for position, change in enumerate(changes):
        if change.before is None:
            assert change.after is not None
            sheet.append(list(change.after))
            continue
        row_number = _find_row(sheet, width, _padded(change.before, width))
        if row_number is None:
            stale.append(position)
            continue
        if change.after is None:
            sheet.delete_rows(row_number)
            continue
        for column, value in enumerate(_padded(change.after, width), start=1):
            cell = sheet.cell(row=row_number, column=column)
            if cell_text(cell.value) != value:
                cell.value = value
    if len(stale) < len(changes):
        temporary = path.with_name(f".{path.stem}.assistant-tmp.xlsx")
        try:
            workbook.save(temporary)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    workbook.close()
    return stale


def _padded(values: Sequence[str], width: int) -> tuple[str, ...]:
    return tuple(values[:width]) + ("",) * max(0, width - len(values))


def glossary_table(records: Sequence[Mapping[str, object]]) -> TableData:
    return TableData(
        headers=GLOSSARY_HEADERS,
        rows=tuple(
            tuple(str(record.get(key, "") or "") for key in GLOSSARY_HEADERS)
            for record in records
            if isinstance(record, Mapping)
        ),
    )


def apply_glossary(
    records: Sequence[Mapping[str, object]], changes: Sequence[RowChange]
) -> tuple[list[dict[str, object]], list[int]]:
    """Same contract as ``write_xlsx`` over the glossary records; other record fields are kept."""

    updated = [dict(record) for record in records]
    stale: list[int] = []
    for position, change in enumerate(changes):
        if change.before is None:
            assert change.after is not None
            updated.append({**dict(zip(GLOSSARY_HEADERS, change.after)), "enabled": True})
            continue
        index = next(
            (
                index
                for index, record in enumerate(updated)
                if tuple(str(record.get(key, "") or "") for key in GLOSSARY_HEADERS) == tuple(change.before)
            ),
            None,
        )
        if index is None:
            stale.append(position)
        elif change.after is None:
            del updated[index]
        else:
            updated[index] = {**updated[index], **dict(zip(GLOSSARY_HEADERS, change.after))}
    return updated, stale


__all__ = [
    "GLOSSARY_HEADERS",
    "RowChange",
    "TableData",
    "apply_glossary",
    "cell_text",
    "glossary_table",
    "load_xlsx",
    "write_xlsx",
]
