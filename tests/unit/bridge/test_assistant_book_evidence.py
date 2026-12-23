"""Synthetic whole-book evidence and checkpoint regressions."""

import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)


def _review(tmp_path, segments, edits, *, mode="proofread"):
    response = "\n".join(json.dumps(row, ensure_ascii=False) for row in [*edits, {"done": True, "unfinished": []}])
    transport = QueuedTransport([_text_reply(response)])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("校对全书" if mode == "proofread" else "抽检比例：100%", mode=mode, sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    return env, sid, transport


def _questions(env, sid):
    return env.call("uncertainties", {"session_id": sid})["uncertainties"]


def test_old_majority_is_a_warning_not_an_automatic_rename(tmp_path):
    env, sid, _ = _review(tmp_path, [(f"0:{i}", "김 주임이 왔다.", "金主任到了。") for i in range(6)], [
        {"id": "1/0:0", "old": "金主任", "new": "锦主任", "issue": "name", "term": "김 주임", "term_to": "锦主任", "reason": "同姓"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert q["hold"][3] == "金主任" and "6" in q["missing_evidence"] and q["bulk_dst"] == "锦主任到了。"


def test_cross_batch_unlabelled_term_edits_join_one_verified_group(tmp_path):
    segments = [(f"0:{i}", "에스퍼가 왔다.", "哨兵来了。") for i in range(4)]
    env = _env(tmp_path, QueuedTransport([]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    for i in [3, 0, 1, 2]:
        edit = {"segment_id": f"1/0:{i}", "old": "哨兵", "new": "超能力者", "reason": "称谓", "issue": "mistranslation"}
        if i in (0, 1):
            edit.update(issue="name", term="에스퍼", term_to="超能力者")
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    [card] = _questions(env, sid)
    assert "4 段" in card["missing_evidence"] and card["bulk_dst"] == "超能力者来了。"
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "에스퍼", "term_dst": "异能者"})
    assert [row["suggested_dst"] for row in env.proposals(sid)] == ["异能者来了。"] * 4


def test_stored_questions_join_the_open_rename_and_keep_their_own_wording(tmp_path):
    from transoria.bridge.handlers.assistant_store import (
        SessionStore,
        visible_uncertainties,
    )

    env = _env(tmp_path, QueuedTransport([]), [(f"0:{i}", "에스퍼가 왔다.", "哨兵来了。") for i in range(4)])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "哨兵", "new": "超能力者", "reason": "称谓", "issue": "name",
                  "term": "에스퍼", "term_to": "超能力者"} for i in (0, 1)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    path = next(tmp_path.rglob("uncertainties.json"))
    data = json.loads(path.read_text())
    card = data["items"][0]
    for i, (src, before, after) in enumerate([("에스퍼가 왔다.", "哨兵来了。", "超能力者来了。"),
                                             ("그가 왔다.", "哨兵来了。", "超能力者来了。"),
                                             ("에스퍼가 왔다.", "哨兵来了。", "超能力者笑了。")], start=2):
        data["items"].append({"id": str(i), "source": "1", "work": card["work"], "term": "에스퍼", "segment_id": f"1/0:{i}",
                                  "status": "open", "src": src, "dst": before, "replacements": [after], "candidates": ["超能力者"],
                                  "question": "에스퍼：未确认的译名「超能力者」", "reason": "称谓"})
    path.write_text(json.dumps(data))
    original = path.read_bytes()
    store = SessionStore(env.root / "cache" / "assistant")
    questions, _ = store.read_uncertainties(store.load(sid))
    assert len(questions) == 3 and len(questions[0]["held"]) == 3 and path.read_bytes() == original
    assert [q["bulk_dst"] for q in visible_uncertainties(questions)] == ["超能力者来了。", "超能力者来了。", "超能力者笑了。"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "에스퍼", "term_dst": "异能者"})
    assert len(env.proposals(sid)) == 3


def test_new_chat_can_find_an_unfinished_review_without_restarting_it(tmp_path):
    unfinished = _text_reply('{"done":true,"unfinished":["1/0:0"]}')
    transport = QueuedTransport([unfinished, unfinished, _text_reply("OK")])
    env = _env(tmp_path, transport)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "partial"
    path = tmp_path / "cache" / "assistant" / sid / "job.json"
    original = path.read_bytes()

    def lookup(text, source=TASK_SOURCE):
        return env.call("sessions", {"sources": [source], "message": text})["checkpoint"]

    assert lookup("校对全书")["session_id"] == sid
    assert lookup("续查未完成区间")["reviewed"] == 1
    assert not lookup("只查标点")
    assert not lookup("校对全书", dict(TASK_SOURCE, task_id="other"))
    assert not lookup("校对全书", dict(TASK_SOURCE, role="source_ref"))
    assert path.read_bytes() == original and len(transport.captured) == 2
    env.send("续查未完成区间", session_id=sid)
    assert env.wait(sid)["job"]["status"] == "completed"
    assert not lookup("校对全书")
    assert len(transport.captured) == 3
    assert json.loads(path.read_text())["id"] == json.loads(original)["id"]
    requests = [json.loads(line) for line in (path.parent / "review-requests.jsonl").read_text().splitlines()]
    assert requests[-2]["targets"] == ["1/0:0"]


def test_explicit_resume_does_not_start_a_replacement_job(tmp_path):
    from transoria.bridge.errors import BridgeError

    transport = QueuedTransport([])
    env = _env(tmp_path, transport)
    with pytest.raises(BridgeError, match="断点"):
        env.send_with("断点续查", mode="proofread", sources=[TASK_SOURCE])
    assert not transport.captured and not env.call("sessions")["sessions"]


def test_named_context_preserves_nearby_dialogue_and_distant_evidence():
    from transoria.workflows.translation.review import ReviewItem
    from transoria.workflows.translation.review_batch import context_items

    book = [ReviewItem(str(i), "윤하 씨!" if i in (5, 120, 213) else "비가 왔다.", "下雨了。") for i in range(241)]
    targets = {"120"}
    full = context_items(book, [120], targets, 120)
    assert len(full) == 240
    for name in ("", "없는이름"):
        assert context_items(book, [120], targets, 120, names={"120": name}) == full
    result = context_items(book, [120], targets, 120, {"213"}, names={"120": "윤하"})
    keys = [int(item.segment_id) for item in result]
    assert keys == [*range(3, 8), *range(100, 120), *range(121, 141)]
    assert context_items(book, [120], targets, 120, {"213", "5"}, names={"120": "윤하"}) == [
        item for item in full if item.segment_id not in {"213", "5"}]


def test_model_can_request_only_a_named_characters_context(tmp_path):
    segments = [(f"0:{i}", "윤하 씨!" if i in (0, 29) else "비가 왔다.", "下雨了。") for i in range(32)]
    transport = QueuedTransport([_text_reply('{"id":"1/0:0","more_context":"120","context_name":"윤하"}\n'
                                             '{"done":true,"unfinished":[]}'), *[_text_reply("OK") for _ in range(10)]])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    requests = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    [expanded] = [row for row in requests if row.get("reason") == "context" and row["event"] == "sent"]
    assert expanded["targets"] == ["1/0:0"]
    assert expanded["context"] == [f"1/0:{i}" for i in (*range(1, 21), *range(27, 32))]


def test_swapped_reference_pairing_does_not_match_even_if_paths_are_the_same():
    from transoria.bridge.handlers.assistant_store import _source_signature

    rows = [{"kind": "epub", "path": "a", "id": "1", "role_confirmed": True, "role": "target", "pair_with": "2"},
            {"kind": "epub", "path": "b", "id": "2", "role_confirmed": True, "role": "source_ref"},
            {"kind": "epub", "path": "c", "id": "3", "role_confirmed": True, "role": "source_ref"}]
    assert _source_signature(rows) == _source_signature(rows[::-1])
    assert _source_signature(rows) != _source_signature([{**rows[0], "pair_with": "3"}, *rows[1:]])


@pytest.mark.parametrize("src,before,old,new,reason", [
    ("윤하 씨가 웃었다.", "先生笑了。", "先生", "女士", "后文写明윤하是姐姐"),
    ("누나를 만나 약을 건넸다.", "见到了姐姐，给她递了药。", "给她递", "递", "避免重复代词"),
    ("안경을 벗고 문질렀다.", "他摘下眼镜，用衣服擦了擦。", "，用衣服擦了擦", "，擦了擦", "原文没有写用衣服"),
    ("범인은 경찰이 잡았다.", "犯人抓住了警察。", "犯人抓住了警察", "犯人被警察抓住了", "经手的是警察"),
    ("그는 저를 놀렸다.", "小伙子把他当傻子。", "他", "我", "저是旁白自称"),
    ("“흰 우유?”", "“白牛奶？”", "白牛奶", "白宇允", "原文是谐音"),
    ("또 밀리네.", "又是米主管。", "米主管", "米莉", "人名"),
    ("彼女が来た。", "他来了。", "他", "她", "原文是彼女"),
])
def test_meaning_is_judged_by_the_reviewer_and_decided_by_the_user(tmp_path, src, before, old, new, reason):
    env, sid, transport = _review(tmp_path, [("0:0", src, before)], [
        {"id": "1/0:0", "old": old, "new": new, "reason": reason, "issue": "mistranslation"}])
    [card] = env.proposals(sid)
    assert card["suggested_dst"] == before.replace(old, new) and card["status"] == "pending"
    assert not _questions(env, sid) and len(transport.captured) == 1
    assert not env.call("changes", {"session_id": sid})["changes"]


@pytest.mark.parametrize("before,after,reason,marked", [
    ("允河老师！", "允河女士！", "对女性的敬称", True),
    ("允河先生！", "允河女士！", "윤하是女性", True),
    ("他笑了。", "她笑了。", "윤하是女性", True),
    ("他笑了。", "她笑了。", "允河是女性，应用她", True),
    ("先生笑了。", "女士笑了。", "允河是女性", True),
    # Could be his wife or himself: held for a look of its own, never decided here.
    ("允河的太太来了。", "允河夫人来了。", "称呼允河的妻子", True),
    ("允河老师来了。", "允河夫人来了。", "윤하是女性", True),
    ("允河来了。", "允河夫人来了。", "윤하是女性", True),
    ("允河先生来了。", "允河夫人来了。", "윤하是女性", True),
    ("允河先生来了。", "允河夫人来了。", "对女性的敬称", True),
    ("先生来了。", "夫人来了。", "允河是女性", True),
    ("他笑了。", "她笑了。", "说话的是民雅", False),
    ("允河女士！", "允河先生！", "윤하是男性", False),
])
def test_an_edit_against_a_confirmed_gender_is_marked_and_the_user_can_still_take_it(tmp_path, before, after, reason, marked):
    env = _env(tmp_path, QueuedTransport([]), [("0:0", "윤하 씨!", before)])
    fact = {"kind": "person", "name": "윤하", "translation": "允河", "relation": "男性", "related": ""}
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.call("set_relations", {"session_id": sid, "source_id": "1", "rows": [fact], "expected": []})
    env.call("set_backup", {"session_id": sid, "backup": False})
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [
        {"segment_id": "1/0:0", "old": before, "new": after, "issue": "gender", "reason": reason}]}})
    [card] = env.proposals(sid)
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [card["id"]]})
    assert bool(card.get("core_conflict")) == marked and not result["skipped"]
    [saved] = result["proposals"]
    assert saved["status"] == "accepted" and "core_conflict" not in saved
