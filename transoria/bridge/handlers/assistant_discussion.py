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
from transoria.bridge.handlers.assistant_log import SessionLog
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
from transoria.workflows.assistant.holds import next_place
from transoria.workflows.assistant.relations import relation_lines, relation_rows
from transoria.workflows.assistant.session import quota_hint


def _keys(key: str) -> list[str]:
    if not key.startswith("batch:"):
        return [key]
    try:
        keys = json.loads(key[6:])
    except ValueError:
        keys = None
    if (not isinstance(keys, list) or len(keys) < 2
            or not all(isinstance(k, str) and k.startswith(("question:", "proposal:")) for k in keys)
            or len(keys) != len(set(keys))):
        raise BridgeError.invalid_argument("请选择不同的建议或存疑。")
    return keys


def _cards(store: SessionStore, session: Session, keys: list[str]) -> list[dict]:
    index = {}
    if any(k.startswith("proposal:") for k in keys):
        items, rejected = store.read_proposals(session)
        index.update({"proposal:" + p["id"]: p for p in [*items, *rejected] if p.get("kind") == "text"})
    if any(k.startswith(("question:", "proposal:unc-")) for k in keys):
        for q in store.read_uncertainties(session)[0]:
            if q.get("alignment_end_id") and q["alignment_end_id"] != q["segment_id"]:
                continue
            index[f"question:{q['id']}:{q['segment_id']}"] = q
            index["proposal:unc-" + q["id"]] = q
    if not all(key in index and index[key].get("segment_id") for key in keys):
        raise BridgeError.invalid_argument("找不到对应的建议或存疑，请刷新。")
    return [index[key] for key in keys]


def _public_preview(preview: dict) -> dict:
    return {k: v for k, v in preview.items() if k in {"before", "after", "reason", "verdict", "status"}}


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


