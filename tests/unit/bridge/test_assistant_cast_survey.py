"""A long review learns who the characters are first, and no edit overrules that record unseen."""

import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE, _env, _text_reply
from transoria.bridge.errors import BridgeError
from transoria.workflows.assistant.relations import gender_conflicts, grounded_cast, merge_cast, pending_cast
from transoria.workflows.assistant.survey import Person, attested_people, passages_about
from transoria.workflows.assistant.workspace import Segment

PEOPLE = {"people": [{"names": ["강윤하", "윤하"], "translations": ["姜允河", "允河"]},
                     {"names": ["민지", "없는이름"], "translations": ["敏智", "不在书中"]}],
          "clues": ["남자", "여동생"]}
SEGMENTS = [(f"0:{i}", "비가 온다.", f"下雨了{i}。") for i in range(60)]
SEGMENTS[0] = ("0:0", "강윤하가 왔다.", "姜允河来了，她笑了。")
SEGMENTS[41] = ("0:41", "남자인 강윤하의 눈물.", "身为男人的姜允河的眼泪。")
SEGMENTS[50] = ("0:50", "민지는 윤하의 여동생이다.", "敏智是允河的姐姐。")
MALE = {"id": "1/0:41", "name": "강윤하", "relation": "남자", "related": "", "quote": "남자인 강윤하"}
SISTER = {"id": "1/0:50", "name": "민지", "relation": "妹妹", "related": "윤하", "quote": "윤하의 여동생"}
DONE = '{"done":true,"unfinished":[]}'


@pytest.fixture(autouse=True)
def small_reviews_survey(monkeypatch):
    monkeypatch.setattr("transoria.workflows.assistant.job.SURVEY_MIN_SEGMENTS", 50)


def _reply(*rows):
    return _text_reply("\n".join(json.dumps(row, ensure_ascii=False) for row in rows))


def _review(tmp_path, facts, *edits, people=PEOPLE, segments=SEGMENTS):
    transport = QueuedTransport([_text_reply(json.dumps(people)), _text_reply(json.dumps(facts)),
                                 _reply(*edits, json.loads(DONE)), *[_text_reply("OK")] * 12])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    state = env.wait(sid)
    assert state["job"]["status"] == "completed"
    return env, sid, transport, state


def _messages(call):
    return str(call["payload"]["messages"])


def test_gender_stated_far_away_reaches_the_batch_and_holds_a_contrary_edit(tmp_path):
    edit = {"id": "1/0:0", "old": "她", "new": "他", "issue": "gender", "reason": "강윤하"}
    env, sid, transport, state = _review(tmp_path, [MALE, SISTER], edit)
    drafts = state["sources"][0]["relation_drafts"]
    male, sister = drafts
    assert male["relation"] == "男性" and not male["related"] and "남자인 강윤하" in male["quote"]
    assert male["translation"] == "姜允河" and male["aliases"] == ["윤하", "允河"]
    assert (sister["name"], sister["relation"], sister["related"]) == ("민지", "妹妹", "윤하")
    # The translation is never offered as evidence for who someone is.
    assert "남자인 강윤하의 눈물" in _messages(transport.captured[1]) and "身为男人的" not in _messages(transport.captured[1])
    first = _messages(transport.captured[2])
    assert "강윤하 → 姜允河 · 男性" in first and "남자인 강윤하" in first
    # The record agrees with this edit.
    assert not env.proposals(sid)[0].get("core_conflict")
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [
        {"segment_id": "1/0:0", "old": "姜允河来了", "new": "姜允河小姐来了", "issue": "address", "reason": "강윤하"}]}})
    [held] = [item for item in env.proposals(sid) if item.get("core_conflict")]
    assert held["core_conflict"].startswith("강윤하 · 男性 · ") and "남자인 강윤하" in held["core_conflict"]


def test_short_name_in_a_paragraph_still_brings_the_record(tmp_path):
    segments = [*SEGMENTS]
    segments[0] = ("0:0", "윤하가 왔다.", "允河来了，他笑了。")
    edit = {"id": "1/0:0", "old": "他", "new": "她", "issue": "gender", "reason": "允河是女性"}
    env, sid, transport, _ = _review(tmp_path, [MALE], edit, segments=segments)
    [card] = env.proposals(sid)
    assert "강윤하 · 男性" in card["core_conflict"]


