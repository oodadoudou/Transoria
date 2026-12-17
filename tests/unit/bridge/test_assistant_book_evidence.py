"""Synthetic whole-book evidence and checkpoint regressions."""

import json
from pathlib import Path

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)
from transoria.workflows.translation.review_evidence import (
    source_facts,
    unsupported_gender,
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


def test_direct_character_evidence_follows_the_book_not_a_nickname(tmp_path):
    segments = [("0:0", "건장한 사내로 삼십 평생을 살아온 윤하가 말했다.", "做了三十年男人的允河说。"),
                ("0:1", "윤하가 웃었다.", "允河笑了。"), ("0:2", "윤하 씨!", "允河先生！")]
    facts = source_facts(s for _, s, _ in segments)
    assert [(f.name, f.pronoun) for f in facts] == [("윤하", "他")]
    assert not source_facts(["윤하가 웃었다.", "윤하 옆에 남자가 왔다.", "공주 같은 윤하."])
    assert unsupported_gender("允河先生！", "允河小姐！", "윤하 씨!", "윤하 被称公主", facts)
    assert not unsupported_gender("允河小姐！", "允河先生！", "윤하 씨!", "윤하", facts)
    env, sid, transport = _review(tmp_path, segments, [
        {"id": "1/0:2", "old": "先生", "new": "小姐", "reason": "公主是女性", "issue": "mistranslation"}])
    assert not env.proposals(sid)
    assert not _questions(env, sid)[0].get("bulk_dst")
    assert "윤하" in transport.captured[0]["payload"]["messages"][-1]["content"].split("[Review]")[0]


@pytest.mark.parametrize("old,new", [("先生", "女士"), ("小姐", "先生"), ("先生", "小姐"), ("他", "她")])
def test_unverified_gender_cannot_be_approved_in_bulk(tmp_path, old, new):
    env, sid, _ = _review(tmp_path, [("0:0", "윤하 씨가 웃었다.", f"{old}笑了。")], [
        {"id": "1/0:0", "old": old, "new": new, "reason": "称作公主", "issue": "pronoun"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert not q.get("bulk_dst") and q["replacements"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    q["bulk_dst"] = q["replacements"][0]
    assert not env.call("resolve_uncertainty", {"session_id": sid, "action": "accept_many", "items": [q]})["applied"]


def test_spliced_source_quote_cannot_authorize_deletion(tmp_path):
    env, sid, _ = _review(tmp_path, [("0:0", "안경을 벗고 옷으로 문질렀다.", "他摘下眼镜，用衣服擦了擦。")], [
        {"id": "1/0:0", "old": "摘下眼镜，用衣服擦了擦", "new": "擦了擦眼镜", "issue": "mistranslation",
             "reason": "原文只写了“안경을 문질렀다”，没有摘下或用衣服擦。"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert not q.get("bulk_dst") and "原文" in q["missing_evidence"]


def test_old_majority_is_a_warning_not_an_automatic_rename(tmp_path):
    env, sid, _ = _review(tmp_path, [(f"0:{i}", "김 주임이 왔다.", "金主任到了。") for i in range(6)], [
        {"id": "1/0:0", "old": "金主任", "new": "锦主任", "issue": "name", "term": "김 주임", "term_to": "锦主任", "reason": "同姓"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert q["hold"][3] == "金主任" and "6" in q["missing_evidence"] and not q.get("bulk_dst")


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
    assert "4 段" in card["missing_evidence"] and not card.get("bulk_dst")
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "에스퍼", "term_dst": "异能者"})
    assert [row["suggested_dst"] for row in env.proposals(sid)] == ["异能者来了。"] * 4


def test_stored_questions_cannot_bypass_term_or_gender_confirmation(tmp_path):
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
    assert not any(q.get("bulk_dst") for q in visible_uncertainties(questions))
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "에스퍼", "term_dst": "异能者"})
    assert len(env.proposals(sid)) == 3


def test_previously_pending_unsafe_edits_do_not_get_written_by_bulk_accept(tmp_path):
    env = _env(tmp_path, QueuedTransport([]), [("0:0", "윤하 씨!", "允河先生！"),
                                               ("0:1", "안경을 벗고 옷으로 문질렀다.", "他摘下眼镜，用衣服擦了擦。")])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    path = tmp_path / "cache" / "assistant" / sid / "proposals.json"
    rows = [{"id": str(i), "status": "pending", "source": "1", "kind": "text", "issue": "other", "segment_id": f"1/0:{i}",
                 "original_dst": before, "suggested_dst": after, "src": src, "reason": reason}
            for i, (before, after, src, reason) in enumerate([
                ("允河先生！", "允河女士！", "윤하 씨!", "公主是女性"),
                ("他摘下眼镜，用衣服擦了擦。", "他擦了擦眼镜。", "안경을 벗고 옷으로 문질렀다.", "原文没有写摘眼镜和用衣服擦。")])]
    path.write_text(json.dumps({"items": rows, "rejected": []}))
    response = env.call("resolve", {"action": "accept", "session_id": sid, "ids": ["0", "1"]})
    assert sorted(response["skipped"]) == ["0", "1"]
    assert not env.call("changes", {"session_id": sid})["changes"]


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


def test_another_person_cannot_supply_the_gender_of_an_addressee():
    facts = source_facts(["윤하는 남자였다.", "윤하가 웃었다.", "민아는 여자였다.", "민아가 웃었다."])
    assert len(facts) == 2
    assert unsupported_gender("敏雅叫了一声允河先生。", "敏雅叫了一声允河小姐。",
                              "민아가 윤하 씨를 불렀다.", "민아是女性", facts)
    assert unsupported_gender("允河！", "允河小姐！", "윤하 씨!", "公主", facts)


def test_swapped_reference_pairing_does_not_match_even_if_paths_are_the_same():
    from transoria.bridge.handlers.assistant_store import _source_signature

    rows = [{"kind": "epub", "path": "a", "id": "1", "role_confirmed": True, "role": "target", "pair_with": "2"},
            {"kind": "epub", "path": "b", "id": "2", "role_confirmed": True, "role": "source_ref"},
            {"kind": "epub", "path": "c", "id": "3", "role_confirmed": True, "role": "source_ref"}]
    assert _source_signature(rows) == _source_signature(rows[::-1])
    assert _source_signature(rows) != _source_signature([{**rows[0], "pair_with": "3"}, *rows[1:]])


@pytest.mark.parametrize("issue", ["mistranslation", "pronoun"])
def test_partial_rewrite_of_established_full_name_needs_individual_review(tmp_path, issue):
    rows = [(f"0:{i}", "차지훈이 왔다.", "车志勋来了。") for i in range(10)]
    rows[1] = ("0:1", "차지훈은 웃었다.", "车志勋笑了。")
    env, sid, _ = _review(tmp_path, rows, [
        {"id": "1/0:0", "old": "车", "new": "那个", "issue": issue, "reason": "首字是修饰语"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert "车志勋" in q["question"] and "차지훈" in q["question"]
    assert not q.get("bulk_dst") and not q.get("consistency")


def test_attested_full_name_typo_is_not_a_new_short_name_decision(tmp_path):
    segments = [(f"0:{i}", "차지훈이 왔다.", "车志勋来了。") for i in range(10)]
    segments[1] = ("0:1", "차지훈은 웃었다.", "车志勋笑了。")
    segments += [("0:10", "지훈이 왔다.", "俊秀来了。"), ("0:11", "차지훈이 왔다.", "车志的勋来了。"),
                 ("0:12", "지훈이 왔다.", "志的勋来了。")]
    env, sid, _ = _review(tmp_path, segments, [
        {"id": "1/0:10", "old": "俊秀", "new": "志勋", "issue": "name",
         "term": "지훈", "term_to": "志勋", "reason": "名字不符"},
        *[{"id": f"1/0:{i}", "old": "志的勋", "new": "志勋", "issue": "mistranslation",
           "reason": "多了一个字"} for i in (11, 12)]])
    [q] = _questions(env, sid)
    assert q["segment_id"] == "1/0:12"
    repair = next(p for p in env.proposals(sid) if p["segment_id"] == "1/0:11")
    assert not repair.get("basis")
    (tmp_path / "in/sample.txt").write_text("".join(src + "\n" for _, src, _ in segments), encoding="utf-8")
    [output] = env.router.call("proofreading.regenerate_outputs", {"task_id": TASK_SOURCE["task_id"]})["translated_files"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [repair["id"]]})
    assert not result["warnings"]
    assert any(p["id"] == repair["id"] and p["status"] == "accepted" for p in result["proposals"])
    assert Path(output).read_text("utf-8").splitlines()[-2:] == ["车志勋来了。", "志的勋来了。"]


@pytest.mark.parametrize("issue", ["gender", "mistranslation"])
def test_unrelated_character_cannot_justify_removing_a_pronoun(tmp_path, issue):
    env, sid, _ = _review(tmp_path, [("0:0", "누나를 만나 약을 건넸다.", "见到了姐姐，给她递了药。")], [
        {"id": "1/0:0", "old": "给她递", "new": "递", "issue": issue, "reason": "主角是男性，原文没有女性代词"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert q["replacements"] == ["见到了姐姐，递了药。"] and not q.get("bulk_dst")


def test_group_actor_change_is_not_grounded_by_topic_alone(tmp_path):
    env, sid, _ = _review(tmp_path, [("0:0", "다른 친구들은 어디 갔는지 혼자 온 수진을 보고 한숨을 쉬었다.",
                                    "其他朋友不知去哪儿了，看到秀珍独自过来，敏雅叹了口气。")], [
        {"id": "1/0:0", "old": "敏雅", "new": "其他朋友都", "issue": "mistranslation",
         "reason": "原文主语“다른 친구들은”支配后面的动作。"}])
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert not q.get("bulk_dst") and "动作" in q["missing_evidence"]


def test_only_unsettled_participant_gets_one_context_request(tmp_path, monkeypatch):
    from transoria.workflows.assistant import sampling

    monkeypatch.setattr(sampling, "draw", lambda chapters, rate: (
        sampling.BookSample(16, {"1/0:0"}), {"1/0:0", "1/0:1"}))
    rows = [(f"0:{i}", "잠깐.", "等等。") for i in range(16)]
    rows[0] = ("0:0", "해가 졌다. 그 기자가 처음에 도운 사람이었다.", "太阳升起了。那记者最早帮了一个人。")
    rows[1] = ("0:1", "문이 열렸다.", "门关了。")
    rows[8] = ("0:8", "기자가 도운 사람은 의사였다.", "记者帮助的是医生。")
    edit = {"id": "1/0:0", "old": "那记者最早帮了一个人", "new": "那记者是最早被帮助的人",
            "issue": "mistranslation", "reason": "“도운 사람”指得到帮助的人"}
    other = {"id": "1/0:1", "old": "关", "new": "开", "issue": "mistranslation", "reason": "열렸다"}
    same = {"id": "1/0:0", "old": "升起", "new": "落下", "issue": "mistranslation", "reason": "해가 졌다"}
    reply = "\n".join(json.dumps(x) for x in [edit, other, same, {"done": True, "unfinished": []}])
    transport = QueuedTransport([_text_reply(reply), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["sampling"]["reviewed"] == 2 and job["status"] == "completed"
    logs = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    first, partial, extra, final = logs
    assert partial["reviewed"] == ["1/0:1"] and partial["more_context"] == ["1/0:0"]
    assert extra["reason"] == "context" and extra["parent"] == first["id"]
    assert extra["targets"] == final["reviewed"] == ["1/0:0"] and "1/0:8" in extra["context"]
    assert sorted(p["suggested_dst"] for p in env.proposals(sid)) == ["太阳落下了。那记者最早帮了一个人。", "门开了。"]
    assert not _questions(env, sid)


def test_neutral_title_does_not_confirm_gender_by_model_assertion(tmp_path):
    env, sid, _ = _review(tmp_path, [("0:0", "선생, 무슨 일이죠?", "老师，出什么事了？")], [
        {"id": "1/0:0", "old": "老师", "new": "先生", "issue": "address", "reason": "这是对成年男性的敬称"}], mode="sample")
    assert not env.proposals(sid)
    [q] = _questions(env, sid)
    assert not q.get("bulk_dst") and "性别" in q["missing_evidence"]


def test_direct_action_with_both_participants_does_not_need_another_request(tmp_path):
    env, sid, transport = _review(tmp_path, [("0:0", "경찰이 범인을 잡았다.", "警察被犯人抓住了。")], [
        {"id": "1/0:0", "old": "警察被犯人抓住了", "new": "警察抓住了犯人", "issue": "mistranslation",
         "reason": "“경찰이 범인을 잡았다”明确由警察抓人。"}])
    assert [row["suggested_dst"] for row in env.proposals(sid)] == ["警察抓住了犯人。"]
    assert len(transport.captured) == 1 and not _questions(env, sid)


@pytest.mark.parametrize("quote,allowed", [("기자가 도운 사람은 의사였다", True),
                                           ("기자가 도운 사람은 작가였다", False), ("비가 많이 내렸다", False)])
def test_verified_action_must_use_real_related_source_context(tmp_path, quote, allowed):
    env = _env(tmp_path, QueuedTransport([]), [("0:0", "그 기자가 처음에 도운 사람이었다.", "那记者最早帮了一个人。"),
                                               ("0:1", "비가 많이 내렸다.", "雨下得很大。"),
                                               ("0:2", "기자가 도운 사람은 의사였다.", "记者帮助的是医生。")])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edit = {"segment_id": "1/0:0", "old": "那记者最早帮了一个人", "new": "他最早被那记者帮助过",
            "issue": "mistranslation", "reason": f"下文“{quote}”指明了谁帮助谁。"}
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    assert bool(env.proposals(sid)) == allowed
