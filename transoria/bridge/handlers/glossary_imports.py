"""``glossary.import_rules`` bridge handler.

Reads a glossary file from disk (JSON or XLSX) and returns a list of
``{src, dst, info, regex, case_sensitive, enabled}`` entries the frontend
can splice into its in-memory glossary store.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Mapping

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.router import BridgeRouter
from transoria.formats.text import decode_text_bytes
from transoria.workflows.glossary_review.loader import SOURCE_HEADERS, TARGET_HEADERS, INFO_HEADERS, FREQUENCY_HEADERS
from transoria.workflows.translation.rules import rule_flag
from transoria.workflows.glossary.exporters import is_glossary_text_artifact


def _entry_from_record(raw: object) -> dict[str, object] | None:
    """Coerce one row of an imported glossary into the wire shape.

    Both ``src`` and ``dst`` must be non-empty after trimming —
    earlier versions accepted rows with one side empty, which seeded
    blank terms (rules that match the empty string or replace
    everything with ``""``) into the user's glossary table.
    """

    if not isinstance(raw, Mapping):
        return None
    src = str(raw.get("src") or "").strip()
    dst = str(raw.get("dst") or "").strip()
    if not src or not dst:
        return None
    info_value = raw.get("info") or raw.get("type") or raw.get("description") or ""
    # Frequency is preserved when the source carries it (typical for
    # the glossary-extraction xlsx) so the UI can sort by occurrence
    # count after import. User-authored glossaries without the column
    # default to 0; the UI treats that as "unknown / not measured".
    frequency_raw = raw.get("frequency", 0)
    try:
        frequency = max(0, int(frequency_raw))
    except (TypeError, ValueError):
        frequency = 0
    return {
        "src": src,
        "dst": dst,
        "info": str(info_value).strip(),
        "regex": rule_flag(raw.get("regex", False)),
        "case_sensitive": rule_flag(raw.get("case_sensitive", False)),
        "enabled": rule_flag(raw.get("enabled", True)),
        "frequency": frequency,
    }


def _parse_json(path: Path) -> list[dict[str, object]]:
    # Reuse the txt parser's tolerant cascade so legacy-encoded JSON
    # exports (cp949, gbk, …) load without forcing the user to re-save
    # as UTF-8. The two-try utf-8 / utf-8-sig path that lived here
    # silently failed for any other encoding.
    text, _ = decode_text_bytes(path.read_bytes())
    payload = json.loads(text)
    if not isinstance(payload, list):
        raise BridgeError.invalid_argument(
            "glossary JSON must be an array of entries.",
            details={"path": str(path)},
        )
    out: list[dict[str, object]] = []
    for raw in payload:
        entry = _entry_from_record(raw)
        if entry is not None:
            out.append(entry)
    return out


def _parse_xlsx(path: Path) -> list[dict[str, object]]:
    try:
        from openpyxl import load_workbook  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BridgeError(
            "bridge.io_error",
            "openpyxl is required to import XLSX glossaries.",
            retryable=False,
        ) from exc
    workbook = load_workbook(path, read_only=True, data_only=True)
    aliases = {alias: key for key, names in (
        ("src", SOURCE_HEADERS), ("dst", TARGET_HEADERS), ("info", INFO_HEADERS | {"note", "备注", "说明"}),
        ("frequency", FREQUENCY_HEADERS),
    ) for alias in names}
    try:
        if workbook.active is None:
            return []
        rows = workbook.active.iter_rows(values_only=True)
        headers = [str(value or "").strip().lower() for value in next(rows, ())]
        keys = [aliases.get(header, header) for header in headers]
        result = []
        for row in rows:
            record = dict(zip(keys, row))
            entry = _entry_from_record(record)
            if entry is not None:
                result.append(entry)
        return result
    finally:
        workbook.close()


def import_rules(payload: Mapping[str, object]) -> dict[str, object]:
    path_str = expect_string(payload, "path")
    path = Path(path_str)
    if not path.exists():
        raise BridgeError.not_found(
            f"glossary file does not exist: {path_str!r}",
            details={"path": path_str},
        )
    suffix = path.suffix.lower()
    try:
        if suffix in (".json",):
            entries = _parse_json(path)
        elif suffix in (".xlsx",):
            entries = _parse_xlsx(path)
        else:
            raise BridgeError.invalid_argument(
                f"unsupported glossary format: {suffix or 'unknown'}",
                details={"path": path_str, "suffix": suffix},
            )
    except json.JSONDecodeError as exc:
        raise BridgeError(
            "bridge.io_error",
            f"glossary JSON is malformed: {exc}",
            retryable=False,
            details={"path": path_str},
        ) from exc
    except OSError as exc:
        raise BridgeError(
            "bridge.io_error",
            f"cannot read glossary file: {exc}",
            retryable=True,
            details={"path": path_str},
        ) from exc
    return {"entries": entries}


def _coerce_export_entries(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list):
        raise BridgeError.invalid_argument(
            "entries must be a list of objects.",
            field="entries",
        )
    out: list[dict[str, object]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        try:
            frequency = max(0, int(item.get("frequency", 0) or 0))
        except (TypeError, ValueError):
            frequency = 0
        out.append(
            {
                "src": str(item.get("src", "")),
                "dst": str(item.get("dst", "")),
                "info": str(item.get("info", "")),
                "regex": rule_flag(item.get("regex", False)),
                "case_sensitive": rule_flag(item.get("case_sensitive", False)),
                "enabled": rule_flag(item.get("enabled", True)),
                "frequency": frequency,
            }
        )
    return out


def _write_json(path: Path, entries: list[dict[str, object]]) -> None:
    path.write_text(
        json.dumps(entries, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _write_xlsx(path: Path, entries: list[dict[str, object]]) -> None:
    try:
        from openpyxl import Workbook  # type: ignore[import-not-found]
    except ImportError as exc:
        raise BridgeError(
            "bridge.io_error",
            "openpyxl is required to export XLSX glossaries.",
            retryable=False,
        ) from exc
    workbook = Workbook()
    sheet = workbook.active
    headers = (
        "src",
        "dst",
        "info",
        "regex",
        "case_sensitive",
        "enabled",
        "frequency",
    )
    sheet.append(headers)
    for entry in entries:
        sheet.append(tuple(entry.get(key, "") for key in headers))
    workbook.save(path)


def export_rules(payload: Mapping[str, object]) -> dict[str, object]:
    path_str = expect_string(payload, "path")
    path = Path(path_str)
    suffix = path.suffix.lower()
    if suffix == "":
        path = path.with_suffix(".json")
        suffix = ".json"
    if suffix not in (".json", ".xlsx"):
        raise BridgeError.invalid_argument(
            f"unsupported export format: {suffix}",
            details={"path": path_str, "suffix": suffix},
        )
    entries = _coerce_export_entries(payload.get("entries"))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if suffix == ".json":
            _write_json(path, entries)
        else:
            _write_xlsx(path, entries)
    except OSError as exc:
        raise BridgeError(
            "bridge.io_error",
            f"cannot write glossary file: {exc}",
            retryable=True,
            details={"path": str(path)},
        ) from exc
    return {"path": str(path), "count": len(entries)}


def _presets_dir(cache_root: Path) -> Path:
    return cache_root / "glossary_presets"


def list_presets_factory(cache_root: Path):
    def list_presets(_payload: Mapping[str, object]) -> dict[str, object]:
        directory = _presets_dir(cache_root)
        out: list[dict[str, object]] = []
        if directory.exists() and directory.is_dir():
            for entry_path in sorted(directory.iterdir()):
                if not entry_path.is_file():
                    continue
                if entry_path.suffix.lower() != ".json":
                    continue
                try:
                    entries = _parse_json(entry_path)
                except (BridgeError, OSError, json.JSONDecodeError):
                    continue
                out.append(
                    {
                        "id": entry_path.stem,
                        "name": entry_path.stem.replace("-", " ").replace(
                            "_", " "
                        ),
                        "entry_count": len(entries),
                        "entries": entries,
                    }
                )
        return {"directory": str(directory), "presets": out}

    return list_presets


def read_folder_background(payload: Mapping[str, object]) -> dict[str, object]:
    """Collect the novel notes a user keeps as Markdown beside the source files."""

    folder = Path(expect_string(payload, "folder")).expanduser()
    if not folder.is_dir():
        return {"text": "", "files": []}
    paths = sorted(
        (
            path
            for path in folder.iterdir()
            if path.is_file()
            and path.suffix.lower() == ".md"
            and not path.name.startswith((".", "~$"))
            and not is_glossary_text_artifact(path)
        ),
        key=lambda path: path.name.casefold(),
    )
    texts: list[str] = []
    for path in paths:
        try:
            text, _ = decode_text_bytes(path.read_bytes())
        except OSError:
            continue
        if text.strip():
            texts.append(text.strip())
    return {"text": "\n\n".join(texts), "files": [str(path) for path in paths]}


def register(router: BridgeRouter, *, cache_root: Path) -> None:
    router.register("glossary.import_rules", import_rules)
    router.register("glossary.export_rules", export_rules)
    router.register("glossary.list_presets", list_presets_factory(cache_root))
    router.register("glossary.read_folder_background", read_folder_background)


__all__ = ["register", "import_rules", "export_rules", "list_presets_factory"]
