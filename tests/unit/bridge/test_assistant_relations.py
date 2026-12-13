"""Replay assistant decisions through the bridge without contacting a provider."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import _env, _text_reply, _tool_reply
from transoria.domain import Language
from transoria.llm.client import ChatResponse
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.usage import TokenUsage
from transoria.workflows.translation.review import ReviewItem
from transoria.workflows.translation.review_batch import review_positions
from transoria.workflows.assistant.renames import describe_renames, name_renames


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
    target.write_text("小舟向她挥手。\n")
    edits = [dict(segment_id="1/0:0", old="小舟", new="小周", issue="name", reason="同名"),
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
    assert target.read_text() == "小周向他挥手。\n"
    assert not resolve("undo", pending)["skipped"]
    assert target.read_text() == "小舟向她挥手。\n"
    resolve("reject", pending)
    propose([edits[0], {**edits[0], "new": "小州"}, {**edits[0], "new": "小洲"}])
    alternatives = env.proposals(sid)
    assert len(alternatives) == 2 and all(item["alternative"] for item in alternatives)
    assert len(resolve("accept", alternatives)["skipped"]) == 2
    assert target.read_text() == "小舟向她挥手。\n"
    first, other = env.proposals(sid)
    picked = env.call("resolve", {"session_id": sid, "action": "accept", "ids": [first["id"]],
                                  "dst": first["suggested_dst"], "expected_dst": first["original_dst"]})
    assert not picked["skipped"]
    remaining = next(item for item in picked["proposals"] if item["id"] == other["id"])
    assert remaining["conflict_dst"] == first["suggested_dst"] and not remaining.get("alternative")


@pytest.mark.parametrize("reverse", [True, False])
def test_accepted_name_beats_pending_regardless_of_order(reverse):
    row = dict(kind="text", work="甲", term="서준", term_to="徐俊", status="accepted")
    entries = [row, dict(row, status="pending", term_to="徐军"), dict(row, work="乙", term_to="徐君")]
    known = name_renames(reversed(entries) if reverse else entries)
    assert describe_renames(known, "甲") == ["서준 → 徐俊"]
    assert describe_renames(known, "乙") == ["서준 → 徐君"]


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


def test_core_name_overrides_pending_hint_for_this_target(tmp_path):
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
    assert "未确认关系线索" in str(transport.captured[-1]["payload"]["messages"])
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
