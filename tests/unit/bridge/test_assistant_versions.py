"""Several edits of one paragraph: which may be taken together, and what happens to the versions not taken."""

import json
import random

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import _env
from transoria.bridge.handlers.assistant import _carried
from transoria.bridge.handlers.assistant_apply import (
    _combine_fragments,
    mark_alternatives,
)
from transoria.workflows.assistant.merge import Edit, carry
from transoria.workflows.translation.review import ReviewSuggestion

BASE = "莱昂内尔德说她见过莱昂内尔德。"
NAMES = "莱奥内尔德说她见过莱奥内尔德。"
PRONOUN = "莱昂内尔德说他见过莱昂内尔德。"


def _entry(eid, after, before=BASE, **extra):
    return {"id": eid, "kind": "text", "status": "pending", "source": "1", "segment_id": "1/0:0", "src": "",
            "original_dst": before, "suggested_dst": after, **extra}


def test_an_edit_of_both_names_and_one_of_the_pronoun_between_them_are_not_rivals():
    names, pronoun = _entry("a", NAMES), _entry("b", PRONOUN)
    assert not any(item.get("alternative") for item in mark_alternatives([names, pronoun]))
    for order in ([names, pronoun], [pronoun, names]):
        steps, left = _combine_fragments(order, BASE)
        assert steps[-1][2] == "莱奥内尔德说他见过莱奥内尔德。" and not left


def test_two_rewrites_of_one_place_are_rivals_whichever_arrives_first():
    one, other = _entry("a", "莱昂内尔德说她认识莱昂内尔德。"), _entry("b", "莱昂内尔德说她遇过莱昂内尔德。")
    for order in ([one, other], [other, one]):
        assert all(item.get("alternative") for item in mark_alternatives(order))
        steps, left = _combine_fragments(order, BASE)
        assert [entry for entry, _, _ in steps] == order[:1] and left == order[1:]


def _suggestion(after, before=BASE):
    return ReviewSuggestion(segment_id="1/0:0", original_dst=before, suggested_dst=after, issue="gender", reason="r")


def _ledger(*steps, undone=False):
    return [{"kind": "text", "source": "1", "items": [
        {"local_id": "0:0", "proposal": "w", "before": before, "after": after, **({"undone": True} if undone else {})}
        for before, after in steps]}]


def test_a_finding_that_arrives_after_an_accepted_edit_is_moved_onto_the_new_text():
    entry, proposal, winner = _carried(_entry("b", PRONOUN), _suggestion(PRONOUN), NAMES, _ledger((BASE, NAMES)))
    assert entry["original_dst"] == proposal.original_dst == NAMES and not winner
    assert entry["suggested_dst"] == proposal.suggested_dst == "莱奥内尔德说他见过莱奥内尔德。"


def test_a_late_finding_never_brings_back_text_the_user_replaced_or_follows_an_unknown_change():
    rival = "莱昂内尔德说她遇过莱昂内尔德。"
    accepted = "莱昂内尔德说她认识莱昂内尔德。"
    late = _entry("b", rival)
    # The same place was already rewritten by the accepted version: it stays on the old text and names that version.
    kept, _, winner = _carried(late, _suggestion(rival), accepted, _ledger((BASE, accepted)))
    assert (kept["original_dst"], kept["suggested_dst"], winner) == (BASE, rival, "w")
    # Two accepted steps: an independent one is followed, and the clash is found on the text of its own step.
    kept, _, winner = _carried(late, _suggestion(rival), "莱奥内尔德说她认识莱奥内尔德。",
                               _ledger((BASE, NAMES), (NAMES, "莱奥内尔德说她认识莱奥内尔德。")))
    assert (kept["original_dst"], kept["suggested_dst"], winner) == (NAMES, "莱奥内尔德说她遇过莱奥内尔德。", "w")
    # The paragraph changed outside the session's accepted edits, or the edit was undone.
    for ledger in ([], _ledger((BASE, NAMES), undone=True)):
        kept, _, winner = _carried(_entry("c", PRONOUN), _suggestion(PRONOUN), NAMES, ledger)
        assert kept["original_dst"] == BASE and not winner
    # Already what the text says.
    kept, _, winner = _carried(_entry("d", NAMES), _suggestion(NAMES), NAMES, _ledger((BASE, NAMES)))
    assert kept["original_dst"] == BASE and not winner


def _session(tmp_path, text):
    target = tmp_path / "译文.txt"
    target.write_text(text + "\n")
    env = _env(tmp_path, QueuedTransport(responses=[]))
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]

    def propose(*edits):
        rows = [dict(segment_id="1/0:0", reason="r", **edit) for edit in edits]
        return env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": rows}})

    def resolve(action, entries, **extra):
        return env.call("resolve", {"session_id": sid, "action": action, "ids": [item["id"] for item in entries], **extra})

    return env, sid, target, propose, resolve


