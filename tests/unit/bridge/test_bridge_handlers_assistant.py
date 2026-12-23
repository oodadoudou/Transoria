from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Mapping

import pytest
from openpyxl import Workbook, load_workbook

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_proofreading import _seed_translation_task
from tests.unit.workflows.test_workflows_assistant_files import write_epub
from transoria.workflows.assistant.books import load_book
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.proofreading import register
from transoria.bridge.router import BridgeRouter
from transoria.bridge.task_registry import TaskRegistry
from transoria.bridge.task_service import TaskService
from transoria.llm.client import LlmClient, TransportResult
from transoria.llm.config import ModelConfig, ProviderFormat, ThinkingLevel
from transoria.model_profiles import ModelProfileStore
from transoria.runtime.cache import TaskCache
from transoria.settings import SettingsStore

TASK = "translation-assistant"


def _tool_reply(*calls: tuple[str, dict]) -> TransportResult:
    return TransportResult(
        200,
        {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"c{index}",
                                "type": "function",
                                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
                            }
                            for index, (name, arguments) in enumerate(calls)
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 100, "completion_tokens": 10},
        },
    )


def _text_reply(text: str, prompt_tokens: int = 50) -> TransportResult:
    return TransportResult(
        200,
        {
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 5},
        },
    )


@dataclass
class BlockingTransport:
    started: list[bool] = field(default_factory=list)

    async def execute(self, url: str, headers: Mapping[str, str], payload: Mapping[str, object], timeout: float):
        self.started.append(True)
        await asyncio.sleep(30)
        raise AssertionError("should have been cancelled")


@dataclass
class Env:
    router: BridgeRouter
    settings: SettingsStore
    root: Path
    service: TaskService | None = None

    def reopen(self) -> None:
        """Start again from what is on disk, as after restarting the app."""
        self.router = BridgeRouter()
        register(self.router, service=self.service)

    def call(self, method: str, payload: Mapping[str, object] | None = None) -> dict:
        return self.router.call(f"assistant.{method}", dict(payload or {}))

    def send(self, message: str, session_id: str | None = None, sources: list | None = None) -> str:
        payload: dict[str, object] = {"message": message}
        if session_id:
            payload["session_id"] = session_id
        if sources is not None:
            payload["sources"] = sources
        started = self.call("send", payload)
        self.wait(started["session_id"])
        return started["session_id"]

    def send_with(self, message: str, **extra: object) -> str:
        started = self.call("send", {"message": message, **extra})
        self.wait(started["session_id"])
        return started["session_id"]

    def wait(self, session_id: str) -> dict:
        deadline = time.time() + 10
        while time.time() < deadline:
            state = self.call("poll", {"session_id": session_id})
            if not state["running"]:
                return state
            time.sleep(0.02)
        raise AssertionError("assistant session did not finish")

    def proposals(self, session_id: str) -> list[dict]:
        return self.call("proposals", {"session_id": session_id})["proposals"]


def _env(tmp_path: Path, transport, segments: list[tuple[str, str, str]] | None = None) -> Env:
    cache_root = tmp_path / "cache"
    cache_root.mkdir()
    profile_store = ModelProfileStore.from_cache_root(cache_root)
    profile = ModelConfig(
        id="agent",
        display_name="Agent",
        provider_format=ProviderFormat.OPENAI,
        base_url="https://example/api/v1/",
        model_id="m",
        api_keys=("key",),
        thinking_level=ThinkingLevel.OFF,
        rpm_limit=0,
        context_window=200_000,
    )
    profile_store.create(profile)
    profile_store.set_api_keys(profile.id, ("key",))
    settings_store = SettingsStore(path=cache_root / "settings.json")
    settings_store.save_partial(
        "app", {"active_assistant_model_id": profile.id, "active_translation_review_model_id": profile.id}
    )
    service = TaskService(
        cache=TaskCache(root=cache_root / "tasks"),
        registry=TaskRegistry(),
        settings_store=settings_store,
        profile_store=profile_store,
        prompts_cache_root=cache_root,
        llm_client_factory=lambda: LlmClient(transport=transport),
    )
    router = BridgeRouter()
    register(router, service=service)
    input_dir = tmp_path / "in"
    input_dir.mkdir()
    (input_dir / "sample.txt").write_text("민지가 들어왔다.\n그녀가 웃었다.\n", encoding="utf-8")
    _seed_translation_task(
        service,
        task_id=TASK,
        input_dir=input_dir,
        output_dir=tmp_path / "out",
        file_segments=segments or [("0:0", "민지가 들어왔다.", "敏智进来了。"), ("0:1", "그녀가 웃었다.", "他笑了。")],
        metadata_overrides={"glossary": [{"src": "민지", "dst": "敏智", "info": "female"}]},
    )
    return Env(router=router, settings=settings_store, root=tmp_path, service=service)


TASK_SOURCE = {"kind": "task", "task_id": TASK, "label": "任务"}
GENDER_EDIT = (
    "propose_edits",
    {"edits": [{"segment_id": "1/0:1", "old": "他", "new": "她", "issue": "gender", "reason": "민지 is female"}]},
)


def test_a_turn_over_a_task_proposes_and_accepting_writes_cache_and_output(tmp_path: Path) -> None:
    transport = QueuedTransport(
        responses=[_tool_reply(("search", {"query": "그녀", "field": "src"})), _tool_reply(GENDER_EDIT), _text_reply("改了 1 处。")]
    )
    env = _env(tmp_path, transport)

    session_id = env.send("检查性别", sources=[TASK_SOURCE])
    state = env.call("poll", {"session_id": session_id})

    assert [event["kind"] for event in state["events"]] == ["user", "tool", "proposals", "tool", "assistant", "tokens"]
    assert state["sources"] == [{**TASK_SOURCE, "id": "1", "work": "任务", "role": "target"}]
    assert state["usage"] == {"input_tokens": 250, "output_tokens": 25, "cached_input_tokens": 0}
    assert state["context_tokens"] == 50 and state["context_window"] == 200_000
    first_request = transport.captured[0]["payload"]
    assert first_request["messages"][-1] == {"role": "user", "content": "检查性别"}
    assert "1 本书、0 张表" in first_request["messages"][0]["content"]
    [proposal] = env.proposals(session_id)
    assert (proposal["kind"], proposal["source"], proposal["segment_id"], proposal["suggested_dst"], proposal["src"]) == (
        "text", "1", "1/0:1", "她笑了。", "그녀가 웃었다."
    )

    [output] = env.router.call("proofreading.regenerate_outputs", {"task_id": TASK})["translated_files"]
    env.call("set_backup", {"session_id": session_id, "backup": True})
    result = env.call("resolve", {"session_id": session_id, "action": "accept", "ids": [proposal["id"]]})

    assert result["warnings"] == [] and result["proposals"][0]["status"] == "accepted"
    assert env.router.call("proofreading.load_snapshot", {"task_id": TASK})["items"][1]["dst"] == "她笑了。"
    assert "她笑了。" in Path(output).read_text("utf-8")
    [backup] = [path for path in (tmp_path / "out").iterdir() if ".backup" in path.name]
    assert "他笑了。" in backup.read_text("utf-8")
    [change] = env.call("changes", {"session_id": session_id})["changes"]
    assert (change["kind"], change["source_label"], change["items"][0]["after"]) == ("text", "任务", "她笑了。")

    env.call("resolve", {"session_id": session_id, "action": "undo", "ids": [proposal["id"]]})
    assert env.router.call("proofreading.load_snapshot", {"task_id": TASK})["items"][1]["dst"] == "他笑了。"
    assert env.proposals(session_id)[0]["status"] == "pending"
    assert "他笑了。" in Path(output).read_text("utf-8")
    assert len(list((tmp_path / "out").glob("*.backup*"))) == 1


