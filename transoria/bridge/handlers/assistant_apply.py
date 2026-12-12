"""Loading a session's workspace, and writing accepted proposals into tasks, files and tables (and back)."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import uuid
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.assistant_store import Session, SessionStore, now
from transoria.domain import Language
from transoria.workflows.translation.review import duplicates_translated_sentence
from transoria.workflows.translation.rules import rule_flag
from transoria.workflows.assistant import epub_ops, exports
from transoria.workflows.assistant.align import align_books, file_sha256, normalize_work_name, original_windows
from transoria.workflows.assistant.relations import relation_lines, relation_rows
from transoria.workflows.assistant.books import backup_copy, load_book, write_book_edits
from transoria.workflows.assistant.tables import (
    RowChange,
    apply_glossary,
    glossary_table,
    load_xlsx,
    write_xlsx,
)
from transoria.workflows.assistant.workspace import BookInfo, TableInfo, Workspace

if TYPE_CHECKING:
    from transoria.bridge.task_service import TaskService

Handler = Callable[[Mapping[str, object]], dict[str, object]]
BOOK_KINDS = frozenset({"task", "epub", "txt"})
TABLE_KINDS = frozenset({"xlsx", "glossary"})


def language(value: object) -> Language | None:
    try:
        return Language(str(value))
    except ValueError:
        return None


@dataclass(frozen=True)
class TaskAccess:
    load_snapshot: Handler
    update_segment: Handler
    regenerate_outputs: Handler


def _task_text_hash(items: Sequence[Mapping[str, object]]) -> str:
    digest = hashlib.sha256()
    for item in items:
        row = [item.get(field, "") for field in ("segment_id", "src", "dst")]
        digest.update(json.dumps(row, ensure_ascii=False).encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def load_workspace(service: "TaskService", sources: Sequence[Mapping[str, object]], tasks: TaskAccess) -> tuple[Workspace, list[str]]:
    """Unreadable sources are reported, not fatal: the rest of the workspace still loads."""

    settings = service.settings_store.load_all()
    default_languages = (
        language(settings.translation.source_language),
        language(settings.translation.target_language),
    )
    books: list[tuple[BookInfo, list[Mapping[str, object]]]] = []
    tables: list[TableInfo] = []
    glossary: list[Mapping[str, object]] = []
    scoped: dict[str, list[Mapping[str, object]]] = {}
    errors: list[str] = []
    for source in sources:
        source_id, kind, label = str(source["id"]), str(source.get("kind")), str(source.get("label", ""))
        path = Path(str(source["path"])) if source.get("path") else None
        role = str(source.get("role") or ("glossary" if kind in TABLE_KINDS else "target"))
        work = str(source.get("work") or normalize_work_name(label or str(source.get("task_id") or "")))
        volume = str(source.get("volume") or "")
        pair_with = str(source.get("pair_with") or "")
        content_hash = str(source.get("content_hash") or "")
        try:
            if kind == "task":
                task_id = str(source.get("task_id", ""))
                snapshot = tasks.load_snapshot({"task_id": task_id})
                metadata = service.cache.load_record(task_id).metadata
                raw_glossary = metadata.get("glossary")
                scoped[source_id] = [item for item in raw_glossary or [] if isinstance(item, Mapping) and rule_flag(item.get("enabled", True))]
                items = [dict(item) for item in snapshot["items"] if isinstance(item, Mapping)]
                # Task sources have no EPUB on disk. Pin the text used by review just as we pin a file edition.
                info = BookInfo(
                    id=source_id,
                    label=label,
                    kind="task",
                    source_language=language(metadata.get("source_language")),
                    target_language=language(metadata.get("target_language")),
                    role=role,
                    work=work,
                    volume=volume,
                    pair_with=pair_with,
                    bilingual=True,
                    content_hash=_task_text_hash(items),
                )
                books.append((info, items))
            elif kind in {"epub", "txt"} and path is not None:
                book = load_book(path)
                actual_hash = file_sha256(path)
                items = [{"segment_id": text.local_id, "src": text.src, "dst": text.dst} for text in book.segments]
                books.append(
                    (
                        BookInfo(
                            source_id,
                            label,
                            kind,
                            *default_languages,
                            path=path,
                            role=role,
                            work=work,
                            volume=volume,
                            pair_with=pair_with,
                            content_hash=actual_hash or content_hash,
                            bilingual=book.bilingual,
                        ),
                        items,
                    )
                )
            elif kind == "xlsx" and path is not None:
                data = load_xlsx(path)
                tables.append(TableInfo(source_id, label, kind, data, path=path, role=role, work=work, content_hash=file_sha256(path)))
            elif kind == "glossary":
                records = [item for item in settings.translation.translation_glossary if isinstance(item, Mapping)]
                tables.append(TableInfo(source_id, label, kind, glossary_table(records), role="glossary", work=work))
                glossary.extend(item for item in records if rule_flag(item.get("enabled", True)))
            else:
                errors.append(f"{label}: unsupported source")
        except (OSError, ValueError, KeyError, BridgeError, zipfile.BadZipFile) as exc:
            errors.append(f"{label}: {exc}")

    records_by_id = {str(record["id"]): record for record in sources}
    for index, (info, items) in enumerate(books):
        rows = relation_rows(records_by_id[info.id].get("core_relations"))
        names = tuple((row["name"], row["translation"]) for row in rows if row["translation"])
        books[index] = (replace(info, core_relations=relation_lines(rows), core_names=names), items)
    by_id = {info.id: (idx, info, items) for idx, (info, items) in enumerate(books)}
    for idx, (info, items) in enumerate(list(books)):
        if info.role != "target" or info.bilingual:
            continue
        ref_tuple = by_id.get(info.pair_with) if info.pair_with else None
        if ref_tuple and ref_tuple[1].role not in {"bilingual_ref", "source_ref"}:
            ref_tuple = None
        if not info.pair_with and records_by_id[info.id].get("reference_path") is None:
            candidates = [entry for entry in by_id.values()
                          if entry[1].role in {"bilingual_ref", "source_ref"}
                          and entry[1].pair_with in {"", info.id}
                          and entry[1].work.casefold() == info.work.casefold() and entry[1].volume == info.volume]
            bilinguals = [entry for entry in candidates if entry[1].role == "bilingual_ref"]
            preferred = bilinguals or candidates
            if len(preferred) == 1:
                ref_tuple = preferred[0]
        if ref_tuple is None:
            if info.pair_with:
                books[idx] = (info, [{**item, "alignment_reliable": False} for item in items])
            continue
        _r_idx, ref_info, ref_items = ref_tuple
        if ref_info.role == "source_ref" and not ref_info.bilingual:
            windows = original_windows(items, ref_items, ref_info.id)
            lang = str(records_by_id[ref_info.id].get("language", ""))
            source_language = {"ko": Language.KOREAN, "ja": Language.JAPANESE}.get(lang, info.source_language)
            books[idx] = (replace(info, pair_with=ref_info.id, source_language=source_language), [
                {**item, "alignment_reliable": False,
                 "source_candidates": windows.get(str(item["segment_id"]), ())} for item in items
            ])
            continue
        alignment = align_books(items, ref_items)
        aligned_items: list[dict[str, object]] = []
        for item in items:
            lid = str(item.get("segment_id", ""))
            hit = alignment.mapping.get(lid)
            if hit is not None and hit.reliable:
                aligned_items.append(
                    {
                        **item,
                        "src": hit.src or str(item.get("src", "")),
                        "ref_segment_id": f"{ref_info.id}/{hit.ref_local_id}",
                        "alignment_reliable": True,
                    }
                )
            else:
                aligned_items.append({**item, "ref_segment_id": "", "alignment_reliable": False})
        books[idx] = (
            replace(
                info,
                pair_with=ref_info.id,
                aligned_matched=alignment.matched,
                aligned_unreliable=alignment.unreliable,
            ),
            aligned_items,
        )

    for table in tables:
        if table.kind != "xlsx":
            continue
        records = [row for row in table.data.glossary_records() if row.get("enabled", True)]
        matching = [info.id for info, _ in books if table.work and table.work.casefold() == info.work.casefold()]
        if matching:
            for book in matching:
                scoped.setdefault(book, []).extend(records)
        else:
            glossary.extend(records)
    return Workspace.build(books, tables, glossary, scoped=scoped), errors


@dataclass
class ApplyResult:
    changes: list[dict[str, object]] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    glossary_changed: bool = False


def _local(segment_id: str) -> str:
    return segment_id.split("/", 1)[1] if "/" in segment_id else segment_id


def _row(values: object) -> tuple[str, ...] | None:
    return tuple(str(item) for item in values) if isinstance(values, list | tuple) else None


def _merge_sentence(before: str, after: str, current: str) -> str | None:
    """Carry one approved sentence edit across changes confined to other sentences."""
    split = r"(?<=[。！？!?\n])"
    old, suggested, live = (re.split(split, text) for text in (before, after, current))
    if len(old) != len(suggested) or len(old) != len(live):
        return None
    changed = [i for i in range(len(old)) if old[i] != suggested[i]]
    if len(changed) != 1:
        return None
    i = changed[0]
    if not old[i].strip() or not suggested[i].strip() or old.count(old[i]) != 1:
        return None
    if live[i] == suggested[i] and live.count(suggested[i]) == 1:
        return current
    if live[i] != old[i] or live.count(old[i]) != 1:
        return None
    live[i] = suggested[i]
    return "".join(live)


def _span(before: str, after: str) -> tuple[int, int, str]:
    start = 0
    while start < min(len(before), len(after)) and before[start] == after[start]:
        start += 1
    end, new_end = len(before), len(after)
    while end > start and new_end > start and before[end - 1] == after[new_end - 1]:
        end -= 1
        new_end -= 1
    return start, end, after[start:new_end]


def alternatives(items: Sequence[dict]) -> list[dict]:
    """Mark overlapping options for display, without persisting transient choices."""
    groups: dict[tuple[str, str], list[tuple[int, int, str]]] = {}
    competing = set()
    for entry in items:
        if (entry.get("kind") != "text" or entry.get("status") != "pending"
                or entry.get("stale") or entry.get("core_conflict")):
            continue
        before = entry["original_dst"]
        if entry.get("conflict_dst", before) != before:
            continue
        start, end, _ = _span(before, entry["suggested_dst"])
        siblings = groups.setdefault((entry["segment_id"], before), [])
        for left, right, other in siblings:
            if start == left or (start < right and left < end):
                competing.update((entry["id"], other))
        siblings.append((start, end, entry["id"]))
    return [{**entry, "alternative": True} if entry["id"] in competing else entry for entry in items]


def _combine_fragments(entries: Sequence[dict[str, object]], current: str) -> list[tuple[dict, str, str]]:
    """Apply non-overlapping spans right to left so original offsets stay valid."""
    spans = []
    for entry in entries:
        before, after = str(entry["original_dst"]), str(entry["suggested_dst"])
        if before != current or "conflict_dst" in entry:
            return []
        spans.append((*_span(before, after), entry))
    steps = []
    boundary = len(current) + 1
    for start, end, replacement, entry in sorted(spans, key=lambda span: span[0], reverse=True):
        if end > boundary or start == boundary:
            return []
        updated = current[:start] + replacement + current[end:]
        if updated == current or duplicates_translated_sentence(current, updated, str(entry.get("src") or "")):
            return []
        steps.append((entry, current, updated))
        boundary = start
        current = updated
    return steps


def reconcile_pending(items: Sequence[dict], changes: Sequence[dict]) -> None:
    """Keep incompatible sibling proposals out of the next bulk action."""
    current = {(c["source"], edit["local_id"]): edit["after"] for c in changes
               if c["kind"] == "text" for edit in c["items"]}
    for item in items:
        if item.get("kind") != "text" or item["status"] != "pending":
            continue
        latest = current.get((item["source"], _local(item["segment_id"])))
        if latest is not None and latest != item["original_dst"]:
            if latest == item["suggested_dst"]:
                item.update(status="accepted", already_current=True)
                item.pop("conflict_dst", None)
            elif "conflict_dst" in item or not _combine_fragments(
                [item, {"original_dst": item["original_dst"], "suggested_dst": latest}], item["original_dst"]
            ):
                item["conflict_dst"] = latest


class Applier:
    """Applies and reverts changes for one session; the caller holds the session's store lock."""

    def __init__(self, service: "TaskService", store: SessionStore, session: Session, tasks: TaskAccess) -> None:
        self.service, self.store, self.session, self.tasks = service, store, session, tasks

    def _backup(self, source: Mapping[str, object]) -> bool:
        """Whether this write should back the source up first; true only once per source."""

        source_id = str(source["id"])
        if self.session.backup is not True or source_id in self.session.backed_up:
            return False
        return True

    def _backup_file(self, source: Mapping[str, object], path: Path) -> None:
        if self._backup(source):
            backup_copy(path)
            self.session.backed_up.append(str(source["id"]))

    def _regenerate(self, task_id: str, backup: bool, result: ApplyResult) -> bool:
        metadata = self.service.cache.load_record(task_id).metadata
        try:
            outcome = self.tasks.regenerate_outputs(
                {"task_id": task_id, "bilingual": bool(metadata.get("bilingual_enabled")), "backup": backup}
            )
        except BridgeError as exc:
            result.warnings.append(f"output files not regenerated: {exc}")
            return False
        failed = outcome.get("failed_files") or []
        if failed:
            result.warnings.append(f"output files not regenerated: {len(failed)} files failed")
        return not failed

    def _write_texts(self, source: Mapping[str, object], edits: Mapping[str, tuple[str, str]], result: ApplyResult) -> set[str]:
        """Writes ``local_id -> (before, after)``; returns the local ids that did not match."""

        kind = source.get("kind")
        backup = self._backup(source)
        revision = None

        def publish(before: str, after: str, ids: list[str]) -> None:
            if self.session.running:
                self.session.text_updates.append((str(source["id"]), before, after, {sid: edits[sid][1] for sid in ids}))

        def record(before: str, after: str, ids: list[str]) -> None:
            nonlocal revision
            self.store.record_text_revision(self.session, str(source["id"]), before, after, ids)
            revision = (before, after, ids)

        if kind == "task":
            task_id = str(source.get("task_id"))
            items = [dict(item) for item in self.tasks.load_snapshot({"task_id": task_id})["items"] if isinstance(item, Mapping)]
            before_hash = _task_text_hash(items)
            by_id = {str(item["segment_id"]): item for item in items}
            stale = set()
            applied = []
            try:
                for local, (before, after) in edits.items():
                    item = by_id.get(local)
                    if item is None or str(item.get("dst", "")) != before:
                        stale.add(local)
                        continue
                    self.tasks.update_segment({"task_id": task_id, "segment_id": local, "dst": after})
                    item["dst"] = after
                    applied.append(local)
            finally:
                if applied:
                    record(before_hash, _task_text_hash(items), applied)
                    publish(*revision)
            if applied and self._regenerate(task_id, backup, result) and backup:
                self.session.backed_up.append(str(source["id"]))
            return stale
        path = Path(str(source.get("path")))
        self._backup_file(source, path)
        stale = write_book_edits(path, edits, record_revision=record)
        if revision:
            publish(*revision)
            with self.session.lock:
                for saved in self.session.sources:
                    if saved.get("id") == source["id"] and saved.get("path") == str(path) and saved.get("content_hash") == revision[0]:
                        saved["content_hash"] = revision[1]
                        break
        return set(stale)

    def _write_rows(self, source: Mapping[str, object], changes: Sequence[RowChange], result: ApplyResult,
                    *, deleted: dict[int, tuple[int, dict[str, object]]] | None = None) -> set[int]:
        if source.get("kind") == "glossary":
            settings = self.service.settings_store.load_all()
            updated, stale = apply_glossary(settings.translation.translation_glossary, changes, deleted=deleted)
            if len(stale) < len(changes):
                self.service.settings_store.save_partial("translation", {"translation_glossary": updated})
                result.glossary_changed = True
            return set(stale)
        path = Path(str(source.get("path")))
        self._backup_file(source, path)
        return set(write_xlsx(path, changes))

    def accept(self, entries: Sequence[dict[str, object]], seq: int, *, allow_merge: bool = True) -> ApplyResult:
        result = ApplyResult()
        by_source: dict[tuple[str, str], list[dict[str, object]]] = {}
        for entry in entries:
            if allow_merge and entry.get("core_conflict"):
                result.skipped.append(str(entry["id"]))
                continue
            if entry.get("stale"):
                result.skipped.append(str(entry["id"]))
                entry.setdefault("conflict_dst", None)
                continue
            by_source.setdefault((str(entry.get("source")), str(entry.get("kind"))), []).append(entry)
        for (source_id, kind), group in by_source.items():
            try:
                source = self.session.source(source_id)
                items = self._accept_group(source, kind, group, result, allow_merge=allow_merge)
            except (OSError, ValueError, BridgeError, zipfile.BadZipFile) as exc:
                result.warnings.append(f"{group[0].get('source_label') or source_id}: {exc}")
                result.skipped.extend(str(entry["id"]) for entry in group)
                continue
            if items:
                result.changes.append(
                    {
                        "id": uuid.uuid4().hex[:12],
                        "at": now(),
                        "seq": seq,
                        "source": source_id,
                        "source_label": source.get("label", ""),
                        "kind": kind,
                        "label": _change_label(kind, group),
                        "items": items,
                    }
                )
        return result

    def _accept_group(
        self, source: Mapping[str, object], kind: str, group: Sequence[dict[str, object]], result: ApplyResult, *, allow_merge: bool
    ) -> list[dict[str, object]]:
        if kind in {"text", "op"} and source.get("kind") in BOOK_KINDS:
            role = str(source.get("role") or "target")
            if role != "target":
                result.warnings.append(f"{source.get('label') or source.get('id')}: 只读参考文件（{role}），不能写入修改")
                result.skipped.extend(str(entry["id"]) for entry in group)
                return []
        if kind == "text":
            if source.get("kind") == "task":
                rows = self.tasks.load_snapshot({"task_id": source["task_id"]})["items"]
                current = {row["segment_id"]: row["dst"] for row in rows}
            else:
                book = load_book(Path(str(source["path"])))
                current = {segment.local_id: segment.dst for segment in book.segments}
            by_location: dict[str, list[dict[str, object]]] = {}
            for entry in group:
                by_location.setdefault(_local(str(entry["segment_id"])), []).append(entry)
            approved = set()
            if allow_merge and any(current.get(key) != row["original_dst"]
                                   for key, entries in by_location.items() for row in entries):
                approved = {
                    (item["local_id"], item["before"], item["after"])
                    for change in self.store.read_changes(self.session)
                    if change.get("kind") == "text" and change.get("source") == source.get("id")
                    for item in change["items"] if not item.get("undone")
                }
            edits = {}
            planned = {}
            for local, entries in by_location.items():
                live = current.get(local)
                steps = []
                if len(entries) > 1 and live is not None and allow_merge:
                    steps = _combine_fragments(entries, live)
                elif len(entries) == 1 and live is not None:
                    entry = entries[0]
                    before, after = str(entry["original_dst"]), str(entry["suggested_dst"])
                    if "conflict_dst" not in entry:
                        if live == after:
                            entry["already_current"] = True
                            continue
                        merged = after if live == before else None
                        if merged is None and allow_merge:
                            merged = _merge_sentence(before, after, live)
                            if merged is None and (local, before, live) in approved:
                                prior = {"original_dst": before, "suggested_dst": live}
                                combined = _combine_fragments([prior, entry], before)
                                if combined:
                                    merged = combined[-1][2]
                        if merged == live:
                            entry["already_current"] = True
                            continue
                        if merged is not None and not duplicates_translated_sentence(live, merged, str(entry.get("src") or "")):
                            steps = [(entry, live, merged)]
                if not steps:
                    for entry in entries:
                        entry["conflict_dst"] = live
                        result.skipped.append(str(entry["id"]))
                    continue
                edits[local] = (live, steps[-1][2])
                planned[local] = steps
            stale = self._write_texts(source, edits, result) if edits else set()
            applied = []
            for local, steps in planned.items():
                for entry, before, after in steps:
                    if local in stale:
                        entry["conflict_dst"] = current[local]
                        result.skipped.append(str(entry["id"]))
                        continue
                    if len(steps) == 1:
                        entry.update(original_dst=before, suggested_dst=after)
                    applied.append({"proposal": entry["id"], "local_id": local, "before": before, "after": after})
            return applied
        if kind == "row":
            if source.get("role") in {"reference", "bilingual_ref", "source_ref"}:
                raise ValueError("只读参考表格不能写入修改")
            changes = [RowChange(before=_row(entry.get("before")), after=_row(entry.get("after")),
                                 headers=tuple(entry.get("headers") or ())) for entry in group]
            deleted = {}
            stale = self._write_rows(source, changes, result, deleted=deleted)
            applied = []
            for position, entry in enumerate(group):
                if position in stale:
                    result.skipped.append(str(entry["id"]))
                else:
                    applied.append({"proposal": entry["id"], "before": entry.get("before"), "after": entry.get("after"),
                                    "headers": entry.get("headers") or [],
                                    **({"row_index": deleted[position][0], "record": deleted[position][1]} if position in deleted else {})})
            return applied
        applied = []
        original_blob = None
        batch_hash = last_hash = ""
        for entry in group:
            path = Path(str(source.get("path")))
            blob_name = f"{uuid.uuid4().hex[:12]}{path.suffix}"
            blob = self.store.blob(self.session, blob_name)
            try:
                operation = str(entry.get("operation"))
                options = entry.get("options") if isinstance(entry.get("options"), Mapping) else {}
                if operation in exports.OPERATIONS:
                    inputs = [Path(str(self.session.source(bid).get("path"))) for bid in options["books"]]
                    output, digest, warning = exports.deliver(operation, inputs, options["hashes"], options["output"])
                    if warning:
                        result.warnings.append(warning)
                    applied.append({"proposal": entry["id"], "output": str(output), "after_hash": digest,
                                    "detail": operation_detail(entry)})
                    continue
                current_hash = file_sha256(path)
                if current_hash != entry.get("target_hash"):
                    # Ordered replacements only depend on the exact bytes of their selected resources.
                    same_batch = original_blob and current_hash == last_hash and batch_hash == entry.get("target_hash")
                    if not (same_batch and operation == "replace_sequence"
                            and _replacement_inputs_unchanged(options, original_blob, path)):
                        raise ValueError("EPUB 版本与预览不一致，请重新预览该操作。")
                blob.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, blob)
                self._backup_file(source, path)
                epub_ops.apply(path, operation, options, expected_hash=current_hash)
            except (OSError, ValueError, BridgeError, zipfile.BadZipFile) as exc:
                blob.unlink(missing_ok=True)
                result.skipped.append(str(entry["id"]))
                result.warnings.append(f"{path.name}: {exc}")
                continue
            if original_blob is None:
                original_blob, batch_hash = blob, current_hash
            last_hash = file_sha256(path)
            applied.append({"proposal": entry["id"], "blob": blob_name, "after_hash": last_hash,
                            "detail": operation_detail(entry)})
        return applied

    def undo(self, change: dict[str, object], proposal_ids: set[str] | None, result: ApplyResult) -> tuple[list[str], list[str]]:
        """Reverts the change's items (all, or those of ``proposal_ids``); returns (reverted, conflicting) proposal ids."""

        source = self.session.source(str(change.get("source")))
        items = [
            item
            for item in change.get("items") or []
            if isinstance(item, dict) and not item.get("undone") and (proposal_ids is None or item.get("proposal") in proposal_ids)
        ]
        if not items:
            return [], []
        kind = change.get("kind")
        if kind == "text":
            inverse: dict[str, tuple[str, str]] = {}
            blocked = set()
            for item in reversed(items):
                local = str(item["local_id"])
                after, before = str(item["after"]), str(item["before"])
                if local in inverse and inverse[local][1] != after:
                    blocked.add(local)
                inverse[local] = (inverse.get(local, (after, before))[0], before)
            for local in blocked:
                inverse.pop(local)
            stale = blocked | (self._write_texts(source, inverse, result) if inverse else set())
            conflicts = {str(item["proposal"]) for item in items if item["local_id"] in stale}
        elif kind == "row":
            reverse = [RowChange(before=_row(item.get("after")), after=_row(item.get("before")),
                                 headers=tuple(item.get("headers") or ()), restore=item.get("record"),
                                 restore_index=item.get("row_index")) for item in reversed(items)]
            stale = self._write_rows(source, reverse, result)
            conflicts = {str(item["proposal"]) for position, item in enumerate(reversed(items)) if position in stale}
        else:
            path = Path(str(source.get("path")))
            conflicts = set()
            for item in reversed(items):
                if item.get("output"):
                    output = Path(str(item["output"]))
                    if output.is_symlink() or not output.is_file() or file_sha256(output) != item["after_hash"]:
                        conflicts.add(str(item["proposal"]))
                    else:
                        output.unlink()
                    continue
                if not path.is_file() or file_sha256(path) != item.get("after_hash"):
                    conflicts.add(str(item["proposal"]))
                    continue
                shutil.copy2(self.store.blob(self.session, str(item["blob"])), path)
        reverted = []
        for item in items:
            if str(item["proposal"]) not in conflicts:
                item["undone"] = True
                reverted.append(str(item["proposal"]))
        if all(item.get("undone") for item in change.get("items") or [] if isinstance(item, dict)):
            change["undone"] = True
        return reverted, sorted(conflicts)


def _replacement_inputs_unchanged(options: Mapping[str, object], original: Path, current: Path) -> bool:
    paths = {path for rule in options["rules"] for path in rule["paths"]}
    with zipfile.ZipFile(original) as before, zipfile.ZipFile(current) as after:
        return bool(paths) and all(path in after.namelist() and before.read(path) == after.read(path) for path in paths)


def operation_detail(entry: Mapping[str, object]) -> dict[str, object]:
    return {key: entry[key] for key in ("operation", "options", "count", "files") if key in entry}


def _change_label(kind: str, group: Sequence[Mapping[str, object]]) -> str:
    named = next((str(entry.get("group")) for entry in group if entry.get("group")), "")
    if kind == "op":
        return str(group[0].get("operation", ""))
    return named


__all__ = ["Applier", "ApplyResult", "BOOK_KINDS", "TABLE_KINDS", "TaskAccess", "language", "load_workspace"]
