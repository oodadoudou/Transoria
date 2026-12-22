from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.bridge.test_bridge_handlers_comic import (  # noqa: F401 - fixtures
    Job,
    _regions,
    _settled,
    _started,
    _texts,
    comic,
    router,
)
from transoria.bridge.comic_service import Run
from transoria.bridge.errors import BridgeError
from transoria.bridge.router import BridgeRouter
from transoria.workflows.comic.project import ComicProject


class Painter(Job):
    """Paints one picture after the other, each only when it is allowed to."""

    def __init__(self) -> None:
        super().__init__()
        self.may = threading.Semaphore(0)
        self.painted: list[str] = []
        self.at_the_end = lambda: None

    def __call__(self, project: ComicProject, run: Run, should_stop, report, enter) -> bool:
        if run.again != "patch":
            return super().__call__(project, run, should_stop, report, enter)
        self.asked.append(run)
        assert run.waiting is not None
        while run.waiting:
            if should_stop():
                return False
            page, region_id = run.waiting.popleft()
            basis = project.region(page, region_id).basis("patch")
            project.start_painting(page, region_id, basis)
            while not self.may.acquire(timeout=0.01):
                if should_stop():
                    return False
            if self.error:
                raise self.error
            Image.new("RGB", (120, 40)).save(project.directory / "assets" / f"{region_id}.png")
            project.save_result(page, region_id, "patch", f"{region_id}.png", basis)
            self.painted.append(region_id)
        self.at_the_end()
        return True


@pytest.fixture
def job() -> Painter:
    return Painter()


def _redo(router: BridgeRouter, task_id: str, *ids: str, result: str = "patch") -> dict:
    return dict(router.dispatch("comic.redo", {"task_id": task_id, "regions": _regions(*ids), "result": result}))


def _until(is_so) -> None:
    deadline = time.monotonic() + 5
    while not is_so():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_pictures_asked_for_while_painting_join_the_run_once(router: BridgeRouter, comic: Path, job: Painter) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    _redo(router, task_id, "r0")
    _until(lambda: _texts(router, task_id)["r0"]["painting"])
    before = router.dispatch("comic.snapshot", {"task_id": task_id})["revision"]

    now = _redo(router, task_id, "r0", "r1")
    assert (now["run"], now["status"], now["revision"] != before) == ("part", "running", True)
    texts = _texts(router, task_id)
    assert [(texts[name]["painting"], texts[name]["queued"]) for name in ("r0", "r1")] == [(True, False), (False, True)]
    assert not any("erased" in issue or "painted" in issue for issue in texts["r1"]["issues"])
    _redo(router, task_id, "r1")

    job.may.release(9)
    assert _settled(router, task_id)["status"] == "completed"
    assert (job.painted, len([run for run in job.asked if run.again])) == (["r0", "r1"], 1)
    assert not any(text["queued"] or text["painting"] for text in _texts(router, task_id).values())


def test_what_is_asked_for_during_a_whole_run_comes_after_it(router: BridgeRouter, comic: Path, job: Painter) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    job.may.release(9)
    job.hold.clear()
    router.dispatch("comic.start", {"task_id": task_id})
    _redo(router, task_id, "r0", result="translation")
    _redo(router, task_id, "r0", result="translation")
    _redo(router, task_id, "r1")
    assert job.painted == []
    job.hold.set()
    assert _settled(router, task_id)["status"] == "completed"
    assert job.painted == ["r1"]
    assert sorted(run.again for run in job.asked[1:]) == ["", "patch", "translation"]


def test_a_picture_asked_for_in_the_last_moment_is_still_painted(router: BridgeRouter, comic: Path, job: Painter) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)

    def once_more() -> None:
        job.at_the_end = lambda: None
        _redo(router, task_id, "r1")

    job.at_the_end = once_more
    job.may.release(9)
    _redo(router, task_id, "r0")
    _settled(router, task_id)
    assert job.painted == ["r0", "r1"]


def test_a_stop_forgets_what_was_waiting(router: BridgeRouter, comic: Path, job: Painter) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    _redo(router, task_id, "r0")
    _redo(router, task_id, "r1")
    router.dispatch("comic.stop", {"task_id": task_id})
    try:
        _redo(router, task_id, "r1")
    except BridgeError as error:
        assert error.code == "bridge.conflict"
    _settled(router, task_id)
    job.may.release(9)
    _redo(router, task_id, "r0")
    _settled(router, task_id)
    assert job.painted == ["r0"]


def test_a_failure_afterwards_does_not_undo_the_whole_run(router: BridgeRouter, comic: Path, job: Painter) -> None:
    job.hold.clear()
    task_id = _started(router, comic)
    job.hold.set()
    _settled(router, task_id)
    job.hold.clear()
    router.dispatch("comic.start", {"task_id": task_id})
    _redo(router, task_id, "r1")
    job.may.release(9)
    original = job.at_the_end

    def fail() -> None:
        raise RuntimeError("no money left")

    job.at_the_end = fail
    job.hold.set()
    ended = _settled(router, task_id)
    assert (ended["status"], ended["error"]) == ("completed", "no money left")
    job.at_the_end = original
    _redo(router, task_id, "r0")
    assert _settled(router, task_id)["error"] == ""


def test_a_picture_left_halfway_long_ago_can_be_asked_for(
    router: BridgeRouter, comic: Path, job: Painter, tmp_path: Path
) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    project = ComicProject.open(tmp_path / "cache" / "tasks" / task_id / "project")
    project.start_painting("1.png", "r1", project.region("1.png", "r1").basis("patch"))
    _redo(router, task_id, "r0")
    _until(lambda: _texts(router, task_id)["r0"]["painting"])
    assert not _texts(router, task_id)["r1"]["painting"]
    _redo(router, task_id, "r1")
    job.may.release(9)
    _settled(router, task_id)
    assert job.painted == ["r0", "r1"]