@pytest.mark.parametrize("fact", [
    {**MALE, "quote": "그는 남자다"},
    {**MALE, "quote": ""},
    {**MALE, "quote": "身为男人的姜允河"},
    {**MALE, "id": "1/0:0"},
    {**MALE, "id": "9/9:9"},
    {**MALE, "name": "아무개"},
    {**MALE, "relation": 3},
    "강윤하", None,
])
def test_a_gender_without_its_own_words_in_the_source_is_not_recorded(tmp_path, fact):
    _, _, transport, state = _review(tmp_path, [fact])
    assert not state["sources"][0].get("relation_drafts")
    assert "人物记录（" not in _messages(transport.captured[2])


def test_contradicting_records_ask_once_and_the_answer_becomes_the_confirmed_relation(tmp_path):
    segments = [*SEGMENTS]
    segments[45] = ("0:45", "여자인 강윤하.", "身为女人的姜允河。")
    female = {**MALE, "id": "1/0:45", "relation": "女性", "quote": "여자인 강윤하"}
    env, sid, transport, state = _review(tmp_path, [MALE, female], segments=segments)
    assert {row["relation"] for row in state["sources"][0]["relation_drafts"]} == {"男性", "女性"}
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert "姜允河" in question["question"] and [row["relation"] for row in question["relations"]] == ["男性", "女性"]
    payload = {"session_id": sid, "id": question["id"], "action": "confirm_relation"}
    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {**payload, "relation": "哥哥"})
    env.call("resolve_uncertainty", {**payload, "relation": "男性"})
    [target] = env.wait(sid)["sources"]
    [confirmed] = target["core_relations"]
    assert confirmed["relation"] == "男性" and confirmed["aliases"] == ["윤하", "允河"]
    assert not target["relation_drafts"]
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["status"] == "relation_confirmed"
    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {**payload, "relation": "女性"})


@pytest.mark.parametrize("method", ["set_relations", "set_sources"])
def test_confirming_in_the_relation_table_closes_the_question(tmp_path, method):
    segments = [*SEGMENTS]
    segments[45] = ("0:45", "여자인 강윤하.", "身为女人的姜允河。")
    female = {**MALE, "id": "1/0:45", "relation": "女性", "quote": "여자인 강윤하"}
    env, sid, _, state = _review(tmp_path, [MALE, female], segments=segments)
    row = next(row for row in state["sources"][0]["relation_drafts"] if row["relation"] == "女性")
    if method == "set_relations":
        env.call(method, {"session_id": sid, "source_id": "1", "rows": [row], "expected": []})
    else:
        env.call(method, {"session_id": sid, "sources": [{**state["sources"][0], "core_relations": [row]}]})
    assert not env.wait(sid)["sources"][0]["relation_drafts"]
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["status"] == "relation_confirmed" and "女性" in question["resolution"]


def test_the_survey_runs_once_per_book_and_its_tokens_count(tmp_path):
    env, sid, transport, state = _review(tmp_path, [MALE])
    metrics = state["job"]["metrics"]
    assert metrics["cast_input_tokens"] > 0 and state["job"]["tokens_used"] >= metrics["cast_input_tokens"]
    transport.responses[:] = [_text_reply("OK")] * 12
    before = len(transport.captured)
    env.send_with("再校对全书", session_id=sid, mode="proofread", request_id="again")
    assert env.wait(sid)["job"]["status"] == "completed"
    assert all("整理人物" not in _messages(call) for call in transport.captured[before:])
    rows = env.call("request_log", {"session_id": sid, "filter": "all", "offset": 0})["rows"]
    assert sum(row.get("reason") == "cast" for row in rows) == 2


@pytest.mark.parametrize(
    "broken",
    [
        "抱歉",
        "[]",
        pytest.param("[" * 100_000, id="deeply-nested-json"),
        '{"people": 3}',
        '{"people":[{"names":["없는이름"]}]}',
    ],
)
def test_a_failed_survey_never_stops_the_review_or_is_paid_for_again(tmp_path, broken):
    transport = QueuedTransport([*[_text_reply(broken)] * (2 if broken[0] in "抱[" else 1), *[_text_reply("OK")] * 12])
    env = _env(tmp_path, transport, SEGMENTS)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    state = env.wait(sid)
    assert state["job"]["status"] == "completed" and state["job"]["coverage"]["reviewed_total"] == 60
    assert any(event["kind"] == "warning" for event in state["events"]) == (broken[0] in "抱[")
    before = len(transport.captured)
    transport.responses[:] = [_text_reply("OK")] * 12
    env.send_with("再校对全书", session_id=sid, mode="proofread", request_id="again")
    assert all("整理人物" not in _messages(call) for call in transport.captured[before:])