def test_sessions_are_listed_renamed_continued_and_deleted_in_batches(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("没有问题。"), _text_reply("好的。"), _text_reply("嗯。")])
    env = _env(tmp_path, transport)
    first = env.send("看看")
    second = env.send("第二个")

    env.call("rename", {"session_id": first, "title": "名字校对"})
    listed = env.call("sessions")["sessions"]
    assert [(item["session_id"], item["title"]) for item in listed] == [(second, "第二个"), (first, "名字校对")]
    env.send("继续", session_id=first)
    roles = [message["role"] for message in transport.captured[2]["payload"]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]

    assert sorted(env.call("delete", {"session_ids": [first, second, "missing"]})["deleted"]) == sorted([first, second])
    assert env.call("sessions")["sessions"] == []


def test_deleting_a_chat_leaves_nothing_on_disk_even_when_it_is_damaged(tmp_path: Path) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("好的。"), _text_reply("嗯。")]))
    whole, damaged = env.send("看看"), env.send("第二个")
    root = next(path.parent for path in tmp_path.rglob(whole) if path.is_dir())
    (root / whole / "blobs").mkdir(exist_ok=True)
    (root / whole / "blobs" / "old").write_text("x")
    env.reopen()
    (root / damaged / "session.json").unlink()
    (root / damaged / "session.json").mkdir()

    assert sorted(env.call("delete", {"session_ids": [whole, damaged]})["deleted"]) == sorted([whole, damaged])
    assert list(root.iterdir()) == []


def test_a_chat_with_a_file_in_use_stays_listed_until_all_of_it_is_gone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("好的。")]))
    session_id = env.send("看看")
    unlink = Path.unlink

    def in_use(path: Path, *args: object, **kwargs: object) -> None:
        if path.suffix == ".jsonl":
            raise PermissionError("in use")
        unlink(path, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(Path, "unlink", in_use)
        assert env.call("delete", {"session_ids": [session_id]})["deleted"] == []
    assert [item["session_id"] for item in env.call("sessions")["sessions"]] == [session_id]
    assert env.call("delete", {"session_ids": [session_id]})["deleted"] == [session_id]


def test_remains_that_no_list_shows_are_cleared_at_the_next_start(tmp_path: Path) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("好的。")]))
    kept = env.send("看看")
    root = next(path.parent for path in tmp_path.rglob(kept) if path.is_dir())
    for name in ("0123456789ab", "ba9876543210", "别的"):
        (root / name).mkdir()
        (root / name / "job.json").write_text("{}")
    for name in (kept, "0123456789ab", "别的"):
        os.utime(root / name, (0, 0))
    env.reopen()
    assert sorted(path.name for path in root.iterdir()) == sorted([kept, "ba9876543210", "别的"])


def test_stop_cancels_the_running_request(tmp_path: Path) -> None:
    transport = BlockingTransport()
    env = _env(tmp_path, transport)
    session_id = env.call("send", {"message": "全文校对"})["session_id"]
    deadline = time.time() + 5
    while not transport.started and time.time() < deadline:
        time.sleep(0.01)

    env.call("send", {"session_id": session_id, "message": "again"})
    assert env.call("delete", {"session_ids": [session_id]})["deleted"] == []
    env.call("stop", {"session_id": session_id})
    state = env.wait(session_id)

    assert [event["kind"] for event in state["events"]] == ["user", "user", "stopped"]


@pytest.mark.parametrize("whole_book", [False, True])
def test_steer_twice_during_inference_preserves_order_and_task(tmp_path: Path, whole_book: bool) -> None:
    started = threading.Event()
    release = threading.Event()

    class HeldTransport(QueuedTransport):
        async def execute(self, *args):
            if not started.is_set():
                started.set()
                while not release.is_set():
                    await asyncio.sleep(0.005)
            return await super().execute(*args)

    responses = [_tool_reply(("propose_note", {"text": "superseded"}))]
    if whole_book:
        responses.append(_tool_reply(("read", {"segment_id": "1/0:0", "after": 1})))
    responses.append(_text_reply("已按补充要求完成。\nREVIEWED"))
    transport = HeldTransport(responses=responses)
    env = _env(tmp_path, transport)
    sid = env.call("send", {"message": "校对译文", "sources": [TASK_SOURCE],
                            "mode": "job" if whole_book else "chat", "max_steps_per_round": 1,
                            "budget_tokens": 110 if whole_book else 0})["session_id"]
    assert started.wait(timeout=5)
    activity = env.call("poll", {"session_id": sid})["activity"]
    for message in ("只查性别", "不要润色"):
        env.call("send", {"session_id": sid, "message": message})
    waiting = env.call("poll", {"session_id": sid})
    assert waiting["activity"] == activity and waiting["doing"]["pending_steering"] == 2
    release.set()
    state = env.wait(sid)
    if whole_book:
        assert state["job"]["pause_reason"] == "budget_exceeded"
        assert len(transport.captured) == 1
        from transoria.bridge.handlers.assistant_store import SessionStore

        restored = SessionStore(env.root / "cache" / "assistant").load(sid)
        restored.bind_job(activity["job_id"])
        assert [text for _, text in restored.steering] == ["只查性别", "不要润色"]
        env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
        state = env.wait(sid)
        assert state["job"]["id"] == activity["job_id"]
        assert state["job"]["status"] == "completed" and state["job"]["coverage"]["reviewed_total"] == 2
    assert not any(e["kind"] in {"note", "error"} for e in state["events"])
    assert [e["text"] for e in state["events"] if e["kind"] == "user"] == ["校对译文", "只查性别", "不要润色"]
    for request in transport.captured[1:]:
        wire = request["payload"]["messages"]
        corrections = [m["content"].split("\n", 1)[1] for m in wire if m["role"] == "user"
                       and m["content"].startswith("[用户补充 #")]
        assert corrections == ["只查性别", "不要润色"]


def test_steer_after_final_reply_is_answered(tmp_path: Path, monkeypatch) -> None:
    from transoria.bridge.handlers import assistant

    replied, release = threading.Event(), threading.Event()
    real_turn = assistant.run_turn

    async def hold_final_reply(*args, **kwargs):
        result = await real_turn(*args, **kwargs)
        if not replied.is_set():
            replied.set()
            while not release.is_set():
                await asyncio.sleep(0.005)
        return result

    monkeypatch.setattr(assistant, "run_turn", hold_final_reply)
    transport = QueuedTransport(responses=[_text_reply("第一条回复"), _text_reply("第二条回复")])
    env = _env(tmp_path, transport)
    sid = env.call("send", {"message": "介绍校对流程"})["session_id"]
    assert replied.wait(timeout=5)
    env.call("send", {"session_id": sid, "message": "再简短一点"})
    release.set()
    state = env.wait(sid)
    assert [e["text"] for e in state["events"] if e["kind"] == "assistant"] == ["第一条回复", "第二条回复"]
    assert transport.captured[-1]["payload"]["messages"][-1]["content"] == "再简短一点"


