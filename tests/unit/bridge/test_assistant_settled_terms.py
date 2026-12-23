"""A word the book already translates one way never stops a review. Synthetic text only."""

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_assistant_term_pause import _edit, _questions, _reply
from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE, _env, _text_reply
from transoria.workflows.assistant.sample_index import SampleIndex
from transoria.workflows.assistant.workspace import Segment
from transoria.workflows.translation.review import ReviewSuggestion

VERBS = "来去走笑哭说看听坐站跑跳"


@pytest.fixture(autouse=True)
def one_request_at_a_time(monkeypatch):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)


def test_a_settled_word_never_pauses_and_every_doubted_place_stays_visible(tmp_path):
    rows = [(f"0:{i}", "매니저가 왔다.", f"经纪人{VERBS[i % 12]}了。") for i in range(48)]
    rows[12] = ("0:12", "백화점 매니저가 왔다.", "百货店的经纪人来了。")
    transport = QueuedTransport([_reply(_edit(0, "经纪人", "经理们", "原文매니저"),
                                        _edit(12, "经纪人", "负责人", "매니저指商场负责人")), _text_reply("OK"), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("完整校对", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    assert not env.proposals(sid)
    questions = {q["segment_id"]: q for q in _questions(env, sid)}
    assert set(questions) == {"1/0:0", "1/0:12"}
    for q in questions.values():
        assert not q.get("consistency") and q["bulk_dst"] == q["replacements"][0] and "经纪人" in q["question"]
    assert questions["1/0:12"]["replacements"] == ["百货店的负责人来了。"]
    env.call("set_backup", {"session_id": sid, "backup": False})
    env.call("resolve_uncertainty", {"session_id": sid, "id": questions["1/0:12"]["id"], "action": "edit",
                                     "dst": "百货店的负责人来了。"})
    items = env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]
    assert items[12]["dst"] == "百货店的负责人来了。" and items[0]["dst"] == rows[0][2]


def test_candidates_are_whole_words_not_the_letters_that_differ():
    rows = [Segment(f"1/0:{i}", "매니저가 왔다.", f"经纪人{verb}了。") for i, verb in enumerate(VERBS)]
    edit = ReviewSuggestion("1/0:0", rows[0].dst, "经理们来了。", "mistranslation", "原文매니저")
    question = SampleIndex(rows).question(edit, rows[0])
    assert question.candidates == ("经纪人", "经理们")


@pytest.mark.parametrize("message", ["哨兵这个词译得很好", "千万别把哨兵改成异能者", "把哨兵都改成异能者"])
def test_words_found_in_a_chat_message_never_decide_for_the_user(tmp_path, message):
    rows = [(f"0:{i}", "에스퍼가 왔다.", f"哨兵{VERBS[i]}了。") for i in range(12)]
    env = _env(tmp_path, QueuedTransport([_reply(*[_edit(i, "哨兵", "异能者", "에스퍼") for i in range(3)]), _text_reply("OK")]), rows)
    sid = env.send_with(message, mode="proofread", sources=[TASK_SOURCE])
    env.wait(sid)
    [card] = _questions(env, sid)
    assert not env.proposals(sid) and "另有 2 处" in card["missing_evidence"]


def test_a_name_the_book_uses_everywhere_is_not_called_unconfirmed(tmp_path):
    rows = [(f"0:{i}", "용천하가 왔다.", "龙天下来了。") for i in range(18)]
    rows += [("0:18", "용천하가 웃었다.", "龙天夏笑了。"), ("0:19", "그가 용천하를 봤다.", "他看了他。")]
    name = {"id": "1/0:18", "old": "龙天夏", "new": "龙天下", "issue": "name", "reason": "용천하",
            "term": "용천하", "term_to": "龙天下"}
    person = {"id": "1/0:19", "old": "看了他", "new": "看了龙天下", "issue": "pronoun", "reason": "原文写明용천하"}
    env = _env(tmp_path, QueuedTransport([_reply(name, person)]), rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    env.wait(sid)
    assert "1/0:19" in {p["segment_id"] for p in env.proposals(sid)}
    assert not any("未确认的译名" in q["question"] for q in _questions(env, sid))


def _doubted_twice(tmp_path, *later):
    rows = [(f"0:{i}", "매니저가 왔다.", f"经纪人{VERBS[i % 12]}了。") for i in range(48)]
    first = [_edit(i, "经纪人", "负责人", "매니저指商场负责人") for i in (3, 7)]
    env = _env(tmp_path, QueuedTransport([_reply(*first), *later, _text_reply("OK"), _text_reply("OK")]), rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    env.wait(sid)
    env.call("set_backup", {"session_id": sid, "backup": False})
    return env, sid


def test_one_claim_is_one_card_that_moves_on_to_its_next_place(tmp_path):
    env, sid = _doubted_twice(tmp_path, _reply(_edit(25, "经纪人", "负责人", "매니저指商场负责人")))
    [card] = _questions(env, sid)
    assert card["segment_id"] == "1/0:3" and "另有 2 处" in card["missing_evidence"]
    assert "places" not in card and "claim" not in card
    for local in (3, 7, 25):
        [card] = [q for q in _questions(env, sid) if q["status"] == "open"]
        assert card["segment_id"] == f"1/0:{local}"
        env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "edit",
                                         "dst": card["replacements"][0]})
    assert not [q for q in _questions(env, sid) if q["status"] == "open"]
    items = env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]
    assert [i for i, item in enumerate(items) if "负责人" in item["dst"]] == [3, 7, 25]


def test_declining_a_claim_declines_all_its_places_for_good(tmp_path):
    env, sid = _doubted_twice(tmp_path)
    [card] = _questions(env, sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "keep"})
    assert not [q for q in _questions(env, sid) if q["status"] == "open"]
    assert not env.call("changes", {"session_id": sid})["changes"]


