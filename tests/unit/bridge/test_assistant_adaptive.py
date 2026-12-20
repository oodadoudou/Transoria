"""Exercise the actual review, checkpoint, and model boundary with synthetic, deterministic replies."""

import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.assistant_investigation import EditorialTransport
from tests.unit.bridge.test_assistant_sampling import _requests
from tests.unit.bridge.test_assistant_term_pause import (
    _questions,
    _reply,
    recorded_names,
)
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)


@pytest.fixture(autouse=True)
def serial(monkeypatch):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)


def book():
    return [(f"0:{i}", "하나가 왔다.", f"哈娜第{i}次来了。") for i in range(40)]


def ask(**changes):
    return {
        "action": "ask_user",
        "issue": "name",
        "term": "하나",
        "recommendation": "哈娜",
        "impact": "影响后续两位同名人物的称谓",
        "question": "两个角色的译名要如何区分？",
        "evidence": "하나가 왔다",
        "reason": "上下文无法区分两个同名人物",
        "id": "1/0:0",
        **changes,
    }


@pytest.mark.parametrize("changes", [{"action": "defer"}, {"impact": ""}, {"term": "다른"}])
def test_local_doubt_or_unsupported_question_does_not_block(tmp_path, changes):
    transport = QueuedTransport([_reply(ask(**changes)), _text_reply("OK")])
    env = _env(tmp_path, transport, book())
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 40
    [question] = _questions(env, sid)
    assert not question.get("consistency") and not question.get("term")
    assert len(transport.captured) == 2


def test_blocking_decision_drains_receipt_and_resumes_once_with_answer(tmp_path):
    transport = QueuedTransport([_reply(ask()), _text_reply("OK"), _text_reply("OK")])
    env = _env(tmp_path, transport, book())
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["pause_reason"] == "term_confirmation" and job["coverage"]["reviewed_total"] == 20
    assert len(transport.captured) == 1
    env.reopen()
    [question] = _questions(env, sid)
    env.call(
        "resolve_uncertainty",
        {"session_id": sid, "id": question["id"], "action": "decide_term", "term_src": "하나", "term_dst": "哈娜"},
    )
    after = env.wait(sid)["job"]
    assert after["id"] == job["id"] and after["status"] == "completed"
    targets = [i for r in _requests(tmp_path) for i in r["targets"]]
    assert len(targets) == len(set(targets)) == 40
    assert "用户确认的译名" in str(transport.captured[1]["payload"])


@pytest.mark.parametrize("action", ["verify", "investigate"])
def test_witness_is_context_only_and_the_first_guess_never_leaks_into_pending(tmp_path, action):
    rows = book()
    rows[-1] = ("1:39", "그는 사서였다.", "他是图书管理员。")
    record = {
        "action": action,
        "id": "1/0:0",
        "query": "사서",
        "issue": "mistranslation",
        "question": "职业是什么？",
        "candidate": "经理",
    }
    edit = {"id": "1/0:0", "old": "哈娜", "new": "经理", "issue": "mistranslation", "reason": "职业"}
    transport = QueuedTransport([_reply(edit, record), _text_reply("OK"), _text_reply("OK"), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 40
    reqs = _requests(tmp_path)
    [follow] = [r for r in reqs if r["reason"] == "context"]
    assert follow["targets"] == ["1/0:0"] and "1/1:39" in follow["context"]
    assert sum("1/1:39" in r["targets"] for r in reqs) == 1
    request = transport.captured[reqs.index(follow)]["payload"]["messages"][-1]["content"]
    assert request.index("사서였다") < request.index("独立复核")
    assert not env.proposals(sid)


@pytest.mark.parametrize("action", ["resolve", "defer"])
def test_same_distribution_can_yield_different_nonblocking_choices_without_repeating(tmp_path, action):
    rows = book()
    rows[-1] = ("0:39", "하나가 왔다.", "哈娜儿来了。")
    transport = EditorialTransport([_text_reply("OK"), _text_reply("OK")], action)
    env = _env(tmp_path, transport, rows)
    sid = recorded_names(env, rows, {"하나": ("哈娜", "哈娜儿")})
    env.send_with("校对全书", mode="proofread", session_id=sid)
    assert env.wait(sid)["job"]["status"] == "completed"
    assert len(transport.plans) == 1
    assert len(_questions(env, sid)) == int(action == "defer")
    assert not _requests(tmp_path)[0]["targets"]


def test_only_verbatim_notes_survive_restart_and_they_are_not_confirmations(tmp_path):
    valid = {"memory": ["1/0:0", "하나", "叙述者提到同事", "하나가 왔다"]}
    forged = {"memory": ["1/0:1", "하나", "伪造记录", "하나가 웃었다"]}
    transport = QueuedTransport([_reply(valid, forged), _text_reply("OK")])
    env = _env(tmp_path, transport, book())
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE], budget_tokens=1)
    assert env.wait(sid)["job"]["pause_reason"] == "budget_exceeded"
    env.reopen()
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    assert env.wait(sid)["job"]["status"] == "completed"
    text = str(transport.captured[1]["payload"])
    assert "叙述者提到同事" in text and "未确认" in text and "伪造记录" not in text
    assert not env.call("uncertainties", {"session_id": sid})["term_decisions"]


