"""Actual requests, provider blocks and local checks must remain distinguishable per session."""

import json
from pathlib import Path

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_assistant_book_evidence import _review
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)
from transoria.llm.client import TransportResult

FILTERED = TransportResult(200, {"choices": [{"message": {"content": ""}, "finish_reason": "content_filter"}]})


def test_log_inspects_splits_without_attributing_parent_to_every_passage(tmp_path):
    segments = [("0:0", "첫 문장.", "第一句。"), ("0:1", "두 번째.", "第二句。")]
    transport = QueuedTransport([FILTERED, FILTERED, _text_reply("OK")])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    query = {"session_id": sid}
    log = env.call("request_log", query)
    assert log["counts"] == {"all": 3, "blocked": 2, "checks": 0, "failed": 2}
    rows = env.call("request_log", {**query, "filter": "blocked"})["rows"]
    batch = next(r for r in rows if r["block"] == "batch")
    single = next(r for r in rows if r["block"] == "single")
    assert len(batch["details"]) == 2 and single["parent"] == batch["review"]
    assert single["details"] == [{"segment_id": "1/0:0", "src": "첫 문장.", "dst": "第一句。"}]
    assert single["http_status"] == 200 and single["model_id"]
    assert len(transport.captured) == 3
    folder = tmp_path / "cache" / "assistant" / sid
    for name in ("request-events.jsonl", "review-requests.jsonl"):
        assert "첫 문장" not in (folder / name).read_text(encoding="utf-8")
    exported = env.call("request_log", {**query, "directory": str(tmp_path)})
    data = json.loads(Path(exported["path"]).read_text(encoding="utf-8"))
    assert len(data["events"]) == 3
    assert {r["request_id"] for r in data["events"]} == {r["request_id"] for r in log["rows"]}
    assert all("details" not in r and "model_id" not in r for r in data["events"])
    assert "第一句" not in str(data) and "첫 문장" not in str(data)


def test_log_keeps_local_gate_evidence_separate_from_provider_blocks(tmp_path):
    env, sid, _ = _review(tmp_path, [("0:0", "윤하 씨가 웃었다.", "他笑了。")], [
        {"id": "1/0:0", "old": "他", "new": "3人", "reason": "称作公主", "issue": "mistranslation"}])
    log = env.call("request_log", {"session_id": sid, "filter": "checks"})
    assert log["counts"]["blocked"] == 0
    [check] = log["rows"]
    [detail] = check["details"]
    assert detail["src"] == "윤하 씨가 웃었다." and detail["dst"] == "他笑了。"
    assert detail["suggested"] == "3人笑了。" and detail["failed"]
    assert check["status"] == "completed"
    exported = env.call("request_log", {"session_id": sid, "directory": str(tmp_path)})
    data = json.loads(Path(exported["path"]).read_text(encoding="utf-8"))
    assert data["events"][0]["checks"] == detail["failed"]
    assert "称作公主" not in str(data) and "他笑了" not in str(data)


def test_session_log_private_and_isolated_across_chats_and_broken_lines(tmp_path):
    transport = QueuedTransport([_text_reply("private reply"), TransportResult(400, {"error": {"message": "secret"}})])
    env = _env(tmp_path, transport)
    first, second = env.send("private prompt"), env.send("another question")
    path = tmp_path / "cache" / "assistant" / first / "request-events.jsonl"
    assert "private" not in path.read_text(encoding="utf-8")
    with path.open("ab") as stream:
        stream.write(b'{"truncated":')
    [ok] = env.call("request_log", {"session_id": first})["rows"]
    assert ok["kind"] == "chat" and ok["input_tokens"] == 50
    [bad] = env.call("request_log", {"session_id": second})["rows"]
    assert bad["http_status"] == 400 and "secret" not in str(bad)
    assert ok["request_id"] != bad["request_id"]


def test_history_reads_legacy_receipts_without_guessing_blocked_paragraph(tmp_path):
    env = _env(tmp_path, QueuedTransport([_text_reply("ok")]))
    sid = env.send("test")
    path = tmp_path / "cache" / "assistant" / sid / "review-requests.jsonl"
    with path.open("w", encoding="utf-8") as file:
        for i in range(110):
            for row in ({"event": "sent", "targets": ["1/0:0"]}, {"event": "failed", "code": "llm.content_filter"}):
                print(json.dumps({"id": str(i), **row}), file=file)
    page = env.call("request_log", {"session_id": sid, "filter": "blocked", "offset": 100})
    assert len(page["rows"]) == 10 and page["counts"]["blocked"] == 110
    assert all(r["block"] == "request" and "details" not in r for r in page["rows"])


def test_all_provider_attempts_logged_even_if_retry_succeeds(tmp_path):
    from transoria.model_profiles import ModelProfileStore

    transport = QueuedTransport([TransportResult(429, {"message": "secret"}), _text_reply("OK")])
    env = _env(tmp_path, transport, [("0:0", "두 번째.", "第二句。")])
    profiles = ModelProfileStore.from_cache_root(tmp_path / "cache")
    profiles.set_api_keys("agent", ("secret-a", "secret-b"))
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE], backoff_base=0)
    rows = env.call("request_log", {"session_id": sid})["rows"]
    assert len(rows) == len(transport.captured) == 2
    assert {r["http_status"] for r in rows} == {200, 429}
    assert len({r["review"] for r in rows}) == 1
    assert not any("reviewed" in r for r in rows if r["http_status"] == 429)
    assert "secret" not in str(rows)


def test_discussion_request_does_not_log_messages(tmp_path):
    from tests.unit.bridge.test_assistant_discussion import ask, setup_card

    env, card = setup_card(tmp_path, QueuedTransport([_text_reply("private reply")]))
    ask(env, card, message="private topic")
    [row] = env.call("request_log", {"session_id": card["session_id"]})["rows"]
    assert row["kind"] == "discussion" and row["status"] == "completed"
    assert "private" not in str(row)


def test_local_format_recovery_preserves_findings_and_only_resends_the_gap(tmp_path):
    segments = [("0:0", "문을 닫았다.", "打开了门。"), ("0:1", "비가 온다.", "下雪了。"),
                ("0:2", "밤이다.", "夜晚。")]
    first = {"id": "1/0:0", "old": "打开", "new": "关上", "issue": "mistranslation", "reason": "动作相反"}
    missing = {"old": "下雪", "new": "下雨", "issue": "mistranslation", "reason": "天气"}
    done = '{"done":true,"unfinished":[]}'
    transport = QueuedTransport([
        _text_reply(json.dumps(first) + json.dumps(missing) + done),
        _text_reply(json.dumps({**missing, "id": "1/0:1"}) + done),
    ])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("深度校对", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 3
    assert {x["suggested_dst"] for x in env.proposals(sid)} == {"关上了门。", "下雨了。"}
    log = [json.loads(line) for line in next(tmp_path.rglob("review-requests.jsonl")).read_text().splitlines()]
    sent, partial, retry, complete = log
    assert partial["reviewed"] == ["1/0:0", "1/0:2"]
    assert retry["reason"] == "format" and retry["parent"] == sent["id"]
    assert retry["targets"] == complete["reviewed"] == ["1/0:1"]
    assert job["tokens_used"] == partial["total_tokens"] + complete["total_tokens"]