def test_one_badly_formed_reply_is_asked_for_again(tmp_path):
    transport = QueuedTransport([_text_reply(json.dumps(PEOPLE)), _text_reply("抱歉"), _text_reply(f"结果：{json.dumps([MALE])}"),
                                 *[_text_reply("OK")] * 12])
    env = _env(tmp_path, transport, SEGMENTS)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    [draft] = env.wait(sid)["sources"][0]["relation_drafts"]
    assert draft["relation"] == "男性"


def test_a_book_replaced_during_the_survey_gets_none_of_the_old_records(tmp_path, monkeypatch):
    from transoria.bridge.handlers.assistant_store import SessionStore

    sessions, create = [], SessionStore.create
    monkeypatch.setattr(SessionStore, "create", lambda *args: sessions.append(create(*args)) or sessions[-1])

    class Moved(QueuedTransport):
        async def execute(self, *args, **kwargs):
            if len(self.captured) == 1:
                sessions[0].sources[0].pop("cast_surveyed")  # what relocating or re-pairing the book does
            return await super().execute(*args, **kwargs)

    transport = Moved([_text_reply(json.dumps(PEOPLE)), _text_reply(json.dumps([MALE])), *[_text_reply("OK")] * 12])
    env = _env(tmp_path, transport, SEGMENTS)
    env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    [target] = sessions[0].sources
    assert len(transport.captured) > 2 and not target.get("relation_drafts") and not target.get("cast_surveyed")


def test_the_same_contradiction_is_not_asked_again_after_the_user_kept_it(tmp_path):
    segments = [*SEGMENTS]
    segments[45] = ("0:45", "여자인 강윤하.", "身为女人的姜允河。")
    female = {**MALE, "id": "1/0:45", "relation": "女性", "quote": "여자인 강윤하"}
    env, sid, transport, _ = _review(tmp_path, [female, MALE], segments=segments)
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "keep"})
    session = next(tmp_path.rglob("session.json"))
    data = json.loads(session.read_text())
    data["sources"][0]["relation_drafts"].reverse()
    session.write_text(json.dumps(data))
    env.reopen()
    transport.responses[:] = [_reply({"cast": ["1/0:2", "비가", "", "", "", ""]}, json.loads(DONE)), *[_text_reply("OK")] * 12]
    env.send_with("再校对全书", session_id=sid, mode="proofread", request_id="again")
    assert len(env.call("uncertainties", {"session_id": sid})["uncertainties"]) == 1


def test_a_short_review_does_not_survey(tmp_path):
    transport = QueuedTransport([_text_reply("OK")] * 6)
    env = _env(tmp_path, transport, SEGMENTS[:49])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    assert all("整理人物" not in _messages(call) for call in transport.captured)


def test_a_reviewer_can_record_a_gender_it_read(tmp_path):
    segments = [*SEGMENTS]
    segments[1] = ("0:1", *SEGMENTS[41][1:])
    cast = {"cast": ["1/0:1", "강윤하", "姜允河", "男性", "", "남자인 강윤하"]}
    pronoun = {"cast": ["1/0:0", "강윤하", "姜允河", "女性", "", "她笑了"]}
    _, _, _, state = _review(tmp_path, [], cast, pronoun, segments=segments)
    [draft] = [row for row in state["sources"][0]["relation_drafts"] if row["relation"]]
    assert draft["relation"] == "男性" and draft["evidence_id"] == "1/0:1"


def _row(name="강윤하", relation="男性", related="", basis="src", **extra):
    quote = f"{name} {related} {relation}"
    return dict(kind="person", name=name, translation="", relation=relation, related=related, quote=quote,
                evidence_id="1/0:1", basis=basis, **extra)


def test_reworded_relations_share_one_row_and_never_push_out_a_gender():
    rows = [_row(aliases=["윤하"])]
    for word in ("恋人", "男朋友", "伴侣", "年下男友"):
        rows = merge_cast(rows, _row("강윤하", word, "민지"))
        rows = merge_cast(rows, _row("민지", word, "윤하"))
    assert [(row["name"], row["relation"], row["related"]) for row in rows] == [
        ("강윤하", "男性", ""), ("강윤하", "恋人", "민지")]
    rows = merge_cast(rows, _row("윤하", "外号", "강윤하"))
    assert len(rows) == 3
    for i in range(80):
        rows = merge_cast(rows, _row(f"사람{i}", "同学", "민지", aliases=[f"별명{i}"]))
    rows = merge_cast(rows, _row("나중", "女性"))
    assert len(rows) == 84 and [row["name"] for row in rows[:2]] == ["강윤하", "나중"]


