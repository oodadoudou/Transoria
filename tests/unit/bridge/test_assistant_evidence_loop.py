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


def test_missing_trace_keeps_the_proposal_without_a_warning(tmp_path, monkeypatch):
    env, sid, job = evidence_job(tmp_path, monkeypatch, supplied=False, issue="address",
                                action="investigate", missing_trace=True)
    assert job["coverage"]["reviewed_total"] == 2
    assert len(env.proposals(sid)) == 1
    file = next(tmp_path.rglob("session.json"))
    saved = json.loads(file.read_text())
    assert not any(e["kind"] == "warning" for e in saved["events"])
    assert not any(r["reason"] == "sample_check" for r in _requests(tmp_path))
    env.reopen()
    result = env.call("poll", {"session_id": sid})
    assert not any(e["kind"] == "warning" for e in result["events"])
    assert result["job"]["status"] == "completed" and result["pending_proposals"] == 1


def test_old_trace_notices_disappear_without_hiding_other_warnings_or_moving_the_cursor(tmp_path):
    env = _env(tmp_path, QueuedTransport([]))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    path = next(tmp_path.rglob("session.json"))
    data = json.loads(path.read_text())
    notice = "1/12:34 未取得可验证的检索词，保留原建议。"
    data["events"] = [
        {"seq": 1, "kind": "warning", "message": notice},
        {"seq": 2, "kind": "warning", "messages": [notice, "校对已暂停，请确认术语。"]},
        {"seq": 3, "kind": "warning", "messages": [notice]},
    ]
    path.write_text(json.dumps(data))
    before = path.read_bytes()
    env.reopen()
    result = env.call("poll", {"session_id": sid})
    assert result["cursor"] == 3
    assert result["events"] == [{"seq": 2, "kind": "warning", "messages": ["校对已暂停，请确认术语。"]}]
    tail = env.call("poll", {"session_id": sid, "cursor": 2})
    assert tail["events"] == [] and tail["cursor"] == 3
    assert path.read_bytes() == before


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


def test_specific_finding_survives_group_filter_without_authorizing_unseen_or_excluded_ids():
    from transoria.workflows.assistant.inquiry import probe
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment("1/0:1", "Mira's plan", "米拉的计划"), Segment("1/0:2", "Mira's plan", "米拉的方案"),
            Segment("1/0:3", "Mira's arm", "米拉那只眼睛"), Segment("1/0:4", "Mira's coat", "外衣")]
    case = probe(rows, "Mira's", "米拉的", ["属于米拉的"], {"1/0:4"})
    base = {"action": "investigate", "groups": list(case.groups), "contains": "方案", "reason": "核对同一结构"}
    for record in ({"ids": ["1/0:3"]}, {"reason": "另请复核1/0:3的眼睛，1/0:4只是参照"},
                   {"findings": [{"id": "1/0:3", "old": "眼睛", "question": "指手臂还是眼睛？"}]}):
        ids, _ = case.settle({**base, **record})
        assert ids == {"1/0:2", "1/0:3"}
    for record in ({"reason": "核对1/0:30和1/0:4"}, {"reason": "参照1/0:3", "evidence_ids": ["1/0:3"]},
                   {"findings": [{"id": "1/0:3", "old": "虚构", "question": "何处？"}]}):
        assert case.settle({**base, **record})[0] == {"1/0:2"}


