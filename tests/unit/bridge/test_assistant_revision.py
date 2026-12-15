"""Steering invalidates outstanding work, not the user's saved changes."""

import json
import threading

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
    _tool_reply,
)
from tests.unit.workflows.test_workflows_assistant_files import write_epub


@pytest.mark.parametrize("kind", ["table_edit", "epub_fix"])
def test_steer_during_tool_discards_obsolete_actions(tmp_path, monkeypatch, kind):
    from transoria.workflows.assistant import session

    entered, release = threading.Event(), threading.Event()
    real_tool = session.run_tool

    def blocked(workspace, call):
        outcome = real_tool(workspace, call)
        if call.name == kind and not entered.is_set():
            assert len(outcome.proposals) == 1
            entered.set()
            assert release.wait(5)
        return outcome

    monkeypatch.setattr(session, "run_tool", blocked)
    if kind == "table_edit":
        args = {"table": "1", "edits": [{"action": "delete", "row": 1}], "reason": "删除"}
        workspace = {"glossary": True}
    else:
        path = write_epub(tmp_path / "edition.epub", "<p>第一章。</p>")
        args = {"book": "1", "operation": "set_metadata", "options_json": json.dumps({"title": "新版"}), "reason": "书名"}
        workspace = {"paths": [str(path)]}
    responses = [_tool_reply((kind, args), (kind, args)),
                 _tool_reply(("update_plan", {"steps": [{"text": "核对资料", "status": "doing"}]})),
                 _text_reply("只检查，不修改。")]
    transport = QueuedTransport(responses)
    env = _env(tmp_path, transport)
    env.settings.save_partial("translation", {"translation_glossary": [{"src": "A", "dst": "甲"}]})
    sid = env.call("create_workspace", workspace)["session_id"]
    env.call("send", {"session_id": sid, "message": "按原计划修改"})
    try:
        assert entered.wait(5)
        env.call("send", {"session_id": sid, "message": "改变计划，只核对，不修改"})
    finally:
        release.set()
    events = env.wait(sid)["events"]
    assert not env.proposals(sid)
    assert [e["steps"][0]["text"] for e in events if e["kind"] == "plan"] == ["核对资料"]
    history = transport.captured[1]["payload"]["messages"]
    assert "改变计划" in history[-1]["content"]
    assert len([m for m in history if m["role"] == "tool" and "Superseded" in m["content"]]) == 2


def test_new_translation_after_review_only_touches_the_requested_passage(tmp_path):
    transport = QueuedTransport([_text_reply("OK")])
    env = _env(tmp_path, transport)
    sid = env.send_with("深度校对", mode="proofread", sources=[TASK_SOURCE])
    before = env.wait(sid)["job"]
    assert before["status"] == "completed"
    env.send("把「他笑了。」替换为「她笑了。」", session_id=sid)
    [first] = env.proposals(sid)
    assert first["original_dst"] == "他笑了。" and first["suggested_dst"] == "她笑了。"
    env.call("set_backup", {"session_id": sid, "backup": False})
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [first["id"]]})
    env.send("原译：她笑了。\n新译：她忍不住笑出了声。", session_id=sid)
    [second] = [row for row in env.proposals(sid) if row["status"] == "pending"]
    assert second["original_dst"] == "她笑了。" and second["suggested_dst"] == "她忍不住笑出了声。"
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [second["id"]]})
    assert env.wait(sid)["job"]["coverage"] == before["coverage"]
    assert len(transport.captured) == 1
    rows = env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]
    assert [row["dst"] for row in rows] == ["敏智进来了。", "她忍不住笑出了声。"]


def test_ambiguous_user_replacement_asks_for_context_without_guessing(tmp_path):
    env = _env(tmp_path, transport := QueuedTransport([]), [("0:0", "", "她笑了。"), ("0:1", "", "她笑了。")])
    sid = env.send("把「她笑了。」改成「她笑出了声。」", sources=[TASK_SOURCE])
    assert not env.proposals(sid) and not transport.captured
    assert any("上下文" in e.get("text", "") for e in env.wait(sid)["events"] if e["kind"] == "assistant")


def test_epub_user_revision_uses_latest_text_and_preserves_surrounding_sentences(tmp_path):
    from transoria.workflows.assistant.books import load_book

    env = _env(tmp_path, transport := QueuedTransport([]))
    path = write_epub(tmp_path / "edition.epub", "<p>门开了。他走进来。身后无人。</p>")
    sid = env.call("create_workspace", {"paths": [str(path)]})["session_id"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    original = path.read_bytes()
    env.send("把「他走进来。」改成「她推门而入。」", session_id=sid)
    assert original == path.read_bytes()
    [item] = env.proposals(sid)
    assert not env.call("resolve", {"session_id": sid, "action": "accept", "ids": [item["id"]]})["skipped"]
    assert load_book(path).segments[0].dst == "门开了。她推门而入。身后无人。"
    [change] = env.call("changes", {"session_id": sid})["changes"]
    env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    assert load_book(path).segments[0].dst == "门开了。他走进来。身后无人。"
    assert not transport.captured


def test_streamed_turn_closes_response_iterators_before_event_loop(tmp_path):
    import gc
    import warnings

    import httpx

    from transoria.llm.client import HttpxChatTransport

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'

    transport = HttpxChatTransport()
    transport._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200, stream=Stream())),
    )
    env = _env(tmp_path, transport)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        sid = env.send("hello")
        gc.collect()
    assert [e["text"] for e in env.wait(sid)["events"] if e["kind"] == "assistant"] == ["OK"]
    assert not [w for w in caught if "aclose" in str(w.message) and "never awaited" in str(w.message)]
