"""Private per-card discussion history. Only explicit actions can cross into the main review."""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.handlers.assistant_apply import load_workspace
from transoria.bridge.handlers.assistant_store import (
    Session,
    SessionStore,
    _read_json,
    _write_json,
    now,
)
from transoria.llm.client import LlmRequestError
from transoria.llm.usage import TokenUsage
from transoria.workflows.assistant.discussion import (
    SharedClient,
    checked_edit,
    discuss,
    has_tool_markup,
)
from transoria.workflows.assistant.session import quota_hint


def _card(store: SessionStore, session: Session, key: str) -> dict:
    kind, _, uid = key.partition(":")
    if kind == "proposal" and uid.startswith("unc-"):
        questions, _ = store.read_uncertainties(session)
        rows = [dict(q, id="unc-" + str(q["id"])) for q in questions]
    elif kind == "proposal":
        items, rejected = store.read_proposals(session)
        rows = items + rejected
    elif kind == "question":
        rows, _ = store.read_uncertainties(session)
    else:
        rows = []
    for row in rows:
        expected = str(row.get("id")) + (":" + str(row.get("segment_id")) if kind == "question" else "")
        if expected == uid and row.get("segment_id") and row.get("kind", "text") == "text":
            return row
    raise BridgeError.invalid_argument("找不到对应的建议或存疑，请刷新。")


def _clean_history(thread: dict) -> bool:
    # Old versions stored text tool calls as answers. Read without mutating the cache or replaying the failed turn.
    invalid_answer = False
    messages = []
    for message in thread["messages"]:
        if message["role"] == "assistant" and has_tool_markup(message["text"]):
            if messages and messages[-1]["role"] == "user":
                messages[-1] = {**messages[-1], "failed": True}
            if message is thread["messages"][-1]:
                thread.update(error="上次只收到工具请求，请重新提问。", preview=None)
                invalid_answer = True
        else:
            messages.append(message)
    thread["messages"] = messages
    return invalid_answer


def _direct(session: Session, store: SessionStore, job_id: str, message: str, token: str) -> None:
    with session.command_lock:
        job = store.read_job(session)
        with session.lock:
            if not job or job.id != job_id or job.status not in {"running", "paused"}:
                raise BridgeError.invalid_argument("校对任务已变化，未发送。")
            if session.running and (session.activity.get("job_id") != job_id or session.stop.is_set()):
                raise BridgeError.invalid_argument("任务正在切换，未发送。")
            if not session.running and job.status != "paused":
                raise BridgeError.invalid_argument("当前进程没有运行这个任务。")
            if any(e.get("discussion_instruction") == token for e in session.events):
                return
            seq = len(session.events) + 1
            session.updated_at = now()
            session.events.append(
                {
                    "kind": "user",
                    "at": session.updated_at,
                    "seq": seq,
                    "text": message,
                    "steer_for": job_id,
                    "discussion_instruction": token,
                }
            )
            if session.running:
                session.steering += ((seq, message),)
        store.persist(session)