def test_a_confirmed_gender_outranks_every_record_of_the_same_person():
    confirmed = {**_row(relation="女性"), "aliases": ["윤하"]}
    drafts = [_row("윤하", "男性"), _row("민지", "女性"), _row("민지", "男性", basis="dst")]
    left = pending_cast({"core_relations": [confirmed], "relation_drafts": drafts})
    assert [(row["name"], row["relation"]) for row in left] == [("민지", "女性")]
    assert not gender_conflicts(left)


def test_gender_evidence_must_sit_near_the_name():
    src = "윤하가 왔다." + "비" * 200 + "남자다."
    assert grounded_cast(("1/0:0", "윤하", "", "男性", "", "남자다"), src, "") is None
    near = grounded_cast(("1/0:0", "윤하", "", "男性", "", "남자다"), src + "윤하는 남자다.", "")
    assert near["relation"] == "男性" and "윤하는 남자다" in near["quote"]
    assert grounded_cast(("1/0:0", "允河", "允河", "男性", "", "男人"), "", "允河是男人。")["relation"] == ""


def test_passages_cover_the_whole_book_and_prefer_words_about_the_person():
    rows = [Segment(f"1/0:{i}", f"윤하가 {i}번 말했다.", "") for i in range(1000)]
    rows[777] = Segment("1/0:777", "남자인 윤하는 웃었다.", "")
    chosen = passages_about(Person(("윤하",), ()), rows, ["남자"])
    assert rows[777] in chosen and len(chosen) == 20
    places = [int(row.segment_id.split(":")[1]) for row in chosen]
    assert places == sorted(places) and places[-1] >= 900


def test_shared_or_invented_spellings_are_dropped():
    rows = [Segment("1/0:0", "윤하와 민지, 하나.", "允河和敏智。")]
    people = attested_people([{"names": ["윤하", "하나"], "translations": ["允河", "敏智"]},
                              {"names": ["민지", "하나", "가짜"], "translations": ["敏智"]}, "x", {"names": None}], rows)
    assert people == [Person(("윤하",), ("允河",)), Person(("민지",), ())]


def test_a_name_inside_another_persons_name_is_not_a_mention_of_them():
    rows = [Segment("1/0:0", "여자인 강민지가 왔다.", "姜敏智来了。"), Segment("1/0:1", "민지는 남자다. 수가 왔다.", "敏智是男人。")]
    people = attested_people([{"names": ["민지"], "translations": ["敏智"]}, {"names": ["강민지"], "translations": ["姜敏智"]},
                              {"names": ["수"], "translations": ["秀"]}], rows)
    assert [person.names for person in people] == [("민지",), ("강민지",)]
    assert passages_about(people[0], rows, ["남자", "여자"]) == [rows[1]]


def test_accepting_an_edit_during_the_survey_keeps_its_result(tmp_path, monkeypatch):
    from transoria.bridge.handlers.assistant_store import SessionStore

    sessions, create = [], SessionStore.create
    monkeypatch.setattr(SessionStore, "create", lambda *args: sessions.append(create(*args)) or sessions[-1])

    class Edited(QueuedTransport):
        async def execute(self, *args, **kwargs):
            if len(self.captured) == 1:
                sessions[0].sources[0]["content_hash"] = "after the user's edit"
            return await super().execute(*args, **kwargs)

    env = _env(tmp_path, Edited([_text_reply(json.dumps(PEOPLE)), _text_reply(json.dumps([MALE])), *[_text_reply("OK")] * 12]), SEGMENTS)
    env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert [row["relation"] for row in sessions[0].sources[0]["relation_drafts"]] == ["男性"]


@pytest.mark.parametrize(("reason", "held"), [
    ("此处所指为女性", True), ("后文以“她”指称", True), ("강윤하", True), ("说话的是民雅", False), ("민지", False), ("此处所指为민지", False)])