@pytest.mark.parametrize("quoted", ["眼睛", "林安那只眼睛", None])
def test_planner_carries_a_local_finding_through_resume_and_scoped_review(tmp_path, monkeypatch, quoted):
    from transoria.workflows.assistant.workspace import Segment

    fixed(monkeypatch)
    rows = [(f"0:{i}", "비.", "雨。") for i in range(30)]
    rows[0] = ("0:0", "Rin's memory", "林安的思绪")
    rows[12] = ("0:12", "Rin's arm", "林安那只眼睛")
    edit = {"id": "1/0:0", "old": "林安的", "new": "关于林安的", "issue": "mistranslation",
            "trace": ["Rin's", "林安的", "关于林安的", "属格指向"], "reason": "对象"}
    fix = {"id": "1/0:12", "old": "眼睛", "new": "手臂", "issue": "mistranslation", "reason": "arm"}
    unrelated = {**fix, "old": "那只", "new": "这只"}

    class Planner(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            text = payload["messages"][-1]["content"]
            if text.startswith('{"instructions":'):
                case, = json.loads(text)["cases"]
                decision = ({"action": "investigate", "reason": "核实身体部位，1/0:12把手臂译为眼睛"}
                            if quoted is None else {"action": "resolve", "reason": "无需整组检查", "findings": [
                                {"id": "1/0:12", "old": quoted, "question": "核实身体部位，眼睛是否应为手臂"}]})
                self.responses.insert(0, _text_reply(json.dumps({"key": case["key"], **decision})))
            return await super().execute(url, headers, payload, timeout)

    transport = Planner([_reply(edit), _reply(fix, unrelated)])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    assert env.wait(sid)["job"]["sampling"]["checked"] == 1
    assert {p["suggested_dst"] for p in env.proposals(sid)} == {"关于林安的思绪", "林安那只手臂"}
    state = json.loads(next(tmp_path.rglob("job.json")).read_text())
    restored = sampling.BookSample.from_dict(state["samples"]["1"])
    assert rows[12][2] not in restored.focus["1/0:12"]
    assert "核实身体部位" in restored.instruction([Segment("1/0:12", *rows[12][1:])])


@pytest.mark.parametrize("pause", ["", "extract", "plan"])
def test_planning_fans_out_within_review_concurrency_and_commits_each_chunk_once(tmp_path, monkeypatch, pause):
    import asyncio
    import threading

    from transoria.workflows.assistant import inquiry

    fixed(monkeypatch)
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 2)
    monkeypatch.setattr(inquiry, "chunks", lambda cases: ([item] for item in cases))
    monkeypatch.setattr(sampling, "draw", lambda chapters, rate: (sampling.BookSample(30), {"1/0:0", "1/0:1", "1/0:2"}))
    rows = [(f"0:{i}", "비.", "雨。") for i in range(30)]
    changes = []
    hints = {}
    for i, (src, old, new) in enumerate([("형", "弟弟", "哥哥"), ("누나", "妹妹", "姐姐"), ("아빠", "妈妈", "爸爸")]):
        for n in (i, i + 10):
            rows[n] = (f"0:{n}", src + " 도착", old + "来了。")
        sid = "1/0:" + str(i)
        changes.append({"id": sid, "old": old, "new": new, "issue": "mistranslation", "reason": "称谓"})
        hints[sid] = [src, old, new, "身份"]

    class Planner(QueuedTransport):
        peak = active = 0

        async def execute(self, url, headers, payload, timeout):
            text = payload["messages"][-1]["content"]
            if text.startswith('{"instructions":'):
                plan = json.loads(text)
                case, = plan["cases"]
                self.active += 1
                self.peak = max(self.active, self.peak)
                phases.append((plan["phase"], case["key"]))
                try:
                    started = sum(phase == pause for phase, _ in phases)
                    if pause == plan["phase"] and started > 1 and not release.is_set():
                        if started == 3:
                            ready.set()
                        await asyncio.wait_for(asyncio.to_thread(release.wait, 3), 5)
                    await asyncio.sleep(0.03 if self.active == 1 else 0.01)
                    completed.append((plan["phase"], case["key"]))
                finally:
                    self.active -= 1
                result = {"key": case["key"], "reason": "核实"}
                if plan["phase"] == "extract":
                    result["trace"] = hints[case["id"]]
                else:
                    result.update(action="investigate", groups=list(case["groups"]))
                return _text_reply(json.dumps(result))
            return await super().execute(url, headers, payload, timeout)

    ready, release = threading.Event(), threading.Event()
    phases, completed = [], []
    transport = Planner([_reply(*changes), _text_reply("OK")])
    env = _env(tmp_path, transport, rows)
    sid = env.call("send", {"message": "抽检", "mode": "sample", "sources": [TASK_SOURCE]})["session_id"]
    if pause:
        try:
            assert ready.wait(3)
            env.call("stop", {"session_id": sid})
        finally:
            release.set()
        assert env.wait(sid)["job"]["status"] == "paused"
        assert sum(phase == pause for phase, _ in completed) == 1
        snapshot = json.loads(next(tmp_path.rglob("job.json")).read_text())
        if pause == "extract":
            assert len(snapshot["samples"]["1"]["extraction"]) == 2
        else:
            assert len(snapshot["investigations"]) == 1
        env.reopen()
        env.call("job_action", {"session_id": sid, "action": "resume"})
    job = env.wait(sid)["job"]
    assert transport.peak == 2
    assert [phase for phase, _ in completed] == ["extract"] * 3 + ["plan"] * 3
    assert len(set(completed)) == len(set(phases)) == 6 and job["sampling"]["checked"] == 3
    assert job["coverage"]["reviewed_total"] == 6
    logs = _requests(tmp_path)
    assert {key for row in logs if row["reason"] == "sample_check" for key in row["targets"]} == {
        "1/0:10", "1/0:11", "1/0:12"}