def _file_versions(sources: list[dict]) -> tuple:
    # Task caches and global glossary data have their own lifetimes. Never cache those snapshots.
    versions = []
    for source in sources:
        if source.get("kind") not in {"epub", "txt", "xlsx"} or not source.get("path"):
            return ()
        try:
            stat = Path(source["path"]).stat()
        except OSError:
            return ()
        versions.append((stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return tuple(versions)


def build_discussion_handler(service, store: SessionStore, tasks, assistant_model, save, identity):
    # Keep only the most recent file workspace for follow-ups. Never share the job's mutable index.
    @lru_cache(maxsize=1)
    def snapshot(session_id: str, records: str, versions: tuple, languages: tuple):
        return load_workspace(service, json.loads(records), tasks)

    def handle(payload: Mapping[str, object]) -> dict:
        session = store.load(expect_string(payload, "session_id"))
        action = expect_string(payload, "action")
        path = session.directory / "discussions.json"
        lock = session.discussion_lock

        def read() -> dict:
            return dict(_read_json(path))

        def write(thread: dict) -> None:
            data = read()
            data[key] = thread
            _write_json(path, data)

        def response(thread: dict) -> dict:
            result = {k: v for k, v in thread.items() if k not in {"by_job", "pending"}}
            result["running"] = key in session.discussions
            if thread.get("pending") and not result["running"]:
                result["error"] = "上次讨论中断，未自动重发。"
            if preview := thread.get("preview"):
                result["preview"] = {k: preview[k] for k in ("before", "after", "reason")}
            return result

        def workspace_for(card: dict, *, fresh: bool = False):
            with session.lock:
                sources = [dict(s) for s in session.sources]
            versions = _file_versions(sources)
            if versions and not fresh:
                translation = service.settings_store.load_all().translation
                languages = (translation.source_language, translation.target_language)
                workspace, warnings = snapshot(
                    session.id, json.dumps(sources, ensure_ascii=False), versions, languages
                )
                if warnings:
                    snapshot.cache_clear()
            else:
                workspace, warnings = load_workspace(service, sources, tasks)
            if versions and versions != _file_versions(sources):
                raise BridgeError.invalid_argument("读取期间文件已变化，请重试。")
            workspace.decisions = tuple(store.read_uncertainties(session)[1])
            anchor = workspace.get(card["segment_id"])
            if not anchor or not workspace.is_editable_book(anchor.book) or anchor.book != card["source"]:
                raise BridgeError.invalid_argument("目标已变化或只读。" + " ".join(warnings[:1]))
            return workspace, anchor

        with lock:
            threads = read()
            if action == "list":
                return {
                    "threads": [
                        {"key": k, "label": t["label"], "running": k in session.discussions}
                        for k, t in sorted(threads.items(), key=lambda item: item[1]["at"], reverse=True)
                    ]
                }
            key = expect_string(payload, "key")
            thread = threads.get(key)
            invalid_answer = thread and _clean_history(thread)
            if action == "get" and thread:
                return response(thread)
            if action == "cancel":
                if not thread:
                    raise BridgeError.invalid_argument("讨论不存在。")
                if key in session.discussions and thread["version"] == payload.get("version"):
                    session.discussions[key].set()
                return response(thread)
            if key in session.discussions:
                raise BridgeError.invalid_argument("这条讨论还在进行中。")
            with session.store_lock:
                card = _card(store, session, key)
                if action in {"send", "generate"}:
                    local = card["segment_id"].split("/", 1)[-1]
                    accepted = [
                        {"before": row["before"], "after": row["after"]}
                        for change in store.read_changes(session)
                        if change.get("kind") == "text" and change.get("source") == card["source"]
                        for row in change["items"] if row.get("local_id") == local and not row.get("undone")
                    ]
                    if accepted:
                        card["accepted_changes"] = accepted[-3:]
            if thread and thread["segment"] != card["segment_id"]:
                raise BridgeError.invalid_argument("当前存疑已指向另一段，请重新选择。")
            if not thread:
                label = str(card.get("question") or card.get("suggested_dst") or card["segment_id"])
                thread = {
                    "version": "",
                    "segment": card["segment_id"],
                    "messages": [],
                    "label": label[:80],
                    "usage": TokenUsage().to_dict(),
                }
            if action == "get":
                return response(thread)
            if payload.get("version") != thread["version"]:
                raise BridgeError.invalid_argument("讨论已更新，请重新打开。")
            token = uuid.uuid4().hex
            if action == "publish":
                preview = thread.get("preview")
                if not preview:
                    raise BridgeError.invalid_argument("没有待发布的建议。")
                revision = session.edit_revision
                workspace, anchor = workspace_for(card, fresh=True)
                if (anchor.dst, anchor.src) != (preview["before"], preview["src"]):
                    raise BridgeError.invalid_argument("原文或译文已变化，请重新生成建议。")
                try:
                    proposal = checked_edit(workspace, anchor, preview["edit"])
                except ValueError as exc:
                    raise BridgeError.invalid_argument(str(exc)) from exc
                if proposal.suggested_dst != preview["after"]:
                    raise BridgeError.invalid_argument("建议内容已变化，请重新生成。")
                saved = save(session, workspace, [proposal], worker=False, expected_revision=revision)
                result = "pending" if saved.pending else "held" if saved.held or saved.questions else "skipped"
                thread.update(version=token, preview=None, result=result)
                write(thread)
                return response(thread)
            if action not in {"send", "generate", "direct"}:
                raise BridgeError.invalid_argument("Unknown discussion action.")
            message = expect_string(payload, "message").strip()
            if not message or len(message) > 20000:
                raise BridgeError.invalid_argument("请输入 1–20000 个字符。")
            if action == "direct":
                if (
                    not thread["messages"]
                    or thread["messages"][-1]["role"] != "assistant"
                    or thread.get("result") == "directed"
                ):
                    raise BridgeError.invalid_argument("请先发起讨论。")
                _direct(session, store, expect_string(payload, "job_id"), message, thread["version"])
                thread.update(version=token, result="directed")
                write(thread)
                return response(thread)
            if session.discussions:
                raise BridgeError.invalid_argument("请等待当前插问完成，或先停止它。")
            model = assistant_model()
            settings = service.settings_store.load_all()
            prompt = identity(settings.assistant, session)
            job = store.read_job(session)
            if job and job.status == "paused" and job.pause_reason in {"quota_exhausted", "auth_failed"}:
                raise BridgeError.invalid_argument(job.recovery_hint or "请先检查模型授权或额度。")
            generate = action == "generate"
            if generate and invalid_answer:
                raise BridgeError.invalid_argument("请先重新提问。")
            if thread.get("pending") and thread["messages"]:
                thread["messages"][-1]["failed"] = True
            thread.update(version=token, pending=True, preview=None, error="", result="", at=now())
            thread["messages"].append({"role": "user", "text": message})
            stop = threading.Event()
            write(thread)
            session.discussions[key] = stop

        def charge(usage: TokenUsage) -> None:
            with lock:
                for name in ("input_tokens", "output_tokens", "cached_input_tokens", "total_tokens"):
                    thread["usage"][name] += getattr(usage, name)
                thread["usage"]["usage_estimated"] |= usage.estimated
                if job:
                    spent = thread.setdefault("by_job", {})
                    spent[job.id] = spent.get(job.id, 0) + usage.total_tokens
                write(thread)

        def check_budget() -> None:
            if stop.is_set():
                raise asyncio.CancelledError
            if job and job.budget_tokens:
                latest = store.read_job(session)
                used = latest.tokens_used if latest and latest.id == job.id else job.tokens_used
                with lock:
                    used += sum(t.get("by_job", {}).get(job.id, 0) for t in read().values())
                if used >= job.budget_tokens:
                    raise ValueError("已达到任务 Token 预算。")

        def trace(record: dict) -> None:
            try:
                with (session.directory / "discussion-requests.jsonl").open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps({"at": now(), "turn": token, "action": action,
                                             "segment_id": card["segment_id"], **record}) + "\n")
            except OSError:
                logging.getLogger(__name__).warning("Could not save discussion diagnostics")

        async def run():
            check_budget()
            workspace, anchor = workspace_for(card)
            client = SharedClient(service.llm_client_factory(), session.slots, before_request=check_budget)
            try:
                request = asyncio.create_task(
                    discuss(
                        client,
                        model,
                        workspace,
                        anchor,
                        card,
                        thread["messages"],
                        identity=prompt,
                        generate=generate,
                        charge=charge,
                        trace=trace,
                        refused=set(job.refused) if job else set(),
                    )
                )
                while not request.done():
                    if stop.is_set():
                        request.cancel()
                        break
                    await asyncio.wait({request}, timeout=0.1)
                return await request
            finally:
                await client.aclose()

        def worker() -> None:
            answer, preview, error = "", None, ""
            try:
                answer, preview = asyncio.run(run())
            except asyncio.CancelledError:
                stop.set()
            except LlmRequestError as exc:
                if isinstance(usage := getattr(exc, "usage", None), TokenUsage):
                    charge(usage)
                error = quota_hint(exc) or str(exc)[:500]
            except Exception as exc:  # noqa: BLE001 - record failures on this discussion only
                error = str(exc)[:500] or type(exc).__name__
            finally:
                with lock:
                    session.discussions.pop(key, None)
                    thread.update(pending=False, error=error, result="stopped" if stop.is_set() else "")
                    if answer and not stop.is_set():
                        thread["messages"].append({"role": "assistant", "text": answer})
                        thread["preview"] = preview
                    else:
                        thread["messages"][-1]["failed"] = True
                    write(thread)

        threading.Thread(target=worker, daemon=True, name="assistant-discussion").start()
        with lock:
            return response(thread)

    return handle