def test_a_reason_without_a_name_is_held_for_the_one_person_the_source_names(tmp_path, reason, held):
    segments = [*SEGMENTS]
    segments[0] = ("0:0", "강윤하가 왔다.", "姜允河来了，他笑了。")
    female = {"id": "1/0:45", "name": "민지", "relation": "女性", "related": "", "quote": "여자인 민지"}
    segments[45] = ("0:45", "여자인 민지.", "身为女人的敏智。")
    edit = {"id": "1/0:0", "old": "他", "new": "她", "issue": "gender", "reason": reason}
    env, sid, _, _ = _review(tmp_path, [MALE, female], edit, segments=segments)
    assert bool(env.proposals(sid)[0].get("core_conflict")) is held


def test_a_longer_name_is_another_person_only_with_a_gender_of_its_own():
    from transoria.workflows.translation.review_evidence import CharacterFact, contradicted

    short, long = CharacterFact(("민지", "敏智"), "他", "男性"), CharacterFact(("강민지", "姜敏智"), "她", "女性")
    edit = ("姜敏智来了，他笑了。", "姜敏智来了，她笑了。", "강민지가 왔다.", "강민지(姜敏智)为女性")
    assert contradicted([short], *edit) == [short]
    assert contradicted([short, long], *edit) == []


@pytest.mark.parametrize(("who", "src", "reason", "held"), [
    ("강윤하", "강윤하는 박서연을 보았다.", "此处所指为女性", True),
    ("박서연", "강윤하는 박서연을 보았다.", "此处所指为女性", False),
    ("강윤하", "밖으로 나갔다.", "此处所指为女性", True),
    ("어머니", "강윤하의 어머니가 웃었다.", "此处所指为女性", False),
    ("그", "강윤하가 왔다.", "강윤하是女性", True),
])
def test_the_person_an_edit_says_it_is_about_decides_what_it_contradicts(tmp_path, who, src, reason, held):
    segments = [("0:0", src, "他出去了。"), *SEGMENTS[1:]]
    edit = {"id": "1/0:0", "old": "他", "new": "她", "issue": "pronoun", "who": who, "reason": reason}
    env, sid, _, _ = _review(tmp_path, [MALE], edit, segments=segments)
    [card] = env.proposals(sid)
    assert card["who"] == who and not card.get("term")
    assert bool(card.get("core_conflict")) is held
    env.call("set_backup", {"session_id": sid, "backup": False})
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [card["id"]]})
    assert not result["skipped"]


def test_the_chat_agent_can_say_whom_an_edit_is_about(tmp_path):
    env, sid, _, _ = _review(tmp_path, [MALE], segments=[("0:0", "밖으로 나갔다.", "他出去了。"), *SEGMENTS[1:]])
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [
        {"segment_id": "1/0:0", "old": "他", "new": "她", "issue": "gender", "who": "윤하", "reason": "女性"}]}})
    [card] = env.proposals(sid)
    assert card["who"] == "윤하" and card["core_conflict"]


def test_two_people_in_one_paragraph_do_not_pass_for_one():
    from transoria.workflows.translation.review import parse_review_reply

    def line(old, new, who):
        return json.dumps({"id": "a", "old": old, "new": new, "issue": "pronoun", "reason": old, "who": who})

    items = {"a": "他甲，他乙。"}
    [both] = parse_review_reply(line("他甲", "她甲", "강윤하") + "\n" + line("他乙", "她乙", "민지"), items=items)
    [same] = parse_review_reply(line("他甲", "她甲", "민지") + "\n" + line("他乙", "她乙", "민지"), items=items)
    assert (both.who, same.who) == ("", "민지")


def test_replacing_the_paired_original_reads_the_characters_again(tmp_path):
    env, sid, _, state = _review(tmp_path, [MALE])
    paths = []
    for name in ("old.txt", "new.txt"):
        path = tmp_path / name
        path.write_text("\n".join(f"{name} {src}" for _, src, _ in SEGMENTS), encoding="utf-8")
        paths.append(str(path))
    env.call("set_sources", {"session_id": sid, "sources": [*state["sources"], {"kind": "txt", "path": paths[0], "role": "reference"}]})
    session = next(tmp_path.rglob("session.json"))
    data = json.loads(session.read_text())
    target, reference = data["sources"]
    target.update(pair_with=reference["id"], cast_surveyed=True)
    session.write_text(json.dumps(data))
    env.reopen()
    assert env.wait(sid)["sources"][0]["cast_surveyed"] is True
    env.call("relocate_source", {"session_id": sid, "source_id": reference["id"], "path": paths[1], "confirm_version_change": True})
    assert "cast_surveyed" not in env.wait(sid)["sources"][0]