def build_discussion_handler(service, store: SessionStore, tasks, assistant_model, save, identity, resolve):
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
            result["messages"] = [{k: v for k, v in msg.items() if k != "drafts"} for msg in thread["messages"]]
            result["running"] = key in session.discussions
            if thread.get("pending") and not result["running"]:
                result["error"] = "上次讨论中断，未自动重发。"
            if preview := thread.get("preview"):
                if "results" in preview:
                    result.pop("preview")
                    result["results"] = [_public_preview(r) for r in preview["results"]]
                else:
                    result["preview"] = _public_preview(preview)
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
            if thread and (draft := thread.get("preview")):
                rows = draft.get("results", [draft])
                if any(row.get("applied_id") for row in rows):
                    accepted_ids = {row["id"] for row in store.read_proposals(session)[0]
                                    if row.get("status") == "accepted"}
                    for row in rows:
                        if row.get("applied_id") and row["applied_id"] not in accepted_ids:
                            row.pop("status", None)
                            row.pop("applied_id")
                            if thread.get("result") == "applied":
                                thread["result"] = ""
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
            keys = _keys(key)
            approving = action in {"apply", "publish"}
            number = payload.get("number", 1)
            if approving and (type(number) is not int or not 1 <= number <= len(keys)):
                raise BridgeError.invalid_argument("无效的建议编号。")
            with session.store_lock:
                cards = _cards(store, session, [keys[number - 1]] if approving else keys)
                card = cards[0]
                if action in {"send", "generate"}:
                    changes = store.read_changes(session)
                    for item in cards:
                        local = item["segment_id"].split("/", 1)[-1]
                        accepted = [
                            {"before": row["before"], "after": row["after"]}
                            for change in changes
                            if change.get("kind") == "text" and change.get("source") == item["source"]
                            for row in change["items"] if row.get("local_id") == local and not row.get("undone")
                        ]
                        if accepted:
                            item["accepted_changes"] = accepted[-3:]
            if thread and not approving and thread["segment"] != card["segment_id"]:
                raise BridgeError.invalid_argument("当前存疑已指向另一段，请重新选择。")
            if not thread:
                label = str(card.get("question") or card.get("suggested_dst") or card["segment_id"])
                thread = {
                    "version": "",
                    "segment": card["segment_id"],
                    "messages": [],
                    "label": (f"{len(keys)} · " if len(keys) > 1 else "") + label[:80],
                    "usage": TokenUsage().to_dict(),
                }
            if action == "get":
                return response(thread)
            if payload.get("version") != thread["version"]:
                raise BridgeError.invalid_argument("讨论已更新，请重新打开。")
            token = uuid.uuid4().hex
            if approving:
                preview = thread.get("preview") or {}
                if len(keys) > 1:
                    results = preview.get("results", [])
                    preview = results[number - 1] if len(results) == len(keys) else {}
                if not preview.get("edit") or preview.get("status"):
                    raise BridgeError.invalid_argument("没有可采纳的建议。")
                revision = session.edit_revision
                workspace, anchor = workspace_for(card, fresh=True)
                if (anchor.dst, anchor.src) != (preview["before"], preview["src"]):
                    raise BridgeError.invalid_argument("原文或译文已变化，请重新提问。")
                try:
                    proposal = checked_edit(workspace, anchor, preview["edit"])
                except ValueError as exc:
                    raise BridgeError.invalid_argument(str(exc)) from exc
                if proposal.suggested_dst != preview["after"]:
                    raise BridgeError.invalid_argument("建议内容已变化，请重新提问。")
                with session.store_lock:
                    if action == "apply":
                        if session.backup is None:
                            raise BridgeError.invalid_argument("请先选择是否备份原文件。")
                        current = _cards(store, session, [keys[number - 1]])[0]
                        if current.get("hold"):
                            raise BridgeError.invalid_argument("请先确认这组译名的对应关系。")
                        if keys[number - 1].startswith("question:") and current["status"] != "open":
                            raise BridgeError.invalid_argument("此存疑已处理。")
                    answering = card["id"] if action == "apply" and keys[number - 1].startswith("question:") else ""
                    saved = save(session, workspace, [proposal], worker=False, expected_revision=revision, answering=answering)
                    result = "pending" if saved.pending else "held" if saved.held or saved.questions else "skipped"
                    if action == "apply" and result != "held":
                        def matches(row):
                            return (row.get("status") == "pending" and row.get("segment_id") == anchor.segment_id
                                    and row.get("original_dst") == anchor.dst and row.get("suggested_dst") == preview["after"]
                                    and not row.get("stale") and "conflict_dst" not in row and not row.get("core_conflict"))

                        matching = [p for p in store.read_proposals(session)[0] if matches(p)]
                        if len(matching) != 1:
                            raise BridgeError.invalid_argument("建议与已有决定冲突或已被处理，请重新核对。")
                        pid = matching[0]["id"]
                        outcome = resolve({"session_id": session.id, "action": "accept", "ids": [pid]}, answering=answering)
                        if outcome["skipped"] or not any(p["id"] == pid and p["status"] == "accepted"
                                                         for p in outcome["proposals"]):
                            raise BridgeError.invalid_argument(" ".join(outcome["warnings"]) or "未应用，请重新核对译文。")
                        if keys[number - 1].startswith("question:"):
                            questions, decisions = store.read_uncertainties(session)
                            question = next(q for q in questions if q["id"] == card["id"])
                            question.update(status="edited", resolution=preview["after"], resolved_by=pid)
                            if following := next_place(
                                    question, lambda sid: row.dst if (row := workspace.get(sid)) else None):
                                questions.append(following)
                            store.write_uncertainties(session, questions, decisions)
                        result = "applied"
                        preview["applied_id"] = pid
                        thread["error"] = " ".join(outcome["warnings"])
                if len(keys) == 1 and action == "publish":
                    thread["preview"] = None
                else:
                    preview["status"] = result
                thread.update(version=token, result=result if len(keys) == 1 else "")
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

        def live_relations(books: set[str]) -> dict[str, tuple[str, ...]]:
            with session.lock:
                return {bid: relation_lines(relation_rows(session.source(bid).get("core_relations"))) for bid in books}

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
                        others=tuple(cards[1:]), live_relations=live_relations,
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
                with SessionLog(session, "discussion").scope():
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
                        reply = {"role": "assistant", "text": answer}
                        if preview:
                            reply["drafts"] = [
                                {k: row["edit"][k] for k in ("segment_id", "old", "new") if k in row["edit"]}
                                for row in preview.get("results", [preview]) if row.get("edit")
                            ]
                        thread["messages"].append(reply)
                        thread["preview"] = preview
                    else:
                        thread["messages"][-1]["failed"] = True
                    write(thread)

        threading.Thread(target=worker, daemon=True, name="assistant-discussion").start()
        with lock:
            return response(thread)

    return handle
