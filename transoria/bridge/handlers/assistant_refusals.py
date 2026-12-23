"""Local review of isolated provider refusals, outside model coverage."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.handlers.assistant_apply import (
    Applier,
    TaskAccess,
    load_workspace,
    reconcile_pending,
)
from transoria.bridge.handlers.assistant_store import Session, SessionStore
from transoria.workflows.assistant.job import JobState, changed_versions
from transoria.workflows.assistant.workspace import Workspace


def _workspace(service, store: SessionStore, session: Session, tasks: TaskAccess, job: JobState) -> Workspace:
    with session.lock:
        sources = [dict(src) for src in session.sources]
    workspace, errors = load_workspace(service, sources, tasks)
    store.reconcile_text_revisions(session, job, workspace)
    if changed_versions(job, workspace) or job.changed_sources:
        raise BridgeError.invalid_argument("书稿在校对之外被改动过，请发送“继续”核对版本。")
    for sid in job.refused:
        seg = workspace.get(sid)
        if not seg or not workspace.is_editable_book(seg.book):
            raise BridgeError.invalid_argument("被拒段落已变化或只读，请核对文件。" + " ".join(errors[:1]))
    return workspace


def _passages(job: JobState, workspace: Workspace) -> list[dict]:
    rows = []
    for sid in sorted(job.refused, key=workspace.position.__getitem__):
        seg = workspace.get(sid)
        book = workspace.books[seg.book]
        resolution = job.refusal_resolutions.get(sid)
        source = seg.src or "\n".join(ref.dst for ref_id in seg.source_candidates if (ref := workspace.get(ref_id)))
        rows.append({
            "segment_id": sid, "book": book.label, "src": source, "dst": seg.dst,
            "reliable": bool(seg.src and seg.alignment_reliable and not seg.source_candidates),
            "status": "skipped" if resolution == "skipped" else "edited" if resolution else "open",
        })
    return rows


def handle_refusal(service, store: SessionStore, session: Session, tasks: TaskAccess,
                   payload: Mapping[str, object]) -> dict:
    action = payload["action"]
    with session.store_lock:
        job = store.read_job(session)
        if not job or job.id != payload.get("job_id"):
            raise BridgeError.invalid_argument("校对任务已变化，请刷新。")
        if action != "refusals" and (session.running or job.status not in {"paused", "partial", "completed"}):
            raise BridgeError.invalid_argument("请先暂停校对任务。")
        workspace = _workspace(service, store, session, tasks, job)
        if action == "refusals":
            return {"job": job.snapshot(), "passages": _passages(job, workspace), "warnings": []}
        sid = expect_string(payload, "segment_id")
        seg = workspace.get(sid)
        if sid not in job.refused or not seg or payload.get("expected_dst") != seg.dst:
            raise BridgeError.invalid_argument("段落已变化，请重新打开核对。")
        prior = job.refusal_resolutions.get(sid)
        warnings = []
        if action == "restore_refused" and prior == "skipped":
            resolution = ""
        elif prior:
            raise BridgeError.invalid_argument("该段落已处理，请刷新。")
        elif action == "skip_refused":
            resolution = "skipped"
        elif action == "edit_refused":
            if session.backup is None:
                raise BridgeError.invalid_argument("请先选择是否备份原文件。")
            text = expect_string(payload, "dst")
            if not text.strip() or text == seg.dst:
                raise BridgeError.invalid_argument("请填写修改后的译文。")
            resolution = "refused-" + uuid.uuid4().hex
            entry = {
                "id": resolution, "kind": "text", "source": seg.book, "segment_id": sid,
                "original_dst": seg.dst, "suggested_dst": text, "src": seg.src,
                "issue": "other", "reason": "手动修改被拒段落",
            }
            with session.lock:
                seq = len(session.events)
            result = Applier(service, store, session, tasks).accept([entry], seq, allow_merge=False)
            if not result.changes:
                raise BridgeError.invalid_argument(" ".join(result.warnings) or "未写入修改，请重新核对当前译文。")
            warnings = result.warnings
            store.write_changes(session, [*store.read_changes(session), *result.changes])
            items, rejected = store.read_proposals(session)
            items = reconcile_pending(items, result.changes, rejected, [entry])
            store.write_proposals(session, items, rejected)
        else:
            raise BridgeError.invalid_argument("该段落尚未跳过。")
        job.update_refusal(workspace, sid, resolution)
        store.write_job(session, job)
        rows = _passages(job, workspace)
        if action == "edit_refused":
            next(row for row in rows if row["segment_id"] == sid)["dst"] = result.changes[0]["items"][0]["after"]
    store.persist(session)
    return {"job": job.snapshot(), "passages": rows, "warnings": warnings}


def reopen_refusals(service, store: SessionStore, session: Session, tasks: TaskAccess,
                    job: JobState, reverted: Sequence[str]) -> None:
    restored = [sid for sid, value in job.refusal_resolutions.items() if value in reverted]
    if restored:
        workspace, _ = load_workspace(service, session.sources, tasks)
        store.reconcile_text_revisions(session, job, workspace)
        for sid in restored:
            job.update_refusal(workspace, sid, "")
        store.write_job(session, job)
