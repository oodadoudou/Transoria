"""Exercise the separate discussion channel through the real bridge with isolated task data."""

import asyncio
import time

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    GENDER_EDIT,
    TASK,
    BlockingTransport,
    _env,
    _text_reply,
    _tool_reply,
)
from transoria.bridge.errors import BridgeError

EDIT = (
    "propose_edits",
    {"edits": [{"segment_id": "1/0:1", "old": "笑", "new": "微笑", "issue": "mistranslation", "reason": "轻微"}]},
)


def setup_card(tmp_path, transport):
    env = _env(tmp_path, transport)
    sid = env.call("create_workspace", {"tasks": [{"task_id": TASK, "label": "任务"}]})["session_id"]
    env.call("call_tool", {"session_id": sid, "name": GENDER_EDIT[0], "arguments": GENDER_EDIT[1]})
    uid = env.proposals(sid)[0]["id"]
    return env, {"session_id": sid, "key": "proposal:" + uid}


def wait(env, card):
    for _ in range(300):
        state = env.call("discuss", {**card, "action": "get"})
        if not state["running"]:
            return state
        time.sleep(0.01)
    raise AssertionError("Discussion did not finish")


def ask(env, card, action="send", message="请核对"):
    state = wait(env, card)
    env.call("discuss", {**card, "version": state["version"], "action": action, "message": message})
    state = wait(env, card)
    assert not state["error"], state
    return state


def test_private_turns_publish_only_on_explicit_request(tmp_path):
    transport = QueuedTransport(
        [_tool_reply(("find_context", {"query": "민지"})), _text_reply("查到了。"), _tool_reply(EDIT)]
    )
    env, card = setup_card(tmp_path, transport)
    sid = card["session_id"]
    before = env.call("poll", {"session_id": sid})
    assert not wait(env, card)["messages"] and not transport.captured
    first = ask(env, card)
    assert first["usage"]["total_tokens"] == 165
    assert wait(env, card) == first
    assert env.call("discuss", {**card, "action": "list"})["threads"][0]["key"] == card["key"]
    assert "敏智进来了" in transport.captured[1]["payload"]["messages"][-1]["content"]
    state = ask(env, card, "generate", "建议")
    assert state["preview"] == {"before": "他笑了。", "after": "他微笑了。", "reason": "轻微"}
    assert "查到了。" in str(transport.captured[-1]["payload"])
    assert len(env.proposals(sid)) == 1
    after = env.call("poll", {"session_id": sid})
    for key in ("events", "usage", "job", "running"):
        assert before.get(key) == after.get(key)
    publish = {**card, "action": "publish", "version": state["version"]}
    assert env.call("discuss", publish)["result"] == "pending"
    with pytest.raises(BridgeError):
        env.call("discuss", publish)
    assert len(env.proposals(sid)) == 2 and len(transport.captured) == 3


def test_stale_preview_and_accepted_card(tmp_path):
    transport = QueuedTransport([_tool_reply(EDIT), _text_reply("当前为她。")])
    env, card = setup_card(tmp_path, transport)
    state = ask(env, card, "generate")
    sid = card["session_id"]
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [env.proposals(sid)[0]["id"]]})
    with pytest.raises(BridgeError, match="变化"):
        env.call("discuss", {**card, "action": "publish", "version": state["version"]})
    ask(env, card)
    assert "她笑了。" in str(transport.captured[-1]["payload"])


def test_cannot_write_from_chat_or_propose_for_another_paragraph(tmp_path):
    other = {"edits": [dict(EDIT[1]["edits"][0], segment_id="1/0:0")]}
    env, card = setup_card(tmp_path, QueuedTransport([_tool_reply(EDIT), _tool_reply(("propose_edits", other))]))
    for action in ("send", "generate"):
        version = wait(env, card)["version"]
        env.call("discuss", {**card, "version": version, "action": action, "message": "请直接修改"})
        state = wait(env, card)
        assert state["error"] and not state["preview"]
    assert len(env.proposals(card["session_id"])) == 1