def test_accepting_everything_applies_the_independent_edit_and_one_of_the_two_versions(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    wording = {"old": "挥手", "issue": "mistranslation"}
    propose({**wording, "new": "招手"}, {**wording, "new": "摆手"}, {"old": "她", "new": "他", "issue": "gender"})
    result = resolve("accept", env.proposals(sid))
    assert target.read_text() == "他慢慢地向小舟摆手。\n"
    assert not result["skipped"] and not result["warnings"]
    assert all(item["status"] == "accepted" for item in result["proposals"])
    [other] = result["rejected"]
    assert other["suggested_dst"].endswith("招手。") and other["superseded_by"] in {item["id"] for item in result["proposals"]}


def test_accepting_everything_takes_the_latest_of_several_versions(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    for word in ("招手", "摆手"):
        propose({"old": "挥手", "new": word, "issue": "mistranslation"})
    [stored] = tmp_path.rglob("proposals.json")
    data = json.loads(stored.read_text())
    data["items"] = [{**item, "at": f"2026-01-0{index + 1}"} for index, item in enumerate(data["items"])]
    stored.write_text(json.dumps(data, ensure_ascii=False))
    resolve("accept", env.proposals(sid))
    assert target.read_text() == "她慢慢地向小舟摆手。\n"


def test_a_retired_version_is_kept_in_the_history_and_never_offered_again(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "小舟向她挥手。")
    wording = {"old": "挥手", "issue": "mistranslation"}
    propose({**wording, "new": "招手"}, {**wording, "new": "摆手"})
    first, other = env.proposals(sid)
    resolve("accept", [first])
    assert target.read_text() == "小舟向她招手。\n"
    assert [item["id"] for item in env.proposals(sid)] == [first["id"]]
    retired = env.call("proposals", {"session_id": sid})["rejected"]
    assert [(row["id"], row["superseded_by"]) for row in retired] == [(other["id"], first["id"])]
    # The same wording proposed again after an undo is the retired version coming back, not a second card.
    resolve("undo", [first])
    assert sorted(item["suggested_dst"] for item in env.proposals(sid)) == ["小舟向她招手。", "小舟向她摆手。"]
    propose({**wording, "new": "摆手"})
    assert len(env.proposals(sid)) == 2


def test_the_same_edit_arriving_twice_is_one_suggestion(tmp_path):
    env, sid, _target, propose, _resolve = _session(tmp_path, "小舟向她挥手。")
    edit = {"old": "她", "new": "他", "issue": "gender"}
    propose(edit)
    propose(edit)
    assert len(env.proposals(sid)) == 1


def test_a_reply_that_was_in_flight_while_the_user_accepted_an_edit_lands_on_the_new_text(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import (
        TASK_SOURCE,
        _text_reply,
        _tool_reply,
    )

    closed = '\n{"done": true, "unfinished": []}'
    wording = json.dumps({"id": "1/0:0", "old": "说了一句话", "new": "开了口", "issue": "mistranslation", "reason": "原文是开口"},
                         ensure_ascii=False)
    gender = json.dumps({"id": "1/0:0", "old": "她", "new": "他", "issue": "gender", "reason": "헤이드是男性"}, ensure_ascii=False)
    rival = json.dumps({"id": "1/0:0", "old": "说了一句话", "new": "出了声", "issue": "mistranslation", "reason": "原文是开口"},
                       ensure_ascii=False)

    class AcceptsMidFlight(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if not payload.get("tools") and len([r for r in self.captured if not r["payload"].get("tools")]) == 1:
                # The second review request is out; the user accepts the first finding before its reply returns.
                [first] = env.proposals(sid)
                env.call("resolve", {"session_id": sid, "action": "accept", "ids": [first["id"]]})
            return await super().execute(url, headers, payload, timeout)

    transport = AcceptsMidFlight(responses=[
        _tool_reply(("review_job", {"issues": ["mistranslation"]})), _text_reply(wording + closed),
        _tool_reply(("review_job", {"issues": ["gender", "mistranslation"]})), _text_reply(gender + "\n" + rival + closed),
    ])
    env = _env(tmp_path, transport, [("0:0", "헤이드가 입을 열었다. 그리고 그는 천천히 웃었다.", "海德说了一句话，然后她慢慢地笑了。")])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "查误译"})["session_id"])
    env.wait(env.call("send", {"session_id": sid, "message": "再查性别和误译"})["session_id"])
    def pending():
        return [p for p in env.proposals(sid) if p["status"] == "pending"]

    def saved():
        return [row["dst"] for row in env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]]

    [taken] = [p for p in env.proposals(sid) if p["status"] == "accepted"]
    # The independent finding moved onto the accepted text; the other wording of the place already taken is
    # history, not a card that would bring the old text back.
    assert [(p["original_dst"], p["suggested_dst"]) for p in pending()] == [
        ("海德开了口，然后她慢慢地笑了。", "海德开了口，然后他慢慢地笑了。")]
    passed_over = env.call("proposals", {"session_id": sid})["rejected"]
    assert [(row["suggested_dst"], row["superseded_by"]) for row in passed_over] == [
        ("海德出了声，然后她慢慢地笑了。", taken["id"])]
    # Undoing the accepted wording puts both wordings up for choice, with the independent finding beside them.
    env.call("resolve", {"session_id": sid, "action": "undo", "ids": [taken["id"]]})
    assert saved() == ["海德说了一句话，然后她慢慢地笑了。"]
    assert sorted((p["suggested_dst"], bool(p.get("alternative"))) for p in pending()) == [
        ("海德出了声，然后她慢慢地笑了。", True), ("海德开了口，然后她慢慢地笑了。", True),
        ("海德说了一句话，然后他慢慢地笑了。", False)]
    assert not env.call("proposals", {"session_id": sid})["rejected"]
    other = next(p for p in pending() if "出了声" in p["suggested_dst"])
    gender = next(p for p in pending() if not p.get("alternative"))
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [other["id"], gender["id"]]})
    assert not result["skipped"] and saved() == ["海德出了声，然后他慢慢地笑了。"] and not pending()


def test_an_edit_of_two_names_is_shown_as_two_places_before_and_after_it_is_accepted(tmp_path):
    env, sid, _target, propose, resolve = _session(tmp_path, BASE)
    propose({"old": "莱昂内尔德说她见过莱昂内尔德", "new": "莱奥内尔德说她见过莱奥内尔德", "issue": "mistranslation"},
            {"old": "她", "new": "他", "issue": "gender"})
    name, pronoun = env.proposals(sid)
    assert name["hunks"] == [[1, 2, "奥"], [10, 11, "奥"]] and "hunks" not in pronoun
    result = resolve("accept", [name])
    [accepted] = [item for item in result["proposals"] if item["status"] == "accepted"]
    assert accepted["hunks"] == [[1, 2, "奥"], [10, 11, "奥"]]
    # The display marks are never written back.
    saved = (next((tmp_path / "cache").rglob("proposals.json"))).read_text()
    assert "hunks" not in saved and "alternative" not in saved