def test_model_errors_and_unreadable_sources_are_reported(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[TransportResult(400, {"error": {"message": "bad request"}})])
    env = _env(tmp_path, transport)

    session_id = env.send("看看", sources=[{"kind": "epub", "path": str(tmp_path / "gone.epub"), "label": "gone.epub"}])
    state = env.call("poll", {"session_id": session_id})

    assert [event["kind"] for event in state["events"]] == ["user", "warning", "error"]
    assert state["events"][1]["messages"][0].startswith("gone.epub:")
    assert "bad request" in state["events"][2]["message"]
    assert transport.captured[0]["payload"]["messages"][-1]["content"].startswith("[无法读取的来源]\ngone.epub:")


def test_batch_review_uses_the_assistant_profile_even_with_a_different_translation_review_selection(tmp_path: Path) -> None:
    review_line = json.dumps({"id": "1/0:1", "old": "他", "new": "她", "issue": "gender", "reason": "敏智是女性"}, ensure_ascii=False)
    transport = QueuedTransport(
        responses=[_tool_reply(("batch_review", {"start_id": "1/0:0", "end_id": "1/0:1"})), _text_reply(review_line + '\n{"done": true, "unfinished": []}'), _text_reply("查完了。")]
    )
    env = _env(tmp_path, transport)

    profiles = ModelProfileStore.from_cache_root(tmp_path / "cache")
    assistant = profiles.get("agent")
    assert assistant is not None
    profiles.create(replace(assistant, id="translator", model_id="translation-only"))
    profiles.set_api_keys("translator", ("test-key",))
    env.settings.save_partial("app", {"active_translation_review_model_id": "translator"})
    goal = "只查人称性别，保留原来的敬语。"
    session_id = env.send(goal, sources=[TASK_SOURCE])
    state = env.call("poll", {"session_id": session_id})

    tool = next(event for event in state["events"] if event["kind"] == "tool")
    assert (tool["tool"], tool["summary"], tool["proposed"]) == ("batch_review", "1/2", 1)
    assert {call["payload"]["model"] for call in transport.captured} == {"m"}
    assert env.settings.load_all().app.active_translation_review_model_id == "translator"
    review_request = transport.captured[1]["payload"]
    assert "tools" not in review_request and "1/0:1" in review_request["messages"][-1]["content"]
    assert f"本次用户要求：{goal}" in review_request["messages"][-1]["content"]
    assert "重点检查：" not in review_request["messages"][0]["content"]
    assert [item["segment_id"] for item in env.proposals(session_id)] == ["1/0:1"]


def test_saved_instructions_replace_the_default(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("好。")])
    env = _env(tmp_path, transport)
    env.settings.save_partial("assistant", {"instructions": "민지 是女性"})

    env.send("看看")

    assert transport.captured[0]["payload"]["messages"][0]["content"].endswith("工作要求：\n민지 是女性")
    assert "只改确实有错的地方" in env.call("defaults")["instructions"]


def test_global_identity_saves_without_any_session_and_survives_reload(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("好。")])
    env = _env(tmp_path, transport)
    data = json.loads(env.settings.path.read_text(encoding="utf-8"))
    data["assistant"].pop("default_identity")
    env.settings.path.write_text(json.dumps(data), encoding="utf-8")
    assert env.call("defaults")["identity"] == ""
    assert env.call("defaults")["identity_scope"] == "global"
    assert env.call("set_identity", {"identity": "  保留人物口吻  "}) == {"identity": "保留人物口吻"}
    assert env.call("sessions")["sessions"] == []
    assert SettingsStore(path=env.settings.path).load_all().assistant.default_identity == "保留人物口吻"
    sid = env.send("检查")
    assert "身份：\n保留人物口吻" in transport.captured[0]["payload"]["messages"][0]["content"]
    assert env.call("poll", {"session_id": sid})["identity"] == "保留人物口吻"


def test_global_identity_replaces_and_clears_legacy_prompts_across_all_chats(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("好。") for _ in range(4)])
    env = _env(tmp_path, transport)
    old = env.send_with("旧对话", identity="旧书人物设定")
    assert "旧书人物设定" in transport.captured[0]["payload"]["messages"][0]["content"]
    assert env.call("defaults")["identity"] == ""
    workspace = env.call("create_workspace", {"glossary": True})["session_id"]
    env.call("set_identity", {"identity": "核实指代"})
    env.send("继续", session_id=old)
    new = env.send_with("新对话", identity="")
    for request in transport.captured[1:]:
        prompt = request["payload"]["messages"][0]["content"]
        assert "身份：\n核实指代" in prompt and "旧书人物设定" not in prompt

    # A previous frontend may still include an old or deleted chat id.
    env.call("set_identity", {"session_id": "deleted", "identity": "保留文风", "save_as_default": True})
    for sid in (old, workspace, new):
        assert env.call("poll", {"session_id": sid})["identity"] == "保留文风"
        assert "身份：\n保留文风" in env.call("context", {"session_id": sid})["system_prompt"]

    env.call("set_identity", {"identity": "  "})
    assert env.call("defaults")["identity"] == ""
    for sid in (old, workspace, new):
        assert env.call("poll", {"session_id": sid})["identity"] == ""
    env.send("继续", session_id=old)
    assert "身份：" not in transport.captured[-1]["payload"]["messages"][0]["content"]


def test_invalid_identity_does_not_change_the_global_prompt(tmp_path: Path) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[]))
    env.call("set_identity", {"identity": "保留文风"})
    for patch in ({}, {"identity": None}, {"identity": "x" * 4001}):
        with pytest.raises(BridgeError):
            env.call("set_identity", patch)
    assert env.call("defaults")["identity"] == "保留文风"


def test_each_turn_reports_its_tokens_and_the_session_keeps_the_total(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("好。", prompt_tokens=50), _text_reply("嗯。", prompt_tokens=70)])
    env = _env(tmp_path, transport)

    session_id = env.send("看看")
    env.send("再看", session_id=session_id)
    state = env.call("poll", {"session_id": session_id})

    turns = [event for event in state["events"] if event["kind"] == "tokens"]
    assert [(item["input_tokens"], item["output_tokens"]) for item in turns] == [(50, 5), (70, 5)]
    assert state["context_window"] == 200_000
    assert env.call("sessions")["sessions"][0]["tokens"] == 130
    assert env.call("context", {"session_id": session_id})["usage"]["input_tokens"] == 120


def test_rejections_are_remembered_and_reported_once(tmp_path: Path) -> None:
    replace_call = ("replace_text", {"find": "笑", "replace": "哭", "issue": "other", "reason": "x"})
    transport = QueuedTransport(
        responses=[
            _tool_reply(GENDER_EDIT, replace_call),
            _text_reply("改了。"),
            _tool_reply(GENDER_EDIT),
            _text_reply("好。"),
            _text_reply("三。"),
        ]
    )
    env = _env(tmp_path, transport)
    session_id = env.send("检查", sources=[TASK_SOURCE])
    pending = env.proposals(session_id)
    assert [(item["segment_id"], item.get("group", "")) for item in pending] == [("1/0:1", ""), ("1/0:1", "笑 → 哭")]

    env.call("resolve", {"session_id": session_id, "action": "reject", "ids": [pending[1]["id"]]})
    env.send("再看看", session_id=session_id)

    told = transport.captured[2]["payload"]["messages"][-1]["content"]
    assert told == "[用户拒绝了你提交的这些修改]\n笑 → 哭 (1 处)\n\n再看看"
    assert [(item["suggested_dst"], item["status"]) for item in env.proposals(session_id)] == [("她笑了。", "pending")]
    env.send("三", session_id=session_id)
    assert transport.captured[-1]["payload"]["messages"][-1]["content"] == "三"