def test_discussion_cancellation_does_not_stop_active_turn(tmp_path):
    transport = BlockingTransport()
    env, card = setup_card(tmp_path, transport)
    owner = {"session_id": card["session_id"]}
    env.call("send", {**owner, "message": "继续检查"})
    try:
        state = env.call("discuss", {**card, "action": "send", "message": "单独查", "version": ""})
        for _ in range(200):
            if len(transport.started) == 2:
                break
            time.sleep(0.01)
        assert len(transport.started) == 2
        env.call("discuss", {**card, "action": "cancel", "version": state["version"]})
        assert wait(env, card)["result"] == "stopped"
        main = env.call("poll", owner)
        assert main["running"] and "单独查" not in str(main["events"])
    finally:
        env.call("stop", owner)
        env.wait(owner["session_id"])


def test_paused_checkpoint_and_steering_are_independent(tmp_path):
    class Mixed(BlockingTransport):
        async def execute(self, url, headers, payload, timeout):
            if "independently reviewing ONE passage" in str(payload):
                return _text_reply("可用建议")
            return await super().execute(url, headers, payload, timeout)

    transport = Mixed()
    env, card = setup_card(tmp_path, transport)
    owner = {"session_id": card["session_id"]}
    env.call("send", {**owner, "message": "整书校对", "mode": "job"})
    for _ in range(300):
        if transport.started:
            break
        time.sleep(0.01)
    assert transport.started
    job_path = tmp_path / "cache" / "assistant" / card["session_id"] / "job.json"
    job_id = env.call("poll", owner)["job"]["id"]
    ask(env, card, message="核对本段")
    assert env.call("poll", owner)["running"]
    env.call("job_action", {**owner, "job_id": job_id, "action": "pause"})
    assert env.wait(card["session_id"])["job"]["status"] == "paused"
    snapshot = job_path.read_bytes()
    state = ask(env, card, message="再核对")
    assert job_path.read_bytes() == snapshot
    direct = {**card, "action": "direct", "message": "尊重说话人", "version": state["version"]}
    with pytest.raises(BridgeError):
        env.call("discuss", {**direct, "job_id": "wrong"})
    assert env.call("discuss", {**direct, "job_id": job_id})["result"] == "directed"
    main = env.call("poll", owner)
    assert not main["running"] and job_path.read_bytes() == snapshot
    assert [e["text"] for e in main["events"] if e.get("steer_for") == job_id] == ["尊重说话人"]


def test_slot_priority_and_cancellation(monkeypatch):
    from transoria.workflows.assistant import discussion

    monkeypatch.setattr(discussion, "effective_concurrency_limit", lambda _: 1)

    async def run():
        slots = discussion.RequestSlots()
        gate = asyncio.Event()
        order = []

        class Fake:
            async def chat(self, request):
                order.append(request.model)
                await gate.wait()

        from types import SimpleNamespace

        main = discussion.SharedClient(Fake(), slots)
        side = discussion.SharedClient(Fake(), slots, before_request=lambda: None)
        a = asyncio.create_task(main.chat(SimpleNamespace(model=1)))
        b = asyncio.create_task(main.chat(SimpleNamespace(model=2)))
        c = asyncio.create_task(side.chat(SimpleNamespace(model=3)))
        await asyncio.sleep(0)
        assert slots.active == 1 and slots.waiting == 1
        gate.set()
        await asyncio.gather(a, b, c)
        assert order == [1, 3, 2]
        assert slots.active == slots.waiting == 0

    asyncio.run(run())


def test_discussion_reuses_local_context_until_source_changes(tmp_path, monkeypatch):
    from transoria.bridge.handlers import assistant_discussion

    loads = []
    load = assistant_discussion.load_workspace

    def counted(*args):
        loads.append(True)
        return load(*args)

    monkeypatch.setattr(assistant_discussion, "load_workspace", counted)
    transport = QueuedTransport([_text_reply("答复")] * 3)
    env = _env(tmp_path, transport)
    target = tmp_path / "edition.txt"
    target.write_text("敏智进来了。\n他笑了。\n")
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    env.call(
        "call_tool",
        {
            "session_id": sid,
            "name": "record_uncertainty",
            "arguments": {
                "segment_id": "1/0:1",
                "question": "此处指谁？",
                "reason": "有两位说话人。",
                "missing_evidence": "未标出发言人。",
                "confidence": "medium",
                "evidence": "他笑了",
            },
        },
    )
    [q] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    card = {"session_id": sid, "key": "question:" + q["id"] + ":" + q["segment_id"]}
    for _ in range(2):
        ask(env, card)
    assert len(loads) == 1
    target.write_text("敏智进来了。\n她笑出了声。\n")
    ask(env, card)
    assert "她笑出了声" in str(transport.captured[-1]["payload"])
    assert len(loads) == 2
    target.unlink()
    env.call("discuss", {**card, "action": "send", "version": wait(env, card)["version"], "message": "核实"})
    assert wait(env, card)["error"] and len(transport.captured) == 3


