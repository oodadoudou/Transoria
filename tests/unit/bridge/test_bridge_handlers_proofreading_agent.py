from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_proofreading import _seed_translation_task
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

TASK = "translation-agent"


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


def _text_reply(text: str) -> TransportResult:
    return TransportResult(
        200,
        {
            "choices": [{"message": {"role": "assistant", "content": text}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 5},
        },
    )


@dataclass
class BlockingTransport:
    started: list[bool] = field(default_factory=list)

    async def execute(self, url: str, headers: Mapping[str, str], payload: Mapping[str, object], timeout: float):
        self.started.append(True)
        await asyncio.sleep(30)
        raise AssertionError("should have been cancelled")


def _env(tmp_path: Path, transport) -> BridgeRouter:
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
    )
    profile_store.create(profile)
    profile_store.set_api_keys(profile.id, ("key",))
    settings_store = SettingsStore(path=cache_root / "settings.json")
    settings_store.save_partial(
        "app",
        {"active_translation_agent_model_id": profile.id, "active_translation_review_model_id": profile.id},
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
    _seed_translation_task(
        service,
        task_id=TASK,
        input_dir=tmp_path / "in",
        output_dir=tmp_path / "out",
        file_segments=[
            ("0:0", "민지가 들어왔다.", "敏智进来了。"),
            ("0:1", "그녀가 웃었다.", "他笑了。"),
        ],
        metadata_overrides={"glossary": [{"src": "민지", "dst": "敏智", "info": "female"}]},
    )
    return router


def _wait(router: BridgeRouter, session_id: str) -> dict:
    deadline = time.time() + 5
    while time.time() < deadline:
        state = router.call("proofreading_agent.poll", {"task_id": TASK, "session_id": session_id})
        if not state["running"]:
            return state
        time.sleep(0.02)
    raise AssertionError("agent session did not finish")


def test_agent_turn_searches_proposes_and_answers(tmp_path: Path) -> None:
    transport = QueuedTransport(
        responses=[
            _tool_reply(("search", {"query": "그녀", "field": "src"})),
            _tool_reply(
                ("propose_edits", {"edits": [{"segment_id": "0:1", "old": "他", "new": "她", "issue": "gender", "reason": "민지 is female"}]})
            ),
            _text_reply("改了 1 处。"),
        ]
    )
    router = _env(tmp_path, transport)

    started = router.call("proofreading_agent.send", {"task_id": TASK, "message": "检查性别"})
    state = _wait(router, started["session_id"])

    kinds = [event["kind"] for event in state["events"]]
    assert kinds == ["user", "tool", "tool", "assistant"]
    assert state["events"][1]["summary"] == "1"
    assert state["events"][2]["proposed"] == ["0:1"]
    assert state["events"][3]["text"] == "改了 1 处。"
    assert state["usage"] == {"input_tokens": 250, "output_tokens": 25, "cached_input_tokens": 0}
    suggestions = router.call("proofreading.review_suggestions", {"task_id": TASK})["suggestions"]
    assert [(item["segment_id"], item["suggested_dst"], item["source"]) for item in suggestions] == [
        ("0:1", "她笑了。", "agent")
    ]
    first_request = transport.captured[0]["payload"]
    assert first_request["messages"][-1] == {"role": "user", "content": "检查性别"}
    assert "2 段" in first_request["messages"][0]["content"]
    assert router.call("proofreading.load_snapshot", {"task_id": TASK})["items"][1]["dst"] == "他笑了。"

    later = router.call("proofreading_agent.poll", {"task_id": TASK, "session_id": started["session_id"], "cursor": 3})
    assert [event["kind"] for event in later["events"]] == ["assistant"]


def test_second_turn_continues_the_conversation_after_reload(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("没有问题。"), _text_reply("好的。")])
    router = _env(tmp_path, transport)
    session_id = router.call("proofreading_agent.send", {"task_id": TASK, "message": "看看"})["session_id"]
    _wait(router, session_id)

    listed = router.call("proofreading_agent.sessions", {"task_id": TASK})["sessions"]
    assert [(item["session_id"], item["title"]) for item in listed] == [(session_id, "看看")]
    router.call("proofreading_agent.send", {"task_id": TASK, "session_id": session_id, "message": "继续"})
    _wait(router, session_id)

    roles = [message["role"] for message in transport.captured[1]["payload"]["messages"]]
    assert roles == ["system", "user", "assistant", "user"]
    saved = json.loads(next((tmp_path / "cache" / "tasks").rglob(f"{session_id}.json")).read_text("utf-8"))
    assert [message["role"] for message in saved["history"]] == ["user", "assistant", "user", "assistant"]


def test_stop_cancels_the_running_request(tmp_path: Path) -> None:
    transport = BlockingTransport()
    router = _env(tmp_path, transport)
    session_id = router.call("proofreading_agent.send", {"task_id": TASK, "message": "全文校对"})["session_id"]
    deadline = time.time() + 5
    while not transport.started and time.time() < deadline:
        time.sleep(0.01)

    with pytest.raises(BridgeError):
        router.call("proofreading_agent.send", {"task_id": TASK, "session_id": session_id, "message": "again"})
    router.call("proofreading_agent.stop", {"task_id": TASK, "session_id": session_id})
    state = _wait(router, session_id)

    assert [event["kind"] for event in state["events"]] == ["user", "stopped"]
    router.call("proofreading_agent.delete_session", {"task_id": TASK, "session_id": session_id})
    assert router.call("proofreading_agent.sessions", {"task_id": TASK})["sessions"] == []


