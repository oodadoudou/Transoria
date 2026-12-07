"""Bridge surface for the proofreading agent: chat sessions that run in the background."""

from __future__ import annotations

import asyncio
import json
import os
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers._utils import expect_string
from transoria.bridge.handlers.proofreading_review import (
    STORE_LOCK,
    read_rejected,
    store_pending_suggestions,
    write_rejected,
)
from transoria.domain import Language
from transoria.llm.client import LlmRequestError
from transoria.llm.config import ModelConfig, effective_concurrency_limit
from transoria.llm.tools import ChatMessage
from transoria.prompts import PromptKind, PromptPreset
from transoria.workflows.translation.agent_session import (
    Reviewer,
    TurnUsage,
    message_from_dict,
    message_to_dict,
    run_turn,
)
from transoria.workflows.translation.agent_tools import BookIndex
from transoria.workflows.translation.review import ReviewItem, ReviewSuggestion, build_review_system_prompt
from transoria.workflows.translation.review_batch import ReviewBatchOutcome, review_positions

if TYPE_CHECKING:
    from transoria.bridge.task_service import TaskService

SESSIONS_DIRNAME = "agent-sessions"
MAX_MESSAGE_CHARS = 4000
TITLE_CHARS = 40
MAX_REVIEW_CONCURRENCY = 4
MAX_REPORTED_REJECTIONS = 30
SHORT_CHARS = 80

Handler = Callable[[Mapping[str, object]], dict[str, object]]


