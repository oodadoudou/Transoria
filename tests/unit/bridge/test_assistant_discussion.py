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


def _question_book(tmp_path, transport):
    import json

    env = _env(tmp_path, transport)
    target = tmp_path / "test.txt"
    target.write_text("他笑了。\n她走了。\n他来了。\n他回来了。\n")
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    env.call("set_backup", {"session_id": sid, "backup": True})
    for i, old in enumerate(("笑", "走", "来", "回来")):
        options = [["微笑"], ["离开"], [], ["回来啦", "回来过"]][i]
        env.call("call_tool", {"session_id": sid, "name": "record_uncertainty", "arguments": {
            "segment_id": f"1/0:{i}", "reason": "前文的动作主体可能发生变化。", "confidence": "medium",
            "question": f"第{i}句的动作是否准确？", "evidence": old,
            "replacements": [{"old": old, "new": v} for v in options],
        }})
    rows = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    keys = ["question:" + q["id"] + ":" + q["segment_id"] for q in rows]
    return env, target, sid, rows, {"session_id": sid, "key": "batch:" + json.dumps(keys)}


def test_one_batch_question_and_independent_approval_and_undo(tmp_path):
    edits = [{"number": i + 1, "verdict": "edit", "segment_id": f"1/0:{i}", "old": old, "new": new,
              "reason": "依据上下文", "issue": "mistranslation"} for i, (old, new) in enumerate([("笑", "微笑"), ("走", "离开")])]
    answers = [edits[1], edits[0], {"number": 3, "segment_id": "1/0:2", "verdict": "keep", "reason": "无需修改"},
               {"number": 4, "segment_id": "1/0:0", "verdict": "edit", "reason": "编号指错"}]
    transport = QueuedTransport([_tool_reply(("review_passages", {"results": answers}))])
    env, target, sid, _, card = _question_book(tmp_path, transport)
    state = ask(env, card, "generate", "请逐一检查")
    assert len(transport.captured) == 1 and not env.proposals(sid)
    assert [r["verdict"] for r in state["results"]] == ["edit", "edit", "keep", "missing"]
    assert state["results"][0]["after"] == "他微笑了。" and "edit" not in state["results"][0]
    assert target.read_text().startswith("他笑了。")
    apply = {**card, "version": state["version"], "action": "apply", "number": 2}
    state = env.call("discuss", apply)
    assert state["results"][1]["status"] == "applied" and target.read_text().startswith("他笑了。\n她离开了。")
    with pytest.raises(BridgeError):
        env.call("discuss", apply)
    with pytest.raises(BridgeError):
        env.call("discuss", {**apply, "version": state["version"], "number": 3})
    state = env.call("discuss", {**apply, "version": state["version"], "number": 1})
    assert state["results"][0]["status"] == "applied" and target.read_text().startswith("他微笑了。\n她离开了。")
    assert [q["status"] for q in env.call("uncertainties", {"session_id": sid})["uncertainties"]] == [
        "edited", "edited", "open", "open"]
    changes = env.call("changes", {"session_id": sid})["changes"]
    env.call("undo", {"session_id": sid, "change_ids": [c["id"] for c in changes]})
    assert target.read_text().startswith("他笑了。\n她走了。")
    assert all(q["status"] == "open" for q in env.call("uncertainties", {"session_id": sid})["uncertainties"])
    assert len(transport.captured) == 1
    assert all(not row.get("status") for row in wait(env, card)["results"])


def test_accept_all_questions_writes_the_first_wording_shown_and_checks_the_live_text(tmp_path):
    env, target, sid, rows, _ = _question_book(tmp_path, QueuedTransport([]))
    assert [r.get("bulk_dst") for r in rows] == ["他微笑了。", "她离开了。", None, "他回来啦了。"]
    request = {"session_id": sid, "action": "accept_many", "items": rows}
    response = env.call("resolve_uncertainty", request)
    assert response["applied"] == 3 and response["skipped"] == [rows[2]["id"]]
    assert target.read_text() == "他微笑了。\n她离开了。\n他来了。\n他回来啦了。\n"
    assert env.call("resolve_uncertainty", request)["applied"] == 0
    [change] = env.call("changes", {"session_id": sid})["changes"]
    env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    assert target.read_text().startswith("他笑了。\n她走了。")
    assert all(q["status"] == "open" for q in env.call("uncertainties", {"session_id": sid})["uncertainties"])
    target.write_text("他哭了。\n她走了。\n他来了。\n他回来了。\n")
    rows[1]["bulk_dst"] = "不应写入。"
    request["items"] = rows[:2]
    moved = env.call("resolve_uncertainty", request)
    assert moved["applied"] == 0 and target.read_text().startswith("他哭了。\n她走了。")
    # The doubt now stands on the present text, so the next click writes what its card shows.
    [again] = [row for row in moved["uncertainties"] if row["id"] == rows[0]["id"]]
    assert (again["dst"], again["bulk_dst"]) == ("他哭了。", "他微笑了。")
    assert env.call("resolve_uncertainty", {**request, "items": [again]})["applied"] == 1
    assert target.read_text().startswith("他微笑了。\n她走了。")