def test_a_gender_with_a_related_name_still_needs_its_quote():
    src = "강윤하와 민지가 왔다."
    assert grounded_cast(("1/0:0", "강윤하", "", "男性", "민지", ""), src, "")["relation"] == ""
    assert not pending_cast({"relation_drafts": [_row("강윤하", "男性", "민지")]})


def test_confirming_only_a_name_keeps_the_gender_found_in_the_same_sentence():
    found = _row()
    named = {**found, "relation": ""}
    assert pending_cast({"core_relations": [named], "relation_drafts": [found]}) == [found]


def test_two_people_with_one_translation_stay_apart():
    first, other = ({**_row(name, gender), "translation": "金智贤", "quote": name}
                    for name, gender in (("김지현", "女性"), ("김지헌", "男性")))
    assert pending_cast({"core_relations": [first], "relation_drafts": [other]}) == [other]
    assert not gender_conflicts([first, other])


def test_a_long_paragraph_is_cut_around_the_words_that_state_the_fact(tmp_path):
    segments = [*SEGMENTS]
    segments[41] = ("0:41", "강윤하가 왔다. " + "비가 온다. " * 50 + "남자인 강윤하의 눈물.", "姜允河来了。")
    _, _, transport, state = _review(tmp_path, [MALE], segments=segments)
    assert "남자인 강윤하의 눈물" in _messages(transport.captured[1])
    assert "남자인 강윤하" in state["sources"][0]["relation_drafts"][0]["quote"]


def test_a_long_quote_from_a_batch_is_kept(tmp_path):
    segments = [*SEGMENTS]
    sentence = "남자인 강윤하의 눈물은 " + "비처럼 " * 18 + "흘렀다."
    segments[1] = ("0:1", sentence, "身为男人的姜允河的眼泪。")
    assert 64 < len(sentence) < 160
    cast = {"cast": ["1/0:1", "강윤하", "姜允河", "男性", "", sentence]}
    _, _, _, state = _review(tmp_path, [], cast, segments=segments)
    assert [row["relation"] for row in state["sources"][0]["relation_drafts"] if row["relation"]] == ["男性"]


def test_a_one_letter_name_cannot_carry_a_gender():
    assert grounded_cast(("1/0:0", "수", "秀", "男性", "", "남자 지수"), "남자 지수가 왔다.", "")["relation"] == ""


def test_a_batch_is_not_given_the_record_of_a_shorter_name(tmp_path):
    segments = [*SEGMENTS]
    segments[0] = ("0:0", "강민지가 왔다.", "姜敏智来了。")
    segments[41] = ("0:41", "남자인 민지.", "身为男人的敏智。")
    segments[45] = ("0:45", "여자인 강민지.", "身为女人的姜敏智。")
    people = {"people": [{"names": ["민지"], "translations": ["敏智"]}, {"names": ["강민지"], "translations": ["姜敏智"]}],
              "clues": ["남자", "여자"]}
    facts = [{"id": "1/0:41", "name": "민지", "relation": "男性", "related": "", "quote": "남자인 민지"},
             {"id": "1/0:45", "name": "강민지", "relation": "女性", "related": "", "quote": "여자인 강민지"}]
    transport = QueuedTransport([_text_reply(json.dumps(people)), _text_reply(json.dumps(facts)), *[_text_reply("OK")] * 12])
    env = _env(tmp_path, transport, segments)
    env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    first = next(_messages(call) for call in transport.captured[2:] if "강민지가 왔다" in _messages(call))
    assert "여자인 강민지" in first and "남자인 민지" not in first


def test_a_long_paragraph_is_cut_around_the_person_it_was_chosen_for(tmp_path):
    segments = [*SEGMENTS]
    segments[41] = ("0:41", "민지는 여자다. " + "비가 왔다. " * 60 + "강윤하가 바로 그 남자였다.", "敏智是女人。姜允河正是那个男人。")
    people = {**PEOPLE, "clues": ["남자", "여자"]}
    transport = QueuedTransport([_text_reply(json.dumps(people)), _text_reply("[]"), *[_text_reply("OK")] * 12])
    env = _env(tmp_path, transport, segments)
    env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert "강윤하가 바로 그 남자였다" in _messages(transport.captured[1])


@pytest.mark.parametrize(("who", "reason", "held"), [
    ("윤하", "此处指女性", True), ("강 윤하", "此处指女性", True), ("민지의 오빠", "민지의 오빠 강윤하是女性", True),
    ("민지", "강윤하看着她，민지是女性", False), ("민지의 어머니", "어머니是女性", False)])