def test_a_failed_or_replayed_question_is_not_sent_again(tmp_path):
    transport = QueuedTransport([_tool_reply(("replace_text", {})), _text_reply("答复")])
    env, card = setup_card(tmp_path, transport)
    first = {**card, "action": "send", "message": "第一次提问", "version": ""}
    env.call("discuss", first)
    assert wait(env, card)["error"]
    with pytest.raises(BridgeError):
        env.call("discuss", first)
    state = ask(env, card)
    assert "第一次提问" not in str(transport.captured[-1]["payload"])
    assert state["usage"]["total_tokens"] == 165
    assert len(transport.captured) == 2


def test_late_rule_cannot_turn_into_a_new_review(tmp_path, monkeypatch):
    from threading import Event

    from transoria.bridge.handlers import assistant

    started, finish = Event(), Event()

    async def end_job(job, context, *, persist_job, **kwargs):
        job.status = "running"
        persist_job(job)
        started.set()
        for _ in range(500):
            if finish.is_set():
                break
            await asyncio.sleep(0.01)
        job.status = "completed"
        persist_job(job)

    monkeypatch.setattr(assistant, "run_job", end_job)
    transport = QueuedTransport([_text_reply("答复")])
    env, card = setup_card(tmp_path, transport)
    owner = {"session_id": card["session_id"]}
    env.call("send", {**owner, "message": "整书校对", "mode": "job"})
    try:
        assert started.wait(timeout=5)
        job_id = env.call("poll", owner)["job"]["id"]
        state = ask(env, card)
        env.call(
            "discuss",
            {**card, "action": "direct", "message": "只看代词", "version": state["version"], "job_id": job_id},
        )
    finally:
        finish.set()
    assert env.wait(owner["session_id"])["job"]["status"] == "completed"
    assert len(transport.captured) == 1


def test_truncated_reply_is_charged_once_without_replaying(tmp_path):
    reply = _text_reply("未完成")
    reply.body["choices"][0]["finish_reason"] = "length"
    transport = QueuedTransport([reply])
    env, card = setup_card(tmp_path, transport)
    env.call("discuss", {**card, "action": "send", "message": "请检查", "version": ""})
    state = wait(env, card)
    assert state["error"] and state["usage"]["total_tokens"] == 55
    assert not state["preview"] and len(transport.captured) == 1


DSML = """<｜｜DSML｜｜ calls>
<｜｜DSML｜｜ invoke name="read_context">
<｜｜DSML｜｜ parameter name="anchor" string="true">1/0:1</｜｜DSML｜｜ parameter>
</｜｜DSML｜｜ invoke>
</｜｜DSML｜｜ calls>"""


@pytest.mark.parametrize("bars", ["｜", "|"])
def test_discussion_reads_text_tool_calls_instead_of_saving_or_replaying_markup(tmp_path, bars):
    import json

    transport = QueuedTransport([_text_reply(DSML.replace("｜", bars)), _text_reply("依据不足。")])
    env, card = setup_card(tmp_path, transport)
    state = ask(env, card)
    assert state["messages"][-1]["text"] == "依据不足。" and state["usage"]["total_tokens"] == 110
    messages = transport.captured[1]["payload"]["messages"]
    assert messages[-1]["role"] == "tool" and "DSML" not in str(messages)
    assert messages[-2]["tool_calls"][0]["function"]["name"] == "read_context"
    log = next(tmp_path.rglob("discussion-requests.jsonl")).read_text()
    assert "请核对" not in log and "依据不足" not in log and "他笑了" not in log
    rows = [json.loads(line) for line in log.splitlines()]
    assert [r["total_tokens"] for r in rows] == [55, 55] and rows[0]["tools"] == ["read_context"]


@pytest.mark.parametrize("bad", [DSML[:-4], DSML.replace("read_context", "propose_edits"),
                                 DSML.replace("anchor", "path"), "混合内容" + DSML])
