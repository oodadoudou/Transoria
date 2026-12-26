from __future__ import annotations

from pathlib import Path


from transoria.bridge.router import build_default_router
from transoria.runtime.cache import TaskCache


def _start(tmp_path: Path, content: bytes | None):
    book = tmp_path / "a.txt"
    book.write_bytes(content or "첫 문장".encode())
    router = build_default_router(cache_root=tmp_path / "cache")
    options = {"source_path": str(book), "output_dir": str(tmp_path / "out"), "title": "t", "toc_entries": []}
    return router, router.call("txt_to_epub.start_task", {"request_id": "r", "options": options})["task_id"]


def test_a_run_that_ends_while_it_is_being_read_keeps_its_result(tmp_path, monkeypatch):
    """The status was read as running, the runner finished, and the poll then wrote 'stopped' over it."""

    load = TaskCache.load
    stale: dict[str, object] = {}

    def remember(cache, task_id):
        snapshot = load(cache, task_id)
        if snapshot.record.status.value in ("pending", "running"):
            stale.setdefault(task_id, snapshot)
        return stale.pop("next", None) or snapshot

    monkeypatch.setattr(TaskCache, "load", remember)
    router, task_id = _start(tmp_path, None)
    for _ in range(2000):
        status = router.call("txt_to_epub.read_snapshot", {"task_id": task_id})["snapshot"]["header"]["status"]
        if status == "completed":
            break
    assert status == "completed"
    assert task_id in stale
    stale["next"] = stale[task_id]

    for _ in range(2):
        snapshot = router.call("txt_to_epub.read_snapshot", {"task_id": task_id})["snapshot"]
        assert snapshot["header"]["status"] == "completed"
