"""All texts of a comic as a spreadsheet, to be changed elsewhere and read back."""

from __future__ import annotations

import os
import zipfile
from collections.abc import Iterable
from dataclasses import astuple, dataclass, fields
from pathlib import Path

from transoria.workflows.comic.project import ComicProjectError


class TableColumnsMissing(ComicProjectError):
    code = "table_columns"


@dataclass(frozen=True)
class Row:
    id: str
    page: str
    kind: str
    speaker: str
    src: str
    dst: str


COLUMNS = tuple(column.name for column in fields(Row))
WIDTHS = (18, 16, 12, 14, 60, 60)


def write_table(path: Path, rows: Iterable[Row]) -> None:
    from openpyxl import Workbook  # noqa: PLC0415
    from openpyxl.styles import Alignment  # noqa: PLC0415

    book = Workbook()
    sheet = book.active
    sheet.append(COLUMNS)
    for letter, width in zip("ABCDEF", WIDTHS, strict=True):
        sheet.column_dimensions[letter].width = width
    for number, row in enumerate(rows, 2):
        for column, value in enumerate(astuple(row), 1):
            cell = sheet.cell(number, column)
            cell.value = _printable(value)
            # A balloon that starts with "=" is not a formula.
            cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    sheet.freeze_panes = "A2"
    partial = path.with_name(f".{path.name}.partial")
    try:
        book.save(partial)
        os.replace(partial, path)
    finally:
        partial.unlink(missing_ok=True)


def write_lines(path: Path, rows: Iterable[Row]) -> None:
    """The original texts alone, one per line, as a source for the glossary tools."""
    path.write_text("".join(f"{' '.join(row.src.split())}\n" for row in rows if row.src.strip()), encoding="utf-8")


def read_table(path: Path) -> list[Row]:
    from openpyxl import load_workbook  # noqa: PLC0415
    from openpyxl.utils.exceptions import InvalidFileException  # noqa: PLC0415

    try:
        book = load_workbook(path, read_only=True, data_only=True)
    except (OSError, KeyError, ValueError, zipfile.BadZipFile, InvalidFileException) as exc:
        raise ComicProjectError(f"This is no table that can be read: {path.name}") from exc
    try:
        rows = book.active.iter_rows(values_only=True) if book.active else iter(())
        heads = [str(value or "").strip().lower() for value in next(rows, ())]
        # Without the originals nothing tells whether it is a table of this comic.
        if not {"id", "src"} <= set(heads):
            raise TableColumnsMissing("The table needs the columns id and src")
        found = []
        for values in rows:
            cells = {head: str(value).strip() for head, value in zip(heads, values, strict=False) if value is not None}
            if cells.get("id"):
                found.append(Row(**{column: cells.get(column, "") for column in COLUMNS}))
        return found
    finally:
        book.close()


def _printable(text: str) -> str:
    return "".join(char for char in text if char in "\t\n\r" or ord(char) >= 32)