def test_model_errors_end_the_turn_with_an_error_event(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[TransportResult(400, {"error": {"message": "bad request"}})])
    router = _env(tmp_path, transport)
    session_id = router.call("proofreading_agent.send", {"task_id": TASK, "message": "看看"})["session_id"]

    state = _wait(router, session_id)

    assert [event["kind"] for event in state["events"]] == ["user", "error"]
    assert "bad request" in state["events"][1]["message"]


def test_batch_review_uses_the_review_model_and_tags_suggestions(tmp_path: Path) -> None:
    review_line = json.dumps({"id": "0:1", "old": "他", "new": "她", "issue": "gender", "reason": "敏智是女性"}, ensure_ascii=False)
    transport = QueuedTransport(
        responses=[
            _tool_reply(("batch_review", {"start_id": "0:0", "end_id": "0:1"})),
            _text_reply(review_line),
            _text_reply("查完了。"),
        ]
    )
    router = _env(tmp_path, transport)

    started = router.call("proofreading_agent.send", {"task_id": TASK, "message": "全书检查"})
    state = _wait(router, started["session_id"])

    tool = state["events"][1]
    assert (tool["tool"], tool["summary"], tool["proposed"]) == ("batch_review", "1/2", ["0:1"])
    review_request = transport.captured[1]["payload"]
    assert "tools" not in review_request and "0:1" in review_request["messages"][-1]["content"]
    assert "suggestions shown to the user: 1 (gender 1)" in transport.captured[2]["payload"]["messages"][-1]["content"]
    suggestions = router.call("proofreading.review_suggestions", {"task_id": TASK})["suggestions"]
    assert [(item["segment_id"], item["source"], item["session_id"]) for item in suggestions] == [
        ("0:1", "agent", started["session_id"])
    ]


def test_saved_notes_reach_the_system_prompt(tmp_path: Path) -> None:
    transport = QueuedTransport(responses=[_text_reply("好。")])
    router = _env(tmp_path, transport)
    SettingsStore(path=tmp_path / "cache" / "settings.json").save_partial(
        "translation", {"agent_notes": "민지 是女性"}
    )

    started = router.call("proofreading_agent.send", {"task_id": TASK, "message": "看看"})
    _wait(router, started["session_id"])

    assert transport.captured[0]["payload"]["messages"][0]["content"].endswith("用户的校对要求：\n민지 是女性")


def test_rejected_edits_are_not_proposed_again_and_the_agent_hears_of_them(tmp_path: Path) -> None:
    edit = ("propose_edits", {"edits": [{"segment_id": "0:1", "old": "他", "new": "她", "issue": "gender", "reason": "x"}]})
    transport = QueuedTransport(
        responses=[_tool_reply(edit), _text_reply("改了。"), _tool_reply(edit), _text_reply("好。")]
    )
    router = _env(tmp_path, transport)
    session_id = router.call("proofreading_agent.send", {"task_id": TASK, "message": "检查"})["session_id"]
    _wait(router, session_id)

    router.call("proofreading.resolve_review_suggestions", {"task_id": TASK, "action": "reject", "segment_ids": ["0:1"]})
    assert router.call("proofreading.review_suggestions", {"task_id": TASK})["suggestions"] == []
    router.call("proofreading_agent.send", {"task_id": TASK, "session_id": session_id, "message": "再看看"})
    state = _wait(router, session_id)

    told = transport.captured[2]["payload"]["messages"][-1]["content"]
    assert told.startswith("[用户拒绝了你提交的这些修改]\n0:1 [gender]: 他笑了。 => 她笑了。") and told.endswith("再看看")
    assert state["events"][-2]["proposed"] == []
    assert "rejected a similar edit" in transport.captured[3]["payload"]["messages"][-1]["content"]
    assert router.call("proofreading.review_suggestions", {"task_id": TASK})["suggestions"] == []
    transport.responses.append(_text_reply("好。"))
    router.call("proofreading_agent.send", {"task_id": TASK, "session_id": session_id, "message": "三"})
    _wait(router, session_id)
    assert transport.captured[-1]["payload"]["messages"][-1]["content"] == "三"


def test_a_rejected_replacement_is_reported_as_one_line(tmp_path: Path) -> None:
    replace_call = ("replace_text", {"find": "笑", "replace": "哭", "issue": "other", "reason": "x"})
    transport = QueuedTransport(responses=[_tool_reply(replace_call), _text_reply("好。"), _text_reply("好。")])
    router = _env(tmp_path, transport)
    session_id = router.call("proofreading_agent.send", {"task_id": TASK, "message": "替换"})["session_id"]
    _wait(router, session_id)
    pending = router.call("proofreading.review_suggestions", {"task_id": TASK})["suggestions"]
    assert [(item["segment_id"], item["group"]) for item in pending] == [("0:1", "笑 → 哭")]

    router.call("proofreading.resolve_review_suggestions", {"task_id": TASK, "action": "reject", "segment_ids": ["0:1"]})
    router.call("proofreading_agent.send", {"task_id": TASK, "session_id": session_id, "message": "好"})
    _wait(router, session_id)

    assert transport.captured[2]["payload"]["messages"][-1]["content"] == (
        "[用户拒绝了你提交的这些修改]\nreplace_text 笑 → 哭 (1 segments)\n\n好"
    )