def test_versions_stay_a_choice_of_one_through_accepts_and_undos_of_the_same_paragraph(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    wording = {"old": "挥手", "issue": "mistranslation"}
    propose({**wording, "new": "招手"}, {**wording, "new": "摆手"}, {"old": "她", "new": "他", "issue": "gender"})

    def pending():
        return [item for item in env.proposals(sid) if item["status"] == "pending"]

    def shown():
        return sorted((item["original_dst"], item["suggested_dst"], bool(item.get("alternative"))) for item in pending())

    pronoun = next(item for item in pending() if not item.get("alternative"))
    resolve("accept", [pronoun])
    # Each card now reads against the text on disk, and the two are still one choice.
    assert shown() == [("他慢慢地向小舟挥手。", "他慢慢地向小舟招手。", True), ("他慢慢地向小舟挥手。", "他慢慢地向小舟摆手。", True)]
    picked = next(item for item in pending() if item["suggested_dst"].endswith("招手。"))
    resolve("accept", [picked])
    assert target.read_text() == "他慢慢地向小舟招手。\n" and not pending()
    resolve("undo", [picked])
    assert target.read_text() == "他慢慢地向小舟挥手。\n"
    assert shown() == [("他慢慢地向小舟挥手。", "他慢慢地向小舟招手。", True), ("他慢慢地向小舟挥手。", "他慢慢地向小舟摆手。", True)]
    # Taking both at once writes one; the other stays in the history.
    taken = pending()
    both = resolve("accept", taken)
    assert target.read_text() == "他慢慢地向小舟摆手。\n" and not both["skipped"] and not pending()
    resolve("undo", taken)
    assert len(pending()) == 2 and not any("conflict_dst" in item for item in pending())
    # Undoing the other edit of the paragraph moves the versions back with it.
    resolve("undo", [pronoun])
    assert target.read_text() == "她慢慢地向小舟挥手。\n"
    assert shown() == [("她慢慢地向小舟挥手。", "他慢慢地向小舟挥手。", False),
                       ("她慢慢地向小舟挥手。", "她慢慢地向小舟招手。", True), ("她慢慢地向小舟挥手。", "她慢慢地向小舟摆手。", True)]
    other = next(item for item in pending() if item["suggested_dst"].endswith("摆手。"))
    resolve("accept", [other])
    assert target.read_text() == "她慢慢地向小舟摆手。\n"
    assert [(item["suggested_dst"], bool(item.get("superseded_by"))) for item in env.call("proposals", {"session_id": sid})["rejected"]] \
        == [("她慢慢地向小舟招手。", True)]


def test_a_suggestion_already_contained_in_an_accepted_edit_is_marked_done_not_left_to_apply_twice(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "莱昂内尔德昨天晚上说她见过那个人。")
    propose({"old": "莱昂内尔德昨天晚上说她", "new": "莱奥内尔德昨天晚上说他", "issue": "mistranslation"},
            {"old": "她", "new": "他", "issue": "gender"})
    whole, pronoun = env.proposals(sid)
    assert not whole.get("alternative") and not pronoun.get("alternative")
    resolve("accept", [whole])
    assert target.read_text() == "莱奥内尔德昨天晚上说他见过那个人。\n"
    state = {item["id"]: item for item in env.proposals(sid)}
    assert state[pronoun["id"]]["status"] == "accepted" and state[pronoun["id"]]["already_current"]


def test_a_suggestion_flagged_by_the_users_own_rewrite_is_usable_again_once_that_rewrite_is_undone(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import (
        TASK_SOURCE,
        _text_reply,
        _tool_reply,
    )

    doubt = ("record_uncertainty", {"segment_id": "1/0:1", "question": "这里是谁？", "reason": "这一段省略了主语，人物称谓有歧义。",
                                    "evidence": "他笑了", "confidence": "medium", "replacements": [{"old": "他", "new": "她"}]})
    edit = ("propose_edits", {"edits": [{"segment_id": "1/0:1", "old": "笑了", "new": "微笑了", "issue": "mistranslation", "reason": "r"}]})
    env = _env(tmp_path, QueuedTransport(responses=[_tool_reply(doubt, edit), _text_reply("好")]))
    sid = env.send("检查这句", sources=[TASK_SOURCE])
    [item] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    [proposal] = env.proposals(sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": item["id"], "action": "edit", "dst": "他哭了。"})
    assert env.proposals(sid)[0]["conflict_dst"] == "他哭了。"
    [change] = env.call("changes", {"session_id": sid})["changes"]
    env.call("undo", {"session_id": sid, "change_ids": [change["id"]]})
    [back] = env.proposals(sid)
    assert "conflict_dst" not in back and back["original_dst"] == "他笑了。"
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [proposal["id"]]})
    assert not result["skipped"] and result["proposals"][0]["status"] == "accepted"


def test_a_rejected_or_passed_over_version_does_not_come_back_after_the_paragraph_changed(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    wording = {"old": "挥手", "issue": "mistranslation"}
    pronoun = {"old": "她", "new": "他", "issue": "gender"}
    propose({**wording, "new": "招手"}, {**wording, "new": "摆手"}, pronoun)

    def pending():
        return [item for item in env.proposals(sid) if item["status"] == "pending"]

    resolve("reject", [item for item in pending() if item["suggested_dst"].startswith("他")])
    resolve("accept", [item for item in pending() if item["suggested_dst"].endswith("招手。")])
    assert target.read_text() == "她慢慢地向小舟招手。\n" and not pending()
    # The model proposes the rejected fix again on the new text, and the passed-over wording over the taken one.
    again = propose(pronoun, {"old": "招手", "new": "摆手", "issue": "mistranslation"})
    assert again["proposed"] == 0 and not pending()
    # A wording nobody has seen for that place is still a new suggestion.
    assert propose({"old": "招手", "new": "扬手", "issue": "mistranslation"})["proposed"] == 1


def test_a_suggestion_that_only_matched_the_users_own_wording_is_open_again_when_that_wording_is_undone(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    wording = {"old": "挥手", "issue": "mistranslation"}
    propose({**wording, "new": "招手"}, {**wording, "new": "摆手"})
    one, other = env.proposals(sid)
    # The user accepts the first card but types the second card's wording.
    resolve("accept", [one], dst=other["suggested_dst"])
    state = {item["id"]: item for item in env.proposals(sid)}
    assert target.read_text() == "她慢慢地向小舟摆手。\n" and state[other["id"]]["already_current"]
    resolve("undo", [one])
    assert target.read_text() == "她慢慢地向小舟挥手。\n"
    # The two cards now propose the same text, so they are one suggestion again.
    assert [(item["status"], bool(item.get("already_current")), item["suggested_dst"]) for item in env.proposals(sid)] == [
        ("pending", False, "她慢慢地向小舟摆手。")]


@pytest.mark.parametrize(("text", "one", "other"), [
    ("于是他愤怒地看着小舟。", {"old": "愤怒", "new": "愤慨", "issue": "mistranslation"}, {"old": "愤怒", "new": "恼怒", "issue": "mistranslation"}),
    ("他看见一千五百人。", {"old": "一千五百", "new": "两千五百", "issue": "mistranslation"},
     {"old": "一千五百", "new": "一千六百", "issue": "mistranslation"}),
    ("智恩笑了。她挥了手。", {"old": "她", "new": "他", "issue": "gender"}, {"old": "挥了手", "new": "招了手", "issue": "mistranslation"}),
])
@pytest.mark.parametrize("moved", [False, True])
def test_edits_of_places_beside_each_other_are_applied_one_at_a_time_and_never_garbled(tmp_path, text, one, other, moved):
    env, sid, target, propose, resolve = _session(tmp_path, ("慢慢地，" if moved else "") + text)
    propose(one, other, *([{"old": "慢慢地，", "new": "", "issue": "other"}] if moved else []))
    if moved:
        # An edit elsewhere in the paragraph is accepted first; both follow it.
        resolve("accept", [item for item in env.proposals(sid) if item["issue"] == "other"])
    pending = [item for item in env.proposals(sid) if item["status"] == "pending"]
    written = text.replace(one["old"], one["new"], 1)
    assert len(pending) == 2 and not any(item.get("alternative") for item in pending)
    first = next(item for item in pending if item["suggested_dst"].endswith(written))
    result = resolve("accept", sorted(pending, key=lambda item: item is not first))
    # The first is written; the other is shown against the text the first left, for the user to redo by hand.
    assert target.read_text() == written + "\n" and len(result["skipped"]) == 1
    [left] = [item for item in result["proposals"] if item["status"] == "pending"]
    assert left["conflict_dst"] == written
    # Undoing the first puts the other back as it was.
    resolve("undo", [first])
    assert target.read_text() == text + "\n"
    assert all("conflict_dst" not in item for item in env.proposals(sid) if item["status"] == "pending")


def test_a_late_finding_beside_an_accepted_edit_is_left_for_the_user_against_the_current_text():
    before, taken, late = "他愤怒地看着她。", "他愤慨地看着她。", "他恼怒地看着她。"
    ledger = [{"kind": "text", "source": "1", "items": [{"local_id": "0:0", "proposal": "w", "before": before, "after": taken}]}]
    kept, _, winner = _carried(_entry("b", late, before), _suggestion(late, before), taken, ledger)
    assert (kept["original_dst"], kept["suggested_dst"], kept["conflict_dst"], winner) == (before, late, taken, "")
    # Text changed outside this session's accepted edits is never assumed.
    kept, _, _ = _carried(_entry("b", late, before), _suggestion(late, before), "他愤慨地看着她！", ledger)
    assert "conflict_dst" not in kept


def test_a_late_finding_beside_an_accepted_edit_arrives_as_a_card_to_redo(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import (
        TASK_SOURCE,
        _text_reply,
        _tool_reply,
    )

    closed = '\n{"done": true, "unfinished": []}'
    number = json.dumps({"id": "1/0:0", "old": "一千五百", "new": "两千五百", "issue": "mistranslation", "reason": "r"}, ensure_ascii=False)
    late = json.dumps({"id": "1/0:0", "old": "一千五百", "new": "一千六百", "issue": "mistranslation", "reason": "r"}, ensure_ascii=False)

    class AcceptsMidFlight(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if not payload.get("tools") and len([r for r in self.captured if not r["payload"].get("tools")]) == 1:
                [first] = env.proposals(sid)
                env.call("resolve", {"session_id": sid, "action": "accept", "ids": [first["id"]]})
            return await super().execute(url, headers, payload, timeout)

    transport = AcceptsMidFlight(responses=[
        _tool_reply(("review_job", {"issues": ["mistranslation"]})), _text_reply(number + closed),
        _tool_reply(("review_job", {"issues": ["mistranslation"]})), _text_reply(late + closed),
    ])
    env = _env(tmp_path, transport, [("0:0", "그는 천오백 명을 보았다.", "他看见一千五百人。")])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "查误译"})["session_id"])
    env.wait(env.call("send", {"session_id": sid, "message": "再查"})["session_id"])
    [card] = [p for p in env.proposals(sid) if p["status"] == "pending"]
    assert (card["suggested_dst"], card["conflict_dst"]) == ("他看见一千六百人。", "他看见两千五百人。")
    saved = [row["dst"] for row in env.router.call("proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]]
    assert saved == ["他看见两千五百人。"]


def test_the_same_change_at_another_spot_of_the_paragraph_is_a_new_suggestion(tmp_path):
    for verdict in ("reject", "accept"):
        (tmp_path / verdict).mkdir()
        env, sid, target, propose, resolve = _session(tmp_path / verdict, "她对他说了一句，又对他说了一句。")
        propose({"old": "对他说了一句，又", "new": "对她说了一句，又", "issue": "gender"})
        resolve(verdict, env.proposals(sid))
        text = target.read_text().strip()
        propose({"old": "又对他", "new": "又对她", "issue": "gender"})
        assert [item["suggested_dst"] for item in env.proposals(sid) if item["status"] == "pending"] == [
            text.replace("又对他", "又对她")], verdict


def test_a_held_rename_released_after_other_edits_of_its_paragraph_lands_on_the_text_they_left(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE

    env = _env(tmp_path, QueuedTransport(responses=[]), [
        ("0:0", "지은이 웃었다. 그는 손을 흔들었다.", "智恩笑了。她慢慢地挥了手。"),
        ("0:1", "지은이 갔다.", "智恩走了。"), ("0:2", "지은이 울었다.", "智恩哭了。")])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    name = [{"segment_id": f"1/0:{i}", "old": "智恩", "new": "志恩", "issue": "name", "reason": "译名", "term": "지은", "term_to": "志恩"}
            for i in range(3)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [
        *name, {"segment_id": "1/0:0", "old": "她", "new": "他", "issue": "gender", "reason": "그는"}]}})
    [gender] = [item for item in env.proposals(sid) if item["issue"] == "gender"]
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [gender["id"]]})
    [question] = [q for q in env.call("uncertainties", {"session_id": sid})["uncertainties"] if q["status"] == "open"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": "지은", "term_dst": "志恩"})
    renames = {item["segment_id"]: item for item in env.proposals(sid) if item["status"] == "pending"}
    assert (renames["1/0:0"]["original_dst"], renames["1/0:0"]["suggested_dst"]) == (
        "智恩笑了。他慢慢地挥了手。", "志恩笑了。他慢慢地挥了手。")
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [item["id"] for item in renames.values()]})
    assert not result["skipped"]
    saved = {row["segment_id"]: row["dst"] for row in env.router.call(
        "proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]}
    assert saved == {"0:0": "志恩笑了。他慢慢地挥了手。", "0:1": "志恩走了。", "0:2": "志恩哭了。"}


@pytest.mark.parametrize("wide_first", [True, False])
def test_an_edit_already_inside_another_one_accepted_with_it_never_blocks_the_accept(tmp_path, wide_first):
    env, sid, target, propose, resolve = _session(tmp_path, "他慢慢地挥手，然后笑了。")
    propose({"old": "他慢慢地挥手，然后笑了", "new": "她慢慢地挥手，然后哭了", "issue": "gender"},
            {"old": "他慢慢", "new": "她慢慢", "issue": "gender"})
    wide, narrow = env.proposals(sid)
    result = resolve("accept", [wide, narrow] if wide_first else [narrow, wide])
    assert target.read_text() == "她慢慢地挥手，然后哭了。\n" and not result["skipped"]
    assert all(item["status"] == "accepted" and "conflict_dst" not in item for item in result["proposals"])


def test_two_edits_that_become_the_same_once_they_follow_the_text_are_one_suggestion(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他慢慢地挥手，然后笑了。")
    propose({"old": "他慢慢", "new": "她慢慢", "issue": "gender"},
            {"old": "他慢慢地挥手，然后笑了", "new": "她慢慢地挥手，然后哭了", "issue": "gender"},
            {"old": "然后笑了", "new": "然后哭了", "issue": "mistranslation"})
    [verb] = [item for item in env.proposals(sid) if item["issue"] == "mistranslation"]
    resolve("accept", [verb])
    pending = [item for item in env.proposals(sid) if item["status"] == "pending"]
    assert [(item["original_dst"], item["suggested_dst"]) for item in pending] == [
        ("他慢慢地挥手，然后哭了。", "她慢慢地挥手，然后哭了。")]
    resolve("accept", pending)
    assert target.read_text() == "她慢慢地挥手，然后哭了。\n"


def test_one_of_several_edits_accepted_together_can_be_undone_alone(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他慢慢地挥手，然后笑了。")
    propose({"old": "他慢慢", "new": "她慢慢", "issue": "gender"}, {"old": "然后笑了", "new": "然后哭了", "issue": "mistranslation"})
    pronoun, verb = env.proposals(sid)
    resolve("accept", [pronoun, verb])
    assert target.read_text() == "她慢慢地挥手，然后哭了。\n"
    result = resolve("undo", [pronoun])
    assert not result["skipped"] and target.read_text() == "他慢慢地挥手，然后哭了。\n"
    state = {item["id"]: item for item in env.proposals(sid)}
    assert state[verb["id"]]["status"] == "accepted"
    # Back on the paragraph as it now reads, ready to take again.
    assert (state[pronoun["id"]]["status"], state[pronoun["id"]]["original_dst"]) == ("pending", "他慢慢地挥手，然后哭了。")
    resolve("undo", [verb])
    assert target.read_text() == "他慢慢地挥手，然后笑了。\n"
    resolve("accept", [item for item in env.proposals(sid) if item["status"] == "pending"])
    assert target.read_text() == "她慢慢地挥手，然后哭了。\n"


def test_a_held_rename_whose_name_the_user_rewrote_meanwhile_comes_back_as_a_card_to_redo(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE

    env = _env(tmp_path, QueuedTransport(responses=[]), [
        ("0:0", "지은이 웃었다. 그는 손을 흔들었다.", "智恩笑了。她慢慢地挥了手。"),
        ("0:1", "지은이 갔다.", "智恩走了。"), ("0:2", "지은이 울었다.", "智恩哭了。")])
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    name = [{"segment_id": f"1/0:{i}", "old": "智恩", "new": "志恩", "issue": "name", "reason": "译名", "term": "지은", "term_to": "志恩"}
            for i in range(3)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [
        *name, {"segment_id": "1/0:0", "old": "她", "new": "他", "issue": "gender", "reason": "그는"}]}})
    [gender] = [item for item in env.proposals(sid) if item["issue"] == "gender"]
    # The user accepts the pronoun fix but types the name another way in the same step.
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [gender["id"]], "dst": "智银笑了。他慢慢地挥了手。",
                         "expected_dst": gender["original_dst"]})
    [question] = [q for q in env.call("uncertainties", {"session_id": sid})["uncertainties"] if q["status"] == "open"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": "지은", "term_dst": "志恩"})
    [card] = [item for item in env.proposals(sid) if item["status"] == "pending" and item["segment_id"] == "1/0:0"]
    assert card["conflict_dst"] == "智银笑了。他慢慢地挥了手。"
    assert card["conflict_result"] == "志恩笑了。他慢慢地挥了手。"
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [card["id"]]})
    saved = {row["segment_id"]: row["dst"] for row in env.router.call(
        "proofreading.load_snapshot", {"task_id": TASK_SOURCE["task_id"]})["items"]}
    assert saved["0:0"] == card["conflict_result"]