def test_bad_text_calls_have_one_text_only_recovery_and_never_become_edits(tmp_path, bad):
    transport = QueuedTransport([_text_reply(bad), _text_reply(DSML)])
    env, card = setup_card(tmp_path, transport)
    env.call("discuss", {**card, "action": "generate", "message": "请检查", "version": ""})
    state = wait(env, card)
    assert state["error"] and state["messages"][-1]["failed"] and not state["preview"]
    assert len(transport.captured) == 2 and state["usage"]["total_tokens"] == 110
    final = transport.captured[-1]["payload"]
    assert not final.get("tools") and "DSML" not in str(final) and "DSML" not in str(state)
    assert len(env.proposals(card["session_id"])) == 1


def test_repeated_reads_do_not_exhaust_the_turn_or_duplicate_context(tmp_path):
    replies = [_tool_reply(("read_context", {"anchor": "1/0:1"}))] * 2
    transport = QueuedTransport([*replies, _text_reply("答复")])
    env, card = setup_card(tmp_path, transport)
    assert ask(env, card)["messages"][-1]["text"] == "答复"
    final = transport.captured[-1]["payload"]
    assert not final.get("tools") and str(final).count("敏智进来了") == 1


def test_legacy_markup_is_not_an_answer_or_a_new_instruction(tmp_path):
    import json

    transport = QueuedTransport([_text_reply("旧答复"), _text_reply("新答复")])
    env, card = setup_card(tmp_path, transport)
    previous = ask(env, card, message="历史问题")
    path = next(tmp_path.rglob("discussions.json"))
    data = json.loads(path.read_text())
    data[card["key"]]["messages"][-1]["text"] = DSML
    path.write_text(json.dumps(data))
    original = path.read_bytes()
    state = wait(env, card)
    assert state["messages"][-1].get("failed") and "DSML" not in str(state) and state["error"]
    assert state["usage"] == previous["usage"] and path.read_bytes() == original
    ask(env, card, message="新问题")
    assert "历史问题" not in str(transport.captured[-1]) and "DSML" not in str(transport.captured[-1])


def test_last_turn_text_call_recovers_from_evidence_only(tmp_path):
    lookups = [_tool_reply(("find_context", {"query": word})) for word in ("敏智", "他", "她", "笑")]
    transport = QueuedTransport([*lookups, _text_reply(DSML), _text_reply("证据不足。")])
    env, card = setup_card(tmp_path, transport)
    state = ask(env, card)
    assert state["messages"][-1]["text"] == "证据不足。"
    assert len(transport.captured) == 6 and state["usage"]["total_tokens"] == 550
    final = transport.captured[-1]["payload"]
    assert not final.get("tools") and "DSML" not in str(final)
    assert "민지가" in str(final) and "plain language" in str(final)


def test_discussion_sees_live_accepted_change_and_previews_against_that_version(tmp_path):
    import json

    transport = QueuedTransport([_tool_reply(EDIT)])
    env, card = setup_card(tmp_path, transport)
    sid = card["session_id"]
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [env.proposals(sid)[0]["id"]]})
    state = ask(env, card, "generate")
    assert state["preview"]["after"] == "她微笑了。"
    payload = transport.captured[-1]["payload"]
    content = next(m["content"] for m in payload["messages"] if m["role"] == "user")
    evidence, _ = json.JSONDecoder().raw_decode(content)
    assert evidence["target"]["dst"] == "她笑了。"
    assert evidence["previous"]["accepted_changes"] == [{"before": "他笑了。", "after": "她笑了。"}]


def test_text_lookup_supplies_new_evidence_once_and_rejects_foreign_anchors(tmp_path):
    lookups = [DSML.replace("1/0:1", sid) for sid in ("2/0:5", "1/0:5", "1/0:6")]
    transport = QueuedTransport([*map(_text_reply, lookups), _text_reply("可以判断。")])
    env = _env(tmp_path, transport, [(f"0:{i}", f"원문{i}.", f"译文第{i}句。") for i in range(18)])
    sid = env.call("create_workspace", {"tasks": [{"task_id": TASK, "label": "任务"}]})["session_id"]
    edit = {"segment_id": "1/0:1", "old": "译文", "new": "译稿", "reason": "措辞", "issue": "mistranslation"}
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    card = {"session_id": sid, "key": "proposal:" + env.proposals(sid)[0]["id"]}
    assert ask(env, card)["messages"][-1]["text"] == "可以判断。"
    tools = [m["content"] for m in transport.captured[-1]["payload"]["messages"] if m["role"] == "tool"]
    assert tools[0] == "Unknown paragraph in this book."
    assert "译文第5句" in tools[1] and "译文第5句" not in tools[2] and "译文第14句" in tools[2]
