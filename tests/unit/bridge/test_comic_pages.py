"""Pages a person wants left as they are."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.unit.bridge.test_bridge_handlers_comic import _plan, _settled
from tests.unit.bridge.test_comic_library import (  # noqa: F401 - fixtures
    SETTINGS,
    Job,
    _by_id,
    _export,
    _go,
    _opened,
    _page,
    job,
    router,
    shelf,
)
from tests.unit.workflows.test_workflows_comic import _picture
from transoria.bridge.errors import BridgeError
from transoria.bridge.router import BridgeRouter

WIDTHS = {"1.png": 100, "2.png": 110, "3.png": 120}


@pytest.fixture
def comic(tmp_path: Path) -> Path:
    folder = tmp_path / "comic"
    folder.mkdir()
    for name, width in WIDTHS.items():
        _page(width).save(folder / name)
    return folder


def _skip(router: BridgeRouter, task_id: str, state: str, *paths: str) -> dict:
    return dict(router.dispatch("comic.skip_pages", {"task_id": task_id, "paths": list(paths), "state": state}))


def _states(snapshot: dict) -> dict[str, str]:
    return {page["path"]: page["state"] for page in snapshot["pages"]}


def _translated(job: Job) -> list[str]:
    return [line.text for lines, _ in job.models.batches for line in lines]


def _shape(layout: str) -> dict:
    return {**SETTINGS, "layout": layout}


@pytest.mark.parametrize("layout", ["paged", "strip"])
@pytest.mark.parametrize("state", ["off", "removed"])
def test_a_page_left_out_costs_nothing_and_comes_out_as_it_was(
    router: BridgeRouter, job: Job, comic: Path, layout: str, state: str
) -> None:
    task_id = _opened(router, comic)["task_id"]
    assert _states(_skip(router, task_id, state, "1.png")) == {"1.png": state, "2.png": "on", "3.png": "on"}
    router.dispatch("comic.configure", {"task_id": task_id, "settings": _shape(layout)})
    done = _go(router, task_id)

    assert (done["status"], done["waiting"], _states(done)["1.png"]) == ("completed", False, state)
    assert _translated(job) == ["TWO", "THREE"] and job.models.recognized == 2
    texts = router.dispatch("comic.texts", {"task_id": task_id})["items"]
    assert [text["page"] for text in texts] == ["2.png", "3.png"]
    assert router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"] == []
    out = Path(_export(router, task_id)["exported"])
    assert sorted(path.name for path in out.iterdir()) == sorted(WIDTHS)
    assert (out / "1.png").read_bytes() == (comic / "1.png").read_bytes()
    assert (out / "2.png").read_bytes() != (comic / "2.png").read_bytes()


@pytest.mark.parametrize("layout", ["paged", "strip"])
def test_a_page_that_comes_back_is_done_without_doing_the_others_again(
    router: BridgeRouter, job: Job, comic: Path, layout: str
) -> None:
    task_id = _opened(router, comic)["task_id"]
    _skip(router, task_id, "off", "1.png")
    router.dispatch("comic.configure", {"task_id": task_id, "settings": _shape(layout)})
    done = _go(router, task_id)
    detected = job.models.detected

    back = _skip(router, task_id, "on", "1.png")
    assert back["waiting"] and back["revision"] != done["revision"]
    assert _go(router, task_id)["waiting"] is False
    assert _translated(job) == ["TWO", "THREE", "ONE"] and job.models.detected == detected

    # Taken out again and back once more: everything is still there.
    away = _skip(router, task_id, "removed", "1.png")
    assert (away["waiting"], away["counts"]["texts"]) == (False, 2)
    again = _skip(router, task_id, "on", "1.png")
    assert (again["waiting"], again["counts"]["texts"], again["counts"]["translated"]) == (False, 3, 3)
    assert len(_translated(job)) == 3


def test_a_page_that_comes_back_waits_where_the_plan_says(router: BridgeRouter, comic: Path) -> None:
    task_id = _opened(router, comic)["task_id"]
    _skip(router, task_id, "off", "1.png")
    assert _go(router, task_id, terms=True)["paused_at"] == "terms"
    assert _go(router, task_id, terms=True)["status"] == "completed"
    _skip(router, task_id, "on", "1.png")
    assert _go(router, task_id, terms=True)["paused_at"] == "terms"


def test_a_text_across_the_cut_never_draws_on_the_page_left_out(
    router: BridgeRouter, job: Job, tmp_path: Path
) -> None:
    folder = tmp_path / "strip"
    folder.mkdir()
    # One block of ink that starts on the first page and ends a little into the second.
    _picture((300, 400), [(60, 350, 160, 400)]).save(folder / "1.png")
    _picture((300, 400), [(60, 0, 160, 10), (60, 200, 170, 240)]).save(folder / "2.png")
    task_id = _opened(router, folder)["task_id"]
    router.dispatch("comic.configure", {"task_id": task_id, "settings": _shape("strip")})
    _skip(router, task_id, "off", "2.png")
    _go(router, task_id)
    texts = router.dispatch("comic.texts", {"task_id": task_id})["items"]
    assert [text["page"] for text in texts] == ["1.png"]
    out = Path(_export(router, task_id)["exported"])
    assert (out / "2.png").read_bytes() == (folder / "2.png").read_bytes()
    assert (out / "1.png").read_bytes() != (folder / "1.png").read_bytes()


def test_the_pages_of_a_book_can_be_seen_before_it_is_worked_on(router: BridgeRouter, job: Job, shelf: Path) -> None:
    opened = _opened(router, shelf)
    task_id, book = opened["task_id"], "第10话.pdf"
    ask = {"task_id": task_id, "book": book}
    first, second = (page["path"] for page in router.dispatch("comic.book_pages", ask)["pages"])
    picture = router.dispatch("comic.picture", {"task_id": task_id, "path": first, "result": False, "width": 90})
    assert picture["data_url"].startswith("data:image/jpeg")
    left = _skip(router, task_id, "removed", first)
    assert left["pages"] == [] and _by_id(left)[book]["pages"] == 1
    assert [page["state"] for page in router.dispatch("comic.book_pages", ask)["pages"]] == ["removed", "on"]

    done = _go(router, task_id)
    assert (done["status"], _states(done)[first], _states(done)[second]) == ("completed", "removed", "on")
    assert _translated(job) == ["ONE", "TWO", "THREE"]


def test_what_cannot_be_left_out_is_refused(router: BridgeRouter, job: Job, comic: Path) -> None:
    task_id = _opened(router, comic)["task_id"]
    for paths, state in ((["9.png"], "off"), ([], "off"), (["1.png"], "gone"), (["../1.png"], "off")):
        with pytest.raises(BridgeError):
            router.dispatch("comic.skip_pages", {"task_id": task_id, "paths": paths, "state": state})
    with pytest.raises(BridgeError):
        router.dispatch("comic.book_pages", {"task_id": task_id, "book": "x"})
    assert set(_states(router.dispatch("comic.snapshot", {"task_id": task_id})).values()) == {"on"}


def test_nothing_is_left_out_while_it_runs(router: BridgeRouter, job: Job, comic: Path) -> None:
    task_id = _opened(router, comic)["task_id"]
    refused: list[str] = []

    def on_enter(book: str) -> None:
        with pytest.raises(BridgeError) as error:
            _skip(router, task_id, "off", "1.png")
        refused.append(error.value.code)

    job.on_enter = on_enter
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan()})
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["error"] == "" and refused