def test_a_stated_rename_of_a_settled_name_is_one_card_and_never_pauses(tmp_path):
    rows = [(f"0:{i}", "김하늘이 왔다.", f"金夏宁{VERBS[i % 12]}了。") for i in range(48)]
    claims = [{**_edit(i, "金夏宁", "金河娜", "人名音译"), "issue": "name", "term": "김하늘", "term_to": "金河娜"} for i in (1, 4)]
    env = _env(tmp_path, QueuedTransport([_reply(*claims), _text_reply("OK"), _text_reply("OK")]), rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    [card] = _questions(env, sid)
    assert card["candidates"] == ["金河娜"] and not card.get("consistency") and not env.proposals(sid)


def test_one_name_dispute_is_one_card_and_one_decision_settles_it(tmp_path):
    rows = [(f"0:{i}", "바다가 왔다.", f"海达{VERBS[i % 12]}了。") for i in range(12)]
    claims = [{**_edit(i, "海达", name, "角色名"), "issue": "name", "term": "바다", "term_to": name}
              for i, name in enumerate(("大海", "巴达", "巴达", "巴达"))]
    env = _env(tmp_path, QueuedTransport([_reply(*claims), *[_text_reply("OK") for _ in range(5)]]), rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    env.wait(sid)
    [card] = [q for q in _questions(env, sid) if set(q["candidates"]) == {"大海", "巴达"}]
    assert "另有 2 处" in card["missing_evidence"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "바다", "term_dst": "大海"})
    env.wait(sid)
    closed = next(q for q in _questions(env, sid) if q["id"] == card["id"])
    assert closed["status"] == "term_decided" and "另有" not in closed["missing_evidence"]


def test_residue_in_one_paragraph_is_one_edit_and_other_fixes_stay_separate(tmp_path):
    rows = [("0:0", "뭐해 ㅋㅋ 자? ㅋㅋ 잘자 ㅋㅋ 형", "干嘛呢ㅋㅋ，睡了吗？ㅋㅋ，晚安ㅋㅋ，大叔。")]
    edits = [{**_edit(0, old, new, f"残留{n}"), "issue": "residue"} for n, (old, new) in enumerate(
        (("干嘛呢ㅋㅋ", "干嘛呢哈哈"), ("睡了吗？ㅋㅋ", "睡了吗？哈哈"), ("晚安ㅋㅋ", "晚安哈哈")))]
    env = _env(tmp_path, QueuedTransport([_reply(*edits, _edit(0, "干嘛呢", "在做什么", "语气")), _text_reply("OK")]), rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    env.wait(sid)
    residue = [p for p in env.proposals(sid) if p["issue"] == "residue"]
    assert [p["suggested_dst"] for p in residue] == ["干嘛呢哈哈，睡了吗？哈哈，晚安哈哈，大叔。"]
    assert [p["issue"] for p in env.proposals(sid)].count("mistranslation") == 1


def test_a_phrase_cut_by_a_shared_letter_is_searched_whole():
    from transoria.workflows.assistant.sampling import BookSample

    book = BookSample(3)
    book.learn(ReviewSuggestion("a", "哥几个给我打电话。", "哥哥们给我打电话。", "address", "称呼"), "형들이 전화했다.")
    rows = [Segment("a", "형들이 전화했다.", "哥几个给我打电话。"), Segment("b", "몇 개 샀다.", "买了几个。"),
            Segment("c", "형들이 왔다.", "哥几个来了。")]
    [case] = book.candidates(rows, {"a"})
    assert case.choose({"groups": list(case.groups)}) == {"c"}


def test_a_settled_name_put_on_someone_else_can_still_be_corrected(tmp_path):
    rows = [(f"0:{i}", "송화가 왔다.", f"松花{VERBS[i % 12]}了。") for i in range(12)]
    rows.append(("0:12", "송화가 천하를 불렀다.", "松花叫了松花。"))
    edit = {"id": "1/0:12", "old": "叫了松花", "new": "叫了天下", "issue": "mistranslation", "reason": "原文「송화가 천하를」，被叫的是천하"}
    env = _env(tmp_path, QueuedTransport([_reply(edit), _text_reply("OK")]), rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    env.wait(sid)
    assert [p["suggested_dst"] for p in env.proposals(sid)] == ["松花叫了天下。"]


def test_a_protected_name_may_leave_only_the_place_it_never_belonged():
    from transoria.workflows.assistant.sample_index import protected_term

    names = {"송화": "松花"}
    assert protected_term("松花叫了松花。", "松花叫了天下。", "송화가 천하를 불렀다.", names) == ""
    assert protected_term("松花叫了松花。", "天下叫了天下。", "송화가 천하를 불렀다.", names) == "송화"
    assert protected_term("松花来了。", "菊花来了。", "송화가 왔다.", names) == "송화"


@pytest.mark.parametrize(("others", "asked"), [(3, False), (30, True)])
def test_a_name_is_settled_by_most_of_its_sentences_not_by_every_one(tmp_path, others, asked):
    rows = [(f"0:{i}", "용천하가 왔다.", "龙天下来了。") for i in range(18)]
    rows += [(f"0:{18 + i}", "그가 웃었다.", "龙天下笑了。") for i in range(others)]
    last = 18 + others
    rows += [(f"0:{last}", "용천하가 웃었다.", "龙天夏笑了。"), (f"0:{last + 1}", "그가 용천하를 봤다.", "他看了他。")]
    edits = [{"segment_id": f"1/0:{last}", "old": "龙天夏", "new": "龙天下", "issue": "name", "reason": "용천하",
              "term": "용천하", "term_to": "龙天下"},
             {"segment_id": f"1/0:{last + 1}", "old": "看了他", "new": "看了龙天下", "issue": "pronoun", "reason": "原文写明용천하"}]
    env = _env(tmp_path, QueuedTransport([]), rows)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    assert any("未确认的译名" in q["question"] for q in _questions(env, sid)) is asked