def test_direct_accept_reuses_existing_suggestion_after_explicit_backup_choice(tmp_path):
    env, card = setup_card(tmp_path, QueuedTransport([_tool_reply(GENDER_EDIT)]))
    state = ask(env, card, "generate")
    sid = card["session_id"]
    command = {**card, "version": state["version"], "action": "apply"}
    with pytest.raises(BridgeError, match="备份"):
        env.call("discuss", command)
    env.call("set_backup", {"session_id": sid, "backup": False})
    assert env.call("discuss", command)["result"] == "applied"
    [p] = env.proposals(sid)
    assert p["status"] == "accepted"
    [change] = env.call("changes", {"session_id": sid})["changes"]
    assert change["items"][0]["after"] == "她笑了。"


def test_accepting_doubts_about_a_name_writes_their_paragraphs_and_does_not_decide_the_name(tmp_path):
    import json

    env, target, sid, _, _ = _question_book(tmp_path, QueuedTransport([]))
    path = next(tmp_path.rglob("uncertainties.json"))
    data = json.loads(path.read_text())
    first, second, third, _ = data["items"]
    first.update(term="민지", candidates=["敏智"], replacements=["敏智笑了。"])
    second.update(term="민지", candidates=["敏智", "闵智"], replacements=["敏智走了。"])
    third.update(term="민지", candidates=["敏智"], question="민지：未确认的译名「敏智」", replacements=["敏智来了。"])
    path.write_text(json.dumps(data))
    rows = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert [r.get("bulk_dst") for r in rows] == ["敏智笑了。", "敏智走了。", "敏智来了。", "他回来啦了。"]
    result = env.call("resolve_uncertainty", {"action": "accept_many", "session_id": sid, "items": rows[:3]})
    assert result["applied"] == 3 and not result["term_decisions"] and not result["skipped"]
    assert target.read_text() == "敏智笑了。\n敏智走了。\n敏智来了。\n他回来了。\n"


def test_discussion_followup_receives_the_draft_but_cannot_apply_a_stale_version(tmp_path):
    transport = QueuedTransport([_tool_reply(EDIT), _text_reply("保持原文。")])
    env, card = setup_card(tmp_path, transport)
    state = ask(env, card, "generate")
    sid = card["session_id"]
    env.call("set_backup", {"session_id": sid, "backup": True})
    env.call("resolve", {"action": "accept", "session_id": sid, "ids": [env.proposals(sid)[0]["id"]]})
    with pytest.raises(BridgeError, match="变化"):
        env.call("discuss", {**card, "action": "apply", "version": state["version"]})
    followup = ask(env, card, "generate", "刚才的改法呢？")
    assert not followup["preview"] and "微笑" in str(transport.captured[-1]["payload"])
    assert len(env.proposals(sid)) == 1


def test_bulk_writes_only_the_wording_the_card_showed(tmp_path):
    import json

    env, target, sid, _, _ = _question_book(tmp_path, QueuedTransport([]))
    path = next(tmp_path.rglob("uncertainties.json"))
    data = json.loads(path.read_text())
    data["items"][0].update(missing_evidence="本段原文中没有理由所依据的名字", replacements=["陌生人笑了。"])
    path.write_text(json.dumps(data))
    rows = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert rows[0]["bulk_dst"] == "陌生人笑了。"
    rows[0]["bulk_dst"] = "别人笑了。"
    result = env.call("resolve_uncertainty", {"action": "accept_many", "session_id": sid, "items": rows[:1]})
    assert result["applied"] == 0 and target.read_text().startswith("他笑了。")


