"""Synthetic, offline, end-to-end checks for evidence collection and adversarial decisions."""

import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_assistant_sampling import _requests
from tests.unit.bridge.test_assistant_term_pause import _reply
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)
from transoria.workflows.assistant import sampling


def fixed(monkeypatch):
    monkeypatch.setattr(sampling, "draw", lambda chapters, rate: (sampling.BookSample(30), {"1/0:0", "1/0:1"}))
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)


def evidence_job(tmp_path, monkeypatch, *, supplied=True, action="resolve", issue="gender", dismiss=False, missing_trace=False):
    fixed(monkeypatch)
    rows = [(f"0:{i}", "비.", "雨。") for i in range(30)]
    rows[0] = ("0:0", "그 어르신을 뵀어.", "见到了那位婆婆。")
    rows[12] = ("0:12", "어르신은 가셨다.", "婆婆走了。")
    rows[15] = ("0:15", "어르신이 왔다.", "长者来了。")
    rows[16] = ("0:16", "다른 분이다.", "婆婆来了。")
    change = {
        "id": "1/0:0",
        "old": rows[0][2],
        "new": "见到了那位长者。",
        "issue": issue,
        "reason": "语境不支持性别判断",
    }
    if supplied:
        change["trace"] = ["어르신", "婆婆", "长者", "核查是否误加性别"]
    follow = {**change, "id": "1/0:12", "old": "婆婆走了。", "new": "长者走了。"}

    class Planner(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            text = payload["messages"][-1]["content"]
            if text.startswith('{"instructions":'):
                plan = json.loads(text)
                (case,) = plan["cases"]
                record = {"key": case["key"], "action": action, "reason": "称呼对象不同"}
                if plan.get("phase") == "extract":
                    if not missing_trace:
                        record.update(trace=["어르신", "婆婆", "长者", "核查是否误加性别"])
                else:
                    assert case["term"] == "어르신" and case["old"] == "婆婆"
                    if dismiss:
                        record.update(
                            evidence_ids=["1/0:12"],
                            exclusions=[
                                {"group": g, "id": "1/0:12", "reason": "另一个角色"}
                                for g in case["groups"]
                                if "old" in g
                            ],
                        )
                self.responses.insert(0, _text_reply(json.dumps(record)))
            return await super().execute(url, headers, payload, timeout)

    transport = Planner([_reply(change), _reply(follow)])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed"
    return env, sid, job


@pytest.mark.parametrize("supplied,issue", [(True, "gender"), (False, "address"), (True, "mistranslation")])
def test_unexplained_omission_of_a_paired_variant_never_loses_the_variant(tmp_path, monkeypatch, supplied, issue):
    env, sid, job = evidence_job(tmp_path, monkeypatch, supplied=supplied, issue=issue)
    assert job["sampling"]["checked"] == 1
    assert {p["segment_id"] for p in env.proposals(sid)} == {"1/0:0", "1/0:12"}
    assert [r["targets"] for r in _requests(tmp_path) if r["reason"] == "sample_check"] == [["1/0:12"]]
    state = json.loads(next(tmp_path.rglob("job.json")).read_text())
    (decision,) = state["investigation_log"].values()
    assert decision["reason"] == "称呼对象不同" and decision["selected"] == 1 and decision["candidates"] == 3
    assert decision["action"] == "investigate" and decision["requested"] == "resolve"
    assert not env.call("uncertainties", {"session_id": sid})["term_decisions"]


def test_a_grounded_counterexample_can_stop_expansion(tmp_path, monkeypatch):
    env, sid, job = evidence_job(tmp_path, monkeypatch, dismiss=True)
    state = json.loads(next(tmp_path.rglob("job.json")).read_text())
    (decision,) = state["investigation_log"].values()
    assert decision["action"] == "resolve" and decision["evidence_ids"] == ["1/0:12"]
    assert not job["sampling"]["checked"] and len(env.proposals(sid)) == 1
    assert "称呼对象不同" not in next(tmp_path.rglob("review-requests.jsonl")).read_text()


def test_alias_claim_gets_new_witnesses_before_any_proposal_is_published(tmp_path, monkeypatch):
    fixed(monkeypatch)
    rows = [(f"0:{i}", "비.", "雨。") for i in range(30)]
    rows[0] = ("0:0", "돌멩이가 넘어졌다.", "小石头摔了一跤。")
    rows[27] = ("0:27", "그의 별명은 돌멩이다.", "他的绰号是小石头。")
    edit = {
        "id": "1/0:0",
        "old": "摔了一跤",
        "new": "滚了下来",
        "issue": "mistranslation",
        "reason": "原文“돌멩이”是石头，不能摔跤",
    }
    transport = QueuedTransport([_reply(edit), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and not env.proposals(sid)
    primary, verify = _requests(tmp_path)
    assert verify["parent"] == primary["id"] and verify["targets"] == ["1/0:0"]
    assert "1/0:27" in verify["context"] and "1/0:27" not in primary["context"]
    assert job["sampling"]["reviewed"] == 2


def test_survey_keeps_all_witnesses_and_waits_for_each_parallel_reader():
    import asyncio
    from types import SimpleNamespace

    from transoria.llm.usage import TokenUsage
    from transoria.workflows.assistant.survey import survey_cast
    from transoria.workflows.assistant.workspace import Segment

    names = ["Risa", "Nora", "Jules"]
    rows = [Segment(f"1/0:{i}", f"{name} and Pat {i}", f"{name} {i}") for i in range(45) for name in [names[i // 15]]]

    class Reader:
        def __init__(self):
            self.peak = self.running = 0
            self.seen = []

        async def chat(self, request):
            data = json.loads(request.user_prompt)
            if isinstance(data, list):
                result = {"people": [{"names": [name], "translations": []} for name in names]}
            else:
                self.running += 1
                self.peak = max(self.peak, self.running)
                await asyncio.sleep(0.01)
                self.running -= 1
                self.seen.extend(row[0] for row in data["passages"])
                result = [
                    {
                        "id": next(sid for sid, quote in data["passages"] if name in quote),
                        "name": name,
                        "related": "Pat",
                        "quote": name + " and Pat",
                        "relation": "朋友",
                    }
                    for name in data["subjects"]
                ]
            return SimpleNamespace(content=json.dumps(result), usage=TokenUsage(10, 20))

    reader = Reader()
    usage = []
    records = asyncio.run(survey_cast(reader, None, rows, usage.append, concurrency=2))
    assert reader.peak == 2
    assert {r["name"] for r in records} == set(names)
    assert sorted(reader.seen) == sorted(r.segment_id for r in rows)
    assert sum(u.output_tokens for u in usage) == 60


def test_local_log_has_why_and_export_omits_book_text(tmp_path, monkeypatch):
    env, sid, _ = evidence_job(tmp_path, monkeypatch)
    records = env.call("request_log", {"session_id": sid, "filter": "all"})["rows"]
    (row,) = [r for r in records if r.get("reason") == "investigation"]
    (audit,) = row["investigations"]
    assert audit["reason"] == "称呼对象不同" and audit["selected_ids"] == ["1/0:12"]
    result = env.call("request_log", {"session_id": sid, "directory": str(tmp_path)})
    from pathlib import Path

    text = Path(result["path"]).read_text()
    assert "称呼对象不同" not in text and "婆婆" not in text and "어르신" not in text


@pytest.mark.parametrize(
    "bad",
    [
        ["not in source", "婆婆", "长者", "why"],
        ["어르신", "位", "长者", "why"],
        ["어르신", "婆婆", "长者", ""],
        [None],
        {"old": "bad"},
    ],
)
def test_untrusted_anchor_cannot_schedule_a_different_change(bad):
    from transoria.workflows.translation.review_actions import trace

    assert not trace(bad, "어르신", "见到了那位婆婆。", "见到了那位长者。")


def test_trace_warning_keeps_the_proposal_and_survives_reopen(tmp_path, monkeypatch):
    env, sid, job = evidence_job(tmp_path, monkeypatch, supplied=False, issue="address",
                                action="investigate", missing_trace=True)
    assert job["coverage"]["reviewed_total"] == 2
    assert len(env.proposals(sid)) == 1
    file = next(tmp_path.rglob("session.json"))
    saved = json.loads(file.read_text())
    warning, = [e for e in saved["events"] if e["kind"] == "warning"]
    assert warning["messages"] == ["1/0:0 未取得可验证的检索词，保留原建议。"]
    assert "message" not in warning
    # Reopen an older session without migrating or discarding its history.
    warning["message"] = warning.pop("messages")[0]
    file.write_text(json.dumps(saved))
    env.reopen()
    result = env.call("poll", {"session_id": sid, "cursor": warning["seq"] - 1})
    event = result["events"][0]
    assert event["seq"] == warning["seq"] and event["messages"] == [warning["message"]]
    assert result["job"]["status"] == "completed" and result["pending_proposals"] == 1


def test_replaying_mixed_warnings_preserves_messages_and_cursor_without_writing(tmp_path):
    env = _env(tmp_path, QueuedTransport([]))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    path = next(tmp_path.rglob("session.json"))
    data = json.loads(path.read_text())
    warnings = [
        {"messages": ["first", "second"]},
        {"messages": "single"},
        {"messages": [None, "valid", {}]},
        {"messages": None, "message": "legacy"},
        {"messages": ["preferred"], "message": "duplicate"},
        {},
    ]
    data["events"] = [{"seq": i, "kind": "warning", **w} for i, w in enumerate(warnings, 1)]
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    env.reopen()
    poll = env.call("poll", {"session_id": sid})
    assert poll["cursor"] == len(warnings)
    assert [event["messages"] for event in poll["events"]] == [
        ["first", "second"], ["single"], ["valid"], ["legacy"], ["preferred"], [],
    ]
    assert path.read_bytes() == before