def test_a_person_is_recognised_however_the_edit_spells_them(who, reason, held):
    from transoria.workflows.translation.review_evidence import CharacterFact, contradicted

    facts = [CharacterFact(("강윤하", "姜允河"), "他", "男性"), CharacterFact(("민지", "敏智"), "她", "女性")]
    assert bool(contradicted(facts, "他笑了。", "她笑了。", "강윤하와 민지가 왔다.", reason, who)) is held


@pytest.mark.parametrize(("before", "after", "held"), [
    ("走进了房间。", "她走进了房间。", True), ("姜允河来了。", "她来了。", True), ("他笑了。", "他笑了，她走了。", True),
    ("走进了房间。", "他走进了房间。", False), ("她走了。", "走了。", False)])
def test_a_pronoun_written_in_for_a_named_person_must_fit_their_record(before, after, held):
    from transoria.workflows.translation.review_evidence import CharacterFact, contradicted

    assert bool(contradicted([CharacterFact(("강윤하",), "他", "男性")], before, after, "들어갔다.", "补出主语", "강윤하")) is held


def test_accepting_every_question_writes_each_wording_shown(tmp_path):
    env, sid, _, _ = _review(tmp_path, [MALE], segments=[("0:0", "강윤하가 왔다.", "姜允河来了，他笑了。"), *SEGMENTS[1:]])
    env.call("call_tool", {"session_id": sid, "name": "record_uncertainty", "arguments": {
        "segment_id": "1/0:0", "question": "他是否应为她？", "reason": "강윤하可能是女性，需核对原文", "confidence": "high",
        "evidence": "他笑了", "missing_evidence": "原文未写明性别，需查前文", "candidates": ["他 → 她"],
        "replacements": [{"old": "他笑", "new": "她笑"}]}})
    [question] = [row for row in env.call("uncertainties", {"session_id": sid})["uncertainties"] if row.get("bulk_dst")]
    env.call("set_backup", {"session_id": sid, "backup": False})
    result = env.call("resolve_uncertainty", {"session_id": sid, "action": "accept_many", "items": [
        {key: question[key] for key in ("id", "segment_id", "dst", "bulk_dst")}]})
    assert (result["applied"], result["skipped"]) == (1, [])
    items = env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]
    assert items[0]["dst"] == question["bulk_dst"] == "姜允河来了，她笑了。"