def test_rewinding_undoes_every_change_after_a_message(tmp_path: Path) -> None:
    book = tmp_path / "book.txt"
    book.write_text("他笑了。\n他哭了。\n", encoding="utf-8")
    source = {"kind": "txt", "path": str(book), "label": "book.txt"}
    first = ("propose_edits", {"edits": [{"segment_id": "1/0:0", "old": "他", "new": "她", "issue": "gender", "reason": "x"}]})
    second = ("propose_edits", {"edits": [{"segment_id": "1/0:1", "old": "他", "new": "她", "issue": "gender", "reason": "x"}]})
    transport = QueuedTransport(responses=[_tool_reply(first), _text_reply("一"), _tool_reply(second), _text_reply("二"), _text_reply("三")])
    env = _env(tmp_path, transport)

    session_id = env.send("一", sources=[source])
    env.call("resolve", {"session_id": session_id, "action": "accept", "ids": [env.proposals(session_id)[0]["id"]]})
    env.send("二", session_id=session_id)
    second_seq = next(event["seq"] for event in env.call("poll", {"session_id": session_id})["events"] if event.get("text") == "二")
    later = [item["id"] for item in env.proposals(session_id) if item["status"] == "pending"]
    env.call("resolve", {"session_id": session_id, "action": "accept", "ids": later})
    assert book.read_text("utf-8") == "她笑了。\n她哭了。\n"
    assert not list(tmp_path.glob("book.backup*"))

    rewound = env.call("undo", {"session_id": session_id, "after_seq": second_seq})

    assert book.read_text("utf-8") == "她笑了。\n他哭了。\n"
    assert [change.get("undone", False) for change in rewound["changes"]] == [False, True]
    env.send("三", session_id=session_id)
    assert transport.captured[-1]["payload"]["messages"][-1]["content"] == "[用户撤销了这些已应用的修改]\n0:1 她哭了。 => 他哭了。\n\n三"


def test_table_edits_reach_xlsx_files_and_the_translation_glossary(tmp_path: Path) -> None:
    workbook = Workbook()
    workbook.active.append(["src", "dst", "info"])
    workbook.active.append(["민지", "民智", "female"])
    xlsx = tmp_path / "terms.xlsx"
    workbook.save(xlsx)
    transport = QueuedTransport(
        responses=[
            _tool_reply(
                ("table_edit", {"table": "1", "reason": "外部建议", "edits": [{"action": "update", "row": 1, "values": {"dst": "敏智"}}]}),
                ("table_edit", {"table": "2", "reason": "补充", "edits": [{"action": "add", "values": {"src": "치웅", "dst": "治雄"}}]}),
            ),
            _text_reply("改好了。"),
        ]
    )
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(xlsx)], "glossary": True, "glossary_label": "术语表"})["sources"]
    assert [item["kind"] for item in sources] == ["xlsx", "glossary"]

    session_id = env.send("按建议改表：민지 应为 敏智", sources=sources)
    ids = [item["id"] for item in env.proposals(session_id)]
    result = env.call("resolve", {"session_id": session_id, "action": "accept", "ids": ids})

    assert result["glossary_changed"] and result["skipped"] == []
    assert [[cell.value for cell in row] for row in load_workbook(xlsx).active.iter_rows()][1] == ["민지", "敏智", "female"]
    glossary = env.settings.load_all().translation.translation_glossary
    assert [(item["src"], item["dst"]) for item in glossary] == [("치웅", "治雄")]

    undone = env.call("undo", {"session_id": session_id, "change_ids": [change["id"] for change in env.call("changes", {"session_id": session_id})["changes"]]})
    assert undone["glossary_changed"] and env.settings.load_all().translation.translation_glossary == ()
    assert [[cell.value for cell in row] for row in load_workbook(xlsx).active.iter_rows()][1] == ["민지", "民智", "female"]


def test_epub_operations_apply_and_undo_from_a_copy(tmp_path: Path) -> None:
    (tmp_path / "books").mkdir()
    book = write_epub(tmp_path / "books" / "book.epub", "<p>敏智進來了。</p>")
    original = book.read_bytes()
    transport = QueuedTransport(
        responses=[
            _tool_reply(("epub_fix", {"book": "1", "operation": "chinese_script", "conversion": "t2s", "reason": "繁转简"})),
            _text_reply("提议了。"),
        ]
    )
    env = _env(tmp_path, transport)
    folder_sources = env.call("resolve_sources", {"paths": [str(tmp_path / "books")]})["sources"]
    assert [(item["label"], item["folder"]) for item in folder_sources] == [("book.epub", str(tmp_path / "books"))]

    session_id = env.send("统一成简体", sources=folder_sources)
    [proposal] = env.proposals(session_id)
    assert (proposal["kind"], proposal["operation"], proposal["files"]) == ("op", "chinese_script", ["OEBPS/one.xhtml"])
    env.call("resolve", {"session_id": session_id, "action": "accept", "ids": [proposal["id"]]})
    assert book.read_bytes() != original and "进来" in load_book(book).segments[0].dst
    [change] = env.call("changes", {"session_id": session_id})["changes"]
    expected = {key: proposal[key] for key in ("operation", "options", "count", "files")}
    assert change["items"][0]["detail"] == expected
    # Reopen the earlier ledger format; an operation can recover its saved preview by proposal ID.
    path = next(tmp_path.rglob("changes.json"))
    ledger = json.loads(path.read_text())
    del ledger["changes"][0]["items"][0]["detail"]
    path.write_text(json.dumps(ledger))
    [legacy] = env.call("changes", {"session_id": session_id})["changes"]
    assert legacy["items"][0]["detail"] == expected


    env.call("resolve", {"session_id": session_id, "action": "undo", "ids": [proposal["id"]]})
    assert book.read_bytes() == original


def test_manual_compaction_replaces_the_history_with_a_summary(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("查完了。", prompt_tokens=900), _text_reply("摘要：查完了名字"), _text_reply("好。")])
    env = _env(tmp_path, transport)
    session_id = env.send("查名字")

    env.call("compact", {"session_id": session_id})
    state = env.wait(session_id)

    assert state["events"][-1]["kind"] == "compacted" and state["context_tokens"] == 0
    context = env.call("context", {"session_id": session_id})
    assert context["summary"] == "摘要：查完了名字" and context["messages"] == 2
    env.send("继续", session_id=session_id)
    contents = [message["content"] for message in transport.captured[-1]["payload"]["messages"][1:]]
    assert contents == ["[之前对话的摘要]\n摘要：查完了名字", "已读取摘要，接着做。", "继续"]


