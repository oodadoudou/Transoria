"""Assistant checkpoint writes must tolerate a short-lived Windows file handle."""

import json
import os
import sys
import threading
from pathlib import Path

import pytest

from tests.helpers.transport import QueuedTransport
from tests.unit.bridge.test_assistant_sampling import _requests
from tests.unit.bridge.test_bridge_handlers_assistant import (
    TASK_SOURCE,
    _env,
    _text_reply,
)
from transoria.bridge.handlers.assistant_store import _read_json, _write_json
from transoria.workflows.assistant.recheck import Rechecks


@pytest.mark.parametrize("filename", ["job.json", "proposals.json", "rechecks.json"])
def test_locked_destination_retries_only_replace(tmp_path, monkeypatch, filename):
    path = tmp_path / filename
    path.write_text('{"old": true}')
    legacy = path.with_suffix(".tmp")
    legacy.write_text("untouched")
    replace = os.replace
    attempts = []

    def intermittent(src, dst):
        attempts.append(src)
        assert dst == path and _read_json(path) == {"old": True}
        assert _read_json(src) == {"new": True}
        if len(attempts) <= 3:
            error = PermissionError("locked")
            error.winerror = (5, 32, 33)[len(attempts) - 1]
            raise error
        replace(src, dst)

    monkeypatch.setattr(os, "replace", intermittent)
    if filename == "rechecks.json":
        Rechecks(path, threading.Lock())._save({"new": True})
    else:
        _write_json(path, {"new": True})
    assert len(attempts) == 4 and len(set(attempts)) == 1
    assert _read_json(path) == {"new": True}
    assert legacy.read_text() == "untouched"
    assert not attempts[0].exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows delete sharing")
def test_real_windows_reader_blocks_first_rename(tmp_path, monkeypatch):
    path = tmp_path / "job.json"
    _write_json(path, {"reviewed": 5})
    replace = os.replace
    failures = []
    with path.open("rb") as reader:
        def replace_and_release(src, dst):
            try:
                replace(src, dst)
            except PermissionError as exc:
                failures.append(exc.winerror)
                reader.close()
                raise

        monkeypatch.setattr(os, "replace", replace_and_release)
        _write_json(path, {"reviewed": 6})
    assert len(failures) == 1 and failures[0] in {5, 32, 33}
    assert _read_json(path) == {"reviewed": 6}


def test_read_lock_is_not_an_empty_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / "job.json"
    _write_json(path, {"reviewed": 7})
    read = Path.read_text
    failures = [True]

    def locked(self, *args, **kwargs):
        if self == path and failures:
            failures.pop()
            raise PermissionError("busy")
        return read(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", locked)
    assert _read_json(path) == {"reviewed": 7}
    failures.extend([True] * 30)
    with pytest.raises(OSError):
        _read_json(path)
    assert failures


def test_checkpoint_denied_stops_worker_then_resumes_without_rebilling(tmp_path, monkeypatch):
    monkeypatch.setattr("transoria.bridge.handlers.assistant.effective_concurrency_limit", lambda _: 1)
    env = _env(tmp_path, QueuedTransport([_text_reply("OK") for _ in range(40)]),
               [(f"0:{i}", "조용하다.", "很安静。") for i in range(80)])
    replace = os.replace
    blocked = []

    def locked(src, dst):
        if Path(dst).name == "job.json" and _read_json(src)["coverage"]["reviewed_by_check"]:
            blocked.append((src, dst.read_bytes()))
            raise PermissionError("busy")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", locked)
        sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
        paused = env.wait(sid)
        assert paused["job"]["status"] == "paused"
        assert paused["job"]["pause_reason"] == "checkpoint_write"
        [failure] = env.call("request_log", {"session_id": sid, "filter": "failed"})["rows"]
        assert failure["kind"] == "storage"
        assert not paused["doing"] and not paused["activity"]
        assert 1 < len(blocked) < 12
        assert not list(tmp_path.rglob("*.tmp"))
        path = next(tmp_path.rglob("job.json"))
        assert path.read_bytes() == blocked[0][1]
        assert len(_requests(tmp_path)) == 1
    env.call("job_action", {"session_id": sid, "job_id": paused["job"]["id"], "action": "resume"})
    assert env.wait(sid)["job"]["status"] == "completed"
    assert json.loads(path.read_text(encoding="utf-8"))["status"] == "completed"
    targets = [target for row in _requests(tmp_path) for target in row["targets"]]
    assert len(targets) == len(set(targets)) == 80


def test_last_checkpoint_failure_can_be_saved_without_repeating_the_review(tmp_path, monkeypatch):
    transport = QueuedTransport([_text_reply("OK")])
    env = _env(tmp_path, transport, [("0:0", "첫 문장.", "第一句。")])
    replace = os.replace

    def locked(src, dst):
        if Path(dst).name == "job.json" and _read_json(src)["status"] == "completed":
            raise PermissionError("locked")
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", locked)
        patch.setattr("transoria.workflows.assistant.storage._LOCK_DELAYS", ())
        sid = env.send_with("校对全书", mode="proofread", sources=[TASK_SOURCE])
        checkpoint = env.wait(sid)["job"]
        assert checkpoint["pause_reason"] == "checkpoint_write" and checkpoint["counts"]["pending"] == 0
    env.call("job_action", {"session_id": sid, "action": "resume"})
    assert env.wait(sid)["job"]["status"] == "completed"
    assert len(transport.captured) == 1
