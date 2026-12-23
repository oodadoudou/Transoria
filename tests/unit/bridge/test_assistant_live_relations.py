"""A relation edit during review changes future requests without starting a second job."""

import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)
from transoria.bridge.errors import BridgeError

CAST = {"kind": "person", "name": "윤하", "translation": "允河", "relation": "男性", "related": "", "quote": ""}
TERM = {"kind": "term", "name": "에스퍼", "translation": "哨兵", "relation": "", "related": "", "quote": ""}


def _publish(env, sid, rows, expected=(), book="1"):
    return env.call("set_relations", {"session_id": sid, "source_id": book,
                                      "rows": rows, "expected": list(expected)})


def test_save_between_response_and_followup(tmp_path):
    class Live(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if not self.captured:
                [session] = env.call("sessions")["sessions"]
                sid = session["session_id"]
                assert session["running"]
                before = env.call("poll", {"session_id": sid})["job"]
                _publish(env, sid, [CAST, TERM])
                assert env.call("poll", {"session_id": sid})["job"] == before
            return await super().execute(url, headers, payload, timeout)

    response = ('{"id":"1/0:0","old":"哨兵","new":"异能者","issue":"mistranslation","reason":"职业"}\n'
                '{"id":"1/0:1","more_context":8}\n{"done":true,"unfinished":[]}')
    transport = Live([_text_reply(response), _text_reply("OK"), _text_reply("知道了")])
    env = _env(tmp_path, transport, [("0:0", "에스퍼다.", "是哨兵。"), ("0:1", "윤하 씨.", "允河先生。")])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    poll = env.wait(sid)
    assert poll["job"]["status"] == "completed" and poll["job"]["coverage"]["reviewed_total"] == 2
    assert len(transport.captured) == 2
    assert "윤하 → 允河 · 男性" not in str(transport.captured[0])
    assert str(transport.captured[1]).count("윤하 → 允河 · 男性") == 1
    assert "에스퍼 → 哨兵" in str(transport.captured[1])
    [card] = env.proposals(sid)
    assert card["core_conflict"] == "哨兵"
    env.call("set_backup", {"session_id": sid, "backup": False})
    env.call("resolve", {"action": "accept", "session_id": sid, "ids": [card["id"]]})
    assert env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"][0]["dst"] == card["suggested_dst"]
    env.send("现在的人物设定是什么？", session_id=sid)
    assert "윤하 → 允河 · 男性" in str(transport.captured[2])


def test_live_settings_do_not_overwrite_newer_edits_or_other_sources(tmp_path):
    env = _env(tmp_path, QueuedTransport([]))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    result = _publish(env, sid, [CAST])
    assert result["source"]["core_relations"] == [CAST]
    with pytest.raises(BridgeError):
        _publish(env, sid, [TERM])
    for rows in ([{**CAST, "name": " "}], [CAST, {**CAST, "relation": "女性"}], [{**TERM, "name": "X" * 161}]):
        with pytest.raises(BridgeError):
            _publish(env, sid, rows, [CAST])
    path = next(tmp_path.rglob("session.json"))
    assert json.loads(path.read_text())["sources"][0]["core_relations"] == [CAST]
    _publish(env, sid, [], [CAST])
    assert not json.loads(path.read_text())["sources"][0]["core_relations"]


def test_new_confirmations_and_concurrent_drafts_survive_next_batch(tmp_path):
    class Live(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if not self.captured:
                [session] = env.call("sessions")["sessions"]
                _publish(env, session["session_id"], [TERM])
            return await super().execute(url, headers, payload, timeout)

    transport = Live([_text_reply('OK\n{"cast":["1/0:0","윤하","允河","哥哥","민지"]}')])
    env = _env(tmp_path, transport, [("0:0", "윤하는 민지의 오빠다.", "允河是敏智的哥哥。")])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    [target] = env.wait(sid)["sources"]
    assert target["core_relations"] == [TERM]
    [draft] = target["relation_drafts"]
    assert draft["related"] == "민지" and draft["relation"] == "哥哥"
    corrected = {**draft, "relation": "亲哥哥"}
    _publish(env, sid, [TERM, corrected], [TERM])
    assert not env.wait(sid)["sources"][0]["relation_drafts"]
    transport.responses.append(_text_reply("OK"))
    env.send_with("继续检查姓名", session_id=sid, mode="proofread")
    request = str(transport.captured[-1])
    assert "윤하 → 允河 · 亲哥哥 → 민지" in request and "人物记录（" not in request
    assert len(transport.captured) == 2


def test_pending_gender_edit_is_protected_after_user_correction(tmp_path):
    transport = QueuedTransport([_text_reply('{"id":"1/0:0","old":"他","new":"她","issue":"pronoun","reason":"그녀"}\n'
                                             '{"done":true,"unfinished":[]}')])
    env = _env(tmp_path, transport, [("0:0", "그녀가 왔다.", "允河看见他来了。")])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    [card] = env.proposals(sid)
    assert not card.get("core_conflict")
    _publish(env, sid, [CAST])
    # Mentioning another character in the sentence cannot alone justify overruling an explicit pronoun.
    assert not env.proposals(sid)[0].get("core_conflict")


def test_discussion_refreshes_relations_between_tool_calls(tmp_path):
    from tests.unit.bridge.test_assistant_discussion import ask, setup_card
    from tests.unit.bridge.test_bridge_handlers_assistant import _tool_reply

    class Live(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if not self.captured:
                _publish(env, card["session_id"], [CAST], [TERM])
            return await super().execute(url, headers, payload, timeout)

    transport = Live([_tool_reply(("find_context", {"query": "민지"})), _text_reply("查到了。")])
    env, card = setup_card(tmp_path, transport)
    _publish(env, card["session_id"], [TERM])
    ask(env, card)
    first, second = [str(request["payload"]["messages"]) for request in transport.captured]
    assert "에스퍼 → 哨兵" in first and "윤하 → 允河" not in first
    assert "윤하 → 允河" in second and "에스퍼 → 哨兵" not in second


def test_a_repeated_translated_name_can_be_inspected_without_becoming_a_decision(tmp_path):
    edit = {"id": "1/0:0", "old": "允荷", "new": "允河", "reason": "核对姓名",
            "issue": "name", "term": "윤하", "term_to": "允河"}
    transport = QueuedTransport([_text_reply(json.dumps(edit) + '\n{"done":true,"unfinished":[]}')])
    env = _env(tmp_path, transport, [("0:0", "윤하가 왔다.", "允荷到了。"), ("0:1", "윤하가 웃었다.", "允河笑了。"),
                                     ("0:2", "윤하가 말했다.", "允河说。")])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    [target] = env.wait(sid)["sources"]
    [draft] = target["relation_drafts"]
    assert draft["kind"] == "term" and draft["name"] == "윤하" and draft["translation"] == "允河"
    assert draft["evidence_id"] != "1/0:0" and draft["quote"] == "윤하가 웃었다."
    assert not target.get("core_relations") and not env.proposals(sid)[0].get("basis")
    assert len(transport.captured) == 1


def test_old_title_suggestion_is_marked_against_the_new_confirmed_gender(tmp_path):
    transport = QueuedTransport([_text_reply('{"id":"1/0:0","old":"先生","new":"小姐","issue":"mistranslation","reason":"윤하"}\n'
                                             '{"done":true,"unfinished":[]}')])
    env = _env(tmp_path, transport, [("0:0", "윤하 씨.", "允河先生。")])
    earlier = {**CAST, "relation": "女性"}
    sid = env.send_with("核对称呼", mode="proofread", sources=[{**TASK_SOURCE, "core_relations": [earlier]}])
    [card] = env.proposals(sid)
    assert not card.get("core_conflict")
    _publish(env, sid, [CAST], [earlier])
    [current] = env.proposals(sid)
    assert current["core_conflict"] and current["id"] == card["id"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    outcome = env.call("resolve", {"action": "accept", "session_id": sid, "ids": [card["id"]]})
    assert not outcome["skipped"] and outcome["proposals"][0]["status"] == "accepted"


def test_relation_update_rejects_reference_and_cannot_switch_books(tmp_path):
    target = tmp_path / "星光_中文.txt"
    original = tmp_path / "星光_原文.txt"
    target.write_text("允河来了。\n", encoding="utf-8")
    original.write_text("윤하가 왔다.\n", encoding="utf-8")
    env = _env(tmp_path, QueuedTransport([]))
    ws = env.call("create_workspace", {"paths": [str(target), str(original)]})
    target_row = next(s for s in ws["sources"] if s["role"] == "target")
    reference = next(s for s in ws["sources"] if s["role"] == "source_ref")
    with pytest.raises(BridgeError):
        _publish(env, ws["session_id"], [CAST], book=reference["id"])
    payload = {"session_id": ws["session_id"], "source_id": target_row["id"], "expected": [], "rows": [CAST],
               "role": "source_ref", "path": str(original), "reference_path": ""}
    env.call("set_relations", payload)
    result = env.wait(ws["session_id"])["sources"]
    assert {s["id"]: s for s in result} == {
        target_row["id"]: {**target_row, "core_relations": [CAST], "relation_drafts": []}, reference["id"]: reference}


def test_large_cast_is_saved_and_reopened_in_full(tmp_path):
    env = _env(tmp_path, QueuedTransport([]))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    rows = [{**CAST, "name": f"배우{i}", "translation": f"演员{i}", "relation": "成员", "related": "극단"}
            for i in range(150)]
    rows[-1]["aliases"] = [f"艺名{i}" for i in range(20)]
    assert _publish(env, sid, rows)["source"]["core_relations"] == rows
    env.reopen()
    assert env.wait(sid)["sources"][0]["core_relations"] == rows
    edited = [*rows[:-1], {**rows[-1], "relation": "团长"}]
    assert _publish(env, sid, edited, rows)["source"]["core_relations"] == edited
    with pytest.raises(BridgeError):
        _publish(env, sid, [], rows)
    assert json.loads(next(tmp_path.rglob("session.json")).read_text())["sources"][0]["core_relations"] == edited
