"""A folder with several comics is one job: its books share names and terms and come back one by one."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter

from tests.unit.bridge.test_bridge_handlers_comic import _plan, _settled
from tests.unit.formats.test_formats_comic_epub import _book
from tests.unit.formats.test_formats_comic_pdf import Book, _stream
from tests.unit.workflows.test_workflows_comic import FakeModels, _picture
from tests.unit.workflows.test_workflows_comic_story import Models
from transoria.bridge import comic_library, comic_service
from transoria.bridge.comic_service import ComicService
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.comic import register
from transoria.bridge.router import BridgeRouter
from transoria.bridge.task_registry import TaskRegistry
from transoria.domain import Language, translated_path
from transoria.formats.comic_books import EPUB, FOLDER, free_name
from transoria.model_profiles import ModelProfileStore
from transoria.runtime.cache import TaskCache
from transoria.utils.paths import long_path
from transoria.workflows.comic.component import ComponentInstaller
from transoria.workflows.comic.pipeline import run_comic


SETTINGS = {"source_language": "en", "target_language": "zh", "layout": "paged", "right_to_left": False}
TEXTS = {100: "ONE", 110: "TWO", 120: "THREE"}
WHOLE = "q 300 0 0 400 0 0 cm /P0 Do Q"


class Job:
    """The real pipeline with models that answer from the drawing."""

    def __init__(self) -> None:
        self.models = FakeModels(TEXTS)
        self.story = Models({})
        self.entered: list[str] = []
        self.on_enter = lambda book: None

    def __call__(self, project, run, should_stop, report, enter) -> bool:
        def entered(book: str) -> None:
            enter(book)
            self.entered.append(book)
            self.on_enter(book)

        stages = replace(self.models.stages(), story_reader=self.story, term_reader=self.story)
        return asyncio.run(run_comic(project, stages, should_stop, report, run.until, run.only, run.again, entered))


@pytest.fixture
def job() -> Job:
    return Job()


@pytest.fixture
def router(tmp_path: Path, job: Job) -> BridgeRouter:
    try:
        comic_service._font()
    except BridgeError:
        pytest.skip("no font for Chinese on this machine")
    root = tmp_path / "cache"
    cache = TaskCache(root=root / "tasks")
    profiles = ModelProfileStore.from_cache_root(root)
    installer = ComponentInstaller(root / "comic_component")
    router = BridgeRouter()
    register(router, service=ComicService(cache, TaskRegistry(), profiles, lambda: None, root, installer, job))
    return router


def _page(width: int) -> Image.Image:
    return _picture((300, 400), [(60, 100, 60 + width, 140)])


def _pdf(path: Path, *widths: int) -> Path:
    book = Book()
    for width in widths:
        book = book.page(WHOLE, _stream(_page(width)))
    return book.save(path)


@pytest.fixture
def shelf(tmp_path: Path) -> Path:
    """Two PDFs, a folder with pictures, and things that are no comic."""
    folder = tmp_path / "海街"
    (folder / "番外").mkdir(parents=True)
    _pdf(folder / "第2话.pdf", 110)
    _pdf(folder / "第10话.pdf", 120, 120)
    _page(100).save(folder / "番外" / "1.png")
    (folder / "说明.txt").write_text("x", encoding="utf-8")
    return folder


def _opened(router: BridgeRouter, *paths: Path) -> dict:
    return dict(router.dispatch("comic.open", {"paths": [str(path) for path in paths]}))


def _go(router: BridgeRouter, task_id: str, **pauses: bool) -> dict:
    if router.dispatch("comic.snapshot", {"task_id": task_id})["settings"] is None:
        router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan(**pauses)})
    router.dispatch("comic.start", {"task_id": task_id})
    return _settled(router, task_id)


def _choose(router: BridgeRouter, task_id: str, *books: str) -> dict:
    return dict(router.dispatch("comic.choose_books", {"task_id": task_id, "books": list(books)}))


def _by_id(snapshot: dict) -> dict[str, dict]:
    return {book["id"]: book for book in snapshot["books"]}


def _export(router: BridgeRouter, task_id: str, *books: str, folder: Path | None = None) -> dict:
    router.dispatch("comic.export", {"task_id": task_id, "books": list(books), **({"folder": str(folder)} if folder else {})})
    return _settled(router, task_id)


def _names(folder: Path) -> list[str]:
    return sorted(path.relative_to(folder).as_posix() for path in folder.rglob("*") if path.is_file())


def test_every_book_of_a_folder_is_found_in_reading_order(router: BridgeRouter, shelf: Path) -> None:
    opened = _opened(router, shelf)
    assert (opened["title"], opened["source_kind"], opened["layout"]) == ("海街", "library", "paged")
    found = [(book["id"], book["kind"], book["pages"], book["chosen"]) for book in opened["books"]]
    assert found == [("番外", "folder", 1, True), ("第2话.pdf", "pdf", 1, True), ("第10话.pdf", "pdf", 2, True)]


def test_only_chosen_books_are_unpacked_and_paid_for(router: BridgeRouter, shelf: Path, job: Job, tmp_path: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _choose(router, task_id, "第2话.pdf")
    done = _go(router, task_id)

    assert (done["status"], done["waiting"], done["error"]) == ("completed", False, "")
    assert [page["path"] for page in done["pages"]] == ["第2话.pdf/0001/0001.jpg"]
    assert [line.text for lines, _ in job.models.batches for line in lines] == ["TWO"]
    assert len(list((tmp_path / "cache" / "tasks" / task_id / "books").iterdir())) == 1
    for result in (False, True):
        shown = router.dispatch("comic.picture", {"task_id": task_id, "path": done["pages"][0]["path"], "result": result, "width": 90})
        assert shown["data_url"].startswith("data:image/jpeg")
    books = _by_id(done)
    assert (books["第2话.pdf"]["ready"], books["第10话.pdf"]["ready"]) == (True, False)


def test_books_chosen_later_join_without_doing_the_others_again(router: BridgeRouter, shelf: Path, job: Job) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _choose(router, task_id, "第10话.pdf")
    _go(router, task_id)
    scenes, detected = len(job.story.scenes), job.models.detected
    more = _choose(router, task_id, "第10话.pdf", "番外")
    assert (more["status"], more["waiting"]) == ("completed", True)

    done = _go(router, task_id)
    assert (done["status"], done["waiting"]) == ("completed", False)
    assert len(job.story.scenes) == scenes + 1 and job.models.detected == detected + 1
    assert [line.text for lines, _ in job.models.batches for line in lines] == ["THREE", "THREE", "ONE"]

    fewer = _choose(router, task_id, "番外")
    assert {page["book"] for page in fewer["pages"]} == {"番外"} and not fewer["waiting"]
    back = _choose(router, task_id, "第10话.pdf", "番外")
    assert _by_id(back)["第10话.pdf"]["ready"] and not back["waiting"]


def test_a_later_book_waits_after_the_terms_like_the_first(router: BridgeRouter, shelf: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _choose(router, task_id, "番外")
    assert _go(router, task_id, terms=True)["paused_at"] == "terms"
    assert _go(router, task_id, terms=True)["status"] == "completed"
    assert _choose(router, task_id, "番外", "第2话.pdf")["paused_at"] == ""
    assert _go(router, task_id, terms=True)["paused_at"] == "terms"


def test_a_book_is_finished_before_the_next_and_can_be_taken_out_at_once(
    router: BridgeRouter, shelf: Path, job: Job, tmp_path: Path
) -> None:
    second, go_on = threading.Event(), threading.Event()

    def on_enter(book: str) -> None:
        if len(job.entered) == 2:
            second.set()
            go_on.wait(10)

    job.on_enter = on_enter
    task_id = _opened(router, shelf)["task_id"]
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan()})
    router.dispatch("comic.start", {"task_id": task_id})
    assert second.wait(10)

    now = router.dispatch("comic.snapshot", {"task_id": task_id})
    assert (now["status"], now["progress"]["book"]) == ("running", "第2话.pdf")
    assert [book["ready"] for book in now["books"]] == [True, False, False]
    router.dispatch("comic.export", {"task_id": task_id, "books": ["番外"]})
    deadline = time.monotonic() + 10
    while (now := router.dispatch("comic.snapshot", {"task_id": task_id}))["exporting"] and time.monotonic() < deadline:
        time.sleep(0.01)
    assert _names(tmp_path / "海街[zh]") == ["番外[zh]/1.png"]
    assert now["status"] == "running"
    go_on.set()
    assert _settled(router, task_id)["status"] == "completed"
    assert job.entered == ["番外", "第2话.pdf", "第10话.pdf"]


def test_books_come_back_one_by_one_in_the_format_they_had(router: BridgeRouter, shelf: Path, tmp_path: Path) -> None:
    _book(shelf / "小说.epub")
    before = {path: path.read_bytes() for path in shelf.rglob("*") if path.is_file()}
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    done = _export(router, task_id, "第2话.pdf", "小说.epub")
    target = tmp_path / "海街[zh]"
    assert (done["exported"], done["export_error"]) == (str(target), "")
    assert _names(target) == ["小说[zh].epub", "第2话[zh].pdf"]
    assert len(PdfReader(target / "第2话[zh].pdf").pages) == 1
    assert zipfile.is_zipfile(target / "小说[zh].epub")

    first = (target / "第2话[zh].pdf").read_bytes()
    assert first != before[shelf / "第2话.pdf"]
    _export(router, task_id, "番外", "第2话.pdf")
    assert _names(target) == ["小说[zh].epub", "番外[zh]/1.png", "第2话[zh] 2.pdf", "第2话[zh].pdf"]
    assert (target / "第2话[zh].pdf").read_bytes() == first
    assert {path: path.read_bytes() for path in shelf.rglob("*") if path.is_file()} == before


def test_a_book_that_cannot_be_opened_does_not_stop_the_others(router: BridgeRouter, shelf: Path, job: Job) -> None:
    writer = PdfWriter()
    writer.add_blank_page(300, 400)
    writer.write(shelf / "0 文字.pdf")
    writer.encrypt("secret")
    writer.write(shelf / "1 加密.pdf")
    (shelf / "3 坏的.epub").write_bytes(b"no zip")
    opened = _by_id(_opened(router, shelf))
    assert (opened["1 加密.pdf"]["error"], opened["1 加密.pdf"]["chosen"]) == ("protected", False)
    assert opened["3 坏的.epub"]["error"] and not opened["3 坏的.epub"]["chosen"]

    task_id = _opened(router, shelf)["task_id"]
    done = _go(router, task_id)
    assert (done["status"], done["waiting"]) == ("completed", False)
    assert _by_id(done)["0 文字.pdf"]["error"] == "no_pages"
    assert _by_id(done)["第2话.pdf"]["ready"]


def test_a_book_that_changed_or_is_gone_is_left_out_until_it_is_back(router: BridgeRouter, shelf: Path, tmp_path: Path, job: Job) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    os.rename(shelf / "番外", tmp_path / "番外")
    os.rename(shelf / "第2话.pdf", tmp_path / "第2话.pdf")
    _choose(router, task_id, "番外", "第2话.pdf", "第10话.pdf")
    books = _by_id(router.dispatch("comic.snapshot", {"task_id": task_id}))
    assert books["番外"]["error"] and not books["第10话.pdf"]["error"]

    done = _by_id(_export(router, task_id, "第2话.pdf", "第10话.pdf"))
    assert done["第2话.pdf"]["error"] and done["第10话.pdf"]["exported"] and not done["第2话.pdf"]["exported"]

    os.rename(tmp_path / "番外", shelf / "番外")
    asked = len(job.models.batches)
    assert _by_id(_go(router, task_id))["番外"]["ready"]
    assert len(job.models.batches) == asked


def test_texts_and_kept_originals_are_those_of_one_book(router: BridgeRouter, shelf: Path, job: Job) -> None:
    job.models.answers = lambda line: None if line.text == "TWO" else f"译{line.text}"
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)

    def texts(book: str) -> list[dict]:
        return router.dispatch("comic.texts", {"task_id": task_id, "book": book})["items"]

    assert [item["source_text"] for item in texts("第10话.pdf")] == ["THREE", "THREE"]
    assert len(router.dispatch("comic.texts", {"task_id": task_id})["items"]) == 4
    assert texts("第2话.pdf")[0]["issues"]
    router.dispatch("comic.keep_originals", {"task_id": task_id, "book": "第10话.pdf"})
    assert not texts("第2话.pdf")[0]["keep_original"]
    router.dispatch("comic.keep_originals", {"task_id": task_id, "book": "第2话.pdf"})
    assert texts("第2话.pdf")[0]["keep_original"]


def test_one_book_in_a_folder_is_that_book(router: BridgeRouter, tmp_path: Path) -> None:
    folder = tmp_path / "下载"
    folder.mkdir()
    _pdf(folder / "短篇.pdf", 100)
    opened = _opened(router, folder)
    assert (opened["title"], opened["source_kind"], opened["books"]) == ("短篇", "pdf", [])


def test_several_dropped_files_are_one_job_and_go_back_beside_them(router: BridgeRouter, shelf: Path) -> None:
    opened = _opened(router, shelf / "第2话.pdf", shelf / "番外")
    assert [book["id"] for book in opened["books"]] == ["番外", "第2话.pdf"]
    _go(router, opened["task_id"])
    done = _export(router, opened["task_id"], "番外", "第2话.pdf")
    assert Path(done["exported"]) == shelf.resolve() / "第2话[zh]"
    assert _names(Path(done["exported"])) == ["番外[zh]/1.png", "第2话[zh].pdf"]


@pytest.mark.parametrize("names", [["a.png"], ["a.png", "b.png"]])
def test_loose_pictures_come_back_as_pictures(router: BridgeRouter, tmp_path: Path, names: list[str]) -> None:
    for name in (*names, "别的.png"):
        _page(100).save(tmp_path / name)
    opened = _opened(router, *(tmp_path / name for name in names))
    assert ([page["path"] for page in opened["pages"]], opened["title"]) == (names, "a")
    _go(router, opened["task_id"])
    router.dispatch("comic.export", {"task_id": opened["task_id"]})
    done = _settled(router, opened["task_id"])
    exported = Path(done["exported"])
    assert exported.name == ("a[zh].png" if len(names) == 1 else "a[zh]"), done["export_error"]
    if len(names) == 1:
        assert Image.open(exported).size == (300, 400)
    else:
        assert _names(exported) == names


FAR = [("d" * 120, "n" * 100), ("d" * 120 + "/" + "e" * 120, "n")]


def _far_file(tmp_path: Path, folder: str, name: str) -> Path:
    path = tmp_path / folder / name
    assert len(str(path)) > 260
    long_path(path.parent, always=True).mkdir(parents=True, exist_ok=True)
    on_disk = long_path(path, always=True)
    if path.suffix == ".pdf":
        _pdf(on_disk, 100)
    elif path.suffix == ".epub":
        _book(on_disk)
    else:
        _page(100).save(on_disk)
    return path


@pytest.mark.parametrize("ending", [".pdf", ".epub", ".png"])
@pytest.mark.parametrize(("folder", "name"), FAR)
def test_a_file_far_down_is_opened_and_goes_back_beside_it(
    router: BridgeRouter, tmp_path: Path, folder: str, name: str, ending: str
) -> None:
    source = _far_file(tmp_path, folder, name + ending)
    before = long_path(source).read_bytes()
    task_id = _opened(router, source)["task_id"]
    assert _go(router, task_id)["status"] == "completed"
    done = _export(router, task_id)
    target = source.with_name(f"{name}[zh]{ending}")
    assert (done["export_error"], done["exported"]) == ("", str(target))
    assert long_path(source).read_bytes() == before
    assert sorted(os.listdir(long_path(source.parent, always=True))) == sorted([source.name, target.name])


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are a Windows thing")
@pytest.mark.parametrize("ending", [".pdf", ".epub", ".png", ""])
def test_a_short_way_to_a_place_far_down_works_too(router: BridgeRouter, tmp_path: Path, ending: str) -> None:
    import _winapi

    deep = tmp_path / ("d" * (225 - len(str(tmp_path))))
    source = _far_file(tmp_path, f"{deep.name}/{'k' * 60}", f"1{ending or '.png'}")
    _winapi.CreateJunction(str(deep), str(tmp_path / "j"))
    near = tmp_path / "j" / source.parent.name
    opened = _opened(router, near / source.name if ending else near)
    assert _go(router, opened["task_id"])["status"] == "completed"
    done = _export(router, opened["task_id"])
    target = source.with_name(f"1[zh]{ending}") if ending else source.parent.with_name(f"{source.parent.name}[zh]")
    assert (done["export_error"], done["source"], done["exported"]) == ("", str(source if ending else source.parent), str(target))
    assert long_path(target).exists()
    assert router.dispatch("comic.made_from", {"paths": [str(target)]})["job"]["task_id"] == opened["task_id"]


@pytest.mark.parametrize(("folder", "name"), FAR[1:])
def test_an_export_that_cannot_be_written_names_the_usual_path(
    router: BridgeRouter, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, folder: str, name: str
) -> None:
    def fail(source: Path, target: Path, new: object) -> None:
        raise PermissionError(13, "Permission denied", str(target))

    monkeypatch.setattr("transoria.formats.comic_epub._write_copy", fail)
    monkeypatch.setattr("transoria.formats.comic_pdf._write_copy", fail)
    for ending in (".epub", ".pdf"):
        task_id = _opened(router, _far_file(tmp_path, folder, name + ending))["task_id"]
        _go(router, task_id)
        error = _export(router, task_id)["export_error"]
        assert "Permission denied" in error and "\\\\?\\" not in error


@pytest.mark.parametrize(("folder", "name"), FAR)
def test_books_far_down_are_one_job_and_go_back_beside_them(
    router: BridgeRouter, tmp_path: Path, folder: str, name: str
) -> None:
    files = [_far_file(tmp_path, folder, name + ending) for ending in (".pdf", ".epub", ".png")]
    opened = _opened(router, *files)
    assert [book["error"] for book in opened["books"]] == ["", "", ""]
    assert _go(router, opened["task_id"])["status"] == "completed"
    for _ in range(2):
        done = _export(router, opened["task_id"], *_by_id(opened))
        assert (done["export_error"], [book["error"] for book in done["books"]]) == ("", ["", "", ""])
        assert Path(done["exported"]).parent == files[0].parent
    assert len(os.listdir(long_path(Path(done["exported"]), always=True))) == 6
    assert len(os.listdir(long_path(files[0].parent, always=True))) == 4


def test_a_folder_far_down_is_opened_and_goes_back_beside_it(router: BridgeRouter, tmp_path: Path) -> None:
    source = _far_file(tmp_path, "d" * 120 + "/" + "e" * 120, "1.png").parent
    task_id = _opened(router, source)["task_id"]
    assert _go(router, task_id)["status"] == "completed"
    done = _export(router, task_id)
    assert (done["export_error"], done["exported"]) == ("", str(source.with_name(f"{source.name}[zh]")))
    assert os.listdir(long_path(Path(done["exported"]), always=True)) == ["1.png"]


def test_pictures_dropped_with_a_book_are_a_book_too(router: BridgeRouter, shelf: Path) -> None:
    _page(100).save(shelf / "封面.png")
    opened = _opened(router, shelf / "封面.png", shelf / "第2话.pdf")
    assert [(book["title"], book["pages"]) for book in opened["books"]] == [("第2话.pdf", 1), ("封面", 1)]
    done = _go(router, opened["task_id"])
    assert all(book["ready"] for book in done["books"])
    exported = _export(router, opened["task_id"], *(book["id"] for book in done["books"]))
    assert _names(Path(exported["exported"])) == ["封面[zh]/封面.png", "第2话[zh].pdf"]


def test_an_export_never_lands_where_it_would_be_opened_as_a_source(router: BridgeRouter, shelf: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    for folder in (shelf, shelf / "番外"):
        with pytest.raises(BridgeError) as refused:
            router.dispatch("comic.export", {"task_id": task_id, "folder": str(folder)})
        assert refused.value.code == "comic.inside_source"


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows has the prefix")
def test_a_job_that_was_saved_with_a_long_path_prefix_keeps_its_source_apart(
    router: BridgeRouter, shelf: Path, tmp_path: Path
) -> None:
    opened = _opened(router, shelf)
    _go(router, opened["task_id"])
    record = tmp_path / "cache" / "tasks" / opened["task_id"] / "task.json"
    saved = json.loads(record.read_text(encoding="utf-8"))
    saved["metadata"]["source"] = str(long_path(shelf, always=True))
    record.write_text(json.dumps(saved), encoding="utf-8")
    with pytest.raises(BridgeError) as refused:
        _export(router, opened["task_id"], *_by_id(opened), folder=shelf / "番外")
    assert refused.value.code == "comic.inside_source"


def test_nothing_can_be_started_without_a_book(router: BridgeRouter, shelf: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _choose(router, task_id)
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    with pytest.raises(BridgeError):
        router.dispatch("comic.start", {"task_id": task_id})
    with pytest.raises(BridgeError):
        _choose(router, task_id, "别的.pdf")


def test_the_list_says_how_many_books_are_ready(router: BridgeRouter, shelf: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _choose(router, task_id, "番外")
    _go(router, task_id)
    _choose(router, task_id, "番外", "第2话.pdf")
    (listed,) = router.dispatch("comic.list", {})["jobs"]
    assert (listed["books"], listed["ready"]) == (2, 1)


def test_deleting_leaves_nothing_behind(router: BridgeRouter, shelf: Path, tmp_path: Path) -> None:
    before = _names(shelf)
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    _export(router, task_id, "番外")
    router.dispatch("comic.delete", {"task_id": task_id})
    assert list((tmp_path / "cache" / "tasks").iterdir()) == []
    assert _names(shelf) == before and (tmp_path / "海街[zh]").is_dir()


def test_what_an_interrupted_opening_left_is_cleared(router: BridgeRouter, tmp_path: Path) -> None:
    tasks = tmp_path / "cache" / "tasks"
    for name in ("comic-20260101000000-aaaaaa", "comic-20260101000000-bbbbbb", "translation-1"):
        (tasks / name / "pages").mkdir(parents=True)
    os.utime(tasks / "comic-20260101000000-aaaaaa", (0, 0))
    os.utime(tasks / "translation-1", (0, 0))
    router.dispatch("comic.list", {})
    assert sorted(path.name for path in tasks.iterdir()) == ["comic-20260101000000-bbbbbb", "translation-1"]


def test_a_refused_opening_leaves_nothing_behind(router: BridgeRouter, tmp_path: Path) -> None:
    (tmp_path / "空").mkdir()
    (tmp_path / "坏.pdf").write_bytes(b"%PDF-1.4 broken")
    for name in ("空", "坏.pdf"):
        with pytest.raises(BridgeError):
            _opened(router, tmp_path / name)
    tasks = tmp_path / "cache" / "tasks"
    assert not tasks.exists() or list(tasks.iterdir()) == []


def test_pictures_that_newer_ones_replaced_are_deleted(router: BridgeRouter, shelf: Path, tmp_path: Path) -> None:
    task_id = _opened(router, shelf / "番外")["task_id"]
    _go(router, task_id)
    assets = tmp_path / "cache" / "tasks" / task_id / "project" / "assets"
    (first,) = assets.iterdir()
    region = {key: router.dispatch("comic.texts", {"task_id": task_id})["items"][0][key] for key in ("canvas_id", "region_id")}
    box = router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"][0]["box"]
    moved = [box[0] - 5, box[1], box[2], box[3]]
    router.dispatch("comic.move_box", {"task_id": task_id, "region": region, "path": "1.png", "box": moved})
    _go(router, task_id)
    (second,) = assets.iterdir()
    assert second.name != first.name


def test_stopping_while_books_are_opened_and_going_on(
    router: BridgeRouter, shelf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opening, go_on = threading.Event(), threading.Event()
    real = comic_library.look_into

    def slow(*args: object) -> object:
        opening.set()
        go_on.wait(10)
        return real(*args)

    monkeypatch.setattr(comic_library, "look_into", slow)
    task_id = _opened(router, shelf)["task_id"]
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan()})
    router.dispatch("comic.start", {"task_id": task_id})
    assert opening.wait(10)
    router.dispatch("comic.stop", {"task_id": task_id})
    go_on.set()
    stopped = _settled(router, task_id)
    assert (stopped["status"], stopped["waiting"], stopped["error"]) == ("stopped", True, "")
    done = _go(router, task_id)
    assert (done["status"], [book["ready"] for book in done["books"]]) == ("completed", [True] * 3)


def test_what_an_interrupted_export_left_is_cleared_by_the_next(router: BridgeRouter, shelf: Path, tmp_path: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    target = Path(_export(router, task_id, "番外")["exported"])
    for folder in (tmp_path, target):
        for name, is_old in ((".cmx-0123abcd", True), (".cmx-4567abcd", False), (".cmx-notes-of-mine", True)):
            (folder / name).mkdir()
            if is_old:
                os.utime(folder / name, (0, 0))
    _export(router, task_id, "第2话.pdf")
    for folder in (tmp_path, target):
        assert sorted(path.name for path in folder.glob(".cmx-*")) == [".cmx-4567abcd", ".cmx-notes-of-mine"]


def test_a_deep_export_that_was_interrupted_is_cleared_too(tmp_path: Path) -> None:
    parent = tmp_path / ("p" * (199 - len(str(tmp_path))))
    left = parent / ".cmx-01234567"
    inside = long_path(left / ("x" * 60), always=True)
    inside.mkdir(parents=True)
    (inside / "1.png").write_bytes(b"x")
    os.utime(left, (0, 0))
    comic_library.drop_abandoned_exports(parent)
    assert not left.exists()


def test_a_job_that_is_being_exported_cannot_be_deleted(
    router: BridgeRouter, shelf: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    go_on = threading.Event()
    real = comic_service.export_one
    monkeypatch.setattr(comic_service, "export_one", lambda *args: (go_on.wait(10), real(*args))[1])
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    router.dispatch("comic.export", {"task_id": task_id, "books": ["番外"]})
    for method in ("comic.delete", "comic.export"):
        with pytest.raises(BridgeError) as refused:
            router.dispatch(method, {"task_id": task_id})
        assert refused.value.code == "bridge.conflict"
    go_on.set()
    assert _by_id(_settled(router, task_id))["番外"]["exported"]
    router.dispatch("comic.delete", {"task_id": task_id})


def test_exports_lying_beside_the_originals_are_not_picked_again(router: BridgeRouter, shelf: Path) -> None:
    task_id = _opened(router, shelf)["task_id"]
    _go(router, task_id)
    out = shelf.parent / "书架"
    out.mkdir()
    done = _export(router, task_id, "第2话.pdf", "番外", folder=out)
    exported = Path(done["exported"])
    _page(100).save(out / "新的.png")
    (out / "新的").mkdir()
    (out / "新的.png").rename(out / "新的" / "1.png")

    again = _opened(router, out)
    assert [book["id"] for book in again["books"] if book["chosen"]] == ["新的"]
    assert len(again["books"]) == 3

    for path in (exported, Path(_by_id(done)["第2话.pdf"]["exported"])):
        assert router.dispatch("comic.made_from", {"paths": [str(path)]})["job"]["task_id"] == task_id
    # Whoever opens the export itself wants all of it.
    assert all(book["chosen"] for book in _opened(router, exported)["books"])


@pytest.mark.parametrize(("target", "tag"), [("zh", "zh"), ("zh-Hant", "zh-H"), ("en", "en")])
def test_an_export_can_be_told_from_a_translated_novel(tmp_path: Path, target: str, tag: str) -> None:
    language = Language(target)
    comic = comic_library.export_tag(language)
    assert free_name(tmp_path, "Vol.1 海街.epub", comic, EPUB).name == f"Vol.1 海街[{tag}].epub"
    assert free_name(tmp_path, "Vol.1 海街", comic, FOLDER).name == f"Vol.1 海街[{tag}]"
    assert translated_path(Path("/out"), Path("Vol.1 海街.epub"), language).name == f"Vol.1 海街-{tag}.epub"
