"""Whole-book EPUB clean-ups the assistant may propose, run through the EPUB editor."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from transoria.tools.epub_cleanup import SCRIPT_TARGETS
from transoria.tools.epub_content import ContentSession
from transoria.tools.epub_editor_tools import run_tool

OPERATIONS: dict[str, str] = {
    "chinese_script": "convert Chinese script; option conversion is one of " + ", ".join(SCRIPT_TARGETS),
    "clean_spans": "unwrap span tags that carry no used class or attribute",
    "cleanup_css": "remove CSS rules no document uses",
    "remove_bilingual": "drop the original-text copies of a bilingual book, keeping the translation",
    "swap_bilingual": "put the translation before the original in a bilingual book",
}
MAX_ISSUES = 30


def _options(operation: str, options: Mapping[str, object]) -> dict[str, object]:
    if operation not in OPERATIONS:
        raise ValueError(f"operation must be one of {', '.join(OPERATIONS)}")
    if operation == "chinese_script":
        conversion = str(options.get("conversion", ""))
        if conversion not in SCRIPT_TARGETS:
            raise ValueError(f"conversion must be one of {', '.join(SCRIPT_TARGETS)}")
        return {"conversion": conversion}
    return {}


def check(path: Path) -> str:
    session = ContentSession.open(str(path))
    issues = run_tool(session, "issues", {})
    rows = issues.get("rows") or []
    kinds = Counter(str(row.get("kind")) for row in rows)
    lines = [
        f"files: {len(session.files)}, reading order: {len(session.spine)}, toc entries: {len(session.toc)}",
        f"issues: {issues.get('count', 0)}" + (f" ({', '.join(f'{kind} {count}' for kind, count in kinds.most_common())})" if kinds else ""),
    ]
    lines.extend(f"{row.get('path')}:{row.get('line')} [{row.get('kind')}] {row.get('message')}" for row in rows[:MAX_ISSUES])
    return "\n".join(lines)


def preview(path: Path, operation: str, options: Mapping[str, object]) -> tuple[int, list[str]]:
    """How many changes the operation makes, and in which files."""

    session = ContentSession.open(str(path))
    result = run_tool(session, operation, {**_options(operation, options), "apply": False})
    files = [str(row.get("path")) for row in result.get("rows") or [] if isinstance(row, Mapping)]
    return int(result.get("count") or 0), files


def apply(path: Path, operation: str, options: Mapping[str, object]) -> int:
    session = ContentSession.open(str(path))
    settings = _options(operation, options)
    planned = run_tool(session, operation, {**settings, "apply": False})
    result = run_tool(session, operation, {**settings, "apply": True, "fingerprint": planned.get("fingerprint")})
    if session.dirty:
        session.save(str(path), overwrite=True)
    return int(result.get("count") or 0)


__all__ = ["OPERATIONS", "apply", "check", "preview"]