def test_discussion_sees_confirmed_relations_even_late_in_the_table(tmp_path):
    transport = QueuedTransport([_text_reply("查到了。")])
    env, card = setup_card(tmp_path, transport)
    rows = [{"kind": "person", "name": f"단원{i}", "translation": f"团员{i}"} for i in range(60)]
    rows.append({"kind": "person", "name": "민지", "translation": "敏智", "relation": "团长", "related": "剧团"})
    env.call("set_relations", {"session_id": card["session_id"], "source_id": "1", "rows": rows, "expected": []})
    ask(env, card)
    assert "敏智 · 团长 → 剧团" in str(transport.captured[0]["payload"])


def test_discussion_without_live_refresh_also_keeps_all_relationships():
    from transoria.workflows.assistant.discussion import _evidence
    from transoria.workflows.assistant.workspace import BookInfo, Workspace

    facts = tuple(f"演员{i} · 成员 → 剧团" for i in range(120))
    book = BookInfo("1", "剧团", "txt", None, None, core_relations=facts)
    workspace = Workspace.build([(book, [{"segment_id": "0:0", "dst": "演员119来了。"}])])
    data = _evidence(workspace, workspace.segments[0], {}, workspace.segments, 0, set())
    assert data["relations"] == facts


def _doubts(tmp_path, change):
    import json

    env, target, sid, _, _ = _question_book(tmp_path, QueuedTransport([]))
    path = next(tmp_path.rglob("uncertainties.json"))
    data = json.loads(path.read_text())
    data["items"] = change(data["items"])
    path.write_text(json.dumps(data))
    rows = env.call("uncertainties", {"session_id": sid})["uncertainties"]

    def accept(items=rows):
        return env.call("resolve_uncertainty", {"action": "accept_many", "session_id": sid, "items": items})

    return env, target, sid, rows, accept


def test_accepting_a_held_rename_writes_every_place_it_holds_and_undo_offers_them_again(tmp_path):
    def held(items):
        rows = [{"id": f"h{i}", "kind": "text", "status": "pending", "source": "1", "segment_id": f"1/0:{i}", "issue": "name",
                 "term": "민지", "term_to": "敏智", "original_dst": before, "suggested_dst": after, "reason": "译名"}
                for i, (before, after) in enumerate([("他笑了。", "敏智笑了。"), ("她走了。", "敏智走了。")])]
        return [{**items[2], "segment_id": "1/0:0", "dst": "他笑了。", "term": "민지", "candidates": ["敏智"],
                 "hold": ["书", "민지", "敏智", "他"], "held": rows}]

    env, target, sid, rows, accept = _doubts(tmp_path, held)
    assert [row["bulk_dst"] for row in rows] == ["敏智笑了。"]
    result = accept()
    assert result["applied"] == 1 and not result["skipped"] and not result["term_decisions"]
    assert target.read_text() == "敏智笑了。\n敏智走了。\n他来了。\n他回来了。\n"
    assert result["uncertainties"][0]["status"] == "edited" and accept()["applied"] == 0
    assert [item["status"] for item in env.proposals(sid)] == ["accepted"] * 2
    env.call("undo", {"session_id": sid, "change_ids": [row["id"] for row in env.call("changes", {"session_id": sid})["changes"]]})
    assert target.read_text().startswith("他笑了。\n她走了。\n")
    assert [item["status"] for item in env.proposals(sid)] == ["pending"] * 2


def test_accepting_a_shared_doubt_writes_its_other_places_too(tmp_path):
    def shared(items):
        first = items[0]
        return [{**first, "places": [{"segment_id": "1/0:1", "src": "", "dst": "她走了。", "replacements": ["她离开了。"]},
                                     {"segment_id": "1/0:3", "src": "", "dst": "他回来了。", "replacements": ["他归来了。"]}]}]

    env, target, sid, rows, accept = _doubts(tmp_path, shared)
    assert "另有 2 处" in rows[0]["missing_evidence"]
    result = accept()
    assert target.read_text() == "他微笑了。\n她离开了。\n他来了。\n他归来了。\n" and not result["skipped"]
    assert {row["status"] for row in result["uncertainties"]} == {"edited"}
    env.call("undo", {"session_id": sid, "change_ids": [row["id"] for row in env.call("changes", {"session_id": sid})["changes"]]})
    reopened = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert target.read_text().startswith("他笑了。\n她走了。\n") and [row["status"] for row in reopened] == ["open"] * 3