def test_context_specific_expansion_needs_an_example_from_each_dismissed_group():
    from transoria.workflows.assistant.inquiry import probe
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment(f"1/0:{i}", f"Rin's coat {i}", f"林安的外套{i}") for i in range(60)]
    rows.append(Segment("1/0:60", "Rin's arm", "林安抬起头"))
    case = probe(rows, "Rin's", "林安的", ["关于林安的"], set())
    reply = {"action": "investigate", "scope": "context", "ids": ["1/0:60"], "reason": "外套的所属无误"}
    assert case.settle({**reply, "evidence_ids": ["1/0:0"]})[0] == {"1/0:60"}
    for invalid in ("1/0:60", "1/0:2", "2/0:0"):
        assert len(case.settle({**reply, "evidence_ids": [invalid]})[0]) == len(rows)


def test_parallel_planner_stops_dispatch_while_waiting_for_a_term(tmp_path, monkeypatch):
    import asyncio

    from tests.unit.bridge.test_assistant_term_pause import recorded_names
    from transoria.workflows.assistant import inquiry

    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 2)
    monkeypatch.setattr(inquiry, "chunks", lambda cases: ([item] for item in cases))
    names = {"김민수": ("金民洙", "金敏洙"), "한지연": ("韩智妍", "韩知妍"), "이수현": ("李秀贤", "李秀炫")}
    rows = [(f"0:{i}", src + " 도착", form + "到了。") for i, (src, form) in enumerate(
        (src, form) for src, forms in names.items() for form in forms)]
    started, returned = [], []

    class Planner(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            request = json.loads(payload["messages"][-1]["content"])
            case, = request["cases"]
            started.append(case["term"])
            answer = {"key": case["key"], "action": "resolve", "reason": "核实"}
            if len(started) == 1:
                await asyncio.sleep(.05)
            else:
                answer.update(action="ask_user", recommendation=case["forms"][0], question="确认译名？",
                              impact="后文重复出现", evidence_ids=[next(iter(case["examples"].values()))[0][0]])
            returned.append(case["term"])
            return _text_reply(json.dumps(answer))

    env = _env(tmp_path, Planner([]), rows)
    sid = recorded_names(env, rows, names)
    env.send_with("校对全书", mode="proofread", session_id=sid)
    assert env.wait(sid)["job"]["pause_reason"] == "term_confirmation"
    assert len(started) == 2 and returned == started[::-1]
    state = json.loads(next(tmp_path.rglob("job.json")).read_text())
    assert {x["action"] for x in state["investigation_log"].values()} == {"ask_user", "resolve"}
    assert not any(row["targets"] for row in _requests(tmp_path))


@pytest.mark.parametrize("pause", [False, True])
def test_clarify_only_ambiguous_evidence_once_and_keep_the_actual_outlier(tmp_path, monkeypatch, pause):
    fixed(monkeypatch)
    rows = [(f"0:{i}", f"Rin's coat {i}", f"林安的外套{i}") for i in range(30)]
    rows[0] = ("0:0", "Rin's memory", "林安的思绪")
    rows[12] = ("0:12", "Rin's arm", "林安那只眼睛")
    edit = {"id": "1/0:0", "old": "林安的", "new": "关于林安的", "issue": "mistranslation",
            "trace": ["Rin's", "林安的", "关于林安的", "属格指向"], "reason": "对象"}
    fix = {"id": "1/0:12", "old": "眼睛", "new": "手臂", "issue": "mistranslation", "reason": "arm"}
    phases = []

    class Planner(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            text = payload["messages"][-1]["content"]
            if text.startswith('{"instructions":'):
                plan = json.loads(text)
                case, = plan["cases"]
                phases.append(plan["phase"])
                group, = case["paired"]
                if plan["phase"] == "plan":
                    decision = {"action": "investigate", "reason": "所属关系正常，12可能译错部位，需回看",
                                "groups": [group], "contains": "思绪", "evidence_ids": ["1/0:12", "1/0:2"]}
                else:
                    assert case["mentioned"] == ["1/0:12"]
                    decision = {"reason": "只需核实身体部位",
                                "exclusions": [{"group": group, "id": "1/0:2", "reason": "物主关系"}],
                                "findings": [{"id": "1/0:12", "old": "眼睛", "question": "核实身体部位"}]}
                self.responses.insert(0, _text_reply(json.dumps({"key": case["key"], **decision})))
            return await super().execute(url, headers, payload, timeout)

    transport = Planner([_reply(edit), _reply(fix)])
    env = _env(tmp_path, transport, rows)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE], budget_tokens=100 if pause else 0)
    if pause:
        assert env.wait(sid)["job"]["pause_reason"] == "budget_exceeded"
        assert phases == ["plan"]
        records = env.call("request_log", {"session_id": sid, "filter": "all"})["rows"]
        assert not any(row.get("investigations") for row in records)
        env.reopen()
        env.call("job_action", {"session_id": sid, "action": "resume", "budget_tokens": 0})
    job = env.wait(sid)["job"]
    assert phases == ["plan", "clarify"]
    assert job["status"] == "completed" and job["sampling"]["checked"] == 1
    assert {p["suggested_dst"] for p in env.proposals(sid)} == {"关于林安的思绪", "林安那只手臂"}
    assert [r["targets"] for r in _requests(tmp_path) if r["reason"] == "sample_check"] == [["1/0:12"]]
    state = json.loads(next(tmp_path.rglob("job.json")).read_text())
    audit, = state["investigation_log"].values()
    assert audit["recovered"] == 0 and audit["plan_request"] != audit["request"]
    records = env.call("request_log", {"session_id": sid, "filter": "all"})["rows"]
    decision, = [item for row in records for item in row.get("investigations", [])]
    assert decision["selected_ids"] == ["1/0:12"] and "pending_plan" not in decision