def test_saved_review_survives_reopen_and_bulk_action_only_applies_pending_ids(tmp_path: Path) -> None:
    from transoria.bridge.handlers.assistant_store import SessionStore

    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("准备审阅")]))
    sid = env.send("开始", sources=[TASK_SOURCE])
    store = SessionStore(env.root / "cache" / "assistant")
    session = store.load(sid)
    pending = [
        {"id": "name", "status": "pending", "kind": "text", "source": "1", "segment_id": "1/0:0",
         "original_dst": "敏智进来了。", "suggested_dst": "闵智进来了。"},
        {"id": "pronoun", "status": "pending", "kind": "text", "source": "1", "segment_id": "1/0:1",
         "original_dst": "他笑了。", "suggested_dst": "她笑了。"},
    ]
    store.write_proposals(session, pending, [])
    env.call("resolve", {"session_id": sid, "action": "reject", "ids": ["name"]})
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": ["name", "pronoun", "expired"]})
    assert result["skipped"] == ["expired", "name"]
    assert [(p["id"], p["status"]) for p in result["proposals"]] == [("pronoun", "accepted")]
    assert [(p["id"], p["status"]) for p in result["rejected"]] == [("name", "rejected")]
    reloaded = SessionStore(store.root)
    active, rejected = reloaded.read_proposals(reloaded.load(sid))
    assert active == result["proposals"] and rejected == result["rejected"]
    undone = env.call("resolve", {"session_id": sid, "action": "undo", "ids": ["pronoun"]})
    assert undone["proposals"][0]["status"] == "pending" and undone["rejected"] == rejected
    assert env.call("proposals", {"session_id": sid}) == {"proposals": undone["proposals"], "rejected": rejected}


def test_uncertainty_card_keeps_public_tool_turn_reply_and_structured_evidence(tmp_path: Path) -> None:
    call = _tool_reply(("record_uncertainty", {
        "segment_id": "1/0:0", "question": "此处指谁？", "reason": "上文有两位说话人。",
        "missing_evidence": "未标出发言人。", "candidates": ["甲", "乙"], "confidence": "medium", "evidence": "敏智",
    }))
    call.body["choices"][0]["message"]["content"] = "<think>internal</think>两位角色都可能在这里开口。"
    env = _env(tmp_path, QueuedTransport(responses=[call, _text_reply("已记录")]))
    sid = env.send("检查这句话", sources=[TASK_SOURCE])
    [item] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert item["origin"] == "model" and item["model_reply"] == "两位角色都可能在这里开口。"
    assert item["reason"] == "上文有两位说话人。" and item["candidates"] == ["甲", "乙"]


def test_old_alignment_noise_hidden_from_counts_without_erasing_history(tmp_path: Path) -> None:
    from transoria.bridge.handlers.assistant_store import SessionStore

    env = _env(tmp_path, QueuedTransport(responses=[_text_reply("好")]))
    sid = env.send("你好", sources=[TASK_SOURCE])
    store = SessionStore(env.root / "cache" / "assistant")
    session = store.load(sid)
    marker = {
        "id": "noise", "status": "open", "segment_id": "1/0:0", "dst": "“…….”", "src": "",
        "question": "双语对照段落无法可靠匹配，需要人工确认原文对应关系",
        "reason": "目标版与双语对照版存在章节切分或拆合段差异，自动对齐置信度不足",
        "missing_evidence": "未对齐范围：1/0:0..1/0:0（1 段）",
    }
    items = [marker, {**marker, "id": "kept", "status": "kept"}, {**marker, "id": "omission", "src": "누구야"},
             {**marker, "id": "range", "question": "双语对照区间 1/0:0 到 1/0:1（共 2 段）无法可靠匹配，需要人工确认对应关系",
              "missing_evidence": "未对齐范围：1/0:0..1/0:1（2 段）"},
             {**marker, "id": "model", "question": "引号是否缺了一半？"}]
    store.write_uncertainties(session, items, [])
    visible = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert [(i["id"], i["origin"]) for i in visible] == [
        ("model", "model"), ("kept", "alignment"),
    ]
    assert env.call("poll", {"session_id": sid})["uncertainty_count"] == 1
    resolved = env.call("resolve_uncertainty", {"session_id": sid, "id": "model", "action": "keep"})
    assert len(resolved["uncertainties"]) == 2
    assert store.read_uncertainties(session)[0][0] == marker


def test_apply_uncertainty_alternative_then_undo_reopens_it(tmp_path: Path) -> None:
    call = _tool_reply(("record_uncertainty", {
        "segment_id": "1/0:1", "question": "这里是谁？", "reason": "这一段省略了主语，人物称谓有歧义。",
        "evidence": "他笑了", "confidence": "medium", "replacements": [{"old": "他", "new": "她"}],
    }))
    env = _env(tmp_path, QueuedTransport(responses=[call, _text_reply("好")]))
    sid = env.send("检查这句", sources=[TASK_SOURCE])
    [item] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    [alternative] = item["replacements"]
    payload = {"session_id": sid, "id": item["id"], "action": "edit", "dst": alternative}
    result = env.call("resolve_uncertainty", payload)
    assert result["uncertainties"][0]["resolution"] == alternative == "她笑了。"
    assert result["uncertainties"][0]["status"] == "edited"
    [change] = env.call("changes", {"session_id": sid})["changes"]
    assert change["items"][0]["after"] == alternative
    env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    [restored] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert restored["status"] == "open" and restored["dst"] == "他笑了。"


def test_stalled_turn_records_work_then_requests_one_tool_free_answer(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_tool_reply(("overview", {}))] * 12 + [_text_reply("沿用原文称呼。")])
    env = _env(tmp_path, transport)
    session_id = env.send("沿用原文称呼", sources=[TASK_SOURCE])
    events = env.call("poll", {"session_id": session_id})["events"]
    [receipt] = [e for e in events if e["kind"] == "turn_report"]
    assert (receipt["reason"], receipt["calls"], receipt["proposed"], receipt["doubts"]) == ("stalled", 12, 0, 0)
    assert events[-2]["text"] == "沿用原文称呼。"
    assert len(transport.captured) == 13 and "tools" not in transport.captured[-1]["payload"]


@pytest.mark.parametrize(("budget", "reason"), [(1, "budget"), (0, "limit")])
def test_partial_turn_reports_saved_edits_even_when_summary_fails(tmp_path: Path, budget: int, reason: str) -> None:
    responses = [_tool_reply(GENDER_EDIT)]
    if not budget:
        responses.append(TransportResult(401, {"error": {"message": "summary unavailable"}}))
    transport = QueuedTransport(responses=responses)
    env = _env(tmp_path, transport)
    sid = env.send_with("检查这句", sources=[TASK_SOURCE], max_steps_per_round=1, budget_tokens=budget)
    events = env.call("poll", {"session_id": sid})["events"]
    [receipt] = [e for e in events if e["kind"] == "turn_report"]
    assert (receipt["reason"], receipt["calls"], receipt["proposed"]) == (reason, 1, 1)
    assert bool([e for e in events if e["kind"] == "error"]) == (not budget)
    assert len(env.proposals(sid)) == 1
    assert len(transport.captured) == (1 if budget else 2)


def test_empty_public_answer_keeps_a_visible_receipt(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("<think>考虑中</think>"), _text_reply("收到。")])
    env = _env(tmp_path, transport)
    sid = env.send("沿用称呼")
    events = env.call("poll", {"session_id": sid})["events"]
    assert [e["reason"] for e in events if e["kind"] == "turn_report"] == ["empty"]
    assert events[-2]["text"] == "收到。"


