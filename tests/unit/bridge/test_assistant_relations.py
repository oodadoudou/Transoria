"""Replay assistant decisions through the bridge without contacting a provider."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from tests.helpers.transport import QueuedTransport
from transoria.bridge.errors import BridgeError
from tests.unit.bridge.test_bridge_handlers_assistant import TASK, TASK_SOURCE, _env, _text_reply, _tool_reply
from transoria.domain import Language
from transoria.llm.client import ChatResponse
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.usage import TokenUsage
from transoria.workflows.translation.review import ReviewItem
from transoria.workflows.translation.review_batch import review_positions
from transoria.workflows.assistant.renames import name_renames


def test_source_pair_and_confirmed_cast_reach_reviewer(tmp_path):
    original = tmp_path / "星光_原文.txt"
    original.write_text("서준은 은하의 오빠다.\n서준이 문을 열었다.\n")
    target = tmp_path / "星光_中文.txt"
    target.write_text("徐俊是银河的哥哥。\n徐俊关上了门。\n")
    cast = [
        dict(kind="person", name="서준", translation="徐俊", related="은하", relation="哥哥", quote="서준은 은하의 오빠다."),
        dict(kind="person", name="없는이", translation="无", quote="없는이"),
    ]
    finding = dict(id="1/0:1", old="关上", new="打开", issue="mistranslation", reason="动作方向相反",
                   ref_id="2/0:1", ref_quote="문을 열었다")
    transport = QueuedTransport(responses=[
        _text_reply(json.dumps(cast)), _tool_reply(("batch_review", {"segment_ids": ["1/0:1"]})),
        _text_reply(json.dumps(finding)), _text_reply("已检查"),
    ])
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(target), str(original)]})["sources"]
    sources.sort(key=lambda source: source["role"] != "target")
    assert [source["role"] for source in sources] == ["target", "source_ref"]
    result = env.call("draft_relations", {"source": sources[1]})
    assert result["rows"] == cast[:1]
    assert result["usage"]["output_tokens"] == 5
    assert "core_relations" not in sources[0]
    sources[0]["core_relations"] = result["rows"]
    sid = env.send("检查动作", sources=sources)
    state = env.wait(sid)
    assert state["sources"][0]["pair_with"] == "2"
    assert state["sources"][0]["core_relations"] == cast[:1]
    content = transport.captured[2]["payload"]["messages"][-1]["content"]
    assert "서준 → 徐俊 · 哥哥 → 은하" in content and "서준이 문을 열었다" in content
    [proposal] = env.proposals(sid)
    assert (proposal["src"], proposal["ref_segment_id"], proposal["reference_kind"]) == (
        "서준이 문을 열었다.", "2/0:1", "candidate")
    env.call("resolve", {"session_id": sid, "ids": [proposal["id"]], "action": "accept"})
    assert "打开" in target.read_text() and original.read_text() == "서준은 은하의 오빠다.\n서준이 문을 열었다.\n"


def test_multiple_raw_books_require_a_choice_and_validate_quotes(tmp_path):
    target = tmp_path / "星光_中文.txt"
    target.write_text("他进来了。\n")
    paths = [target]
    for suffix in ["原文", "kr"]:
        ref = tmp_path / f"星光_{suffix}.txt"
        ref.write_text(f"그가 들어왔다. {suffix}\n")
        paths.append(ref)
    transport = QueuedTransport(responses=[
        _tool_reply(("batch_review", {"segment_ids": ["1/0:0"]})),
        _text_reply(json.dumps(dict(id="1/0:0", old="进来", new="出去", issue="mistranslation",
                                    ref_id="2/0:0", ref_quote="나갔다", reason="方向"))),
        _text_reply("结束"),
    ])
    env = _env(tmp_path, transport)
    ws = env.call("create_workspace", {"paths": [str(p) for p in paths]})
    sources = ws["sources"]
    assert sources[0]["role"] == "target" and not sources[0].get("pair_with")
    sources[0]["reference_path"] = sources[1]["path"]
    sid = ws["session_id"]
    assert env.call("set_sources", {"session_id": sid, "sources": sources})["sources"][0]["pair_with"] == "2"
    env.send("检查原文", session_id=sid)
    assert not env.proposals(sid)
    assert "Recheck only these unresolved IDs" in str(transport.captured[-1]["payload"]["messages"])
    sources[0]["reference_path"] = ""
    env.call("set_sources", {"session_id": sid, "sources": sources})
    read = env.call("call_tool", {"session_id": sid, "name": "read", "arguments": {"segment_id": "1/0:0"}})
    assert "그가" not in read["text"]


def test_independent_edits_survive_bulk_accept_and_undo(tmp_path):
    target = tmp_path / "译文.txt"
    target.write_text("小舟慢慢地向她挥手。\n")
    edits = [{"segment_id": "1/0:0", "old": "小舟", "new": "小周", "issue": "name", "reason": "同名", "term": "小舟", "term_to": "小周"},
             dict(segment_id="1/0:0", old="她", new="他", issue="gender", reason="指代")]
    env = _env(tmp_path, QueuedTransport(responses=[]))
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    def propose(group):
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": group}})
    def resolve(action, entries):
        return env.call("resolve", {"session_id": sid, "action": action, "ids": [item["id"] for item in entries]})
    propose(edits)
    pending = env.proposals(sid)
    assert len(pending) == 2
    assert not resolve("accept", pending)["skipped"]
    assert target.read_text() == "小周慢慢地向他挥手。\n"
    assert not resolve("undo", pending)["skipped"]
    assert target.read_text() == "小舟慢慢地向她挥手。\n"
    resolve("reject", pending)
    # Competing renames of one source name become a question; competing wording stays as alternatives.
    wording = {"segment_id": "1/0:0", "old": "挥手", "issue": "mistranslation", "reason": "动作"}
    propose([{**wording, "new": "招手"}, {**wording, "new": "摆手"}])
    alternatives = env.proposals(sid)
    assert len(alternatives) == 2 and all(item["alternative"] for item in alternatives)
    assert len(resolve("accept", alternatives)["skipped"]) == 2
    assert target.read_text() == "小舟慢慢地向她挥手。\n"
    first, other = env.proposals(sid)
    picked = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [first["id"]],
                                  "dst": first["suggested_dst"], "expected_dst": first["original_dst"]})
    assert not picked["skipped"]
    # Taking one version retires the other into the history; undoing the choice offers both again.
    assert [item["id"] for item in picked["proposals"]] == [first["id"]]
    [retired] = picked["rejected"][-1:]
    assert retired["id"] == other["id"] and retired["superseded_by"] == first["id"] and retired["reported"]
    undone = env.call("resolve", {"session_id": sid, "action": "undo", "ids": [first["id"]]})
    assert target.read_text() == "小舟慢慢地向她挥手。\n"
    assert {item["id"] for item in undone["proposals"] if item["status"] == "pending" and item["alternative"]} == {
        first["id"], other["id"]}
    assert not any(item.get("superseded_by") for item in undone["rejected"])


@pytest.mark.parametrize("reverse", [True, False])
def test_accepted_name_beats_pending_regardless_of_order(reverse):
    row = {"kind": "text", "issue": "name", "work": "甲", "term": "서준", "term_to": "徐俊", "status": "accepted"}
    entries = [row, dict(row, status="pending", term_to="徐军"), dict(row, work="乙", term_to="徐君")]
    known = name_renames(reversed(entries) if reverse else entries)
    assert known == {("甲", "서준"): "徐俊", ("乙", "서준"): "徐君"}


def test_grouped_name_reply_validates_each_occurrence_and_keeps_separate_fixes():
    book = [
        ReviewItem("1/1:1", "서준이 그에게 손을 흔들었다.", "徐军向她挥手。"),
        ReviewItem("1/1:2", "서준이 돌아왔다.", "徐军回来了。"),
        ReviewItem("1/1:3", "민호가 떠났다.", "徐军离开了。"),
    ]
    reply = [
        dict(ids=[item.segment_id for item in book], issue="name", old="徐军", new="徐俊",
             term="서준", term_to="徐俊", reason="统一译名"),
        dict(id="1/1:1", issue="gender", old="她", new="他", reason="收话人"),
        {"done": True, "unfinished": []},
    ]
    client = AsyncMock()
    client.chat.return_value = ChatResponse(json.dumps(reply), TokenUsage(100, 25, 30))
    usage = []
    result = asyncio.run(review_positions(
        client=client, model=ModelConfig(id="review", display_name="Review", provider_format=ProviderFormat.OPENAI,
                                         base_url="", model_id="test", max_output_tokens=1234),
        system_prompt="", book=book, positions=[0, 1, 2],
        glossary=None, source_language=Language.KOREAN, target_language=Language.CHINESE_SIMPLIFIED,
        strict_reply=True, on_usage=usage.append,
    ))
    assert result.reviewed == ("1/1:1", "1/1:2")
    assert result.unresolved == ("1/1:3",)
    assert [s.suggested_dst for s in result.suggestions] == ["徐俊向她挥手。", "徐俊回来了。", "徐军向他挥手。"]
    assert usage == [TokenUsage(100, 25, 30)]
    assert client.chat.await_count == 1
    assert client.chat.await_args.args[0].max_output_tokens is None


def test_original_title_pairing_and_direct_citation(tmp_path):
    target = tmp_path / "星光-별나라[译].txt"
    original = tmp_path / "별나라.txt"
    target.write_text("他进来了。\n")
    original.write_text("그가 나갔다.\n")
    env = _env(tmp_path, QueuedTransport(responses=[]))
    ws = env.call("create_workspace", {"paths": [str(target), str(original)]})
    assert ws["sources"][0]["pair_with"] == "2"
    sid = ws["session_id"]
    edit = dict(segment_id="1/0:0", old="进来", new="出去", issue="mistranslation", reason="方向")
    def submit(**extra):
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [{**edit, **extra}]}})
        return env.proposals(sid)
    assert not submit() and not submit(ref_id="2/0:0", ref_quote="없는 원문")
    [first] = submit(ref_id="2/0:0", ref_quote="나갔다")
    [again] = submit(ref_id="2/0:0", ref_quote="나갔다")
    assert first["reference_kind"] == "candidate" and first["id"] == again["id"]


def test_source_name_without_source_text_needs_a_confirmed_relation(tmp_path):
    target = tmp_path / "星光.txt"
    target.write_text("徐军回来了。\n徐军笑了。\n")
    env = _env(tmp_path, QueuedTransport(responses=[]))
    ws = env.call("create_workspace", {"paths": [str(target)]})
    sid = ws["session_id"]
    def propose(index, new):
        edit = dict(segment_id=f"1/0:{index}", old="徐军", new=new, issue="name",
                    reason="人名", term="서준", term_to=new)
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    propose(0, "徐均")
    assert env.proposals(sid) == []
    ws["sources"][0]["core_relations"] = [{"kind": "person", "name": "서준", "translation": "徐俊"}]
    env.call("set_sources", {"session_id": sid, "sources": ws["sources"]})
    propose(1, "徐俊")
    assert [p["term_to"] for p in env.proposals(sid)] == ["徐俊"]


def test_core_name_overrides_pending_hint_for_this_target(tmp_path):
    target = tmp_path / "星光-별나라[译].txt"
    target.write_text("徐军回来了。\n徐军笑了。\n")
    (tmp_path / "별나라.txt").write_text("서준이 돌아왔다.\n서준이 웃었다.\n")
    env = _env(tmp_path, QueuedTransport(responses=[]))
    ws = env.call("create_workspace", {"paths": [str(target), str(tmp_path / "별나라.txt")]})
    sid = ws["session_id"]
    def propose(index, new):
        edit = {"segment_id": f"1/0:{index}", "old": "徐军", "new": new, "issue": "name", "reason": "人名",
                    "term": "서준", "term_to": new, "ref_id": f"2/0:{index}", "ref_quote": "서준"}
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    propose(0, "徐均")
    ws["sources"][0]["core_relations"] = [dict(kind="person", name="서준", translation="徐俊")]
    env.call("set_sources", {"session_id": sid, "sources": ws["sources"]})
    propose(1, "徐俊")
    assert [p["term_to"] for p in env.proposals(sid)] == ["徐均", "徐俊"]
    propose(1, "徐骏")
    assert len(env.proposals(sid)) == 2
    assert "徐俊" in env.call("uncertainties", {"session_id": sid})["uncertainties"][0]["question"]
    pending = env.proposals(sid)
    assert pending[0]["core_conflict"] == "徐俊"
    result = env.call("resolve", {"session_id": sid, "ids": [p["id"] for p in pending], "action": "accept"})
    assert result["skipped"] == [pending[0]["id"]]
    assert target.read_text() == "徐军回来了。\n徐俊笑了。\n"
    ws["sources"][0]["core_relations"] = []
    env.call("set_sources", {"session_id": sid, "sources": ws["sources"]})
    assert "core_conflict" not in env.proposals(sid)[0]


def test_epub_pair_windows_do_not_cross_chapters_or_duplicate_source(tmp_path):
    from tests.unit.workflows.test_workflows_assistant_p0 import _make_epub

    target = _make_epub(tmp_path / "星光_中文.epub", [
        ("start.xhtml", ["<p>第一章的开头。</p>"]),
        ("end.xhtml", ["<p>她回来了。</p>", "<p>门又关上了。</p>"]),
    ])
    original = _make_epub(tmp_path / "星光_原文.epub", [
        ("ch1.xhtml", ["<p>첫 장의 시작이다.</p>"]),
        ("ch2.xhtml", ["<p>그녀가 돌아왔다.</p>", "<p>문이 다시 닫혔다.</p>"]),
    ])
    env = _env(tmp_path, QueuedTransport(responses=[]))
    ws = env.call("create_workspace", {"paths": [str(target), str(original)]})
    assert ws["sources"][0]["pair_with"] == "2"
    read = env.call("call_tool", {"session_id": ws["session_id"], "name": "read",
                                  "arguments": {"book": "1", "chapter": "1"}})
    assert "첫 장" not in read["text"]
    assert read["text"].count("그녀가 돌아왔다.") == read["text"].count("문이 다시 닫혔다.") == 1


def test_proofread_shortcut_runs_one_review_and_persists_only_grounded_cast(tmp_path):
    target = tmp_path / "星光_中文.txt"
    target.write_text("小梅是小林的姐姐。\n两人回来了。\n")
    facts = [
        {"cast": ["1/0:0", "小梅", "小梅", "姐姐", "小林"]},
        {"cast": ["1/0:1", "小松", "小松", "同桌", "小林"]},
    ]
    reply = "OK\n" + "\n".join(json.dumps(f) for f in facts)
    transport = QueuedTransport(responses=[_text_reply(reply)])
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(target)]})["sources"]
    request = dict(message="检查全书", sources=sources, mode="proofread", request_id="first")
    from unittest.mock import patch
    from transoria.bridge.handlers.assistant import load_workspace

    with patch("transoria.bridge.handlers.assistant.load_workspace", wraps=load_workspace) as load:
        sid = env.call("send", request)["session_id"]
        assert env.call("send", request)["session_id"] == sid
        state = env.wait(sid)
        assert load.call_count == 1
    assert state["job"]["status"] == "completed" and state["job"]["coverage"]["reviewed_total"] == 2
    assert len(transport.captured) == 1
    assert [e["tool"] for e in state["events"] if e["kind"] == "tool"] == ["overview", "batch_review"]
    assert all("rejected" in e for e in state["events"] if e["kind"] == "tool")
    assert len([e for e in state["events"] if e["kind"] == "user"]) == 1
    [source] = state["sources"]
    [draft] = source["relation_drafts"]
    assert draft["related"] == "小林" and draft["quote"] == "小梅是小林的姐姐。" and draft["basis"] == "dst"
    assert not source.get("core_relations")
    assert not env.proposals(sid)
    data = json.loads((tmp_path / "cache" / "assistant" / sid / "session.json").read_text())
    assert data["sources"][0]["relation_drafts"] == [draft]
    transport.responses.append(_text_reply("OK\n" + json.dumps(facts[0])))
    env.send_with("检查全书", session_id=sid, mode="proofread", request_id="second")
    assert len(transport.captured) == 2
    assert "人物记录" in str(transport.captured[-1]["payload"]["messages"])
    assert env.wait(sid)["sources"][0]["relation_drafts"] == [draft]


def test_cast_alone_cannot_mark_reviewed_and_gender_does_not_collect_cast(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE

    bad = json.dumps({"cast": ["1/0:0", "민지", "敏智", "", ""]})
    transport = QueuedTransport(responses=[_text_reply(bad), _text_reply("OK"),
                                           _tool_reply(("review_job", {"issues": ["gender"]})), _text_reply("OK")])
    env = _env(tmp_path, transport)
    sid = env.send_with("全书", sources=[TASK_SOURCE], mode="proofread")
    state = env.wait(sid)
    assert len(transport.captured) == 2 and "格式无效" in str(transport.captured[1]["payload"]["messages"])
    assert not state["sources"][0].get("relation_drafts")
    env.send("只查性别", session_id=sid)
    assert '"cast"' not in str(transport.captured[-1]["payload"]["messages"])
    assert len(transport.captured) == 4


def test_quota_pauses_at_verified_gap_and_resumes_without_replay(tmp_path):
    from transoria.llm.client import TransportResult
    from tests.unit.workflows.test_workflows_assistant_p0 import _make_epub

    target = _make_epub(tmp_path / "星光_中文.epub", [
        ("start.xhtml", ["<p>第一章开场。</p>"]), ("end.xhtml", ["<p>第二章结束。</p>"]),
    ])
    quota = TransportResult(429, {"error": {"code": "AccountQuotaExceeded",
                                            "message": "It will reset at 2027-01-03 00:00:00 +0800 CST."}})
    transport = QueuedTransport(responses=[_text_reply("OK"), quota, _text_reply("OK")])
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(target)]})["sources"]
    sid = env.send_with("检查全书", sources=sources, mode="proofread", backoff_base=0)
    state = env.wait(sid)
    job = state["job"]
    assert job["status"] == "paused" and job["pause_reason"] == "quota_exhausted"
    assert "2027-" in job["recovery_hint"] and "AccountQuotaExceeded" not in job["recovery_hint"]
    assert job["coverage"]["reviewed_total"] == 1 and len(transport.captured) == 2
    env.call("job_action", {"session_id": sid, "action": "resume"})
    finished = env.wait(sid)["job"]
    assert finished["status"] == "completed" and finished["coverage"]["reviewed_total"] == 2
    assert len(transport.captured) == 3
    assert "第一章开场" not in transport.captured[-1]["payload"]["messages"][-1]["content"].split("[Review]\n")[-1]


def test_nickname_evidence_blocks_bulk_normalization_without_confirming_draft(tmp_path):
    target = tmp_path / "星光_中文.txt"
    target.write_text("小林的外号是木头。\n大家叫他木头。\n")
    fact = {"cast": ["1/0:0", "木头", "木头", "外号", "小林"]}
    transport = QueuedTransport(responses=[_text_reply("OK\n" + json.dumps(fact))])
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(target)]})["sources"]
    sid = env.send_with("检查全书", sources=sources, mode="proofread")
    edit = dict(segment_id="1/0:1", old="木头", new="小林", issue="name", reason="统一",
                term="木头", term_to="小林")
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    [proposal] = env.proposals(sid)
    assert proposal["core_conflict"] == "木头"
    result = env.call("resolve", {"session_id": sid, "ids": [proposal["id"]], "action": "accept"})
    assert result["skipped"] == [proposal["id"]]
    assert "大家叫他木头。" in target.read_text()
    [source] = env.wait(sid)["sources"]
    assert not source.get("core_relations")
    source["core_relations"] = source["relation_drafts"]
    confirmed = env.call("set_sources", {"session_id": sid, "sources": [source]})
    assert not confirmed["sources"][0]["relation_drafts"]
    assert env.proposals(sid)[0]["core_conflict"] == "木头"


def test_cast_uses_actual_source_and_rejects_damaged_cached_rows(tmp_path):
    from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE
    from transoria.bridge.handlers.assistant_store import Session

    fact = {"cast": ["1/0:0", "민지", "敏智", "同学", "不在原文"]}
    transport = QueuedTransport(responses=[_text_reply("OK\n" + json.dumps(fact))])
    env = _env(tmp_path, transport)
    sid = env.send_with("检查全书", sources=[TASK_SOURCE], mode="proofread")
    [source] = env.wait(sid)["sources"]
    [draft] = source["relation_drafts"]
    assert draft["basis"] == "src" and draft["quote"] == "민지가 들어왔다."
    assert draft["translation"] == "敏智" and not draft["relation"] and not draft["related"]
    directory = tmp_path / "cache" / "assistant" / sid
    data = json.loads((directory / "session.json").read_text())
    data["sources"][0]["relation_drafts"].extend([None, {}, {**draft, "name": "不存在"}])
    assert Session.from_dict(directory, data).sources[0]["relation_drafts"] == [draft]


def test_bulk_rename_waits_for_one_user_decision_then_shows_it_as_confirmed(tmp_path):
    target = tmp_path / "译文.txt"
    target.write_text("海德说。\n海德笑了。\n海德走了。\n")
    env = _env(tmp_path, QueuedTransport(responses=[]))
    sid = env.call("create_workspace", {"paths": [str(target)]})["session_id"]
    rename = {"find": "海德", "replace": "哈罗德", "issue": "name", "reason": "统一"}

    def call():
        env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})

    call()
    assert env.proposals(sid) == []
    [question] = env.call("uncertainties", {"session_id": sid})["uncertainties"]
    assert question["term"] == "海德" and question["candidates"] == ["哈罗德"]
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": "海德", "term_dst": "哈罗德", "scope": "global"})
    call()
    pending = env.proposals(sid)
    assert len(pending) == 3 and {item["basis"] for item in pending} == {"decision"}


def _named_task(tmp_path, count):
    segments = [(f"0:{i}", f"헤이드가 {i}번 말했다.", f"海德第{i}次说。") for i in range(count)]
    return segments


def _questions(env, sid):
    return [q for q in env.call("uncertainties", {"session_id": sid})["uncertainties"] if q["status"] == "open"]


@pytest.mark.parametrize("issue", ["name", "mistranslation"])
@pytest.mark.parametrize("entry", ["propose_edits", "replace_text", "batch_review"])
def test_every_entry_point_holds_a_repeated_unconfirmed_rename_for_one_decision(tmp_path, entry, issue):
    ids = [f"1/0:{i}" for i in range(4)]
    group = {"issue": issue, "ids": ids, "old": "海德", "new": "哈罗德", "term": "말했다", "term_to": "哈罗德", "reason": "统一"}
    # Grouped replies are a name-only shortcut; other labels come back one line per paragraph.
    lines = [json.dumps(group, ensure_ascii=False)] if issue == "name" else [
        json.dumps({k: v for k, v in group.items() if k != "ids"} | {"id": item}, ensure_ascii=False) for item in ids]
    responses = [_tool_reply(("review_job", {"issues": [issue]})), _text_reply("\n".join(lines)),
                 _text_reply("OK")] if entry == "batch_review" else []
    env = _env(tmp_path, QueuedTransport(responses=responses), _named_task(tmp_path, 4))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    if entry == "propose_edits":
        edits = [{"segment_id": item, "old": "海德", "new": "哈罗德", "issue": issue, "reason": "统一", "term": "말했다", "term_to": "哈罗德"}
                 for item in ids]
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    elif entry == "replace_text":
        rename = {"find": "海德", "replace": "哈罗德", "src_contains": "말했다", "issue": issue, "reason": "统一"}
        result = env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
        assert (result["proposed"], result["held"], result["uncertainties"]) == (0, 4, 1)
    else:
        env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    assert env.proposals(sid) == []
    [question] = _questions(env, sid)
    assert question["candidates"] == ["哈罗德"] and question["missing_evidence"].startswith("4 段")

    # Confirming once releases every held position without another tool call or model request.
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": question["term"], "term_dst": "哈罗德"})
    pending = env.proposals(sid)
    assert len(pending) == 4 and {p["basis"] for p in pending} == {"decision"}


def test_changed_decision_redirects_earlier_suggestions_and_stale_ones_cannot_be_accepted(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _named_task(tmp_path, 3))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]

    def snapshot():
        return [item["dst"] for item in env.router.call("proofreading.load_snapshot", {"task_id": TASK})["items"]]

    def tool(name, arguments):
        env.call("call_tool", {"session_id": sid, "name": name, "arguments": arguments})

    def decide(question, dst):
        env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                         "term_src": "헤이드", "term_dst": dst})

    tool("propose_edits", {"edits": [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "统一",
                                          "term": "헤이드", "term_to": "哈罗德"} for i in range(3)]})
    [held] = _questions(env, sid)
    decide(held, "哈罗德")
    assert {p["term_to"] for p in env.proposals(sid)} == {"哈罗德"}

    tool("record_uncertainty", {"segment_id": "1/0:0", "question": "译名？", "reason": "前后译名不同。",
                                "evidence": "海德", "confidence": "medium"})
    [later] = _questions(env, sid)
    decide(later, "哈罗得")
    pending = env.proposals(sid)
    assert {(p["term_to"], p["basis"]) for p in pending} == {("哈罗得", "decision")}
    assert pending[0]["suggested_dst"] == "哈罗得第0次说。"

    # A decision changed behind a suggestion's back is caught when it is accepted.
    [path] = tmp_path.rglob("uncertainties.json")
    data = json.loads(path.read_text())
    data["term_decisions"][-1]["dst"] = "哈罗特"
    path.write_text(json.dumps(data, ensure_ascii=False))
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [p["id"] for p in pending]})
    assert len(result["skipped"]) == 3 and result["warnings"]
    assert snapshot() == [f"海德第{i}次说。" for i in range(3)]
    data["term_decisions"][-1]["dst"] = "哈罗得"
    path.write_text(json.dumps(data, ensure_ascii=False))
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [p["id"] for p in pending]})
    assert snapshot() == [f"哈罗得第{i}次说。" for i in range(3)]


def test_same_name_in_two_works_asks_once_per_work(tmp_path):
    paths = []
    for title in ("甲书", "乙书"):
        (tmp_path / f"{title}.txt").write_text(f"{title}里海德说。\n海德笑了。\n")
        paths.append(str(tmp_path / f"{title}.txt"))
    env = _env(tmp_path, QueuedTransport(responses=[]))
    sid = env.call("create_workspace", {"paths": paths})["session_id"]
    rename = {"find": "海德", "replace": "哈罗德", "issue": "name", "reason": "统一"}
    env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
    questions = _questions(env, sid)
    assert sorted((q["source"], q["missing_evidence"][:3]) for q in questions) == [("1", "2 段"), ("2", "2 段")]


def test_failed_manual_edit_keeps_the_batch_and_empty_source_word_is_refused(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _named_task(tmp_path, 4))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    rename = {"find": "海德", "replace": "哈罗德", "src_contains": "헤이드", "issue": "name", "reason": "统一"}
    first = env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
    again = env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
    assert (first["held"], again["held"], again["duplicates"]) == (4, 0, 4)
    [question] = _questions(env, sid)

    tweak = {"segment_id": "1/0:0", "old": "第0次", "new": "第零次", "issue": "other", "reason": "数字"}
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [tweak]}})
    [pending] = env.proposals(sid)
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [pending["id"]]})
    failed = env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "edit",
                                              "dst": "海德第1次说。"})
    assert failed["skipped"] and [q["id"] for q in _questions(env, sid)] == [question["id"]]

    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                         "term_src": " ", "term_dst": "哈罗得"})
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": "헤이드", "term_dst": "哈罗得"})
    released = [p for p in env.proposals(sid) if p["status"] == "pending"]
    assert len(released) == 4 and {p["group"] for p in released} == {"海德 → 哈罗得"}
    assert not _questions(env, sid)


def test_a_decision_no_held_paragraph_supports_changes_nothing(tmp_path):
    segments = [(f"0:{i}", "헤이드가 말했다." if i < 3 else "헤럴드가 말했다.", f"海德第{i}次说。") for i in range(5)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    for word, new in (("헤이드", "哈罗德"), ("헤럴드", "赫拉德")):
        rename = {"find": "海德", "replace": new, "src_contains": word, "issue": "name", "reason": "统一"}
        env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
    first, second = sorted(_questions(env, sid), key=lambda q: q["term"], reverse=True)
    assert (first["term"], second["term"]) == ("헤이드", "헤럴드")
    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {"session_id": sid, "id": first["id"], "action": "decide_term",
                                         "term_src": "헤럴드", "term_dst": "哈罗德"})
    state = env.call("uncertainties", {"session_id": sid})
    assert state["term_decisions"] == [] and len(_questions(env, sid)) == 2 and env.proposals(sid) == []


def test_partial_confirmation_points_the_remaining_question_at_its_own_paragraphs(tmp_path):
    segments = [(f"0:{i}", "헤이드와 헤럴드가 말했다." if i < 3 else "헤이드가 말했다.", f"海德第{i}次说。") for i in range(5)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    rename = {"find": "海德", "replace": "哈罗德", "src_contains": "헤이드", "issue": "name", "reason": "统一"}
    env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
    [question] = _questions(env, sid)
    result = env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                              "term_src": "헤럴드", "term_dst": "哈罗德"})
    assert result["warnings"] and len(env.proposals(sid)) == 3
    [rest] = _questions(env, sid)
    assert (rest["segment_id"], rest["dst"], rest["missing_evidence"][:3]) == ("1/0:3", "海德第3次说。", "2 段")
    env.call("resolve_uncertainty", {"session_id": sid, "id": rest["id"], "action": "edit", "dst": "海德甲第3次说。"})
    dsts = [item["dst"] for item in env.router.call("proofreading.load_snapshot", {"task_id": TASK})["items"]]
    assert dsts[0] == "海德第0次说。" and dsts[3] == "海德甲第3次说。"


def test_stated_name_must_be_the_change_actually_made(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _named_task(tmp_path, 4))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "mistranslation", "reason": "统一",
                  "term": "헤이드", "term_to": "海迪"} for i in range(4)]
    result = env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    assert (result["proposed"], result["held"]) == (0, 0)
    assert {tuple(r["failed"]) for r in result["rejected"]} == {("name_mismatch",)}


def test_punctuation_and_pronoun_replacements_stay_ordinary_batch_edits(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _named_task(tmp_path, 4))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    for find, new in (("。", "！"), ("说", "她说")):
        rename = {"find": find, "replace": new, "issue": "mistranslation", "reason": "统一"}
        result = env.call("call_tool", {"session_id": sid, "name": "replace_text", "arguments": rename})
        assert (result["held"], result["uncertainties"]) == (0, 0)
    pronoun = [{"segment_id": f"1/0:{i}", "old": "说", "new": "她说", "issue": "gender", "reason": "性别", "term": "헤이드", "term_to": "她"}
               for i in range(4)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": pronoun}})
    assert not _questions(env, sid)


def test_decisions_prefer_the_work_and_never_narrow_a_cited_name():
    from transoria.workflows.assistant.holds import decided, narrows

    decisions = [{"src": "아리", "dst": "艾莉", "work": "甲", "scope": "work"},
                 {"src": "아리", "dst": "爱丽", "work": "", "scope": "global"}]
    assert (decided(decisions, "甲", "아리"), decided(decisions, "乙", "아리")) == ("艾莉", "爱丽")
    assert narrows({"term": "아리스"}, "아리") and not narrows({"term": "아리"}, "아리")


def test_settling_a_decision_never_revives_a_rejected_edit():
    from transoria.bridge.handlers.assistant import _settle_renames

    row = {"id": "r", "kind": "text", "issue": "name", "work": "甲", "segment_id": "1/0:0", "term": "아리", "term_to": "爱丽",
               "src": "아리가 왔다.", "original_dst": "阿丽来了。", "suggested_dst": "爱丽来了。", "status": "pending"}
    question = {"status": "open", "hold": ["甲", "아리", "爱丽"], "held": [row]}
    rejected = [{**row, "term_to": "艾莉", "suggested_dst": "艾莉来了。", "status": "rejected"}]
    proposals: list = []
    decisions = [{"src": "아리", "dst": "艾莉", "work": "甲", "scope": "work"}]
    assert _settle_renames(proposals, [question], decisions, answered=question, chosen="艾莉",
                           rejected=rejected, warnings=[]) == 0
    assert proposals == []


def test_rival_names_conflict_with_held_and_decided_ones_and_narrowed_words_are_refused(tmp_path):
    segments = [(f"0:{i}", "헤이드스가 말했다.", f"海德第{i}次说。") for i in range(3)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]

    def propose(indexes, new):
        edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": new, "issue": "name", "reason": "统一",
                      "term": "헤이드스", "term_to": new} for i in indexes]
        return env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})

    propose([0, 1], "哈罗德")
    [question] = _questions(env, sid)
    rival = propose([2], "赫德")
    assert (rival["proposed"], rival["uncertainties"]) == (0, 1)

    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                         "term_src": "헤이드", "term_dst": "哈罗德"})
    decided = env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                               "term_src": "헤이드스", "term_dst": "哈罗德"})
    # The card's old spelling proves only the card's paragraphs; the rest is left to a review.
    assert not [p for p in env.proposals(sid) if p["segment_id"] == "1/0:2"] and not decided["warnings"]
    later = propose([2], "海迪")
    [pending] = [p for p in env.proposals(sid) if p["segment_id"] == "1/0:2"]
    # Its spelling follows the decision, but whether it is the same person stays for the user to confirm.
    assert later["proposed"] == 1 and (pending["term_to"], pending["basis"]) == ("哈罗德", None)


def test_two_edits_of_one_paragraph_are_not_a_repeated_rename(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _named_task(tmp_path, 1))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": "1/0:0", "old": old, "new": new, "issue": "name", "reason": "统一", "term": "헤이드", "term_to": "哈罗德"}
             for old, new in (("海德第", "哈罗德第"), ("海德第0次说", "哈罗德第0回说"))]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    assert not _questions(env, sid)


def test_settling_drops_pending_rivals_that_become_a_rejected_or_duplicate_edit():
    from transoria.bridge.handlers.assistant import _settle_renames

    base = {"kind": "text", "issue": "name", "work": "甲", "segment_id": "1/0:0", "term": "아리", "src": "아리가 왔다.",
                "original_dst": "阿丽来了。", "status": "pending"}
    first = {**base, "id": "a", "term_to": "爱丽", "suggested_dst": "爱丽来了。"}
    second = {**base, "id": "b", "term_to": "埃莉", "suggested_dst": "埃莉来了。"}
    proposals = [first, second]
    question = {"status": "open"}
    decisions = [{"src": "아리", "dst": "艾莉", "work": "甲", "scope": "work"}]
    _settle_renames(proposals, [question], decisions, answered=question, chosen="艾莉", rejected=[], warnings=[])
    assert [(p["id"], p["suggested_dst"]) for p in proposals] == [("a", "艾莉来了。")]

    rejected = [{**first, "term_to": "艾莉", "suggested_dst": "艾莉来了。", "status": "rejected"}]
    proposals = [dict(second)]
    _settle_renames(proposals, [question], decisions, answered=question, chosen="艾莉", rejected=rejected, warnings=[])
    assert proposals == []


def test_a_decision_never_rewrites_a_name_confirmed_by_core_relations():
    from transoria.bridge.handlers.assistant import _settle_renames

    row = {"id": "c", "kind": "text", "issue": "name", "work": "甲", "segment_id": "1/0:0", "term": "아리", "term_to": "爱丽",
               "src": "아리가 왔다.", "original_dst": "阿丽来了。", "suggested_dst": "爱丽来了。", "status": "pending", "basis": "core"}
    proposals = [dict(row)]
    question = {"status": "open"}
    decisions = [{"src": "아리", "dst": "艾莉", "work": "", "scope": "global"}]
    _settle_renames(proposals, [question], decisions, answered=question, chosen="艾莉", rejected=[], warnings=[])
    assert proposals == [row]


def test_redirected_batch_proposal_reports_the_stored_name(tmp_path):
    late = {"ids": ["1/0:2", "1/0:3"], "old": "海迪", "new": "海蒂", "issue": "name", "reason": "统一", "term": "헤이드", "term_to": "海蒂"}
    responses = [_tool_reply(("batch_review", {"segment_ids": late["ids"]})),
                 _text_reply(json.dumps(late, ensure_ascii=False)), _text_reply("OK")]
    transport = QueuedTransport(responses=responses)
    segments = [(f"0:{i}", f"헤이드가 {i}번 말했다.", f"{'海德' if i < 2 else '海迪'}第{i}次说。") for i in range(4)]
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "统一",
                  "term": "헤이드", "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [question] = _questions(env, sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": question["id"], "action": "decide_term",
                                     "term_src": "헤이드", "term_dst": "哈罗得"})
    env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    # The spelling follows the decision, but whether 海迪 is the same person is still the user's call.
    assert not [p for p in env.proposals(sid) if p["segment_id"] in {"1/0:2", "1/0:3"}]
    assert [(q["question"], q["status"]) for q in _questions(env, sid)] == [("헤이드：海迪 → 哈罗得", "open")]
    told = str([m["content"] for c in transport.captured for m in c["payload"]["messages"] if m.get("role") == "tool"])
    assert "repeated renames waiting for the user's one decision: 2" in told and "海蒂" not in told


def test_misattributed_person_and_spelling_preference_never_share_a_card(tmp_path):
    segments = [(f"0:{i}", "레오넬드가 말했다.", "利西安说。" if i < 2 else "莱昂内尔德说。") for i in range(4)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "利西安" if i < 2 else "莱昂内尔德", "new": "莱奥内尔德", "issue": "name",
                  "reason": "译名", "term": "레오넬드", "term_to": "莱奥内尔德"} for i in range(4)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    cards = sorted(_questions(env, sid), key=lambda q: q["question"])
    assert [q["question"] for q in cards] == ["레오넬드：利西安 → 莱奥内尔德", "레오넬드：莱昂内尔德 → 莱奥内尔德"]
    assert all(q["missing_evidence"].startswith("2 段") for q in cards)


def test_pronoun_or_omission_fixes_cannot_spread_an_unconfirmed_spelling(tmp_path):
    segments = [*[(f"0:{i}", "레오넬드가 말했다.", "莱昂内尔德说。") for i in range(2)],
                ("0:2", "그가 웃었다.", "他笑了。"), ("0:3", "그가 울었다.", "他哭了。"),
                ("0:4", "그가 갔다.", "莱奥内尔德说他走了。"),
                ("0:5", "레오넬드가 울었다.", "他哭了。")]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]

    def propose(*edits):
        return env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": list(edits)}})

    propose(*[{"segment_id": f"1/0:{i}", "old": "莱昂内尔德", "new": "莱奥内尔德", "issue": "name", "reason": "译名",
                   "term": "레오넬드", "term_to": "莱奥内尔德"} for i in range(2)])
    # The old spelling of an unconfirmed rename may be someone else, so it is asked about, never written.
    propose({"segment_id": "1/0:2", "old": "他", "new": "莱奥内尔德", "issue": "pronoun", "reason": "指代不明"})
    assert not env.proposals(sid) and [q["segment_id"] for q in _questions(env, sid) if q.get("term") and not q.get("hold")] == ["1/0:2"]

    propose({"segment_id": "1/0:4", "old": "他走", "new": "莱奥内尔德走", "issue": "pronoun", "reason": "指代不明"})
    asked = [q for q in _questions(env, sid) if q["segment_id"] == "1/0:4"]
    assert len(asked) == 1 and asked[0]["term"] == "레오넬드" and not env.proposals(sid)

    [hold] = [q for q in _questions(env, sid) if q.get("hold")]
    env.call("resolve_uncertainty", {"session_id": sid, "id": hold["id"], "action": "decide_term",
                                     "term_src": "레오넬드", "term_dst": "莱奥内尔德"})
    propose({"segment_id": "1/0:3", "old": "他", "new": "莱奥内尔德", "issue": "pronoun", "reason": "指代不明"})
    # A confirmed spelling does not turn the source pronoun into an explicit name.
    assert not any(p["segment_id"] == "1/0:3" for p in env.proposals(sid))
    propose({"segment_id": "1/0:5", "old": "他", "new": "莱奥内尔德", "issue": "pronoun", "reason": "原文点明姓名"})
    [later] = [p for p in env.proposals(sid) if p["segment_id"] == "1/0:5"]
    assert later["suggested_dst"] == "莱奥内尔德哭了。"


def test_name_decisions_always_record_their_source_word(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _named_task(tmp_path, 2))
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": "1/0:0", "old": "海德", "new": new, "issue": "name", "reason": "译名", "term": "헤이드", "term_to": new}
             for new in ("哈罗德",)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    rival = {"segment_id": "1/0:1", "old": "海德", "new": "海迪", "issue": "name", "reason": "译名", "term": "헤이드", "term_to": "海迪"}
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [rival]}})
    [card] = _questions(env, sid)
    assert card["term"] == "헤이드" and card["candidates"] == ["哈罗德", "海迪"]
    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                         "term_src": "", "term_dst": "海迪"})
    assert env.call("uncertainties", {"session_id": sid})["term_decisions"] == []


def _rechecks_file(tmp_path, sid):
    return json.loads(next((tmp_path / "cache").rglob(f"{sid}/rechecks.json")).read_text())


def test_a_confirmed_name_settles_reviewed_paragraphs_and_asks_only_about_ambiguous_ones(tmp_path):
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。"), ("0:3", "헤이드가 갔다.", "海德对哈罗德说。"),
                ("0:4", "카일이 왔다.", "海德来了。")]
    fix = {"id": "1/0:2", "old": "海德和他", "new": "哈罗德和他", "issue": "name", "reason": "两处都是同一人", "term": "헤이드",
               "term_to": "哈罗德"}
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK"),
        _text_reply(json.dumps(fix, ensure_ascii=False) + '\n{"done": true, "unfinished": []}'),
    ])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    state = env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    assert state["job"]["status"] == "completed" and len(transport.captured) == 2
    reviewed = state["job"]["coverage"]["reviewed_total"]
    review_tokens = state["job"]["metrics"]["review_output_tokens"]

    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    decided = env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                               "term_src": "헤이드", "term_dst": "哈罗德"})
    assert any("2 段已审段落" in note for note in decided["warnings"])
    state = env.wait(sid)

    # One model request covered exactly the two ambiguous paragraphs, after the user's decision.
    [recheck] = transport.captured[2:]
    prompt = str(recheck["payload"]["messages"])
    targets = recheck["payload"]["messages"][-1]["content"].split("\n[Review]\n", 1)[1]
    # Not the one whose source names someone else: the card's old spelling there may be that person.
    assert "헤이드 → 哈罗德" in prompt and all(f'"id": "1/0:{i}"' in targets for i in (2, 3))
    assert '"id": "1/0:0"' not in targets and '"id": "1/0:4"' not in targets
    pending = {p["segment_id"]: p["suggested_dst"] for p in env.proposals(sid) if p["status"] == "pending"}
    assert pending == {"1/0:0": "哈罗德说。", "1/0:1": "哈罗德笑了。", "1/0:2": "哈罗德和他来了。"}
    # The recheck is recorded on its own and never changes the job's coverage.
    assert state["job"]["coverage"]["reviewed_total"] == reviewed and state["job"]["status"] == "completed"
    runs = _rechecks_file(tmp_path, sid)["runs"]
    assert [(r["segments"], r["checked"]) for r in runs] == [(2, 2)] and runs[0]["output_tokens"] > 0
    assert state["job"]["metrics"]["review_output_tokens"] == review_tokens
    assert state["job"]["metrics"]["recheck_output_tokens"] > 0
    assert _rechecks_file(tmp_path, sid)["pending"] == {}


@pytest.mark.parametrize("hold", ["paused", "budget"])
def test_a_paused_or_spent_job_never_calls_the_model_for_a_recheck(tmp_path, hold):
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。")]
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK")])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    job_file = next((tmp_path / "cache").rglob(f"{sid}/job.json"))
    job = json.loads(job_file.read_text())
    held = {"status": "paused", "pause_reason": "user_paused"} if hold == "paused" else {
        "budget_tokens": max(1, job["tokens_used"])}
    job_file.write_text(json.dumps({**job, **held}))
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    decided = env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                               "term_src": "헤이드", "term_dst": "哈罗德"})
    state = env.wait(sid)
    assert any("任务继续后处理" in note for note in decided["warnings"])
    assert len(transport.captured) == 2 and list(_rechecks_file(tmp_path, sid)["pending"]) == ["1/0:2"]
    assert state["job"]["status"] == ("paused" if hold == "paused" else "completed")
    if hold == "budget":
        env.call("job_action", {"session_id": sid, "action": "resume"})
        env.wait(sid)
        assert len(transport.captured) == 2 and list(_rechecks_file(tmp_path, sid)["pending"]) == ["1/0:2"]


def test_a_decision_made_during_a_review_request_rechecks_that_batch_afterwards(tmp_path):
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。")]
    env = None
    decided = {}

    class Transport(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if len(self.captured) == 1:
                [card] = _questions(env, sid)
                decided.update(env.call("resolve_uncertainty", {
                    "session_id": sid, "id": card["id"], "action": "decide_term",
                    "term_src": "헤이드", "term_dst": "哈罗德"}))
            return await super().execute(url, headers, payload, timeout)

    transport = Transport(responses=[
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK"), _text_reply('{"done": true, "unfinished": []}')])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    state = env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    # Not yet reviewed when the user decided, so nothing was queued then; the finished batch is followed up.
    assert decided and not any("专项回查" in note for note in decided["warnings"])
    assert len(transport.captured) == 3 and not transport.responses
    targets = transport.captured[2]["payload"]["messages"][-1]["content"].split("\n[Review]\n", 1)[1]
    assert '"id": "1/0:2"' in targets and '"id": "1/0:0"' not in targets
    assert state["job"]["status"] == "completed" and _rechecks_file(tmp_path, sid)["pending"] == {}


def _decide_after_job(tmp_path, recheck_replies):
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。")]
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK"), *recheck_replies])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "헤이드", "term_dst": "哈罗德"})
    return env, sid, transport, env.wait(sid)


def test_a_failing_recheck_never_fails_the_job_and_gives_up_after_bounded_attempts(tmp_path):
    from transoria.llm.client import TransportResult

    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})
    _, sid, transport, state = _decide_after_job(tmp_path, [blocked] * 4)
    assert state["job"]["status"] == "completed" and not transport.responses
    data = _rechecks_file(tmp_path, sid)
    assert data["pending"] == {} and data["dropped"] == 1 and [r["checked"] for r in data["runs"]] == [0] * len(data["runs"])
    assert len(data["runs"]) == 4 and sum(r["input_tokens"] for r in data["runs"]) == state["job"]["metrics"].get("recheck_input_tokens", 0)
    assert any("专项回查未完成" in line for e in state["events"] if e["kind"] == "warning" for line in e["messages"])


def test_quota_during_a_recheck_pauses_the_job_and_keeps_the_queue(tmp_path):
    from transoria.llm.client import TransportResult

    quota = TransportResult(429, {"error": {"code": "AccountQuotaExceeded",
                                            "message": "It will reset at 2027-01-03 00:00:00 +0800 CST."}})
    _, sid, _transport, state = _decide_after_job(tmp_path, [quota])
    assert state["job"]["status"] == "paused" and state["job"]["pause_reason"] == "quota_exhausted"
    assert list(_rechecks_file(tmp_path, sid)["pending"]) == ["1/0:2"]
    assert _rechecks_file(tmp_path, sid)["dropped"] == 0 and _rechecks_file(tmp_path, sid)["attempts"] == {}


def test_recheck_format_trouble_is_counted_apart_from_the_job(tmp_path):
    _, sid, _transport, state = _decide_after_job(tmp_path, [_text_reply('{"id": "1/0:2"'), _text_reply("OK")])
    metrics = state["job"]["metrics"]
    assert metrics["recheck_format_retries"] == metrics["recheck_format_syntax"] == 1
    assert not any(name.startswith("review_format") for name in metrics)
    assert _rechecks_file(tmp_path, sid)["pending"] == {}


def test_recheck_batch_counters_stay_out_of_the_job_metrics(tmp_path):
    wider = '{"id": "1/0:2", "more_context": 6}\n{"done": true, "unfinished": []}'
    _, sid, transport, state = _decide_after_job(tmp_path, [_text_reply(wider), _text_reply("OK")])
    assert not transport.responses and state["job"]["metrics"].get("review_context_requests", 0) == 0
    assert _rechecks_file(tmp_path, sid)["pending"] == {}


def test_pausing_during_a_recheck_does_not_spend_its_attempts(tmp_path):
    from transoria.llm.client import TransportResult

    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})

    class Pausing(QueuedTransport):
        async def execute(self, url, headers, payload, timeout):
            if len(self.captured) == 2:
                env.call("job_action", {"session_id": sid, "action": "pause"})
            return await super().execute(url, headers, payload, timeout)

    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。")]
    transport = Pausing(responses=[_tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK"), blocked])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "헤이드", "term_dst": "哈罗德"})
    env.wait(sid)
    data = _rechecks_file(tmp_path, sid)
    assert len(transport.captured) == 3 and list(data["pending"]) == ["1/0:2"] and data["attempts"] == {}


def test_a_budget_spent_by_a_failed_recheck_does_not_spend_its_attempts(tmp_path):
    from transoria.llm.client import TransportResult

    blocked = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}],
                                    "usage": {"prompt_tokens": 500, "completion_tokens": 5}})
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。")]
    transport = QueuedTransport(responses=[_tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK"), blocked])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    job_file = next((tmp_path / "cache").rglob(f"{sid}/job.json"))
    job = json.loads(job_file.read_text())
    job_file.write_text(json.dumps({**job, "budget_tokens": job["tokens_used"] + 1}))
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "헤이드", "term_dst": "哈罗德"})
    env.wait(sid)
    data = _rechecks_file(tmp_path, sid)
    assert len(transport.captured) == 3 and list(data["pending"]) == ["1/0:2"] and data["attempts"] == {}


_MISATTRIBUTED = [
    *[(f"0:{i}", "레오넬드가 말했다.", "利西安说。" if i < 2 else "莱昂内尔德说。") for i in range(4)],
    ("0:4", "레오넬드가 루시안을 보았다.", "他看着利西安。"),
    ("0:5", "레오넬드와 레오넬드.", "莱昂内尔德和莱昂内尔德。"),
    ("0:6", "레오넬드가 말했다.", "里奥说。"),
]


@pytest.mark.parametrize("card, other", [("莱昂内尔德", "利西安"), ("利西安", "莱昂内尔德")])
@pytest.mark.parametrize("chosen", ["莱奥内尔德", "莱欧"])
def test_confirming_one_rename_card_never_renames_another_person(tmp_path, card, other, chosen):
    env = _env(tmp_path, QueuedTransport(responses=[]), _MISATTRIBUTED)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "利西安" if i < 2 else "莱昂内尔德", "new": "莱奥内尔德", "issue": "name",
                  "reason": "译名", "term": "레오넬드", "term_to": "莱奥内尔德"} for i in range(4)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    answered = next(q for q in _questions(env, sid) if q["hold"][3] == card)
    result = env.call("resolve_uncertainty", {"session_id": sid, "id": answered["id"], "action": "decide_term",
                                              "term_src": "레오넬드", "term_dst": chosen})
    states = {q["hold"][3]: q["status"] for q in result["uncertainties"] if q.get("hold")}
    assert states == {card: "term_decided", other: "open"}
    mine = {"1/0:0", "1/0:1"} if card == "利西安" else {"1/0:2", "1/0:3"}
    pending = env.proposals(sid)
    assert {p["segment_id"] for p in pending} == mine
    assert all(p["suggested_dst"] == f"{chosen}说。" and p["basis"] == "decision" for p in pending)
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [p["id"] for p in pending]})
    dsts = [item["dst"] for item in env.router.call("proofreading.load_snapshot", {"task_id": TASK})["items"]]
    assert dsts[4] == "他看着利西安。" and dsts[5] == "莱昂内尔德和莱昂内尔德。" and dsts[6] == "里奥说。"
    (tmp_path / "in/sample.txt").write_text("".join(src + "\n" for _, src, _ in _MISATTRIBUTED), encoding="utf-8")
    outputs = env.router.call("proofreading.regenerate_outputs", {"task_id": TASK})["translated_files"]
    text = "".join(Path(path).read_text(encoding="utf-8") for path in outputs)
    assert "他看着利西安。" in text and text.count(f"{chosen}说。") == 2


@pytest.mark.parametrize("first", ["莱昂内尔德", "利西安"])
def test_changing_the_chosen_name_on_the_second_card_moves_every_confirmed_edit_and_no_other(tmp_path, first):
    env = _env(tmp_path, QueuedTransport(responses=[]), _MISATTRIBUTED)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "利西安" if i < 2 else "莱昂内尔德", "new": "莱奥内尔德", "issue": "name",
                  "reason": "译名", "term": "레오넬드", "term_to": "莱奥内尔德"} for i in range(4)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    cards = {q["hold"][3]: q for q in _questions(env, sid)}
    for old, name in ((first, "莱奥内尔德"), (next(o for o in cards if o != first), "莱欧")):
        env.call("resolve_uncertainty", {"session_id": sid, "id": cards[old]["id"], "action": "decide_term",
                                         "term_src": "레오넬드", "term_dst": name})
    pending = {p["segment_id"]: p["suggested_dst"] for p in env.proposals(sid)}
    assert pending == {f"1/0:{i}": "莱欧说。" for i in range(4)}
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [p["id"] for p in env.proposals(sid)]})
    dsts = [item["dst"] for item in env.router.call("proofreading.load_snapshot", {"task_id": TASK})["items"]]
    assert dsts[:4] == ["莱欧说。"] * 4 and dsts[4:] == ["他看着利西安。", "莱昂内尔德和莱昂内尔德。", "里奥说。"]


def test_a_confirmed_cards_old_spelling_never_confirms_a_later_claim_about_another_paragraph(tmp_path):
    env = _env(tmp_path, QueuedTransport(responses=[]), _MISATTRIBUTED)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "利西安" if i < 2 else "莱昂内尔德", "new": "莱奥内尔德", "issue": "name",
                  "reason": "译名", "term": "레오넬드", "term_to": "莱奥内尔德"} for i in range(4)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    card = next(q for q in _questions(env, sid) if q["hold"][3] == "利西安")
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "레오넬드", "term_dst": "莱奥内尔德"})
    # The model later claims the other person's name is this one in two more paragraphs.
    later = [{"segment_id": f"1/0:{i}", "old": "利西安", "new": "莱奥内尔德", "issue": "name", "reason": "译名", "term": "레오넬드",
                  "term_to": "莱奥内尔德"} for i in (4, 0)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": later[:1]}})
    assert not [p for p in env.proposals(sid) if p["segment_id"] == "1/0:4" and p.get("basis") == "decision"]
    confirmed = [p["segment_id"] for p in env.proposals(sid) if p.get("basis") == "decision"]
    assert sorted(confirmed) == ["1/0:0", "1/0:1"]


def test_a_decision_queued_while_the_job_closes_is_rechecked_without_a_manual_resume(tmp_path, monkeypatch):
    import transoria.bridge.handlers.assistant as handlers

    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。")]
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK"), _text_reply('{"done": true, "unfinished": []}')])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    original = handlers.run_job
    decided = {}

    async def run_then_decide(job, *args, **kwargs):
        result = await original(job, *args, **kwargs)
        if not decided:
            # After the job's last look at the queue, while the worker still runs.
            [card] = _questions(env, sid)
            decided.update(env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"],
                                                            "action": "decide_term", "term_src": "헤이드",
                                                            "term_dst": "哈罗德"}))
        return result

    monkeypatch.setattr(handlers, "run_job", run_then_decide)
    env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])
    state = env.wait(sid)
    assert any("专项回查" in note for note in decided["warnings"])
    assert len(transport.captured) == 3 and not transport.responses
    assert _rechecks_file(tmp_path, sid)["pending"] == {} and state["job"]["status"] == "completed"


@pytest.mark.parametrize("issue", ["name", "mistranslation", "omission", "gender"])
def test_no_edit_is_marked_confirmed_for_a_spelling_the_user_never_chose(tmp_path, issue):
    segments = [*[(f"0:{i}", "레오넬드가 말했다.", "莱昂内尔德说。") for i in range(2)],
                ("0:2", "루시안이 웃었다.", "利西安笑了。"), ("0:3", "레오넬드가 루시안을 보았다.", "他看着利西安。")]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "莱昂内尔德", "new": "莱奥内尔德", "issue": "name", "reason": "译名", "term": "레오넬드",
                  "term_to": "莱奥内尔德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "레오넬드", "term_dst": "莱奥内尔德"})
    claims = [{"segment_id": f"1/0:{i}", "old": "利西安", "new": "莱奥内尔德", "issue": issue, "reason": "统一", "term": "레오넬드",
                   "term_to": "莱奥内尔德"} for i in (2, 3)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": claims}})
    later = [p for p in env.proposals(sid) if p["segment_id"] in {"1/0:2", "1/0:3"}]
    assert all(not p.get("basis") for p in later)
    assert {p["segment_id"]: p.get("basis") for p in env.proposals(sid) if p.get("basis")} == {
        "1/0:0": "decision", "1/0:1": "decision"}


def test_a_core_relation_alone_never_confirms_which_person_a_paragraph_means(tmp_path):
    segments = [("0:0", "레오넬드가 말했다.", "莱奥内尔德说。"), ("0:3", "레오넬드가 루시안을 보았다.", "他看着利西安。"),
                ("0:4", "레오넬드가 루시안을 불렀다.", "他叫了利西安。")]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    created = env.call("create_workspace", {"tasks": [TASK_SOURCE]})
    sid = created["session_id"]
    created["sources"][0]["core_relations"] = [{"kind": "person", "name": "레오넬드", "translation": "莱奥内尔德"}]
    env.call("set_sources", {"session_id": sid, "sources": created["sources"]})
    claims = [{"segment_id": f"1/0:{i}", "old": "利西安", "new": "莱奥内尔德", "issue": "name", "reason": "统一", "term": "레오넬드",
                   "term_to": "莱奥内尔德"} for i in (3, 4)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": claims}})
    assert not env.proposals(sid) and [q["question"] for q in _questions(env, sid)] == ["레오넬드：利西安 → 莱奥内尔德"]


def test_a_name_decision_never_resumes_a_job_whose_text_changed_outside_it(tmp_path):
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。"), ("0:3", "그녀가 왔다.", "他来了。")]
    transport = QueuedTransport(responses=[_tool_reply(("review_job", {"issues": ["name"]})), _text_reply("OK")])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    assert env.wait(env.call("send", {"session_id": sid, "message": "只查名字"})["session_id"])["job"]["status"] == "completed"
    env.router.call("proofreading.update_segment", {"task_id": TASK, "segment_id": "0:3", "dst": "她来了。"})
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    decided = env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                               "term_src": "헤이드", "term_dst": "哈罗德"})
    state = env.wait(sid)
    # The queue waits for the user to settle the version change; the finished job is not turned into a pause.
    assert any("确认版本变化后处理" in note for note in decided["warnings"])
    assert state["job"]["status"] == "completed" and len(transport.captured) == 2
    assert list(_rechecks_file(tmp_path, sid)["pending"]) == ["1/0:2"]


def test_a_global_name_the_cards_own_work_overrides_is_refused_before_anything_changes(tmp_path):
    segments = [(f"0:{i}", f"레오넬드가 {i}번 말했다.", f"利昂第{i}次说。" if i < 2 else f"莱昂内尔德第{i}次说。") for i in range(4)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]

    def propose(ids, old, new):
        edits = [{"segment_id": f"1/0:{i}", "old": old, "new": new, "issue": "name", "reason": "译名", "term": "레오넬드", "term_to": new}
                 for i in ids]
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})

    propose((0, 1), "利昂", "莱昂内尔德")
    propose((2, 3), "莱昂内尔德", "莱奥内尔德")
    first = next(q for q in _questions(env, sid) if q.get("hold") and q["hold"][3] == "利昂")
    env.call("resolve_uncertainty", {"session_id": sid, "id": first["id"], "action": "decide_term",
                                     "term_src": "레오넬드", "term_dst": "莱昂内尔德"})
    second = next(q for q in _questions(env, sid) if q["status"] == "open")
    before = (env.proposals(sid), _questions(env, sid))
    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {"session_id": sid, "id": second["id"], "action": "decide_term",
                                         "term_src": "레오넬드", "term_dst": "莱奥内尔德", "scope": "global"})
    assert (env.proposals(sid), _questions(env, sid)) == before


def test_accepting_an_assistant_edit_does_not_hold_back_a_later_recheck(tmp_path):
    segments = [("0:0", "헤이드가 말했다.", "海德说。"), ("0:1", "헤이드가 웃었다.", "海德笑了。"),
                ("0:2", "헤이드와 헤이드가 왔다.", "海德和他来了。"), ("0:3", "그녀가 왔다.", "他来了。")]
    fix = {"id": "1/0:3", "old": "他", "new": "她", "issue": "gender", "reason": "原文为그녀"}
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"issues": ["name", "gender"]})),
        _text_reply(json.dumps(fix, ensure_ascii=False) + '\n{"done": true, "unfinished": []}'), _text_reply('{"done": true, "unfinished": []}')])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    env.wait(env.call("send", {"session_id": sid, "message": "查名字和性别"})["session_id"])
    [gender] = env.proposals(sid)
    env.call("resolve", {"session_id": sid, "action": "accept", "ids": [gender["id"]]})
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    decided = env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                               "term_src": "헤이드", "term_dst": "哈罗德"})
    state = env.wait(sid)
    assert decided["warnings"][-1].endswith("已加入专项回查。")
    assert len(transport.captured) == 3 and not transport.responses and state["job"]["status"] == "completed"
    assert _rechecks_file(tmp_path, sid)["pending"] == {}


@pytest.mark.parametrize("same_person", [False, True])
def test_the_user_decides_whether_a_cards_old_spelling_means_this_person_everywhere(tmp_path, same_person):
    segments = [*[(f"0:{i}", "헤이드가 말했다.", "海德说。") for i in range(4)],
                ("0:4", "헤이드가 카일을 봤다.", "他看着海德。"), ("0:5", "카일이 왔다.", "海德来了。")]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]

    def propose(ids):
        edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                      "term_to": "哈罗德"} for i in ids]
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})

    propose((0, 1))
    [card] = _questions(env, sid)
    assert card["olds"] == ["海德"]
    decided = env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                               "term_src": "헤이드", "term_dst": "哈罗德", "same_person": same_person})
    [decision] = decided["term_decisions"]
    assert decision["former"] == [] and decision["aliases"] == (["海德"] if same_person else [])
    # The program never rewrites another paragraph on the user's word alone: 0:4's 海德 may be 카일.
    assert {p["segment_id"] for p in env.proposals(sid)} == {"1/0:0", "1/0:1"}
    propose((2, 3))
    open_cards = [q for q in _questions(env, sid) if q["status"] == "open"]
    assert bool(open_cards) is not same_person
    later = {p["segment_id"]: p.get("basis") for p in env.proposals(sid) if p["segment_id"] in {"1/0:2", "1/0:3"}}
    assert later == ({"1/0:2": "decision", "1/0:3": "decision"} if same_person else {})


@pytest.mark.parametrize("payload", [{"scope": "global"}, {"term_src": "헤이"}])
def test_vouching_for_an_old_spelling_is_refused_outside_the_cards_own_word_and_work(tmp_path, payload):
    segments = [(f"0:{i}", "헤이드가 말했다.", "海德说。") for i in range(2)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "海德", "new": "哈罗德", "issue": "name", "reason": "译名", "term": "헤이드",
                  "term_to": "哈罗德"} for i in range(2)]
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})
    [card] = _questions(env, sid)
    before = (env.proposals(sid), _questions(env, sid))
    with pytest.raises(BridgeError):
        env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term", "term_src": "헤이드",
                                         "term_dst": "哈罗德", "same_person": True, **payload})
    assert (env.proposals(sid), _questions(env, sid)) == before


def test_a_core_relation_never_outranks_the_users_name_decision(tmp_path):
    segments = [(f"0:{i}", f"레오넬드가 {i}번 말했다.", f"利昂第{i}次说。" if i < 2 else f"莱昂内尔德第{i}次说。") for i in range(7)]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    created = env.call("create_workspace", {"tasks": [TASK_SOURCE]})
    sid = created["session_id"]

    def propose(ids, old, new):
        edits = [{"segment_id": f"1/0:{i}", "old": old, "new": new, "issue": "name", "reason": "译名", "term": "레오넬드", "term_to": new}
                 for i in ids]
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": edits}})

    propose((0, 1), "利昂", "莱昂内尔德")
    propose((2, 3), "莱昂内尔德", "莱奥内尔德")
    first = next(q for q in _questions(env, sid) if q.get("hold") and q["hold"][3] == "利昂")
    env.call("resolve_uncertainty", {"session_id": sid, "id": first["id"], "action": "decide_term",
                                     "term_src": "레오넬드", "term_dst": "莱昂内尔德"})
    second = next(q for q in _questions(env, sid) if q["status"] == "open")
    env.call("resolve_uncertainty", {"session_id": sid, "id": second["id"], "action": "decide_term",
                                     "term_src": "레오넬드", "term_dst": "莱奥内尔德"})
    created["sources"][0]["core_relations"] = [{"kind": "person", "name": "레오넬드", "translation": "雷欧"}]
    env.call("set_sources", {"session_id": sid, "sources": created["sources"]})
    propose((4, 5, 6), "莱昂内尔德", "雷欧")
    later = [p for p in env.proposals(sid) if p["segment_id"] in {"1/0:4", "1/0:5", "1/0:6"}]
    assert later and all(p.get("basis") != "core" and "雷欧" not in p["suggested_dst"] for p in later)
    accepted = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [p["id"] for p in later]})
    # The disagreement stays visible for the user to settle; nothing is written behind their decision.
    assert sorted(accepted["skipped"]) == sorted(p["id"] for p in later)
    assert all(p["status"] == "pending" and p.get("core_conflict") == "雷欧" for p in env.proposals(sid) if p["id"] in accepted["skipped"])


def test_only_a_confirmed_name_reaches_later_requests_never_one_a_chapter_merely_suggested(tmp_path):
    segments = [(f"0:{i}", f"헤이드가 {i}번 말했다.", f"海德第{i}次说。") for i in range(3)]
    rename = json.dumps({"ids": ["1/0:0", "1/0:1"], "issue": "name", "old": "海德", "new": "哈罗德", "term": "헤이드",
                             "term_to": "哈罗德", "reason": "译名"}, ensure_ascii=False)
    transport = QueuedTransport(responses=[
        _tool_reply(("review_job", {"issues": ["name"]})), _text_reply(rename + '\n{"done": true, "unfinished": []}'),
        _tool_reply(("review_job", {"issues": ["gender"]})), _text_reply("OK"),
        _tool_reply(("review_job", {"issues": ["pronoun"]})), _text_reply("OK"), _text_reply("OK"),
    ])
    env = _env(tmp_path, transport, segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]

    def review_requests():
        return [json.dumps(r["payload"], ensure_ascii=False) for r in transport.captured if not r["payload"].get("tools")]

    env.wait(env.call("send", {"session_id": sid, "message": "查名字"})["session_id"])
    [card] = [q for q in _questions(env, sid) if q["status"] == "open"]
    env.wait(env.call("send", {"session_id": sid, "message": "再查性别"})["session_id"])
    # The unconfirmed spelling is known to the program for grouping, but no later request is told it.
    assert len(review_requests()) == 2 and "哈罗德" not in review_requests()[1]
    env.call("resolve_uncertainty", {"session_id": sid, "id": card["id"], "action": "decide_term",
                                     "term_src": "헤이드", "term_dst": "哈罗德"})
    env.wait(sid)
    env.wait(env.call("send", {"session_id": sid, "message": "再查代词"})["session_id"])
    assert "헤이드 → 哈罗德" in review_requests()[-1]


@pytest.mark.parametrize("groups", [((0, 1, 2),), ((2, 0, 1),), ((2,), (0,), (1,)), ((0, 1), (2,))])
def test_spelling_checks_do_not_depend_on_batch_order(tmp_path, groups):
    segments = [("0:0", "레오넬드가 말했다.", "莱昂内尔德说。"), ("0:1", "레오넬드가 왔다.", "莱昂内尔德来了。"),
                ("0:2", "그가 웃었다.", "他笑了。")]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edits = [{"segment_id": f"1/0:{i}", "old": "莱昂内尔德", "new": "莱奥内尔德", "issue": "name",
              "reason": "译名", "term": "레오넬드", "term_to": "莱奥内尔德"} for i in range(2)]
    edits.append({"segment_id": "1/0:2", "old": "他", "new": "莱奥内尔德", "issue": "pronoun", "reason": "指代"})
    for group in groups:
        env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edits[i] for i in group]}})
    assert not env.proposals(sid)
    assert sorted(q["segment_id"] for q in _questions(env, sid)) == ["1/0:0", "1/0:2"]


def test_legacy_unconfirmed_pronoun_cannot_enter_accept_all(tmp_path):
    segments = [("0:0", "레오넬드가 말했다.", "莱昂内尔德说。"), ("0:1", "그가 웃었다.", "他笑了。")]
    env = _env(tmp_path, QueuedTransport(responses=[]), segments)
    sid = env.call("create_workspace", {"tasks": [TASK_SOURCE]})["session_id"]
    edit = {"segment_id": "1/0:0", "old": "莱昂内尔德", "new": "莱奥内尔德", "issue": "name",
            "reason": "译名", "term": "레오넬드", "term_to": "莱奥内尔德"}
    env.call("call_tool", {"session_id": sid, "name": "propose_edits", "arguments": {"edits": [edit]}})
    path = next(tmp_path.rglob("proposals.json"))
    data = json.loads(path.read_text())
    legacy = {**data["items"][0], "id": "early", "segment_id": "1/0:1", "target_segment_id": "1/0:1",
              "issue": "pronoun", "term": "", "term_to": "", "original_dst": "他笑了。", "suggested_dst": "莱奥内尔德笑了。"}
    data["items"].append(legacy)
    path.write_text(json.dumps(data))
    result = env.call("resolve", {"session_id": sid, "action": "accept", "ids": ["early"]})
    assert result["skipped"] == ["early"] and result["warnings"]
    assert all(p["status"] == "pending" for p in env.proposals(sid))


def test_manual_graph_respects_the_models_context_scope(tmp_path):
    path = tmp_path / "book.txt"
    path.write_text("Rin met Jo.\nRin is Jo's sister.\n")
    pair = {"kind": "person", "name": "Rin", "translation": "琳", "related": "Jo"}
    facts = [
        {**pair, "relation": "同行", "quote": "Rin met Jo.", "scope": "scene"},
        {**pair, "relation": "姐姐", "quote": "Rin is Jo's sister.", "scope": "book"},
    ]
    env = _env(tmp_path, QueuedTransport([_text_reply(json.dumps(facts))]))
    [source] = env.call("resolve_sources", {"paths": [str(path)]})["sources"]
    result = env.call("draft_relations", {"source": {**source, "role": "source_ref"}})
    assert [row["relation"] for row in result["rows"]] == ["姐姐"]


def test_translation_only_review_uses_context_and_keeps_only_reusable_relationships(tmp_path):
    path = tmp_path / "单译本.txt"
    path.write_text("叶宁是林悦的姐姐。\n林悦说：“我姐姐叶宁到家了。”\n林悦接过电话，哥哥叶宁在另一头说话。\n")
    facts = [{"scope": scope, "cast": [sid, "林悦", "林悦", relation, "叶宁", quote]}
             for scope, sid, relation, quote in [
                 ("scene", "1/0:2", "接电话的人", "林悦接过电话，哥哥叶宁在另一头说话。"),
                 ("book", "1/0:0", "妹妹", "叶宁是林悦的姐姐。")]]
    edit = {"id": "1/0:2", "issue": "gender", "who": "叶宁", "old": "哥哥", "new": "姐姐",
            "reason": "林悦前面亲口说我姐姐叶宁到家了"}
    transport = QueuedTransport([_text_reply("\n".join([json.dumps(edit), *map(json.dumps, facts),
                                                      '{"done":true,"unfinished":[]}']))])
    env = _env(tmp_path, transport)
    sources = env.call("resolve_sources", {"paths": [str(path)]})["sources"]
    sid = env.send_with("核对称呼", mode="proofread", sources=sources)
    state = env.wait(sid)
    assert state["job"]["status"] == "completed" and len(transport.captured) == 1
    assert "只有译文" in str(transport.captured[0]["payload"])
    [fact] = state["sources"][0]["relation_drafts"]
    assert fact["basis"] == "dst" and fact["relation"] == "妹妹"
    [card] = env.proposals(sid)
    assert "姐姐叶宁" in card["suggested_dst"]
    assert "哥哥叶宁" in path.read_text()
