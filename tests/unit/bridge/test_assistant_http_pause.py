"""Count provider failures across the whole run, preserving good receipts."""

import asyncio
import json

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)
from transoria.llm.client import TransportResult


def _error(status):
    return TransportResult(status, {"error": {"message": "provider details"}})


@pytest.mark.parametrize("mode", ["sample", "proofread"])
def test_http_errors_pause_on_21_and_resume_only_gaps(tmp_path, monkeypatch, mode):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)
    # Separate chapters so some bad units have already failed before the limit is reached.
    segments = [(f"{i}:{i}", "비가 온다.", f"下雨了。{i}") for i in range(32)]
    responses = [_text_reply("OK"), *[_error(400) for _ in range(20)], _text_reply("OK"), _error(429)]
    transport = QueuedTransport([*responses, *[_text_reply("OK") for _ in range(40)]])
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("抽检比例：100%\n抽检" if mode == "sample" else "深度校对",
                        mode=mode, sources=[TASK_SOURCE], backoff_base=0)
    paused = env.wait(sid)["job"]
    assert paused["status"] == "paused" and paused["pause_reason"] == "provider_errors"
    assert "400" in paused["recovery_hint"] and "429" in paused["recovery_hint"]
    assert "provider details" not in paused["recovery_hint"]
    assert len(transport.captured) == 23 and paused["coverage"]["reviewed_total"] == 2
    assert paused["counts"]["failed"] == 0
    env.call("job_action", {"session_id": sid, "action": "resume", "backoff_base": 0})
    finished = env.wait(sid)["job"]
    assert finished["id"] == paused["id"] and finished["status"] == "completed"
    assert finished["coverage"]["reviewed_total"] == 32
    log = next(tmp_path.rglob("review-requests.jsonl"))
    targets = [row["targets"] for line in log.read_text().splitlines() if (row := json.loads(line))["event"] == "sent"]
    assert len(targets) == 53
    assert targets[0] not in targets[23:] and targets[21] not in targets[23:]


def test_provider_pause_drains_concurrent_success(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 2)
    monkeypatch.setattr("transoria.workflows.assistant.job.SURVEY_MIN_SEGMENTS", 10_000)

    class LateSuccess(QueuedTransport):
        async def execute(self, *args, **kwargs):
            result = await super().execute(*args, **kwargs)
            if result.status_code == 200:
                while len(self.captured) < 22:
                    await asyncio.sleep(0.01)
            return result

    transport = LateSuccess([_text_reply("OK"), *[_error(429) for _ in range(60)]])
    segments = [(f"{i // 400}:{i}", "비가 온다.", f"下雨了。{i}") for i in range(1000)]
    env = _env(tmp_path, transport, segments)
    sid = env.send_with("深度校对", mode="proofread", sources=[TASK_SOURCE], backoff_base=0)
    paused = env.wait(sid)["job"]
    assert paused["pause_reason"] == "provider_errors" and len(transport.captured) == 22
    assert paused["coverage"]["reviewed_total"] == 20


def test_key_rotation_counts_physical_responses_and_cannot_bypass_pause(tmp_path):
    from transoria.model_profiles import ModelProfileStore

    transport = QueuedTransport([*[_error(429) for _ in range(21)], _text_reply("OK")])
    env = _env(tmp_path, transport)
    profiles = ModelProfileStore.from_cache_root(tmp_path / "cache")
    profiles.set_api_keys("agent", tuple(f"test-{n}" for n in range(22)))
    sid = env.send_with("深度校对", mode="proofread", sources=[TASK_SOURCE], backoff_base=0)
    paused = env.wait(sid)["job"]
    assert paused["pause_reason"] == "provider_errors"
    assert len(transport.captured) == 21
    env.call("job_action", {"session_id": sid, "action": "resume"})
    assert env.wait(sid)["job"]["status"] == "completed"
    assert len(transport.captured) == 22