def test_invalid_question_and_distinct_search_pages_do_not_end_turn(tmp_path: Path) -> None:
    book = tmp_path / "pages.txt"
    book.write_text("\n".join(f"测试第{i}段。" for i in range(16)), encoding="utf-8")
    transport = QueuedTransport(responses=[
        _tool_reply(("ask_user", {"question": "选哪一个？"})),
        *[_tool_reply(("search", {"query": "测试", "offset": i, "limit": 1})) for i in range(15)],
        _text_reply("已检查搜索结果。"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("看看这些称呼", sources=[{"kind": "txt", "path": str(book), "label": "pages"}])
    events = env.call("poll", {"session_id": sid})["events"]
    assert not any(e["kind"] in {"turn_report", "ask", "error"} for e in events)
    assert events[-2]["text"] == "已检查搜索结果。"
    assert sum(e["kind"] == "tool" for e in events) == 16


@pytest.mark.parametrize(("action", "status", "reason"), [
    ("pause", "paused", "user_paused"), ("cancel", "cancelled", "user_cancelled"),
])
def test_interrupt_background_review_records_actual_checkpoint(tmp_path: Path, action: str, status: str, reason: str) -> None:
    transport = BlockingTransport()
    env = _env(tmp_path, transport)
    sid = env.call("send", {"message": "校对整本书", "mode": "job", "sources": [TASK_SOURCE]})["session_id"]
    deadline = time.monotonic() + 5
    while not transport.started and time.monotonic() < deadline:
        time.sleep(0.01)
    assert transport.started
    env.call("job_action", {"session_id": sid, "action": action})
    state = env.wait(sid)
    assert (state["job"]["status"], state["job"]["pause_reason"]) == (status, reason)
    [checkpoint] = [e for e in state["events"] if e["kind"] == "job_checkpoint"]
    assert checkpoint["reason"] == reason and checkpoint["done"] == 0 < checkpoint["total"]


def test_paused_job_controls_cannot_interrupt_a_later_chat_turn(tmp_path: Path) -> None:
    transport = BlockingTransport()
    env = _env(tmp_path, transport)
    sid = env.call("send", {"message": "整书校对", "mode": "job", "sources": [TASK_SOURCE]})["session_id"]

    def wait_for_call(expected: int) -> dict:
        deadline = time.monotonic() + 5
        while len(transport.started) < expected and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(transport.started) == expected
        return env.call("poll", {"session_id": sid})

    state = wait_for_call(1)
    job_id = state["job"]["id"]
    assert state["activity"] == {"kind": "job", "job_id": job_id}
    command = {"session_id": sid, "job_id": job_id}
    with pytest.raises(BridgeError):
        env.call("job_action", {**command, "job_id": "older", "action": "pause"})
    assert not env.call("poll", {"session_id": sid})["stopping"]
    env.call("job_action", {**command, "action": "pause"})
    assert env.wait(sid)["job"]["status"] == "paused"

    env.call("send", {"session_id": sid, "message": "只判断性别错误", "mode": "chat"})
    chat = wait_for_call(2)
    user = next(e for e in reversed(chat["events"]) if e["kind"] == "user")
    assert chat["activity"] == {"kind": "chat", "from_seq": user["seq"]}
    with pytest.raises(BridgeError):
        env.call("job_action", {**command, "action": "resume", "budget_tokens": 12345})
    assert env.call("job_action", {**command, "action": "pause"})["job"]["status"] == "paused"
    assert env.call("job_action", {**command, "action": "cancel"})["job"]["status"] == "cancelled"
    env.call("stop", {"session_id": sid, "activity": state["activity"]})
    live = env.call("poll", {"session_id": sid})
    assert live["running"] and not live["stopping"] and live["job"]["budget_tokens"] == 0
    env.call("stop", {"session_id": sid})
    assert env.wait(sid)["activity"] is None


def test_continue_reuses_the_paid_read_and_the_same_request_prefix(tmp_path: Path) -> None:
    class InterruptAfterRead:
        def __init__(self) -> None:
            self.payloads = []

        async def execute(self, url, headers, payload, timeout):
            self.payloads.append(payload)
            if len(self.payloads) == 1:
                return _tool_reply(("read", {"start_id": "1/0:0", "end_id": "1/0:1"}))
            if len(self.payloads) == 2:
                await asyncio.sleep(30)
                raise AssertionError("pause must cancel the in-flight model request")
            return _text_reply("已检查。\nREVIEWED")

    transport = InterruptAfterRead()
    env = _env(tmp_path, transport)
    env.settings.save_partial("app", {"active_translation_review_model_id": ""})
    book = tmp_path / "edition.txt"
    book.write_text("他走进大厅。\n她拿起了书。", encoding="utf-8")
    sid = env.call("send", {"message": "校对全书", "mode": "job", "sources": [{"kind": "txt", "path": str(book)}]})["session_id"]
    deadline = time.monotonic() + 5
    while len(transport.payloads) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(transport.payloads) == 2
    env.call("job_action", {"session_id": sid, "action": "pause"})
    paused = env.wait(sid)["job"]
    assert paused["coverage"]["read_total"] == 2 and paused["coverage"]["reviewed_total"] == 0
    assert "pending_turn" not in paused
    env.call("send", {"session_id": sid, "message": "继续"})
    finished = env.wait(sid)["job"]
    assert finished["id"] == paused["id"] and finished["status"] == "completed"
    assert finished["coverage"]["reviewed_total"] == 2
    assert len(transport.payloads) == 3 and transport.payloads[1] == transport.payloads[2]
    disk = json.loads((env.root / "cache" / "assistant" / sid / "job.json").read_text())
    assert not disk["pending_turn"]


def test_overlapping_session_saves_survive_reopen(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from transoria.bridge.handlers.assistant_store import SessionStore

    store = SessionStore(tmp_path)
    session = store.create("simultaneous", "并行写入")
    def append_and_save(index: int) -> None:
        with session.lock:
            session.events.append({"seq": len(session.events) + 1, "kind": "assistant", "text": str(index)})
        store.persist(session)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append_and_save, range(32)))
    reopened = SessionStore(tmp_path).load(session.id)
    assert reopened.events == session.events and len(reopened.events) == 32


def test_workspace_editor_api_preserves_external_edits_and_rejects_host_tools(tmp_path: Path) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[]))
    path = write_epub(tmp_path / "edition.epub", "<p>第一章。</p>")
    sid = env.call("create_workspace", {"paths": [str(path)]})["session_id"]
    assert {"epub_inspect", "epub_fix", "book_export", "table_edit"} <= {x["name"] for x in env.call("list_tools")["tools"]}

    def invoke(name, **args):
        return env.call("call_tool", {"session_id": sid, "name": name, "arguments": {"book": "1", **args}})

    assert "OEBPS/one.xhtml" in invoke("epub_inspect", view="files")["text"]
    assert "第一章" in invoke("epub_inspect", view="read", path="OEBPS/one.xhtml")["text"]
    assert not invoke("epub_fix", operation="epubcheck", reason="unknown")["ok"]
    assert not invoke("epub_inspect", view="read", path=str(tmp_path / "private.txt"))["ok"]
    for title in ("新章", "终章"):
        options = {"path": f"OEBPS/{title}.xhtml", "title": title, "body_text": "正文"}
        assert invoke("epub_fix", operation="create_chapter", options_json=json.dumps(options), reason=title)["proposed"] == 1
    assert len(env.proposals(sid)) == 2
    from transoria.tools.epub_content import ContentSession
    draft = ContentSession.open(str(path))
    draft.write("OEBPS/one.xhtml", draft.read("OEBPS/one.xhtml")["content"].replace("第一章", "编辑器草稿"))
    [entry, second] = env.proposals(sid)
    assert env.call("resolve", {"session_id": sid, "action": "accept", "ids": [entry["id"]]})["skipped"] == []
    with pytest.raises(ValueError, match="changed on disk"):
        draft.save(str(path), overwrite=True)
    assert "新章" in invoke("epub_inspect", view="spine")["text"]
    changed = write_epub(path, "<p>外部编辑器的新内容</p>").read_bytes()
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [second["id"]]})
    assert result["skipped"] == [second["id"]] and path.read_bytes() == changed

    assert invoke("epub_fix", operation="set_metadata", options_json='{"title":"新版书名"}', reason="title")["proposed"] == 1
    entry = next(item for item in env.proposals(sid) if item["operation"] == "set_metadata")
    assert not env.call("resolve", {"session_id": sid, "action": "accept", "ids": [entry["id"]]})["skipped"]
    assert "新版书名" in invoke("epub_inspect", view="metadata")["text"]


