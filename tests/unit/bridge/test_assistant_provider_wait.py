"""A dropped connection is retried, and a silent provider is visible. Synthetic text only."""

import time

import httpx
import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import TASK_SOURCE, _env, _text_reply
from transoria.workflows.assistant.discussion import RequestSlots


class Dropping(QueuedTransport):
    def __init__(self, error, times):
        super().__init__([_text_reply("OK") for _ in range(10)])
        self.error, self.times = error, times

    async def execute(self, *args, **kwargs):
        if self.times:
            self.times -= 1
            raise self.error
        return await super().execute(*args, **kwargs)


@pytest.mark.parametrize("error", [httpx.ReadError(""), httpx.RemoteProtocolError("peer closed"), httpx.ReadTimeout("")])
def test_a_dropped_connection_is_retried_without_leaving_a_gap(tmp_path, error):
    env = _env(tmp_path, Dropping(error, 2), [(f"0:{i}", "봄이 왔다.", "春天来了。") for i in range(4)])
    sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
    job = env.wait(sid)["job"]
    assert job["status"] == "completed" and job["coverage"]["reviewed_total"] == 4


def test_silence_counts_from_the_last_reply_and_ends_with_the_last_request(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    slots = RequestSlots()
    assert slots.silence() == 0
    slots.active, slots.quiet_since = 2, 100.0
    clock[0] = 290.0
    assert slots.silence() == 190
    slots.active = 0
    assert slots.silence() == 0


def test_a_waiting_review_reports_how_long_the_provider_has_been_silent(tmp_path):
    import asyncio
    import threading

    sent, release = threading.Event(), threading.Event()

    class Held(QueuedTransport):
        async def execute(self, *args, **kwargs):
            sent.set()
            await asyncio.to_thread(release.wait, 6)
            return await super().execute(*args, **kwargs)

    env = _env(tmp_path, Held([_text_reply("OK") for _ in range(4)]), [("0:0", "봄이 왔다.", "春天来了。")])
    sid = env.call("send", {"message": "校对全书", "mode": "proofread", "sources": [TASK_SOURCE]})["session_id"]
    try:
        assert sent.wait(5)
        time.sleep(1.1)
        assert env.call("poll", {"session_id": sid})["doing"]["silent_seconds"] >= 1
    finally:
        release.set()
    assert "silent_seconds" not in env.wait(sid)["doing"]


def test_live_requests_count_physical_attempts_and_ignore_side_conversations(tmp_path, monkeypatch):
    from transoria.bridge.handlers.assistant_log import SessionLog
    from transoria.bridge.handlers.assistant_store import LiveRequests, Session

    clock = [100.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    session = Session("abc", tmp_path, "test", "", "")
    log = SessionLog(session, "review", "r", stage="sample")
    side = SessionLog(session, "discussion")

    def send(key, target=log):
        target.append_request_event("abc", {"status": "running", "phase": "sent", "request_id": key})

    send("first")
    send("first")
    send("other", side)
    clock[0] += 5
    send("second")
    log.append_request_event("abc", {"status": "failed", "request_id": "first"})
    log.append_request_event("abc", {"status": "running", "phase": "first_token", "request_id": "second"})
    clock[0] += 9
    assert session.live_requests.snapshot()["requests"] == {
        "sent": 2, "completed": 0, "active": 1, "failed": 1, "cancelled": 0, "oldest_seconds": 9, "stages": ["sample"],
    }
    log.append_request_event("abc", {"status": "cancelled", "request_id": "second"})
    assert session.live_requests.snapshot()["requests"]["cancelled"] == 1
    assert session.live_requests.snapshot()["requests"]["active"] == 0
    session.live_requests = LiveRequests()
    send("late")
    assert session.live_requests.snapshot() == {}