def test_clarification_cannot_override_selections_or_introduce_unseen_ids():
    from transoria.workflows.assistant.inquiry import probe
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment(f"1/0:{i}", f"Ren's parcel {i}", f"任的包裹{i}") for i in range(100)]
    rows.append(Segment("1/1:100", "Ren's coat", "外套"))
    case = probe(rows, "Ren's", "任的", ["属于任的"], set())
    group, = case.payload["paired"]
    plan = {"action": "investigate", "reason": "核实100的归属", "ids": ["1/1:100", "fake"],
            "contains": "走廊", "groups": [group]}
    query = case.clarification(plan)
    assert query["paired"] == [group]
    invalid = {"exclusions": [{"group": group, "id": "1/0:2", "reason": "未提供的段落"}]}
    assert len(case.settle(case.reconcile(plan, query, invalid))[0]) == 101
    reply = {"exclusions": [{"group": group, "id": "1/0:0", "reason": "普通所属"}],
             "findings": [{"id": "1/0:2", "old": "包裹", "question": "未提供的段落"}]}
    assert case.settle(case.reconcile(plan, query, reply))[0] == {"1/1:100"}
    assert case.clarification({**plan, "exclusions": reply["exclusions"]}) is None

    reference = {"action": "investigate", "reason": "参照1/1:100", "reference_ids": ["1/1:100"],
                 "exclusions": reply["exclusions"]}
    assert not case.settle(reference)[0] and case.clarification(reference) is None