@pytest.mark.parametrize("operation", ["export_txt", "export_epub", "merge_books", "compress_epub", "repair_epub"])
def test_workspace_export_requires_accept_and_undo_preserves_changed_files(tmp_path: Path, operation: str) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[]))
    path = tmp_path / "book.txt" if operation == "export_epub" else tmp_path / "book.epub"
    if path.suffix == ".txt":
        path.write_text("第一章\n这是正文。\n", encoding="utf-8")
    else:
        write_epub(path, "<p>这是正文。</p>")
    paths = [path]
    if operation == "merge_books":
        paths.append(write_epub(tmp_path / "sequel.epub", "<p>续集内容</p>"))
    originals = [p.read_bytes() for p in paths]
    session = env.call("create_workspace", {"paths": [str(p) for p in paths]})
    sid = session["session_id"]
    result = env.call("call_tool", {"session_id": sid, "name": "book_export", "arguments": {
        "books": [s["id"] for s in session["sources"]], "operation": operation, "reason": "导出副本"}})
    assert result["proposed"] == 1, result
    [entry] = env.proposals(sid)
    output = tmp_path / entry["options"]["output"]
    assert not output.exists()
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [entry["id"]]})
    assert result["skipped"] == [], result
    assert output.is_file() and all(p.read_bytes() == data for p, data in zip(paths, originals))
    if output.suffix == ".epub":
        assert load_book(output).segments
    else:
        assert "这是正文" in output.read_text("utf-8")
    [change] = env.call("changes", {"session_id": sid})["changes"]
    if operation == "export_txt":
        output.write_text("用户后来改过", encoding="utf-8")
        assert env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})["skipped"]
        assert output.read_text("utf-8") == "用户后来改过"
    else:
        env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
        assert not output.exists()


def test_imported_xlsx_and_agent_agree_on_aliases_disabled_terms_and_blank_cells(tmp_path: Path) -> None:
    from transoria.bridge.handlers.glossary_imports import import_rules
    env = _env(tmp_path, QueuedTransport(responses=[]))
    path = tmp_path / "terms.xlsx"
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["原文", "译文", "备注", "enabled", "regex", "case_sensitive"])
    sheet.append(["Alpha", "阿尔法", "保留", "true", "false", "true"])
    sheet.append(["Beta", "贝塔", None, "false", "false", "false"])
    sheet.append([None, "空值", None, True, False, False])
    workbook.save(path)
    entries = import_rules({"path": str(path)})["entries"]
    assert [(r["src"], r["enabled"], r["regex"], r["case_sensitive"]) for r in entries] == [
        ("Alpha", True, False, True), ("Beta", False, False, False)]
    sid = env.call("create_workspace", {"paths": [str(path)]})["session_id"]
    result = env.call("call_tool", {"session_id": sid, "name": "glossary", "arguments": {}})
    assert "Alpha" in result["text"] and "Beta" not in result["text"] and "空值" not in result["text"]


def test_glossary_deletion_undo_restores_translation_rule_flags(tmp_path: Path) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[]))
    record = {"src": "A+", "dst": "甲", "info": "备注", "enabled": False, "regex": True, "case_sensitive": True, "frequency": 18}
    neighbor = {**record, "src": "B", "dst": "乙"}
    env.settings.save_partial("translation", {"translation_glossary": [record, neighbor]})
    sid = env.call("create_workspace", {"glossary": True})["session_id"]
    result = env.call("call_tool", {"session_id": sid, "name": "table_edit",
                      "arguments": {"table": "1", "edits": [{"action": "delete", "row": 1}], "reason": "删除"}})
    assert result["proposed"] == 1
    [p] = env.proposals(sid)
    assert not env.call("resolve", {"action": "accept", "session_id": sid, "ids": [p["id"]]})["skipped"]
    [change] = env.call("changes", {"session_id": sid})["changes"]
    env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    assert env.settings.load_all().translation.translation_glossary == (record, neighbor)

def test_accept_independent_epub_searches_in_one_batch(tmp_path: Path) -> None:
    env = _env(tmp_path, QueuedTransport(responses=[]))
    path = write_epub(tmp_path / "edition.epub", "<p>第一章。</p>")
    original = path.read_bytes()
    sid = env.call("create_workspace", {"paths": [str(path)]})["session_id"]
    for chapter, query, replacement in (("one", "第一章", "第一卷"), ("two", "第二章", "第二卷"), ("one", "第一章", "序幕")):
        rule = {"query": query, "replacement": replacement, "paths": [f"OEBPS/{chapter}.xhtml"]}
        result = env.call("call_tool", {"session_id": sid, "name": "epub_fix", "arguments": {
            "book": "1", "operation": "replace_sequence", "options_json": json.dumps({"rules": [rule]}), "reason": "章节名"}})
        assert result["proposed"] == 1, result
    ids = [p["id"] for p in env.proposals(sid)]
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": ids})
    assert result["skipped"] == ids[2:]
    assert [s.dst for s in load_book(path).segments] == ["第一卷。", "第二卷。"]
    [change] = env.call("changes", {"session_id": sid})["changes"]
    assert not env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})["skipped"]
    assert path.read_bytes() == original


def test_saved_duplicate_translation_is_hidden_and_skipped_in_bulk_accept(tmp_path: Path) -> None:
    from transoria.bridge.handlers.assistant_store import SessionStore

    env = _env(tmp_path, QueuedTransport(responses=[]))
    path = tmp_path / "book.txt"
    original = "他认真核对了手中的两张车票。"
    path.write_text(original, encoding="utf-8")
    sid = env.call("create_workspace", {"paths": [str(path)]})["session_id"]
    store = SessionStore(env.root / "cache" / "assistant")
    item = {"id": "copy", "kind": "text", "status": "pending", "source": "1", "segment_id": "1/0:0",
            "src": "그는 승차권 두 장을 확인했다.", "original_dst": original, "suggested_dst": original * 2, "issue": "omission"}
    accepted = {**item, "id": "prior", "status": "accepted"}
    store.write_proposals(store.load(sid), [item, accepted], [])
    assert env.proposals(sid) == [accepted]
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": ["copy"]})
    assert result["skipped"] == ["copy"]
    assert path.read_text("utf-8") == original