@pytest.mark.parametrize("finish", ["success", "malformed", "stop"])
def test_cast_drafts_visible_before_last_reply_and_survive_interruption(tmp_path, finish):
    import asyncio
    import threading
    import time

    waiting, release = threading.Event(), threading.Event()
    segments = [(f"0:{i}", "남자인 강윤하가 왔다." if i < 30 else "여자인 민지가 왔다.",
                 "姜允河来了。" if i < 30 else "敏智来了。") for i in range(60)]

    class Split(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if "整理人物" not in payload["messages"][0]["content"] and '"subjects":' not in payload["messages"][-1]["content"]:
                return _text_reply("OK")
            data = json.loads(payload["messages"][-1]["content"])
            if isinstance(data, list):
                return _text_reply(json.dumps(PEOPLE))
            name, = data["subjects"]
            if name == "강윤하":
                waiting.set()
                while not release.is_set():
                    await asyncio.sleep(.01)
                if finish == "malformed":
                    return _text_reply("invalid")
            sid, quote = data["passages"][0]
            return _reply([{"name": name, "id": sid, "relation": "男性" if name == "강윤하" else "女性",
                            "related": "", "quote": quote}])

    env = _env(tmp_path, Split(), segments)
    sid = env.call("send", {"message": "校对全书", "mode": "proofread", "sources": [TASK_SOURCE]})["session_id"]
    try:
        assert waiting.wait(4)
        limit = time.monotonic() + 4
        while time.monotonic() < limit:
            state = env.call("poll", {"session_id": sid})
            if state["doing"].get("done") == 1:
                break
            time.sleep(.02)
        doing = state["doing"]
        assert (doing["what"], doing["done"], doing["total"]) == ("cast", 1, 2)
        stats = doing["requests"]
        assert (stats["sent"], stats["active"], stats["completed"], stats["stages"]) == (3, 1, 2, ["cast"])
        [draft] = state["sources"][0]["relation_drafts"]
        assert draft["name"] == "민지" and state["job"]["coverage"]["reviewed_total"] == 0
        saved = json.loads(next(tmp_path.rglob("session.json")).read_text())
        assert saved["sources"][0]["relation_drafts"] == [draft]
        if finish == "success":
            env.call("set_relations", {"session_id": sid, "source_id": "1", "expected": [],
                                       "rows": [{**draft, "translation": "敏知"}]})
        if finish == "stop":
            env.call("stop", {"session_id": sid})
    finally:
        release.set()
    final = env.wait(sid)
    assert "requests" not in final["doing"]
    source = final["sources"][0]
    if finish == "success":
        assert source["core_relations"][0]["translation"] == "敏知"
        assert [x["name"] for x in source["relation_drafts"]] == ["강윤하"]
    else:
        assert source["relation_drafts"] == [draft]
    if finish == "stop":
        assert final["job"]["coverage"]["reviewed_total"] == 0
        assert source.get("cast_surveyed") is not True


def test_pending_large_ensemble_keeps_incoming_links_and_separate_evidence():
    rows = [Segment(f"1/0:{i}", f"단원{i:03}입니다.", f"成员{i}。") for i in range(90)]
    people = attested_people([{"names": [f"단원{i:03}"]} for i in range(90)], rows)
    assert len(people) == 90
    drafts = [_row(person.names[0], "成员", "극단") for person in people]
    extra = {**_row("단원089", "导演", "극단"), "evidence_id": "1/0:98"}
    drafts = merge_cast(drafts, extra)
    drafts = merge_cast(drafts, _row("단원089", "姐姐", "단원001"))
    assert len(pending_cast({"relation_drafts": drafts})) == 92
    assert pending_cast({"core_relations": drafts[:90], "relation_drafts": drafts}) == drafts[90:]
    assert not pending_cast({"core_relations": drafts, "relation_drafts": drafts})


def test_survey_respects_model_scope_and_requires_evidence_for_both_people(tmp_path):
    fact = {**SISTER, "scope": "book", "quote": "민지는 윤하의 여동생이다."}
    temporary = {**fact, "scope": "scene", "relation": "同行"}
    unsupported = {**fact, "relation": "同事", "quote": "민지는"}
    _, _, transport, state = _review(tmp_path, [temporary, unsupported, fact])
    [record] = state["sources"][0]["relation_drafts"]
    assert (record["name"], record["related"], record["relation"]) == ("민지", "윤하", "妹妹")
    assert "跨场景" in _messages(transport.captured[1])
    assert "跨场景" in _messages(transport.captured[2])


def test_survey_separates_contextual_addresses_and_seeds_narration(tmp_path):
    people = {"people": [{"names": ["강윤하", "윤하", "여동생"], "translations": ["姜允河", "允河", "姐姐"],
                          "addresses": ["여동생", "姐姐"]}],
              "narration": ["从旁观察主角", "姜允河来了，她笑了。"]}
    fact = {**MALE, "scope": "book", "aliases": ["윤하", "允河", "여동생", "姐姐"]}
    _, _, transport, state = _review(tmp_path, [fact], people=people)
    [record] = state["sources"][0]["relation_drafts"]
    assert record["aliases"] == ["윤하", "允河"]
    assert "从旁观察主角" in _messages(transport.captured[2])
    assert "从旁观察主角" in _messages(transport.captured[-1])


def test_survey_verifies_secondary_spellings_and_frame_independently(tmp_path):
    people = {**PEOPLE, "narration": ["不应被采用", "虚构的引文"]}
    _, _, transport, state = _review(tmp_path, [{**MALE, "scope": "book", "aliases": ["윤하"]}], people=people)
    [record] = state["sources"][0]["relation_drafts"]
    assert record["aliases"] == ["윤하"]
    assert "不应被采用" not in _messages(transport.captured[2])


def test_cast_in_previous_scene_reaches_pronoun_only_batch(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)
    rows = [*SEGMENTS]
    rows[19] = ("0:19", "윤하가 웃었다.", "允河笑了。")
    rows[20] = ("0:20", "그는 나갔다.", "他出去了。")
    _, _, transport, _ = _review(tmp_path, [MALE], segments=rows)
    messages = [_messages(req) for req in transport.captured[2:]]
    prompt = next(msg for msg in messages if "1/0:20" in msg.split("[Review]")[-1])
    assert "강윤하 → 姜允河 · 男性" in prompt