def test_two_doubts_about_one_paragraph_are_accepted_together(tmp_path):
    def same(items):
        first = {**items[0], "dst": "他笑了。", "replacements": ["她笑了。"]}
        return [first, {**items[1], "segment_id": "1/0:0", "dst": "他笑了。", "replacements": ["他笑了起来。"]}]

    _, target, _, _, accept = _doubts(tmp_path, same)
    assert accept()["applied"] == 2 and target.read_text().startswith("她笑了起来。\n")


def test_accepting_a_spelling_doubt_settles_on_its_first_name(tmp_path):
    def spelling(items):
        return [{**items[0], "consistency": True, "term": "민지", "work": "test", "candidates": ["敏智", "闵智"], "replacements": []}]

    env, target, _, rows, accept = _doubts(tmp_path, spelling)
    before = target.read_text()
    assert rows[0]["bulk_dst"] == "敏智"
    result = accept()
    assert result["applied"] == 1 and [(row["src"], row["dst"]) for row in result["term_decisions"]] == [("민지", "敏智")]
    assert target.read_text() == before


@pytest.mark.parametrize("undone", ["all", "first"])
def test_undoing_doubts_of_one_paragraph_puts_them_back_on_the_text_in_the_book(tmp_path, undone):
    def same(items):
        first = {**items[0], "dst": "他笑了。", "replacements": ["她笑了。"]}
        return [first, {**items[1], "segment_id": "1/0:0", "dst": "他笑了。", "replacements": ["他笑了起来。"]}]

    env, target, sid, _, accept = _doubts(tmp_path, same)
    accept()
    changes = env.call("changes", {"session_id": sid})["changes"]
    env.call("undo", {"session_id": sid, "change_ids": [row["id"] for row in (changes if undone == "all" else changes[:1])]})
    back = [row for row in env.call("uncertainties", {"session_id": sid})["uncertainties"] if row["status"] == "open"]
    assert {row["dst"] for row in back} == {target.read_text().splitlines()[0]}
    assert accept(back)["applied"] == len(back) and target.read_text().startswith("她笑了起来。\n")


def test_a_held_rename_whose_paragraph_moved_is_shown_again_and_then_accepted(tmp_path):
    def held(items):
        row = {"id": "h", "kind": "text", "status": "pending", "source": "1", "segment_id": "1/0:0", "issue": "name",
               "term": "민지", "term_to": "敏智", "original_dst": "他笑了。", "suggested_dst": "敏智笑了。", "quotes": ["他"]}
        return [{**items[2], "segment_id": "1/0:0", "dst": "他笑了。", "term": "민지", "candidates": ["敏智"],
                 "hold": ["书", "민지", "敏智", "他"], "held": [row]}]

    env, target, sid, _, accept = _doubts(tmp_path, held)
    target.write_text(target.read_text().replace("他笑了。", "他大笑了。"))
    moved = accept()
    assert moved["applied"] == 0 and not env.proposals(sid)
    [card] = moved["uncertainties"]
    assert (card["dst"], card["bulk_dst"]) == ("他大笑了。", "敏智大笑了。")
    assert accept([card])["applied"] == 1 and target.read_text().startswith("敏智大笑了。\n")


def test_two_doubts_wanting_the_same_wording_write_it_once(tmp_path):
    def same(items):
        return [{**item, "segment_id": "1/0:0", "dst": "他笑了。", "replacements": [text]}
                for item, text in zip(items, ("她笑了。", "她笑了。"))]

    env, target, sid, _, accept = _doubts(tmp_path, same)
    rest = target.read_text().split("\n", 1)[1]
    done = accept()
    assert done["applied"] == 2 and not done["skipped"]
    assert target.read_text() == "她笑了。\n" + rest