def test_inflight_second_batch_keeps_receipt_but_cannot_apply_a_pending_term(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 2)

    class Concurrent(QueuedTransport):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            if len(self.captured) == 1:
                for _ in range(100):
                    if len(self.captured) > 1:
                        break
                    await asyncio.sleep(0.001)
            else:
                await asyncio.sleep(0.04)
            return result

    edit = {
        "id": "1/0:20",
        "old": "哈娜",
        "new": "汉娜",
        "issue": "name",
        "term": "하나",
        "term_to": "汉娜",
        "reason": "原文하나的另一译法",
    }
    transport = Concurrent([_reply(ask(recommendation="哈纳")), _reply(edit)])
    rows = [(f"0:{i}", "지훈이 왔다.", "志勋来了。") for i in range(60)]
    rows[0], rows[20] = book()[0], book()[20]
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["pause_reason"] == "term_confirmation" and job["coverage"]["reviewed_total"] == 40
    assert len(transport.captured) == 2
    assert not env.proposals(sid)


def test_submission_with_unseen_evidence_cannot_pause_the_book(tmp_path):
    import json

    class Invented(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            text = payload["messages"][-1]["content"]
            if text.startswith('{"instructions":'):
                [case] = json.loads(text)["cases"]
                return _text_reply(json.dumps({**ask(), "key": case["key"], "evidence_ids": ["other/0:8"]}))
            return await super().execute(url, headers, payload, timeout)

    rows = book()
    rows[-1] = ("0:39", "하나가 왔다.", "汉娜来了。")
    transport = Invented([_text_reply("OK"), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = recorded_names(env, rows, {"하나": ("哈娜", "汉娜")})
    env.send_with("校对全书", mode="proofread", session_id=sid)
    assert env.wait(sid)["job"]["status"] == "completed"
    [card] = _questions(env, sid)
    assert not card.get("consistency") and not card.get("term")
    assert len(_requests(tmp_path)) == 3


def test_query_excludes_blocked_targets_and_context_and_never_credits_a_witness():
    from transoria.workflows.translation.review import ReviewItem
    from transoria.workflows.translation.review_actions import evidence

    rows = [ReviewItem(str(i), f"하나 {i}", "哈娜") for i in range(12)]
    hits = evidence(rows, {"1", "11"}, {"0": {"query": "하나"}}, {"0"})
    assert (hits[0].segment_id, hits[-1].segment_id) == ("2", "10")
    assert not {r.segment_id for r in hits} & {"0", "1", "11"}


def test_filtered_investigation_only_admits_matching_unseen_targets():
    from transoria.workflows.assistant.inquiry import probe
    from transoria.workflows.assistant.workspace import Segment

    rows = [
        Segment("a", "하나야", "一个呀"),
        Segment("b", "사과 하나", "一个苹果"),
        Segment("c", "하나야", "一个呀"),
        Segment("d", "하나", "哈娜"),
    ]
    case = probe(rows, "하나", "一个", ["哈娜"], {"a"})
    assert case.choose({"groups": list(case.groups), "contains": "하나야"}) == {"c"}
    assert case.choose({"ids": ["a"]}) is None
    assert case.choose({"groups": ["invented"]}) is None
    assert case.fingerprint != probe(rows, "하나", "一个", ["哈娜"], {"c"}).fingerprint
    assert case.fingerprint != probe(rows, "하나", "一个", ["哈娜"], {"a"}, confirmed="哈娜").fingerprint


def test_narration_can_be_revised_after_restart_without_crossing_chapters(tmp_path):
    initial = {"narration": ["1/0:0", "book", "早期观察", "哈娜第0次来了"]}
    forged = {"narration": ["1/0:1", "chapter", "虚假视角", "虚构"]}
    local = {"narration": ["1/0:20", "chapter", "本章例外", "哈娜第20次来了"]}
    revised = {"narration": ["1/0:21", "book", "修正观察", "哈娜第21次来了"]}
    rows = book() + [(f"1:{i}", "하나가 왔다.", f"哈娜又来了{i}。") for i in range(10)]
    transport = QueuedTransport([_reply(initial, forged), _reply(local, revised), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE], budget_tokens=1)
    assert env.wait(sid)["job"]["pause_reason"] == "budget_exceeded"
    env.reopen()
    env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    assert env.wait(sid)["job"]["status"] == "completed"
    _, second, third = [str(c["payload"]) for c in transport.captured]
    assert "早期观察" in second and "虚假视角" not in second
    assert "修正观察" in third and "早期观察" not in third and "本章例外" not in third


def test_narration_parallel_observation_cannot_replace_unseen_correction(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 2)

    class Concurrent(QueuedTransport):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            if len(self.captured) == 1:
                await asyncio.sleep(0.08)
            return result

    rows = book() + [(f"0:{i}", "하나가 왔다.", f"哈娜第{i}次来了。") for i in range(40, 60)]
    late = {"narration": ["1/0:0", "book", "迟到的推断", "哈娜第0次来了"]}
    first = {"narration": ["1/0:20", "book", "先到的观察", "哈娜第20次来了"]}
    transport = Concurrent([_reply(late), _reply(first), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["status"] == "completed"
    state = json.loads(next(tmp_path.rglob("session.json")).read_text())
    assert [n["fact"] for n in state["review_notes"]["1"]] == ["先到的观察"]


def test_filter_split_keeps_editorial_checks_without_resending_context(tmp_path):
    from tests.helpers.transport import TransportResult

    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    edit = {"id": "1/0:0", "old": "自己", "new": "我", "issue": "mistranslation", "reason": "视角"}
    rows = [("0:0", "제 얼굴을 떠올렸다.", "他想起了自己的脸。"), ("0:1", "비밀", "隔离段落。")]
    transport = QueuedTransport([blocked, _reply(edit), blocked])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["coverage"]["reviewed_total"] == 1 and job["status"] == "partial"
    assert not env.proposals(sid)
    [question] = _questions(env, sid)
    assert question["segment_id"] == edit["id"] and "第一人称" in question["question"]
    assert len(transport.captured) == 3
    split = str(transport.captured[1]["payload"]["messages"])
    assert "view" in split and "defer" in split and "校对全书" in split
    assert "隔离段落" not in split and "investigate" not in split


def test_scene_continues_across_files_in_the_same_book_without_double_credit(tmp_path):
    rows = book()
    rows[19] = ("0:19", "손님이 말했다.", "客人说。")
    rows[20:] = [(f"1:{i}", "비.", f"下雨了{i}。") for i in range(20, 40)]
    transport = QueuedTransport([_text_reply("OK") for _ in range(4)])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["coverage"]["reviewed_total"] == len(rows)
    reqs = _requests(tmp_path)
    assert "1/1:20" in next(v for v in reqs if "1/0:19" in v["targets"])["context"]
    assert "1/0:19" in next(v for v in reqs if "1/1:20" in v["targets"])["context"]
    assert len({k for v in reqs for k in v["targets"]}) == sum(len(v["targets"]) for v in reqs) == 40


def test_model_chosen_clues_keep_scene_and_retrieve_distinct_counterexamples(tmp_path):
    rows = [(f"0:{i}", f"나리가 걷는다 {i}.", f"小梨在走路{i}。") for i in range(48)]
    rows[31] = ("0:31", "배우 나리가 말했다.", "演员小梨说。")
    rows[38] = ("0:38", "나리가 왔다.", "小梨来了。")
    rows[39] = ("0:39", "가수가 아니었다.", "并非歌手。")
    ask_again = {"id": "1/0:0", "action": "investigate", "issue": "mistranslation",
                 "query": "나리", "clues": ["배우", "歌手"], "question": "她从事什么职业？"}
    transport = QueuedTransport([_reply(ask_again), *[_text_reply("OK")] * 8])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["coverage"]["reviewed_total"] == len(rows)
    requests = _requests(tmp_path)
    [follow] = [row for row in requests if row["reason"] == "context"]
    first = next(row for row in requests if row["id"] == follow["parent"])
    assert follow["targets"] == ["1/0:0"]
    assert set(first["context"] + first["targets"]) <= set(follow["context"] + follow["targets"])
    assert {"1/0:31", "1/0:38", "1/0:39"} <= set(follow["context"])
    assert len(follow["context"]) == len(set(follow["context"]))
    assert all("배우" not in json.dumps(row, ensure_ascii=False) for row in requests)
    assert not env.proposals(sid)


@pytest.mark.parametrize("source", [True, False])
def test_intro_and_clue_search_preserve_boundaries_even_for_partial_pairing(source):
    from transoria.workflows.translation.review import ReviewItem
    from transoria.workflows.translation.review_actions import evidence, parse_action

    def row(i, text):
        return ReviewItem(str(i), text if source else "", text)

    rows = [row(i, f"line {i}") for i in range(100)]
    for i in range(5, 95, 4):
        rows[i] = row(i, f"River {i}")
    rows[2] = row(2, "Intro before first mention")
    rows[41] = row(41, "River with a compass")
    rows[42] = row(42, "Do not send")
    rows[43] = ReviewItem("43", "", "River with a compass", (("alt", "unreliable"),))
    record = {"action": "investigate", "query": "River", "question": "Where?",
              "clues": [None, " ", "compass", "compass", {}, 5]}
    case = parse_action(record, rows[0], (), True)
    assert case.get("clues") == ["compass"]
    found = evidence(rows, {"42"}, {"0": case}, {"0", "40"})
    ids = {x.segment_id for x in found}
    assert {"2", "5", "41", "93"} <= ids and not ids.intersection({"0", "40", "42", "43"})
    assert len(found) == len(ids) < len(rows)


def test_truncated_inquiry_keeps_the_question_and_witness_on_its_only_retry(tmp_path):
    rows = book()
    rows[36] = ("0:36", "목수가 돌아왔다.", "木匠回来了。")
    record = {"action": "investigate", "issue": "mistranslation", "query": "목수",
              "question": "是谁回来了？", "id": "1/0:0", "clues": ["回来"]}
    truncated = _text_reply("...")
    truncated.body["choices"][0]["finish_reason"] = "length"
    transport = QueuedTransport([_reply(record), truncated, *[_text_reply("OK")] * 5])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["coverage"]["reviewed_total"] == len(rows)
    reqs = _requests(tmp_path)
    [follow, retry] = [row for row in reqs if row["reason"] in ("context", "single_retry")]
    assert "1/0:36" in follow["context"] and retry["context"] == follow["context"]
    assert follow["targets"] == retry["targets"] == ["1/0:0"]
    payload = transport.captured[reqs.index(retry)]["payload"]["messages"][-1]["content"]
    assert "是谁回来了" in payload and "목수가 돌아왔다" in payload