def _short(value: object) -> str:
    text = str(value or "").replace("\n", " / ")
    return text if len(text) <= SHORT_CHARS else text[: SHORT_CHARS - 1] + "…"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class _Session:
    id: str
    task_id: str
    title: str
    created_at: str
    updated_at: str
    events: list[dict[str, object]] = field(default_factory=list)
    history: list[ChatMessage] = field(default_factory=list)
    usage: TurnUsage = field(default_factory=TurnUsage)
    running: bool = False
    doing: dict[str, object] = field(default_factory=dict)
    stop: threading.Event = field(default_factory=threading.Event)
    loop: asyncio.AbstractEventLoop | None = None
    task: "asyncio.Task[None] | None" = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def summary(self) -> dict[str, object]:
        return {
            "session_id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "running": self.running,
        }

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "usage": self.usage.to_dict(),
            "events": self.events,
            "history": [message_to_dict(message) for message in self.history],
        }

    @classmethod
    def from_dict(cls, task_id: str, data: Mapping[str, object]) -> "_Session":
        usage = data.get("usage") if isinstance(data.get("usage"), Mapping) else {}
        return cls(
            id=str(data.get("id", "")),
            task_id=task_id,
            title=str(data.get("title", "")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            events=[dict(event) for event in data.get("events") or [] if isinstance(event, Mapping)],
            history=[message_from_dict(item) for item in data.get("history") or [] if isinstance(item, Mapping)],
            usage=TurnUsage(
                input_tokens=int(usage.get("input_tokens") or 0),
                output_tokens=int(usage.get("output_tokens") or 0),
                cached_input_tokens=int(usage.get("cached_input_tokens") or 0),
            ),
        )


def build_agent_handlers(service: "TaskService", *, load_snapshot: Handler) -> dict[str, Handler]:
    live: dict[tuple[str, str], _Session] = {}
    live_lock = threading.Lock()

    def sessions_dir(task_id: str) -> Path:
        return service.cache.task_dir(task_id) / SESSIONS_DIRNAME

    def session_path(task_id: str, session_id: str) -> Path:
        if not session_id or "/" in session_id or "\\" in session_id or session_id.startswith("."):
            raise BridgeError.invalid_argument("invalid session_id.", field="session_id")
        return sessions_dir(task_id) / f"{session_id}.json"

    def persist(session: _Session) -> None:
        path = session_path(session.task_id, session.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with session.lock:
            text = json.dumps(session.to_dict(), ensure_ascii=False)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(text, encoding="utf-8")
        os.replace(temporary, path)

    def load(task_id: str, session_id: str) -> _Session:
        key = (task_id, session_id)
        with live_lock:
            session = live.get(key)
            if session is not None:
                return session
            path = session_path(task_id, session_id)
            if not path.exists():
                raise BridgeError.not_found("session does not exist.", details={"session_id": session_id})
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise BridgeError.not_found(f"session cannot be read: {exc}", details={"session_id": session_id})
            session = _Session.from_dict(task_id, data if isinstance(data, Mapping) else {})
            live[key] = session
            return session

    def emit(session: _Session, kind: str, data: Mapping[str, object]) -> None:
        with session.lock:
            if kind == "doing":
                session.doing = dict(data)
                return
            if kind == "usage":
                session.usage = session.usage.plus(
                    TurnUsage(
                        input_tokens=int(data.get("input_tokens") or 0),
                        output_tokens=int(data.get("output_tokens") or 0),
                        cached_input_tokens=int(data.get("cached_input_tokens") or 0),
                    )
                )
                return
            session.events.append({"seq": len(session.events) + 1, "kind": kind, "at": _now(), **data})
            session.updated_at = _now()
        persist(session)

    def record(session: _Session, message: ChatMessage) -> None:
        with session.lock:
            session.history.append(message)

    def review_setup() -> tuple[ModelConfig, PromptPreset] | None:
        settings = service.settings_store.load_all()
        try:
            model = service._resolve_model_profile(
                settings.app.active_translation_review_model_id, field="active_translation_review_model_id"
            )
            preset = service._resolve_prompt_preset(
                settings.app.active_translation_review_prompt_id, kind=PromptKind.TRANSLATION_REVIEW
            )
        except BridgeError:
            return None
        return model, preset

    def worker(
        session: _Session,
        index: BookIndex,
        model: ModelConfig,
        review: tuple[ModelConfig, PromptPreset] | None,
        notes: str,
        text: str,
    ) -> None:
        loop = asyncio.new_event_loop()
        client = service.llm_client_factory()
        review_client = service.llm_client_factory() if review is not None else None
        reviewer = None
        source_language, target_language = index.source_language, index.target_language
        if review is not None and review_client is not None and source_language and target_language:
            review_model, preset = review
            book = [ReviewItem(segment_id=item.segment_id, src=item.src, dst=item.dst) for item in index.segments]
            system_prompt = build_review_system_prompt(
                preset, source_language=source_language, target_language=target_language
            )

            async def review_group(positions: Sequence[int]) -> ReviewBatchOutcome:
                return await review_positions(
                    client=review_client,
                    model=review_model,
                    system_prompt=system_prompt,
                    book=book,
                    positions=positions,
                    glossary=index.glossary,
                    source_language=source_language,
                    target_language=target_language,
                    log_label="proofreading agent review",
                )

            reviewer = Reviewer(
                review=review_group,
                concurrency=min(MAX_REVIEW_CONCURRENCY, effective_concurrency_limit(review_model)),
            )

        async def main() -> None:
            try:
                await run_turn(
                    client=client,
                    model=model,
                    index=index,
                    history=tuple(session.history),
                    user_text=text,
                    record=lambda message: record(session, message),
                    emit=lambda kind, data: emit(session, kind, data),
                    save_suggestions=lambda items: save(session, items),
                    should_stop=session.stop.is_set,
                    reviewer=reviewer,
                    notes=notes,
                )
            finally:
                await client.aclose()
                if review_client is not None:
                    await review_client.aclose()

        try:
            task = loop.create_task(main())
            with session.lock:
                session.loop, session.task = loop, task
            loop.run_until_complete(task)
            if session.stop.is_set():
                emit(session, "stopped", {})
        except asyncio.CancelledError:
            emit(session, "stopped", {})
        except LlmRequestError as exc:
            emit(session, "error", {"code": exc.code or "llm.error", "message": str(exc)[:1000]})
        except Exception as exc:  # noqa: BLE001
            emit(session, "error", {"code": "agent.error", "message": f"{type(exc).__name__}: {exc}"[:1000]})
        finally:
            loop.close()
            with session.lock:
                session.running = False
                session.doing = {}
                session.loop = session.task = None
                session.updated_at = _now()
            persist(session)

    def save(session: _Session, suggestions: Sequence[ReviewSuggestion]) -> list[ReviewSuggestion]:
        return store_pending_suggestions(
            service, session.task_id, suggestions, {"source": "agent", "session_id": session.id}
        )

    def with_rejections(session: _Session, text: str) -> str:
        """Tells the model which of its edits the user rejected since its last turn, once."""

        with STORE_LOCK:
            rejected = read_rejected(service, session.task_id)
            fresh = [item for item in rejected if item.get("session_id") == session.id and not item.get("reported")]
            if not fresh:
                return text
            write_rejected(
                service,
                session.task_id,
                [{**item, "reported": True} if item in fresh else item for item in rejected],
            )
        groups = Counter(str(item["group"]) for item in fresh if item.get("group"))
        lines = [f"replace_text {group} ({count} segments)" for group, count in groups.items()]
        lines.extend(
            f"{item.get('segment_id')} [{item.get('issue')}]: {_short(item.get('original_dst'))} => "
            f"{_short(item.get('suggested_dst'))}"
            for item in [item for item in fresh if not item.get("group")][:MAX_REPORTED_REJECTIONS]
        )
        return "[用户拒绝了你提交的这些修改]\n" + "\n".join(lines) + f"\n\n{text}"

    def book_index(task_id: str) -> BookIndex:
        snapshot = load_snapshot({"task_id": task_id})
        record_ = service.cache.load_record(task_id)
        return BookIndex.from_snapshot(
            [item for item in snapshot["items"] if isinstance(item, Mapping)],
            record_.metadata.get("glossary"),
            source_language=_language(record_.metadata.get("source_language")),
            target_language=_language(record_.metadata.get("target_language")),
        )

    def send(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        text = expect_string(payload, "message").strip()
        if not text or len(text) > MAX_MESSAGE_CHARS:
            raise BridgeError.invalid_argument(
                f"message must be 1 to {MAX_MESSAGE_CHARS} characters.", field="message"
            )
        settings = service.settings_store.load_all()
        model = service._resolve_model_profile(
            settings.app.active_translation_agent_model_id, field="active_translation_agent_model_id"
        )
        review = review_setup()
        index = book_index(task_id)
        raw_session = payload.get("session_id")
        if isinstance(raw_session, str) and raw_session:
            session = load(task_id, raw_session)
        else:
            now = _now()
            session = _Session(
                id=uuid.uuid4().hex[:12], task_id=task_id, title=text[:TITLE_CHARS], created_at=now, updated_at=now
            )
            with live_lock:
                live[(task_id, session.id)] = session
        with session.lock:
            if session.running:
                raise BridgeError.invalid_argument("this session is still working.", field="session_id")
            session.running = True
            session.stop = threading.Event()
            session.doing = {"what": "thinking"}
        emit(session, "user", {"text": text})
        threading.Thread(
            target=worker,
            args=(session, index, model, review, settings.translation.agent_notes, with_rejections(session, text)), name=f"agent-{session.id}", daemon=True
        ).start()
        return {"task_id": task_id, **session.summary()}

    def poll(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        session = load(task_id, expect_string(payload, "session_id"))
        cursor = payload.get("cursor")
        after = cursor if isinstance(cursor, int) and cursor >= 0 else 0
        with session.lock:
            events = [event for event in session.events if int(event.get("seq", 0)) > after]
            return {
                "task_id": task_id,
                **session.summary(),
                "events": events,
                "cursor": len(session.events),
                "doing": dict(session.doing),
                "usage": session.usage.to_dict(),
            }

    def stop(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        session = load(task_id, expect_string(payload, "session_id"))
        with session.lock:
            session.stop.set()
            loop, task = session.loop, session.task
        if loop is not None and task is not None:
            loop.call_soon_threadsafe(task.cancel)
        return {"task_id": task_id, **session.summary()}

    def sessions(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        directory = sessions_dir(task_id)
        ids = {path.stem for path in directory.glob("*.json")} if directory.exists() else set()
        with live_lock:
            ids.update(session_id for key_task, session_id in live if key_task == task_id)
        found = []
        for session_id in ids:
            try:
                found.append(load(task_id, session_id).summary())
            except BridgeError:
                continue
        found.sort(key=lambda item: str(item["updated_at"]), reverse=True)
        return {"task_id": task_id, "sessions": found}

    def delete(payload: Mapping[str, object]) -> dict[str, object]:
        task_id = expect_string(payload, "task_id")
        session_id = expect_string(payload, "session_id")
        session = load(task_id, session_id)
        with session.lock:
            if session.running:
                raise BridgeError.invalid_argument("stop the session before deleting it.", field="session_id")
        with live_lock:
            live.pop((task_id, session_id), None)
        session_path(task_id, session_id).unlink(missing_ok=True)
        return {"task_id": task_id, "session_id": session_id, "deleted": True}

    return {
        "proofreading_agent.send": send,
        "proofreading_agent.poll": poll,
        "proofreading_agent.stop": stop,
        "proofreading_agent.sessions": sessions,
        "proofreading_agent.delete_session": delete,
    }


def _language(value: object) -> Language | None:
    try:
        return Language(str(value))
    except ValueError:
        return None


__all__ = ["SESSIONS_DIRNAME", "build_agent_handlers"]