def test_redoing_one_of_several_versions_by_hand_retires_the_ones_that_rewrote_the_same_characters(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "于是她愤怒地看着小舟。")
    wording = {"old": "愤怒", "issue": "mistranslation"}
    # A third, overlapping wording makes the three a choice; the pronoun beside them is accepted first.
    propose({**wording, "new": "愤慨"}, {**wording, "new": "恼怒"}, {"old": "愤怒地", "new": "生气地", "issue": "mistranslation"},
            {"old": "她", "new": "他", "issue": "gender"})
    resolve("accept", [item for item in env.proposals(sid) if item["issue"] == "gender"])
    cards = [item for item in env.proposals(sid) if item["status"] == "pending"]
    assert target.read_text() == "于是他愤怒地看着小舟。\n" and len(cards) == 3 and all(item["conflict_dst"] for item in cards)
    chosen, *others = cards
    resolve("accept", [chosen], dst="于是他愤慨地看着小舟。", expected_dst=chosen["conflict_dst"])
    assert target.read_text() == "于是他愤慨地看着小舟。\n"
    # The version that rewrote the same characters is history; one that only touched them stays for the user to judge,
    # now shown against the text they wrote.
    retired = env.call("proposals", {"session_id": sid})["rejected"]
    rival = next(o for o in others if "生气" in o["suggested_dst"])
    near = next(o for o in others if o is not rival)
    assert [(row["id"], row["superseded_by"]) for row in retired] == [(rival["id"], chosen["id"])]
    [left] = [item for item in env.proposals(sid) if item["status"] == "pending"]
    assert (left["id"], left["conflict_dst"]) == (near["id"], "于是他愤慨地看着小舟。")