@pytest.mark.parametrize("before, wordings, first, left", [
    ("他看着远处的她。", ("他看着远处的他。", "他望着远处的她。"), "他望着远处的他。", 0),
    ("他看着她。", ("他看着他。", "他望着她。"), "他看着他。", 1),
    ("他笑了。", ("她笑了。", "他大笑了。"), "她笑了。", 1),
    ("他笑了。她走了。", ("她走了。", "他笑了。"), "她走了。", 1),
    ("他笑了。她走了。", ("她笑了。她走了。", "他大笑了。她走了。", "他笑了。她走开了。"), "她笑了。她走开了。", 1),
])
def test_doubts_of_one_paragraph_never_overwrite_each_other(tmp_path, before, wordings, first, left):
    def same(items):
        return [{**items[0], "id": f"d{index}", "segment_id": "1/0:0", "dst": before, "replacements": [text]}
                for index, text in enumerate(wordings)]

    env, target, _, _, accept = _doubts(tmp_path, same)
    target.write_text(target.read_text().replace(target.read_text().split("\n", 1)[0], before, 1))
    result = accept()
    live = target.read_text().split("\n", 1)[0]
    still = [row for row in result["uncertainties"] if row["status"] == "open"]
    assert (result["applied"], len(result["skipped"]), len(still)) == (len(wordings) - left, left, left)
    assert {row["dst"] for row in still} <= {live}
    assert live == first


def test_a_doubt_that_would_take_back_the_one_written_before_it_waits_for_another_look(tmp_path):
    def same(items):
        first = {**items[0], "segment_id": "1/0:0", "dst": "他笑了。", "replacements": ["她笑了。"]}
        return [first, {**items[1], "segment_id": "1/0:0", "dst": "她笑了。", "replacements": ["他大笑了。"]}]

    env, target, _, _, accept = _doubts(tmp_path, same)
    result = accept()
    [left] = [row for row in result["uncertainties"] if row["status"] == "open"]
    assert (result["applied"], result["skipped"]) == (1, [left["id"]])
    assert target.read_text().startswith("她笑了。\n") and left["dst"] == "她笑了。"
    assert accept([left])["applied"] == 1 and target.read_text().startswith("他大笑了。\n")


@pytest.mark.parametrize("wordings, applied, left", [([], 1, 1), ([""], 1, 1), (["她走了。"], 2, 0)])
def test_a_shared_place_with_nothing_to_write_keeps_its_paragraph(tmp_path, wordings, applied, left):
    def shared(items):
        place = {"id": "p2", "source": "1", "segment_id": "1/0:1", "dst": "她走了。", "replacements": wordings}
        return [{**items[0], "segment_id": "1/0:0", "dst": "他笑了。", "replacements": ["她笑了。"], "places": [place]}]

    env, target, _, _, accept = _doubts(tmp_path, shared)
    lines = target.read_text().splitlines()
    target.write_text("\n".join([lines[0], "她走了。", *lines[2:]]) + "\n")
    result = accept()
    assert target.read_text().splitlines() == ["她笑了。", "她走了。", *lines[2:]]
    assert len([row for row in result["uncertainties"] if row["status"] == "open"]) == left


def test_undoing_reopens_a_doubt_settled_by_the_one_written_beside_it(tmp_path):
    def same(items):
        return [{**item, "segment_id": "1/0:0", "dst": "他笑了。", "replacements": ["她笑了。"]} for item in items[:2]]

    env, target, sid, _, accept = _doubts(tmp_path, same)
    accept()
    env.call("undo", {"session_id": sid, "after_seq": 0})
    back = [row for row in env.call("uncertainties", {"session_id": sid})["uncertainties"] if row["status"] == "open"]
    assert [(row["dst"], row["bulk_dst"]) for row in back] == [("他笑了。", "她笑了。")] * 2
    assert accept(back)["applied"] == 2 and target.read_text().startswith("她笑了。\n")


def test_undoing_one_doubt_leaves_settled_another_the_book_still_follows(tmp_path):
    def same(items):
        wordings = ("他慢慢地走开了。", "她慢慢地走了。")
        return [{**item, "segment_id": "1/0:0", "dst": "他慢慢地走了。", "replacements": [text]}
                for item, text in zip(items, wordings)]

    env, target, sid, _, accept = _doubts(tmp_path, same)
    target.write_text(target.read_text().replace("他笑了。", "她慢慢地走了。", 1))
    assert accept()["applied"] == 2 and target.read_text().startswith("她慢慢地走开了。\n")
    env.call("undo", {"session_id": sid, "after_seq": 0})
    states = [row["status"] for row in env.call("uncertainties", {"session_id": sid})["uncertainties"]]
    assert target.read_text().startswith("她慢慢地走了。\n") and sorted(states) == ["edited", "open"]