def test_sparse_expansion_retries_only_the_selected_ids_after_restart(tmp_path, monkeypatch):
    from tests.unit.bridge.assistant_investigation import EditorialTransport
    from transoria.workflows.assistant import session

    monkeypatch.setattr("transoria.workflows.assistant.job.SURVEY_MIN_SEGMENTS", 2000)
    monkeypatch.setattr(sampling, "draw", lambda chapters, rate: (sampling.BookSample(1360), {"1/0:0"}))
    rows = [(f"0:{i}", "조용하다.", "很安静。") for i in range(1360)]
    for i in (0, 3, 555, 1356):
        rows[i] = (f"0:{i}", "선생님, 살려 주세요!", "老师，请救救我！")
    change = {"id": "1/0:0", "old": "老师", "new": "先生", "issue": "address", "reason": "求救敬称",
              "trace": ["선생님", "老师", "先生", "按说话场景区分职业和敬称"]}
    transport = EditorialTransport([_reply(change), _text_reply("OK")], "investigate")
    env = _env(tmp_path, transport, rows)
    positions = session.batch_positions

    def legacy_limit(workspace, args):
        if args.get("segment_ids"):
            ids = args["segment_ids"]
            args = {"start_id": ids[0], "end_id": ids[-1]}
        return positions(workspace, args)

    monkeypatch.setattr(session, "batch_positions", legacy_limit)
    sid = env.send_with("抽检", mode="sample", sources=[TASK_SOURCE])
    before = env.wait(sid)
    assert before["job"]["status"] == "partial"
    assert sum(e["kind"] == "tool" and not e["ok"] for e in before["events"]) == 1
    monkeypatch.setattr(session, "batch_positions", positions)
    env.reopen()
    env.call("job_action", {"session_id": sid, "action": "retry_failed"})
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["sampling"]["checked"] == 3
    assert [r["targets"] for r in _requests(tmp_path) if r["targets"]] == [
        ["1/0:0"], ["1/0:3", "1/0:555", "1/0:1356"]]
    assert len(transport.plans) == 1


def test_literal_scope_crosses_occurrence_groups_without_broad_recovery():
    from transoria.workflows.assistant.inquiry import probe
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment(f"1/0:{i}", "red red carpet", "红毯") for i in range(80)]
    rows.extend([Segment("1/0:80", "red?", "红吗"), Segment("1/0:81", "red light", "红灯")])
    case = probe(rows, "red", "红", ["赤"], set())
    narrow = {"action": "investigate", "contains": "red?", "reason": "只检查问句"}
    for selection in (narrow, {**narrow, "groups": list(case.groups)}):
        ids, report = case.settle(selection)
        assert ids == {"1/0:80"} and not report["recovered"]
        assert case.clarification(selection) is None
    assert len(case.settle({**narrow, "contains": "made up"})[0]) == len(rows)
    finding = {"id": "1/0:81", "old": "红灯", "question": "指示灯还是信号灯？"}
    ids, _ = case.settle({**narrow, "findings": [finding]})
    assert ids == {"1/0:80", "1/0:81"}
    specific = {"scope": "examples", "reason": "只核对具体疑例", "action": "resolve", "findings": [finding]}
    assert case.settle(specific)[0] == {"1/0:81"}
    assert len(case.settle({**specific, "findings": [{**finding, "old": "不存在"}]})[0]) == len(rows)


def test_local_inquiry_points_to_its_cited_example_even_if_already_sampled():
    from transoria.workflows.assistant.inquiry import probe
    from transoria.workflows.assistant.sample_index import SampleIndex
    from transoria.workflows.assistant.workspace import Segment

    rows = [Segment("1/0:1", "other word", "老朋友"), Segment("1/0:2", "old friend", "老朋友")]
    case = probe(rows, "old", "老", ["故"], {"1/0:2"})
    for key in ("ids", "evidence_ids"):
        answer = {"action": "investigate", "reason": "应核实语境", key: ["1/0:2"]}
        assert not case.settle(answer)[0]
        question = case.question(answer, SampleIndex(rows))
        assert question.segment_id == "1/0:2" and question.evidence == "old friend"
