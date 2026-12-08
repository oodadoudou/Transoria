"""Whole-book EPUB clean-ups the assistant may propose, run through the EPUB editor."""

from __future__ import annotations

import inspect
import json
from collections import Counter
from collections.abc import Mapping
from pathlib import Path

from transoria.tools.epub_cleanup import SCRIPT_TARGETS
from transoria.tools.epub_content import ContentSession
from transoria.tools.epub_editor_tools import run_tool
from transoria.tools.epub_metadata import read_epub_metadata, apply_epub_metadata
from transoria.utils.files import file_sha256, stage_revision

OPERATIONS: dict[str, str] = {
    "chinese_script": "convert Chinese script; option conversion is one of " + ", ".join(SCRIPT_TARGETS),
    "clean_spans": "unwrap span tags that carry no used class or attribute",
    "cleanup_css": "remove CSS rules no document uses",
    "remove_bilingual": "drop the original-text copies of a bilingual book, keeping the translation",
    "swap_bilingual": "put the translation before the original in a bilingual book",
}
# Only operations on the selected archive belong here. Host imports, exports and
# executable paths belong to the desktop file picker, never to a model call.
BATCH_TOOLS = {
    "images": "optimize images (optional quality, max_dimension)",
    "fonts": "subset embedded fonts",
    "replace_sequence": "ordered rules [{query,replacement,paths,case_sensitive?,ignore_markup?}]",
    "transform_css": "paths and rules [{property,action,value?,target?,operator?,match?}]",
    "transform_html": "paths and rules [{selector,action,value?,target?}]",
}
STRUCTURE = {
    "create_chapter": "path, title, body_text, optional after_path",
    "split_chapter": "path, target, index from split_points",
    "split_style": "path, target, index from style_split_points",
    "merge_resources": "paths in reading order",
    "copy_resources": "paths",
    "rename_resource": "path, target",
    "delete_resources": "paths",
    "set_toc": "entries [{label,href,depth}]",
    "generate_toc": "optional source (headings/files/xpath), patterns",
    "generate_toc_page": "title",
}
EDITOR_ACTIONS = {"set_cover": "path of existing image", "embed_font": "path, family, style_path", "upgrade": "upgrade EPUB 2 to EPUB 3"}
OPERATIONS["set_metadata"] = "title, author and/or description"
OPERATIONS.update(BATCH_TOOLS)
OPERATIONS.update(STRUCTURE)
OPERATIONS.update(EDITOR_ACTIONS)
MAX_ISSUES = 30


def inspect_book(path: Path, view: str, resource: str, offset: int) -> str:
    if view == "tools":
        return "\n".join(f"{key}: {value}" for key, value in OPERATIONS.items())
    if view == "metadata":
        metadata = read_epub_metadata(path)
        fields = {"title": metadata.title, "authors": metadata.authors, "description": metadata.description, "cover": metadata.cover_archive_path}
        return json.dumps(fields, ensure_ascii=False)[:5000]
    session = ContentSession.open(str(path))
    if view == "read":
        content = str(session.read(resource)["content"])
        offset = min(offset, len(content))
        return f"{resource} chars {offset}-{min(offset + 5000, len(content))}/{len(content)}\n" + content[offset:offset + 5000]
    if view in {"files", "spine", "toc"}:
        rows = getattr(session, view)
    elif view in {"anchors", "split_points", "style_split_points", "references"}:
        method = "resource_references" if view == "references" else view
        rows = getattr(session, method)(resource)
    elif view == "text_report":
        rows = run_tool(session, view, {}).get("rows", [])
    else:
        raise ValueError("Unknown EPUB inspection view")
    page = [json.dumps(row, ensure_ascii=False)[:500] for row in rows[offset:offset + 12]]
    return "\n".join([*page, f"rows {offset}-{offset + len(page)} of {len(rows)}"])


def _stage(session: ContentSession, name: str, options: Mapping[str, object], *, apply: bool) -> dict:
    if name not in OPERATIONS:
        raise ValueError("Unknown EPUB operation")
    if name in STRUCTURE:
        method = getattr(session, name)
        if "preview_only" in options:
            raise ValueError("preview_only is managed by the editor")
        try:
            inspect.signature(method).bind(**options)
        except TypeError as exc:
            raise ValueError(str(exc)) from exc
        for key, value in options.items():
            if key == "entries":
                valid = isinstance(value, list) and all(isinstance(item, dict) for item in value)
            elif key in {"paths", "patterns"}:
                valid = isinstance(value, list) and all(isinstance(item, str) for item in value)
            elif key == "index":
                valid = type(value) is int
            else:
                valid = isinstance(value, str)
            if not valid:
                raise ValueError(f"Invalid argument for {name}: {key}")
        method(**options)
    elif name in EDITOR_ACTIONS:
        keys = {"set_cover": {"path"}, "embed_font": {"path", "family", "style_path"}, "upgrade": set()}[name]
        if set(options) != keys or not all(isinstance(v, str) for v in options.values()):
            raise ValueError(f"{name} requires {', '.join(sorted(keys)) or 'no options'}")
        run_tool(session, name, dict(options))
    else:
        allowed = {
            "chinese_script": {"conversion"}, "images": {"quality", "max_dimension"},
            "replace_sequence": {"rules"}, "transform_html": {"paths", "rules"}, "transform_css": {"paths", "rules"},
        }.get(name, set())
        if set(options) - allowed:
            raise ValueError(f"Unsupported option for {name}")
        planned = run_tool(session, name, {**options, "apply": False})
        if not apply:
            return planned
        return run_tool(session, name, {**options, "apply": True, "fingerprint": planned.get("fingerprint")})
    return run_tool(session, "diff", {})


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

    if operation == "set_metadata":
        if not options or set(options) - {"title", "author", "description"} or not all(isinstance(v, str) for v in options.values()):
            raise ValueError("Provide title, author or description as text")
        old = read_epub_metadata(path)
        fields = {"title": old.title, "author": ", ".join(old.authors), "description": old.description}
        count = sum(value.strip() != fields[key] for key, value in options.items() if value.strip() or key == "description")
        return count, [old.package_path] if count else []
    session = ContentSession.open(str(path))
    result = _stage(session, operation, options, apply=False)
    rows = result.get("rows") or []
    if operation in {"images", "fonts"}:
        rows = [row for row in rows if row.get("after_size", 0) < row.get("before_size", 0)]
    files = [str(row["path"]) for row in rows if isinstance(row, Mapping) and row.get("path")]
    return int(result.get("count") or 0), files


def apply(path: Path, operation: str, options: Mapping[str, object], *, expected_hash: str = "") -> int:
    if operation == "set_metadata":
        count, _ = preview(path, operation, options)
        if count:
            with stage_revision(path, expected_hash or file_sha256(path)) as staged:
                apply_epub_metadata(path, staged, **options)
        return count
    session = ContentSession.open(str(path))
    if expected_hash and file_sha256(path) != expected_hash:
        raise ValueError("EPUB 版本已变化，请重新预览该操作。")
    result = _stage(session, operation, options, apply=True)
    if session.dirty:
        session.save(str(path), overwrite=True)
    return int(result.get("count") or 0)


__all__ = ["OPERATIONS", "apply", "check", "preview"]