def test_text_proposals_reconcile_current_changes_and_show_an_overlap_before_writing_it(tmp_path: Path) -> None:
    from transoria.bridge.handlers.assistant_store import SessionStore
    from transoria.workflows.assistant.books import write_book_edits

    env = _env(tmp_path, QueuedTransport(responses=[]))
    path = write_epub(tmp_path / "edition.epub", "<p>风停了。他向我招手。</p><p>她已经到家。</p><p>她摇头。</p>")
    sid = env.call("create_workspace", {"paths": [str(path)]})["session_id"]
    store = SessionStore(env.root / "cache" / "assistant")
    segments = load_book(path).segments
    base = {"kind": "text", "status": "pending", "source": "1", "issue": "pronoun"}
    proposals = [{**base, "id": pid, "segment_id": f"1/{seg.local_id}", "original_dst": before, "suggested_dst": after}
                 for seg, (pid, before, after) in zip(segments, [
                     ("merge", "雨停了。他向我招手。", "雨停了。她向我招手。"),
                     ("done", "他已经到家。", "她已经到家。"),
                     ("conflict", "他点头。", "她点头。"),
                 ])]
    store.write_proposals(store.load(sid), proposals, [])

    def resolve(action, ids, **extra):
        return env.call("resolve", {"action": action, "session_id": sid, "ids": ids, **extra})

    result = resolve("accept", ["merge", "done", "conflict"])
    assert result["skipped"] == ["conflict"]
    merged, done, conflict = env.proposals(sid)
    assert (merged["original_dst"], merged["suggested_dst"]) == ("风停了。他向我招手。", "风停了。她向我招手。")
    assert done["status"] == "accepted" and done["already_current"] and "change" not in done
    assert conflict["conflict_dst"] == "她摇头。"
    assert conflict["conflict_result"] == "她点头。"
    assert resolve("undo", ["merge"])["skipped"] == []
    assert load_book(path).segments[0].dst == "风停了。他向我招手。"
    write_book_edits(path, {segments[2].local_id: ("她摇头。", "她又摇头。")})
    retried = resolve("accept", ["conflict"], dst="她轻轻摇头。", expected_dst="她摇头。")
    assert retried["skipped"] == ["conflict"] and retried["proposals"][2]["conflict_dst"] == "她又摇头。"
    assert retried["proposals"][2]["suggested_dst"] == "她点头。"
    assert resolve("accept", ["conflict"], dst="她轻轻摇头。", expected_dst="她又摇头。")["skipped"] == []
    assert load_book(path).segments[2].dst == "她轻轻摇头。"
    resolve("undo", ["conflict"])
    assert not resolve("accept", ["conflict"])["skipped"]


@pytest.mark.parametrize("focus,expected", [("只查性别", ["1/0:1"]), ("另查称谓", ["1/0:0", "1/0:1"])])
def test_review_handoff_reuses_only_matching_saved_work(tmp_path, focus, expected):
    scope = {"issues": ["gender"], "focus": "只查性别"}
    transport = QueuedTransport(responses=[
        _tool_reply(("batch_review", {**scope, "segment_ids": ["1/0:0"]})), _text_reply("OK"),
        _tool_reply(("batch_review", {"segment_ids": ["1/0:1"]}),
                    ("review_job", {**scope, "focus": focus}), ("review_job", {})),
        _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("检查全书性别", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 2
    assert len(transport.captured) == 4 and job["tokens_used"] == 330
    review = transport.captured[-1]["payload"]["messages"][-1]["content"].split("[Review]\n", 1)[1]
    assert [json.loads(row)["id"] for row in review.splitlines() if row.startswith("{")] == expected


def test_accept_during_review_refreshes_reads_and_ignores_outdated_reply(tmp_path):
    class Transport:
        step = 0

        async def execute(self, url, headers, payload, timeout):
            self.step += 1
            if self.step == 1:
                return _tool_reply(GENDER_EDIT)
            if self.step == 2:
                return _tool_reply(("batch_review", {"segment_ids": ["1/0:1"]}))
            if self.step == 3:
                [proposal] = env.proposals(sid)
                env.call("resolve", {"session_id": sid, "action": "accept", "ids": [proposal["id"]]})
                # A separate tool workspace must not drain the active worker's edit queue.
                env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [
                    dict(segment_id="1/0:0", old="敏智", new="敏芝", issue="name", reason="姓名")
                ]}})
                other = next(p for p in env.proposals(sid) if p["status"] == "pending")
                env.call("resolve", {"session_id": sid, "action": "reject", "ids": [other["id"]]})
                return _text_reply(json.dumps(dict(id="1/0:1", old="他", new="敏智", issue="name", reason="姓名")))
            if self.step == 4:
                return _tool_reply(("read", {"segment_id": "1/0:1"}))
            if self.step == 5:
                assert "她笑了。" in payload["messages"][-1]["content"]
                return _tool_reply(("batch_review", {"segment_ids": ["1/0:1"], "focus": "复核姓名"}))
            if self.step == 7:
                return _text_reply("完成")
            assert self.step == 6 and "她笑了。" in payload["messages"][-1]["content"]
            return _text_reply("OK")

    transport = Transport()
    env = _env(tmp_path, transport)
    target = tmp_path / "译文.txt"
    target.write_text("敏智进来了。\n他笑了。\n")
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    env.send("校对", session_id=sid)
    state = env.wait(sid)
    assert transport.step == 7 and not state.get("error")
    [item] = env.proposals(sid)
    assert item["status"] == "accepted" and target.read_text() == "敏智进来了。\n她笑了。\n"


def test_bad_scope_cannot_widen_to_all_books_or_all_issues(tmp_path):
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"start_id": "1/0:1"})),
        _tool_reply(("review_job", {"issues": ["not_an_issue"]})),
        _tool_reply(("review_job", {"ranges": [{"start_id": "1/0:1"}]})),
        _text_reply("OK"),
    ])
    env = _env(tmp_path, transport)
    sid = env.send("检查第二段", sources=[TASK_SOURCE])
    state = env.wait(sid)
    assert state["job"]["status"] == "completed" and state["job"]["coverage"]["reviewed_total"] == 1
    assert [e["ok"] for e in state["events"] if e.get("tool") == "review_job"] == [False, False, True]
    assert len(transport.captured) == 4


def test_handoff_budget_pause_keeps_coverage_on_resume(tmp_path):
    transport = QueuedTransport(responses=[
        _tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})), _text_reply("OK"),
        _tool_reply(("review_job", {"focus": "检查全书"})),
    ])
    env = _env(tmp_path, transport)
    sid = env.send_with("检查全书", sources=[TASK_SOURCE], budget_tokens=275)
    job = env.wait(sid)["job"]
    assert job["pause_reason"] == "budget_exceeded" and job["tokens_used"] == 275
    assert job["coverage"]["reviewed_total"] == 1 and len(transport.captured) == 3
    transport.responses.append(_text_reply("OK"))
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 400})
    resumed = env.wait(sid)["job"]
    assert resumed["id"] == job["id"] and resumed["status"] == "completed"
    assert resumed["coverage"]["reviewed_total"] == 2 and resumed["tokens_used"] == 330
    assert len(transport.captured) == 4
    review = transport.captured[-1]["payload"]["messages"][-1]["content"].split("[Review]\n", 1)[1]
    assert "1/0:1" in review and "1/0:0" not in review


def test_repeating_original_request_keeps_delegated_focus_and_budget(tmp_path):
    transport = QueuedTransport(responses=[_tool_reply(("review_job", {"focus": "保留称谓"}))])
    env = _env(tmp_path, transport)
    sid = env.send_with("检查全书性别", sources=[TASK_SOURCE], budget_tokens=110)
    paused = env.wait(sid)["job"]
    assert paused["pause_reason"] == "budget_exceeded" and "保留称谓" in paused["goal"]
    env.send("检查全书性别", session_id=sid)
    assert env.wait(sid)["job"]["id"] == paused["id"] and len(transport.captured) == 1