def test_two_spellings_of_one_name_accepted_together_never_write_a_third(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "亚历山大笑了。")
    propose({"old": "亚历山大", "new": "阿历山大", "issue": "mistranslation"}, {"old": "亚历山大", "new": "亚历山德", "issue": "other"})
    resolve("accept", env.proposals(sid))
    assert target.read_text() in ("阿历山大笑了。\n", "亚历山德笑了。\n")
    [card] = [item for item in env.proposals(sid) if item["status"] == "pending"]
    assert card["conflict_dst"] == target.read_text().strip()


def test_an_edit_already_made_inside_a_run_of_equal_characters_is_not_made_twice(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他哈哈笑了，她也哈哈笑了。")
    propose({"old": "他哈哈笑了，她也哈哈笑了", "new": "他哈哈哈哈笑了，她也哈哈哈哈笑了", "issue": "other"},
            {"old": "她也哈哈", "new": "她也哈哈哈哈", "issue": "other"})
    result = resolve("accept", env.proposals(sid))
    assert target.read_text() == "他哈哈哈哈笑了，她也哈哈哈哈笑了。\n" and not result["skipped"]
    assert not [item for item in env.proposals(sid) if item["status"] == "pending"]


def test_a_card_set_against_a_text_that_came_back_is_an_ordinary_card_again(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    propose({"old": "小舟", "new": "小船", "issue": "mistranslation"})
    [boat] = env.proposals(sid)
    resolve("accept", [boat])
    propose({"old": "向小船", "new": "朝小船", "issue": "mistranslation"})
    [toward] = [item for item in env.proposals(sid) if item["status"] == "pending"]
    resolve("undo", [boat])
    [toward] = [item for item in env.proposals(sid) if item["id"] == toward["id"]]
    assert toward["conflict_dst"] == "她慢慢地向小舟挥手。"
    resolve("accept", [boat])
    [toward] = [item for item in env.proposals(sid) if item["id"] == toward["id"]]
    assert "conflict_dst" not in toward and toward["original_dst"] == target.read_text().strip()
    resolve("accept", [toward])
    assert target.read_text() == "她慢慢地朝小船挥手。\n"


def test_a_card_against_changed_text_is_accepted_together_with_an_ordinary_card(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "于是她愤怒地看着小舟。")
    propose({"old": "她", "new": "他", "issue": "gender"}, {"old": "愤怒", "new": "愤慨", "issue": "mistranslation"})
    resolve("accept", env.proposals(sid))
    [redo] = [item for item in env.proposals(sid) if item["status"] == "pending"]
    propose({"old": "小舟", "new": "小船", "issue": "other"})
    [boat] = [item for item in env.proposals(sid) if item["status"] == "pending" and "conflict_dst" not in item]
    result = resolve("accept", [redo, boat])
    assert redo["conflict_result"] == "于是他愤慨地看着小舟。"
    assert target.read_text() == "于是他愤慨地看着小船。\n" and not result["skipped"]


def test_a_finding_about_another_spot_is_not_taken_for_a_rejected_one_after_the_first_spot_went(tmp_path):
    env, sid, _target, propose, resolve = _session(tmp_path, "我对她说了几句，他又对她说了。")
    propose({"old": "我对她", "new": "我对他", "issue": "gender"})
    resolve("reject", env.proposals(sid))
    propose({"old": "我对她说了", "new": "我开口说了", "issue": "mistranslation"})
    resolve("accept", [item for item in env.proposals(sid) if item["status"] == "pending"])
    result = propose({"old": "又对她说", "new": "又对他说", "issue": "gender"})
    assert result["proposed"] == 1 and result["duplicates"] == 0



def test_a_card_left_set_against_its_own_text_by_an_earlier_version_is_an_ordinary_card(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她慢慢地向小舟挥手。")
    propose({"old": "她", "new": "他", "issue": "gender"})
    [stored] = tmp_path.rglob("proposals.json")
    data = json.loads(stored.read_text())
    data["items"][0]["conflict_dst"] = data["items"][0]["original_dst"]
    stored.write_text(json.dumps(data, ensure_ascii=False))
    [card] = env.proposals(sid)
    assert "conflict_dst" not in card
    assert not resolve("accept", [card])["skipped"] and target.read_text() == "他慢慢地向小舟挥手。\n"


def test_a_change_the_user_took_and_then_took_back_can_be_suggested_again(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他对她说了。")
    propose({"old": "对她", "new": "对他", "issue": "gender"})
    resolve("accept", env.proposals(sid))
    for old, new in (("对他", "对她"), ("了。", "了！")):
        propose({"old": old, "new": new, "issue": "other"})
        resolve("accept", [item for item in env.proposals(sid) if item["status"] == "pending"])
    assert target.read_text() == "他对她说了！\n"
    assert propose({"old": "对她", "new": "对他", "issue": "gender"})["proposed"] == 1


def test_a_finding_at_a_spot_added_after_a_rejected_one_is_new(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他对她说了。")
    propose({"old": "对她", "new": "对他", "issue": "gender"})
    resolve("reject", env.proposals(sid))
    propose({"old": "说了。", "new": "说了，我对她说过。", "issue": "other"})
    resolve("accept", [item for item in env.proposals(sid) if item["status"] == "pending"])
    assert target.read_text() == "他对她说了，我对她说过。\n"
    assert propose({"old": "我对她", "new": "我对他", "issue": "gender"})["proposed"] == 1


def test_a_late_finding_quoting_the_whole_sentence_still_moves_past_an_edit_that_quoted_another_part():
    before, taken, late = "他慢慢地挥手，然后笑了。", "他慢慢地挥手，然后哭了。", "她慢慢地挥手，然后笑了。"
    ledger = [{"kind": "text", "source": "1", "items": [
        {"local_id": "0:0", "proposal": "w", "before": before, "after": taken, "quotes": ["然后笑了"]}]}]
    entry = {**_entry("b", late, before), "quotes": [before[:-1]]}
    kept, _, winner = _carried(entry, _suggestion(late, before), taken, ledger)
    assert (kept["original_dst"], kept["suggested_dst"], winner) == (taken, "她慢慢地挥手，然后哭了。", "")
    assert "conflict_dst" not in kept


@pytest.mark.parametrize("short_first", [True, False])
@pytest.mark.parametrize("repeat", [True, False])
def test_one_narrow_quote_cannot_turn_two_versions_of_a_name_into_a_third(tmp_path, short_first, repeat):
    env, sid, target, propose, resolve = _session(tmp_path, "亚历山大笑了。")
    edits = [("亚", "阿"), ("亚历山大", "亚历山德")]
    if not short_first:
        edits.reverse()
    if repeat:
        edits.append(("亚历山大", "阿历山大"))
    for old, new in edits:
        propose({"old": old, "new": new, "issue": "mistranslation"})
    cards = env.proposals(sid)
    assert len(cards) == 2
    resolve("accept", cards)
    assert target.read_text().strip() in {c["suggested_dst"] for c in cards}
    [other] = [c for c in env.proposals(sid) if c["status"] == "pending"]
    assert other["conflict_dst"] == target.read_text().strip()


def test_recurring_index_only_compares_competing_rows_and_does_not_render_every_diff(monkeypatch):
    from transoria.bridge.handlers import assistant_apply

    first = _entry("1", NAMES)
    second = _entry("2", NAMES.replace("奥", "欧"))
    others = [_entry(str(i), NAMES, segment_id=f"1/0:{i}") for i in range(3, 103)]
    items = [first, second, *others]
    displayed = mark_alternatives(items)
    calls = []
    original = assistant_apply.hunks

    def counted(before, after):
        calls.append(after)
        return original(before, after)

    monkeypatch.setattr(assistant_apply, "hunks", counted)
    indexed = mark_alternatives(items, include_hunks=False)
    assert indexed == [{k: v for k, v in row.items() if k != "hunks"} for row in displayed]
    assert [row["id"] for row in indexed if row.get("alternative")] == ["1", "2"]
    assert len(calls) == 2


def test_a_shown_deletion_is_written_when_the_user_takes_it(tmp_path):
    from transoria.bridge.handlers.assistant_store import SessionStore

    before, after = "雨停了。她没有回过头。", "雨停了。"
    env, sid, target, _, resolve = _session(tmp_path, before)
    store = SessionStore(env.root / "cache" / "assistant")
    entries = [{"kind": "text", "status": "pending", "source": "1", "issue": "other", "id": "old",
                    "segment_id": "1/0:0", "original_dst": before, "suggested_dst": after}]
    store.write_proposals(store.load(sid), entries, [])
    result = resolve("accept", entries)
    assert not result["skipped"] and not result["warnings"]
    assert target.read_text().strip() == after


@pytest.mark.parametrize("text, taken, later, both", [
    # Neighbouring sentences: the first loses its end, the second gains a new beginning.
    ("全都像饿疯了一样，美味得不得了。把它塞进去，那又算什么呢。", ("全都像饿疯了一样，美味得不得了。", "全都美味得不得了，像饿疯了一样。"),
     ("把它塞进去，那又算什么呢。", "更不用说把它塞进去。"), "全都美味得不得了，像饿疯了一样。更不用说把它塞进去。"),
    ("她挥了手。", ("她", "他"), ("挥了手", "招了手"), "他招了手。"),
    # One word worded two ways: the version being taken replaces the other whole.
    ("他愤怒了。她走了。", ("愤怒", "愤慨"), ("愤怒", "恼怒"), "他恼怒了。她走了。"),
    ("他笑了。她走了。雨停了。", ("他笑了。她走了。", "她笑了。他走了。"), ("他笑了", "他大笑了"), "他大笑了。他走了。雨停了。"),
])
def test_a_suggestion_beside_an_accepted_edit_is_written_as_its_card_shows_in_one_click(tmp_path, text, taken, later, both):
    env, sid, target, propose, resolve = _session(tmp_path, text)
    propose({"old": later[0], "new": later[1], "issue": "mistranslation"})
    [card] = env.proposals(sid)
    [stored] = tmp_path.rglob("proposals.json")
    data = json.loads(stored.read_text())
    live = text.replace(*taken)
    data["items"][0]["conflict_dst"] = live
    stored.write_text(json.dumps(data, ensure_ascii=False))
    target.write_text(live + "\n")
    [card] = env.proposals(sid)
    assert card["conflict_result"] == both and "conflict_result" not in stored.read_text()
    result = resolve("accept", [card])
    assert target.read_text() == both + "\n" and not result["skipped"]
    [accepted] = result["proposals"]
    assert (accepted["status"], accepted["original_dst"], accepted["suggested_dst"]) == ("accepted", live, both)
    assert not {"conflict_dst", "conflict_result", "stale"} & accepted.keys()
    resolve("undo", [card])
    assert target.read_text() == live + "\n"
    assert not resolve("accept", [card])["skipped"] and target.read_text() == both + "\n"


def test_a_card_whose_paragraph_moved_again_is_shown_again_before_anything_is_written(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他愤怒了。")
    propose({"old": "愤怒", "new": "恼怒", "issue": "mistranslation"})
    target.write_text("他愤慨了。\n")
    cards = env.proposals(sid)
    first = resolve("accept", cards)
    assert first["skipped"] == [cards[0]["id"]] and target.read_text() == "他愤慨了。\n"
    assert first["proposals"][0]["conflict_result"] == "他恼怒了。"
    assert not resolve("accept", cards)["skipped"] and target.read_text() == "他恼怒了。\n"


def test_a_stale_suggestion_can_be_taken_and_a_lost_paragraph_says_so(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他愤怒了。")
    propose({"old": "愤怒", "new": "恼怒", "issue": "mistranslation"})
    [stored] = tmp_path.rglob("proposals.json")
    data = json.loads(stored.read_text())
    gone = {**data["items"][0], "id": "gone", "segment_id": "1/0:9", "stale": True, "conflict_dst": None}
    data["items"] = [{**data["items"][0], "stale": True, "conflict_dst": None}, gone]
    stored.write_text(json.dumps(data, ensure_ascii=False))
    result = resolve("accept", env.proposals(sid))
    assert result["skipped"] == ["gone"] and target.read_text() == "他恼怒了。\n"
    assert result["proposals"][0]["status"] == "accepted" and "stale" not in result["proposals"][0]


def test_edits_of_neighbouring_sentences_are_accepted_together(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "他笑了，走了。她哭了。")
    propose({"old": "他笑了，走了。", "new": "他笑了。", "issue": "other"}, {"old": "她哭了。", "new": "而她哭了。", "issue": "other"})
    assert not resolve("accept", env.proposals(sid))["skipped"]
    assert target.read_text() == "他笑了。而她哭了。\n"


@pytest.mark.parametrize("before, edit, current, both", [
    ("她挥手。天很蓝。", ("她", "他"), "夜深了。她挥手。天很蓝。", "夜深了。他挥手。天很蓝。"),
    ("她挥手。天很蓝。", ("天", "天空"), "她挥手。夜深了。天很蓝。", "她挥手。夜深了。天空很蓝。"),
    ("她挥手。天很蓝。", ("天很蓝。", "天很蓝。风停了。"), "他挥手。天很蓝。", "他挥手。天很蓝。风停了。"),
    ("她挥手。天很蓝。", ("她挥手。", ""), "她挥手。", "天很蓝。"),
])
def test_a_sentence_added_beside_the_edited_one_is_kept(before, edit, current, both):
    assert carry(before, Edit(before.replace(*edit), (before,)), current) == both


@pytest.mark.parametrize("seed", range(40))
def test_any_order_of_accepting_and_undoing_ends_on_the_original_text(tmp_path, seed):
    text = "她慢慢地向小舟挥手。天空很蓝。他推开了门。"
    env, sid, target, propose, resolve = _session(tmp_path, text)
    pool = [("她", "他"), ("挥手", "招手"), ("挥手", "摆手"), ("慢慢地", ""), ("很蓝", "湛蓝"), ("推开", "打开"), ("他推", "于是他推")]
    dice = random.Random(seed)
    propose(*({"old": old, "new": new, "issue": "other"} for old, new in dice.sample(pool, 4)))
    for _ in range(5):
        listed = env.proposals(sid)
        action = dice.choice(["accept", "undo"])
        wanted = [item for item in listed if item["status"] == ("pending" if action == "accept" else "accepted")]
        if wanted:
            resolve(action, dice.sample(wanted, dice.randint(1, len(wanted))))
    env.call("undo", {"session_id": sid, "after_seq": 0})
    assert target.read_text().strip() == text


def test_undoing_an_edit_and_then_the_one_written_over_it_does_not_bring_it_back(tmp_path):
    text = "他推开了门。"
    env, sid, target, propose, resolve = _session(tmp_path, text)
    propose({"old": "推开", "new": "打开", "issue": "other"}, {"old": "他推", "new": "于是他推", "issue": "other"})
    first, second = env.proposals(sid)
    resolve("accept", [first])
    resolve("accept", [second])
    assert target.read_text().strip() == "于是他推开了门。"
    resolve("undo", [first])
    resolve("undo", [second])
    assert target.read_text().strip() == text


def test_suggestions_the_paragraph_already_follows_can_be_accepted_together(tmp_path):
    env, sid, target, propose, resolve = _session(tmp_path, "她向小舟挥手。天空很蓝。")
    propose({"old": "她", "new": "他", "issue": "other"}, {"old": "很蓝", "new": "湛蓝", "issue": "other"})
    target.write_text("他向小舟挥手。天空湛蓝。风停了。\n")
    resolve("accept", env.proposals(sid))
    again = resolve("accept", [item for item in env.proposals(sid) if item["status"] == "pending"])
    assert not again["skipped"] and not [item for item in env.proposals(sid) if item["status"] == "pending"]
    assert target.read_text().strip() == "他向小舟挥手。天空湛蓝。风停了。"
