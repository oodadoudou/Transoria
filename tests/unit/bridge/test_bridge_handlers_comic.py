from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import pytest
from PIL import Image, ImageDraw
from pypdf import PdfReader

from tests.unit.formats.test_formats_comic_epub import _book
from tests.unit.formats.test_formats_comic_pdf import WHOLE, Book, _raw, _stream
from tests.unit.formats.test_formats_comic_pdf import _picture as _drawn
from transoria.app_paths import resource_root
from transoria.bridge import comic_service
from transoria.bridge.comic_image_model import ImageModels
from transoria.bridge.comic_service import ComicService, Plan, Run
from transoria.bridge.errors import BridgeError
from transoria.bridge.handlers.comic import register
from transoria.bridge.router import BridgeRouter, build_default_router
from transoria.bridge.task_registry import TaskRegistry
from transoria.domain import Language
from transoria.llm.config import ModelConfig, ModelPurpose, ProviderFormat
from transoria.model_profiles import ModelProfileStore
from transoria.prompts import PromptKind, PromptPreset, PromptPresetStore, usual_comic_prompt
from transoria.runtime.cache import TaskCache
from transoria.workflows.comic.component import FILES, MANIFEST, PROGRAM, Component, ComponentInstaller
from transoria.workflows.comic.project import Character, ComicProject, Region
from transoria.workflows.comic.story import scenes
from transoria.workflows.comic.terms import mentions


SETTINGS = {"source_language": "kr", "target_language": "zh", "layout": "paged", "right_to_left": False}


class Job:
    """Stands in for the models: page 1 gets one finished text and one that cannot be erased."""

    def __init__(self) -> None:
        self.hold = threading.Event()
        self.hold.set()
        self.runs = 0
        self.error: Exception | None = None
        self.asked: list[Run] = []

    def __call__(self, project, run, should_stop, report, enter) -> bool:
        self.runs += 1
        self.asked.append(run)
        report("find", 0, 1)
        while not self.hold.wait(0.01):
            if should_stop():
                return False
        if self.error:
            raise self.error
        first = project.canvases[0]
        if not project.state(first.id).detected:
            boxes = [(20, 20, 140, 60), (20, 100, 140, 140)]
            project.save_detection(first.id, [Region(f"r{i}", box, box) for i, box in enumerate(boxes)])
            project.save_scene("s", "开场", [Character("c1", "주윤", "主角")], ["주윤"], {(first.id, "r0"): "c1"}, {})
            project.save_names({"주윤": "朱尹"}, mentions)
        for number in range(2):
            region = project.region(first.id, f"r{number}")
            if not region.is_current("source_text"):
                project.save_result(first.id, region.id, "source_text", "주윤아", region.basis("source_text"))
            region = project.region(first.id, region.id)
            if not region.is_current("translation"):
                names = project.story().names
                project.save_translation(first.id, region.id, "朱尹啊", region.basis("translation"), names, mentions)
        region = project.region(first.id, "r0")
        Image.new("RGB", (120, 40), "white").save(project.directory / "assets" / "p.png")
        project.save_result(first.id, "r0", "patch", "p.png", region.basis("patch"))
        basis = project.region(first.id, "r1").basis("patch")
        project.save_failure(first.id, "r1", "patch", "not a flat colour", basis)
        return True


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
    router = BridgeRouter()
    service = ComicService(
        TaskCache(root=root / "tasks"),
        TaskRegistry(),
        ModelProfileStore.from_cache_root(root),
        lambda: None,
        root,
        ComponentInstaller(root / "comic_component"),
        job,
    )
    register(router, service=service)
    return router


@pytest.fixture
def comic(tmp_path: Path) -> Path:
    folder = tmp_path / "我的漫画"
    folder.mkdir()
    for name in ("1.png", "2.png"):
        page = Image.new("RGB", (300, 400), "white")
        ImageDraw.Draw(page).rectangle((30, 30, 120, 50), fill="black")
        page.save(folder / name)
    return folder


def _settled(router: BridgeRouter, task_id: str) -> dict:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        seen = router.dispatch("comic.snapshot", {"task_id": task_id})
        if seen["status"] not in ("running", "stopping") and not seen["exporting"]:
            return dict(seen)
        time.sleep(0.01)
    raise AssertionError("the job did not settle")


PRESET = {"name": "韩漫", "source_language": "kr", "target_language": "zh", "shape": "", "plan": {"stages": {}}}


def _plan(profile_id: str = "m", **pauses: bool) -> dict:
    return {"profile_id": profile_id, "stages": {name: {"pause": pause} for name, pause in pauses.items()}}


def _regions(*ids: str) -> list[dict[str, str]]:
    return [{"canvas_id": "1.png", "region_id": region_id} for region_id in ids]


def _started(router: BridgeRouter, path: Path, plan: dict | None = None, **settings: object) -> str:
    task_id = str(router.dispatch("comic.open", {"path": str(path)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": {**SETTINGS, **settings}})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": plan or _plan()})
    router.dispatch("comic.start", {"task_id": task_id})
    return task_id


def _picture(router: BridgeRouter, task_id: str, path: str, result: bool) -> Image.Image:
    answer = router.dispatch("comic.picture", {"task_id": task_id, "path": path, "result": result, "width": 300})
    return Image.open(io.BytesIO(base64.b64decode(str(answer["data_url"]).partition(",")[2])))


def test_a_folder_goes_from_opening_to_export(router: BridgeRouter, comic: Path) -> None:
    before = {path.name: path.read_bytes() for path in comic.iterdir()}
    opened = router.dispatch("comic.open", {"path": str(comic)})
    assert (opened["title"], opened["status"], opened["settings"], opened["layout"]) == ("我的漫画", "pending", None, "paged")
    assert [page["path"] for page in opened["pages"]] == ["1.png", "2.png"]
    task_id = _started(router, comic)

    done = _settled(router, task_id)
    assert (done["status"], done["error"], done["progress"]) == ("completed", "", None)
    assert [page["issues"] for page in done["pages"]] == [1, 0]
    assert done["people"] == [{"id": "c1", "name": "朱尹", "about": "主角"}]
    (term,) = router.dispatch("comic.terms", {"task_id": task_id})["items"]
    assert (term["src"], term["dst"], term["decided"], term["places"]) == ("주윤", "朱尹", False, _regions("r0", "r1"))

    first, second = router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"]
    assert (first["speaker"], first["translation"], first["issues"], first["box"]) == ("c1", "朱尹啊", [], (20, 20, 140, 60))
    assert second["issues"] == ["failed: not a flat colour", "not_erased"]
    item = router.dispatch("comic.texts", {"task_id": task_id})["items"][1]
    assert (item["region_id"], item["page"]) == ("r1", "1.png")

    original, result = (_picture(router, task_id, "1.png", kind) for kind in (False, True))
    assert original.size == result.size == (300, 400)
    assert original.crop((20, 20, 140, 60)).tobytes() != result.crop((20, 20, 140, 60)).tobytes()

    assert router.dispatch("comic.keep_originals", {"task_id": task_id})["pages"][0]["issues"] == 0
    router.dispatch("comic.export", {"task_id": task_id})
    done = _settled(router, task_id)
    assert (done["error"], done["status"]) == ("", "completed")
    assert done["exported"] == str(comic.resolve().parent / "我的漫画[zh]")
    exported = Path(done["exported"])
    assert (exported / "1.png").read_bytes() != before["1.png"]
    assert (exported / "2.png").read_bytes() == before["2.png"]
    assert {path.name: path.read_bytes() for path in comic.iterdir()} == before

    router.dispatch("comic.export", {"task_id": task_id})
    assert _settled(router, task_id)["exported"].endswith("我的漫画[zh] 2")


def test_a_novel_keeps_everything_but_its_pictures(router: BridgeRouter, tmp_path: Path) -> None:
    source = _book(tmp_path / "小说.epub")
    task_id = _started(router, source)
    assert _settled(router, task_id)["source_kind"] == "epub"
    router.dispatch("comic.export", {"task_id": task_id})
    done = _settled(router, task_id)
    assert done["error"] == ""
    assert Path(done["exported"]).name == "小说[zh].epub"
    with zipfile.ZipFile(source) as old, zipfile.ZipFile(done["exported"]) as new:
        assert old.namelist() == new.namelist()
        assert [name for name in old.namelist() if old.read(name) != new.read(name)] == ["OPS/img/cover.jpg"]


def test_stopping_and_going_on(router: BridgeRouter, comic: Path, job: Job) -> None:
    job.hold.clear()
    task_id = _started(router, comic)
    assert router.dispatch("comic.snapshot", {"task_id": task_id})["status"] == "running"
    for method in ("comic.start", "comic.delete"):
        with pytest.raises(BridgeError) as refused:
            router.dispatch(method, {"task_id": task_id})
        assert refused.value.code == "bridge.conflict"
    router.dispatch("comic.stop", {"task_id": task_id})
    assert _settled(router, task_id)["status"] == "stopped"

    job.hold.set()
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["status"] == "completed"
    assert job.runs == 2


def test_originals_are_only_kept_for_good_once_the_comic_is_finished(router: BridgeRouter, comic: Path, job: Job) -> None:
    job.hold.clear()
    task_id = _started(router, comic)
    with pytest.raises(BridgeError):
        router.dispatch("comic.keep_originals", {"task_id": task_id})
    router.dispatch("comic.stop", {"task_id": task_id})
    assert _settled(router, task_id)["status"] == "stopped"
    with pytest.raises(BridgeError):
        router.dispatch("comic.keep_originals", {"task_id": task_id})


def test_a_new_name_on_a_finished_comic_asks_for_another_run(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    assert _settled(router, task_id)["waiting"] is False
    entries = [{"src": "주윤", "dst": "周允"}]
    assert router.dispatch("comic.set_terms", {"task_id": task_id, "entries": entries})["waiting"] is True
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["waiting"] is False


def test_a_typed_translation_that_is_not_drawn_yet_asks_for_another_run(
    router: BridgeRouter, comic: Path, tmp_path: Path
) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    region = {"task_id": task_id, "regions": _regions("r0")}
    (assets,) = tmp_path.glob("cache/tasks/*/project/assets/p.png")
    assets.unlink()
    assert router.dispatch("comic.edit", {**region, "changes": {"translation": "嗯"}})["waiting"] is True
    assert router.dispatch("comic.edit", {**region, "changes": {"keep_original": True}})["waiting"] is False


def test_a_failure_is_shown_and_can_be_continued(router: BridgeRouter, comic: Path, job: Job) -> None:
    job.error = RuntimeError("no connection")
    task_id = _started(router, comic)
    failed = _settled(router, task_id)
    assert (failed["status"], failed["error"]) == ("failed", "no connection")
    job.error = None
    router.dispatch("comic.start", {"task_id": task_id})
    done = _settled(router, task_id)
    assert (done["status"], done["error"]) == ("completed", "")


def test_changes_by_a_person_show_at_once_and_last(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    region = {"task_id": task_id, "regions": _regions("r1")}
    router.dispatch("comic.edit", {**region, "changes": {"translation": "周润啊"}})
    router.dispatch("comic.edit", {**region, "changes": {"keep_original": True, "direction": "vertical"}})
    router.dispatch("comic.start", {"task_id": task_id})
    _settled(router, task_id)
    second = router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"][1]
    assert (second["translation"], second["keep_original"], second["issues"]) == ("周润啊", True, [])
    assert second["direction"] == "vertical"

    router.dispatch("comic.set_terms", {"task_id": task_id, "entries": [{"src": "주윤", "dst": "周允"}]})
    first = router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"][0]
    assert first["issues"] == ["outdated", "name_differs"]


@pytest.mark.parametrize(
    ("method", "extra"),
    [
        ("comic.edit", {"regions": _regions("r0"), "changes": {"patch": "../x"}}),
        ("comic.edit", {"regions": _regions("r0"), "changes": {"speaker": "c9"}}),
        ("comic.edit", {"regions": _regions("nope"), "changes": {"translation": "x"}}),
        ("comic.redo", {"regions": _regions("r0"), "result": "box"}),
        ("comic.picture", {"path": "../../etc/passwd"}),
        ("comic.page", {"path": "/etc/passwd"}),
        ("comic.export", {"folder": "relative"}),
        ("comic.edit", {"regions": _regions("r0"), "changes": {"size": 5000}}),
        ("comic.edit", {"regions": _regions("r0"), "changes": {"direction": "sideways"}}),
        ("comic.edit", {"regions": [], "changes": {"translation": "x"}}),
        ("comic.set_terms", {"entries": [{"src": " ", "dst": "x"}]}),
        ("comic.set_terms", {"entries": [{"src": "x", "dst": 5}]}),
        ("comic.add_box", {"path": "1.png", "box": [10, 10, 12, 12]}),
        ("comic.add_box", {"path": "1.png", "box": [900, 900, 950, 950]}),
        ("comic.move_box", {"path": "1.png", "region": _regions("r0")[0], "box": [0, 0, "9", 9]}),
        ("comic.plan", {"plan": {"stages": {"secret": {}}}}),
        ("comic.import_texts", {"path": "/nope.xlsx"}),
        ("comic.export_texts", {"path": "/nope/deep/a.xlsx"}),
        ("comic.configure", {"settings": {**SETTINGS, "target_language": SETTINGS["source_language"]}}),
        ("comic.save_preset", {"id": "", "preset": {**PRESET, "name": " "}}),
        ("comic.save_preset", {"id": "", "preset": {**PRESET, "source_language": "zh"}}),
        ("comic.save_preset", {"id": "", "preset": {**PRESET, "shape": "round"}}),
        ("comic.save_preset", {"id": "", "preset": {**PRESET, "plan": {"stages": {"x": {}}}}}),
        ("comic.save_preset", {"id": "gone", "preset": PRESET}),
    ],
)
def test_bad_requests_are_refused(router: BridgeRouter, comic: Path, method: str, extra: dict) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    with pytest.raises(BridgeError):
        router.dispatch(method, {"task_id": task_id, **extra})


@pytest.mark.parametrize(("size", "layout"), [((300, 460), "paged"), ((300, 540), "strip"), ((300, 900), "strip")])
def test_a_strip_cut_into_screens_is_told_from_book_pages(
    router: BridgeRouter, tmp_path: Path, size: tuple[int, int], layout: str
) -> None:
    folder = tmp_path / "comic"
    folder.mkdir()
    for name in ("1.png", "2.png", "3.png"):
        Image.new("RGB", size, "white").save(folder / name)
    assert router.dispatch("comic.open", {"path": str(folder)})["layout"] == layout


def test_nothing_is_left_behind_by_a_file_that_cannot_be_used(router: BridgeRouter, tmp_path: Path) -> None:
    empty, broken = tmp_path / "empty", tmp_path / "x.epub"
    empty.mkdir()
    broken.write_bytes(b"no")
    for path in (str(empty), str(broken), str(tmp_path / "missing"), "relative"):
        with pytest.raises(BridgeError):
            router.dispatch("comic.open", {"path": path})
    assert router.dispatch("comic.list") == {"jobs": []}
    assert not list((tmp_path / "cache" / "tasks").glob("*"))


def test_a_file_of_another_kind_is_refused_with_its_own_code(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    other = tmp_path / "notes.docx"
    other.write_bytes(b"text")
    for paths in ([str(other)], [str(comic), str(other)]):
        with pytest.raises(BridgeError) as refused:
            router.dispatch("comic.open", {"paths": paths})
        assert refused.value.code == "comic.unsupported"


def test_deleting_removes_only_the_job(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    assert [job["task_id"] for job in router.dispatch("comic.list")["jobs"]] == [task_id]
    router.dispatch("comic.delete", {"task_id": task_id})
    assert router.dispatch("comic.list") == {"jobs": []}
    assert (comic / "1.png").is_file()
    with pytest.raises(BridgeError) as gone:
        router.dispatch("comic.snapshot", {"task_id": task_id})
    assert gone.value.code == "bridge.not_found"


def test_a_job_cut_off_by_closing_the_app_can_be_continued(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    record = tmp_path / "cache" / "tasks" / task_id / "task.json"
    record.write_text(record.read_text().replace('"completed"', '"running"'))
    assert router.dispatch("comic.snapshot", {"task_id": task_id})["status"] == "stopped"


def test_a_pdf_comes_back_as_a_pdf_with_the_translation(router: BridgeRouter, tmp_path: Path) -> None:
    book = Book().page(WHOLE, _stream(_drawn())).page("0 0 50 50 re f").page(WHOLE, _stream(_drawn(mode="L")))
    source = book.save(tmp_path / "漫画.pdf")
    opened = router.dispatch("comic.open", {"path": str(source)})
    assert (opened["title"], opened["source_kind"], opened["kept_pages"]) == ("漫画", "pdf", [2])
    assert [page["path"] for page in opened["pages"]] == ["0001/0001.jpg", "0001/0003.jpg"]
    task_id = _started(router, source)
    assert _settled(router, task_id)["status"] == "completed"
    router.dispatch("comic.export", {"task_id": task_id, "folder": str(tmp_path)})
    done = _settled(router, task_id)
    assert (done["error"], done["exported"], done["kept_pages"]) == ("", str(tmp_path / "漫画[zh].pdf"), [2])
    assert len(PdfReader(done["exported"]).pages) == 3
    assert [a == b for a, b in zip(_raw(Path(done["exported"])), _raw(source), strict=True)] == [False, True]


def test_a_pdf_that_cannot_be_used_says_why_and_leaves_no_job(router: BridgeRouter, tmp_path: Path) -> None:
    Book().page("").save(tmp_path / "empty.pdf")
    locked = Book().page(WHOLE, _stream(_drawn()))
    locked.writer.encrypt("secret", algorithm="RC4-128")
    locked.save(tmp_path / "locked.pdf")
    for name, code in (("empty", "comic.no_pages"), ("locked", "comic.protected")):
        with pytest.raises(BridgeError) as error:
            router.dispatch("comic.open", {"path": str(tmp_path / f"{name}.pdf")})
        assert error.value.code == code
    assert router.dispatch("comic.list") == {"jobs": []}


def test_a_component_that_does_not_start_is_offered_for_download_again(
    tmp_path: Path, comic: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not any(font.is_file() for font in comic_service.FONTS):
        pytest.skip("no font for Chinese on this machine")
    root = tmp_path / "cache"
    store = ModelProfileStore.from_cache_root(root)
    model = store.create(ModelConfig("m", "m", ProviderFormat.OPENAI, "https://x.test", "m", ("k",)))
    router = build_default_router(cache_root=root)
    version = json.loads((resource_root() / MANIFEST).read_text())["version"]
    folder = root / "comic_component" / str(version)
    folder.mkdir(parents=True)
    (folder / PROGRAM).write_text("not a program")
    (folder / FILES).write_text(json.dumps({PROGRAM: 13}))
    assert router.dispatch("comic.environment")["component"]["state"] == "ready"

    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": {**SETTINGS, "source_language": "en"}})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan(model.id)})
    router.dispatch("comic.start", {"task_id": task_id})
    done = _settled(router, task_id)
    assert (done["status"], done["error"]) == ("failed", "component_missing")
    assert router.dispatch("comic.environment")["component"]["state"] in ("missing", "unavailable")


def test_cache_cleanup_covers_comics_and_the_real_start_checks_first(tmp_path: Path, comic: Path) -> None:
    root = tmp_path / "cache"
    store = ModelProfileStore.from_cache_root(root)
    store.create(ModelConfig("claude", "c", ProviderFormat.ANTHROPIC, "https://x.test", "m", ("k",)))
    router = build_default_router(cache_root=root)
    environment = router.dispatch("comic.environment")
    assert environment["component"]["state"] in ("missing", "unavailable")
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})

    def code(profile_id: str) -> str:
        router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan(profile_id)})
        with pytest.raises(BridgeError) as refused:
            router.dispatch("comic.start", {"task_id": task_id})
        return refused.value.code

    assert code("nobody") == "bridge.invalid_argument"
    assert code("claude") == "comic.component_missing"
    version = json.loads((resource_root() / MANIFEST).read_text())["version"]
    program = root / "comic_component" / str(version) / PROGRAM
    program.parent.mkdir(parents=True)
    program.touch()
    (program.parent / FILES).write_text(json.dumps({PROGRAM: 0}))
    if any(font.is_file() for font in comic_service.FONTS):
        assert code("claude") == "comic.model_cannot_see"
    assert json.loads((root / "tasks" / task_id / "task.json").read_text())["status"] == "pending"

    assert router.dispatch("tasks.summarize_caches")["task_count"] == 1
    router.dispatch("tasks.purge_caches", {"scope": "all"})
    assert router.dispatch("comic.list") == {"jobs": []}


def test_without_the_pdf_library_only_pdfs_stay_closed(tmp_path: Path, comic: Path) -> None:
    source = Book().page(WHOLE, _stream(_drawn())).save(tmp_path / "book.pdf")
    script = f"""
import sys
import subprocess
import sys
sys.modules["pypdf"] = None
from pathlib import Path
from transoria.bridge.errors import BridgeError
from transoria.bridge.router import build_default_router
router = build_default_router(cache_root=Path({str(tmp_path / "cache")!r}))
print(router.dispatch("comic.open", {{"path": {str(comic)!r}}})["source_kind"])
try:
    router.dispatch("comic.open", {{"path": {str(source)!r}}})
except BridgeError as error:
    print(error.code)
print(len(router.dispatch("comic.list")["jobs"]))
"""
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert done.stdout.split() == ["folder", "comic.pdf_missing", "1"], done.stderr


def _texts(router: BridgeRouter, task_id: str) -> dict[str, dict]:
    return {item["region_id"]: item for item in router.dispatch("comic.texts", {"task_id": task_id})["items"]}


def test_a_job_waits_once_where_the_person_wants_to_look(router: BridgeRouter, comic: Path, job: Job) -> None:
    task_id = _started(router, comic, _plan(read=True, terms=True))
    paused = _settled(router, task_id)
    assert (paused["status"], paused["paused_at"], job.asked[-1].until) == ("stopped", "read", "read")
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["paused_at"] == "terms"
    # What is asked for in between leaves the job where it is.
    router.dispatch("comic.redo", {"task_id": task_id, "regions": _regions("r0"), "result": "translation"})
    between = _settled(router, task_id)
    assert (between["status"], between["paused_at"]) == ("stopped", "terms")
    router.dispatch("comic.start", {"task_id": task_id})
    done = _settled(router, task_id)
    assert (done["status"], done["paused_at"], job.asked[-1].until) == ("completed", "", "")
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["status"] == "completed"


def test_unless_told_otherwise_a_job_waits_after_the_terms(router: BridgeRouter, comic: Path) -> None:
    opened = router.dispatch("comic.open", {"path": str(comic)})
    assert {name: stage["pause"] for name, stage in opened["plan"]["stages"].items()} == {
        "read": False,
        "story": False,
        "terms": True,
        "translate": False,
    }
    assert opened["plan"]["check"] is True


def test_only_the_chosen_texts_are_translated_again(router: BridgeRouter, comic: Path, job: Job) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    request = {"task_id": task_id, "regions": _regions("r1"), "result": "translation", "wish": "更撒娇一点"}
    router.dispatch("comic.redo", request)
    assert _settled(router, task_id)["status"] == "completed"
    assert (job.asked[-1].only, job.asked[-1].again) == ({("1.png", "r1")}, "translation")
    texts = _texts(router, task_id)
    assert (texts["r0"]["wish"], texts["r1"]["wish"]) == ("", "更撒娇一点")


def test_a_request_that_cannot_run_leaves_the_translation_alone(tmp_path: Path, comic: Path, router: BridgeRouter) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    real = build_default_router(cache_root=tmp_path / "cache")
    with pytest.raises(BridgeError):
        real.dispatch("comic.redo", {"task_id": task_id, "regions": _regions("r0"), "result": "translation"})
    assert _texts(router, task_id)["r0"]["issues"] == []


def test_the_table_of_texts_goes_out_and_comes_back(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    from openpyxl import load_workbook

    task_id = _started(router, comic)
    _settled(router, task_id)
    router.dispatch("comic.edit", {"task_id": task_id, "regions": _regions("r1"), "changes": {"source_text": "=1+1"}})
    table = tmp_path / "表.xlsx"
    assert router.dispatch("comic.export_texts", {"task_id": task_id, "path": str(table)})["count"] == 2
    unchanged = router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(table)})
    assert unchanged["changed"] == 0
    assert not _texts(router, task_id)["r0"]["typed"]

    book = load_workbook(table)
    assert [cell.value for cell in book.active[1]] == ["id", "page", "kind", "speaker", "src", "dst"]
    assert [cell.value for cell in book.active[3]][4] == "=1+1"
    assert book.active["E3"].data_type == "s"
    book.active["F2"], book.active["D2"], book.active["F3"] = "小朱", "店员", None
    book.active.append(["1.png/gone", "", "", "", "x", "y"])
    book.save(table)
    assert router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(table)})["changed"] == 1
    texts = _texts(router, task_id)
    people = {who["id"]: who["name"] for who in router.dispatch("comic.snapshot", {"task_id": task_id})["people"]}
    assert (texts["r0"]["translation"], people[texts["r0"]["speaker"]]) == ("小朱", "店员")
    assert texts["r0"]["history"] == ["朱尹啊"]
    assert texts["r1"]["translation"] == "朱尹啊"

    lines = tmp_path / "表.txt"
    router.dispatch("comic.export_texts", {"task_id": task_id, "path": str(lines)})
    assert lines.read_text(encoding="utf-8") == "주윤아\n=1+1\n"


def test_a_table_of_another_comic_is_refused(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    from transoria.workflows.comic.text_table import Row, write_table

    task_id = _started(router, comic)
    _settled(router, task_id)
    write_table(tmp_path / "x.xlsx", [Row("other/r0", "", "", "", "a", "b")])
    with pytest.raises(BridgeError) as refused:
        router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(tmp_path / "x.xlsx")})
    assert refused.value.code == "comic.other_table"
    # Pages and texts of two comics are often numbered alike.
    write_table(tmp_path / "z.xlsx", [Row(f"1.png/r{i}", "", "", "", "Good morning", "早上好") for i in range(2)])
    with pytest.raises(BridgeError) as refused:
        router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(tmp_path / "z.xlsx")})
    assert refused.value.code == "comic.other_table"
    # Without the originals only the translations can tell.
    write_table(tmp_path / "v.xlsx", [Row(f"1.png/r{i}", "", "", "", "", "早上好") for i in range(2)])
    with pytest.raises(BridgeError) as refused:
        router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(tmp_path / "v.xlsx")})
    assert refused.value.code == "comic.other_table"
    assert _texts(router, task_id)["r0"]["translation"] == "朱尹啊"
    (tmp_path / "y.xlsx").write_text("not a table")
    with pytest.raises(BridgeError):
        router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(tmp_path / "y.xlsx")})


def test_a_single_row_with_a_new_original_belongs_to_its_comic(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    from transoria.workflows.comic.text_table import Row, write_table

    task_id = _started(router, comic)
    _settled(router, task_id)
    write_table(tmp_path / "x.xlsx", [Row("1.png/r0", "", "", "", "전혀 다른 말", "朱尹啊")])
    router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(tmp_path / "x.xlsx")})
    assert _texts(router, task_id)["r0"]["source_text"] == "전혀 다른 말"


def test_a_table_without_the_originals_says_what_is_missing(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    from openpyxl import Workbook

    task_id = _started(router, comic)
    _settled(router, task_id)
    book = Workbook()
    for row in (["id", "dst"], ["1.png/r0", "新的"]):
        book.active.append(row)
    book.save(tmp_path / "x.xlsx")
    with pytest.raises(BridgeError) as refused:
        router.dispatch("comic.import_texts", {"task_id": task_id, "path": str(tmp_path / "x.xlsx")})
    assert refused.value.code == "comic.table_columns"
    assert _texts(router, task_id)["r0"]["translation"] == "朱尹啊"


def test_boxes_are_drawn_moved_and_deleted(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    added = router.dispatch("comic.add_box", {"task_id": task_id, "path": "1.png", "box": [20, 70, 100, 90]})
    assert (added["added"], added["waiting"]) == ({"canvas_id": "1.png", "region_id": "u0001"}, True)
    assert list(_texts(router, task_id)) == ["r0", "u0001", "r1"]

    region = added["added"]
    router.dispatch("comic.move_box", {"task_id": task_id, "path": "1.png", "region": region, "area": [20, 200, 280, 300]})
    shown = router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"][1]
    assert (shown["box"], shown["area"]) == ((20, 70, 100, 90), (20, 200, 280, 300))
    router.dispatch("comic.move_box", {"task_id": task_id, "path": "1.png", "region": region, "box": [250, 350, 900, 900]})
    shown = router.dispatch("comic.page", {"task_id": task_id, "path": "1.png"})["regions"][1]
    assert (shown["box"], shown["area"]) == ((250, 350, 300, 400), (250, 350, 300, 400))

    router.dispatch("comic.remove_boxes", {"task_id": task_id, "regions": [region]})
    assert list(_texts(router, task_id)) == ["r0", "r1"]
    router.dispatch("comic.remove_boxes", {"task_id": task_id, "regions": [region], "removed": False})
    assert list(_texts(router, task_id)) == ["r0", "u0001", "r1"]


def test_a_glossary_is_taken_over_where_the_comic_mentions_it(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    entries = [
        {"src": "주윤", "dst": "周允", "info": "人名：主角"},
        {"src": "없는말", "dst": "没有", "info": "其他"},
        {"src": "주.", "dst": "x", "regex": True},
    ]
    assert router.dispatch("comic.adopt_terms", {"task_id": task_id, "entries": entries})["used"] == 1
    (term,) = router.dispatch("comic.terms", {"task_id": task_id})["items"]
    assert (term["dst"], term["kind"], term["note"], term["info"], term["decided"]) == (
        "周允",
        "人名",
        "主角",
        "人名：主角",
        True,
    )
    assert _texts(router, task_id)["r0"]["terms"] == [{"src": "주윤", "dst": "周允"}]
    dropped = router.dispatch("comic.drop_terms", {"task_id": task_id, "names": ["주윤"]})
    assert (dropped["counts"]["terms"], dropped["waiting"]) == (0, True)


def test_time_is_counted_per_step(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    done = _settled(router, task_id)
    assert set(done["spent"]) == {"find"}
    assert done["counts"] == {
        "texts": 2, "unsure": 0, "terms": 1, "translated": 2, "made": 2, "unread": 0, "unchecked": 2
    }  # fmt: skip
    assert router.dispatch("comic.read_request_events", {"task_id": task_id}) == {
        "events": [],
        "total": 0,
        "truncated": False,
    }


def test_a_rewritten_prompt_translates_this_comic_only(router: BridgeRouter, comic: Path, tmp_path: Path) -> None:
    root = tmp_path / "cache"
    service = ComicService(
        TaskCache(root=root / "tasks"),
        TaskRegistry(),
        ModelProfileStore.from_cache_root(root),
        lambda: None,  # type: ignore[arg-type, return-value]
        root,
        ComponentInstaller(root / "comic_component"),
    )
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    mine = "把{source_language}写得像诗。" * 500
    saved = router.dispatch("comic.plan", {"task_id": task_id, "plan": {**_plan(), "prompt": mine}})["plan"]
    assert saved["prompt"] == mine

    usual, own = service._guides(Plan(), Language.CHINESE_SIMPLIFIED), service._guides(Plan.read(saved), Language.CHINESE_SIMPLIFIED)
    languages = (Language.KOREAN, Language.CHINESE_SIMPLIFIED)
    rules = own["translate"].rules(*languages)
    assert rules.count("写得像诗。") == 500 and "{source_language}" not in rules
    assert (own["story"], own["terms"]) == (usual["story"], usual["terms"])
    assert service._guides(Plan(prompt=" \n"), Language.CHINESE_SIMPLIFIED)["translate"] == usual["translate"]
    with pytest.raises(BridgeError):
        router.dispatch("comic.plan", {"task_id": task_id, "plan": {**_plan(), "prompt": "长" * 20_001}})


def test_what_was_not_looked_at_yet_is_not_called_unsure(router: BridgeRouter, comic: Path, job: Job, tmp_path: Path) -> None:
    job.hold.clear()
    task_id = _started(router, comic)
    project = ComicProject.open(tmp_path / "cache" / "tasks" / task_id / "project")
    page = project.canvases[0].id
    boxes = {"r0": (20, 20, 140, 60), "r1": (20, 100, 140, 140)}
    project.save_detection(page, [Region(name, box, box) for name, box in boxes.items()])

    def seen() -> dict[str, tuple[list[str], bool]]:
        items = router.dispatch("comic.texts", {"task_id": task_id})["items"]
        return {item["region_id"]: (item["issues"], item["speaker_looked_for"]) for item in items}

    assert seen() == {"r0": (["not_read"], False), "r1": (["not_read"], False)}
    project.save_failure(page, "r0", "source_text", "no answer", project.region(page, "r0").basis("source_text"))
    project.save_result(page, "r1", "source_text", "응", project.region(page, "r1").basis("source_text"))
    project.save_scene("s", "开场", [], [], {(page, "r1"): ""}, {})
    assert seen() == {"r0": (["failed: no answer", "not_recognized"], False), "r1": (["not_translated"], True)}
    job.hold.set()
    _settled(router, task_id)


def test_one_text_is_painted_whatever_the_plan_says(tmp_path: Path, comic: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "cache"
    ModelProfileStore.from_cache_root(root).create(
        ModelConfig("m", "m", ProviderFormat.OPENAI, "https://x.test", "m", ("k",))
    )
    painters: list[object] = []

    async def run(project, stages, *rest) -> bool:
        painters.append(stages.painter)
        return True

    monkeypatch.setattr(comic_service, "run_comic", run)
    monkeypatch.setattr(ComponentInstaller, "component", lambda self: Component(("none",), tmp_path))
    try:
        comic_service._font()
    except BridgeError:
        pytest.skip("no font for Chinese on this machine")
    router = build_default_router(cache_root=root)
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan()})
    paint = {"task_id": task_id, "regions": _regions("r0"), "result": "patch"}
    with pytest.raises(BridgeError, match="No image model") as refused:
        router.dispatch("comic.redo", paint)
    assert refused.value.code == "comic.no_image_model"
    ModelProfileStore.from_cache_root(root).create(_image_profile("art"))
    router.dispatch("comic.plan", {"task_id": task_id, "plan": {**_plan(), "painter": "art"}})
    for method, params in (("comic.redo", paint), ("comic.redo", {**paint, "result": "translation"})):
        router.dispatch(method, params)
        assert _settled(router, task_id)["error"] == ""
    assert painters[0].url == "https://art.test/v3/images/generations" and painters[1] is None


def _image_profile(name: str, keys: tuple[str, ...] = ("k",)) -> ModelConfig:
    url = f"https://{name}.test/v3/"
    return ModelConfig(name, name.title(), ProviderFormat.OPENAI, url, "seedream", keys, purpose=ModelPurpose.IMAGE)


def test_only_a_model_for_pictures_that_has_a_key_can_paint(tmp_path: Path) -> None:
    store = ModelProfileStore.from_cache_root(tmp_path)
    store.create(ModelConfig("text", "text", ProviderFormat.OPENAI, "https://text.test", "text", ("k",)))
    store.create(_image_profile("art"))
    store.create(_image_profile("bare", ()))
    models = ImageModels(tmp_path / comic_service.IMAGE_MODEL_FILE, store)
    url = "https://art.test/v3/images/generations"
    assert models.connection("art") == {"url": url, "model_id": "seedream", "api_key": "k"}
    assert [models.connection(profile_id) for profile_id in ("text", "bare", "gone", "")] == [None] * 4


def test_a_plan_from_before_presets_keeps_the_image_model_it_was_made_with(
    router: BridgeRouter, comic: Path, tmp_path: Path
) -> None:
    (tmp_path / "cache").mkdir(exist_ok=True)
    (tmp_path / "cache" / comic_service.IMAGE_MODEL_FILE).write_text(json.dumps({"image": {"profile_id": "art"}}))
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])

    def painter(plan: dict) -> object:
        return router.dispatch("comic.plan", {"task_id": task_id, "plan": plan})["plan"]["painter"]

    assert painter(_plan()) == "art"
    assert painter({**_plan(), "painter": ""}) == ""
    assert painter({**_plan(), "painter": "other"}) == "other"


@pytest.mark.parametrize(
    ("app", "target", "is_english"),
    [("zh", "zh", False), ("en", "zh", True), ("zh", "en", True), ("zh", "zh-Hant", False)],
)
def test_the_usual_prompts_follow_the_language(tmp_path: Path, app: str, target: str, is_english: bool) -> None:
    root = tmp_path / "cache"
    language = [app]
    service = ComicService(
        TaskCache(root=root / "tasks"),
        TaskRegistry(),
        ModelProfileStore.from_cache_root(root),
        lambda: None,  # type: ignore[arg-type, return-value]
        root,
        ComponentInstaller(root / "comic_component"),
        interface_language=lambda: language[0],
    )
    # A job from before remembers the prompt it began with.
    plan = Plan.read({"stages": {"translate": {"prompt_id": "default-comic-translation-zh"}}})
    tried = service._way_of(plan)
    for name, guide in service._guides(plan, Language(target)).items():
        assert guide.preset == usual_comic_prompt(comic_service.GUIDED[name], "en" if is_english else "zh")
    language[0] = "en"
    assert service._guides(plan, Language.CHINESE_SIMPLIFIED)["translate"].preset.id.endswith("-en")
    assert service._way_of(plan) == tried
    assert service._guides(Plan(prompt="mine"), Language.ENGLISH)["translate"].preset.system_prompt == "mine"

    own = PromptPreset("mine", "mine", PromptKind.COMIC_TRANSLATION, "RULES")
    PromptPresetStore(root / "prompts.comic_translation.json", PromptKind.COMIC_TRANSLATION).save([own])
    chosen = Plan.read({"stages": {"translate": {"prompt_id": "mine"}}})
    assert service._guides(chosen, Language(target))["translate"].preset == own
    assert service._way_of(chosen) != tried


def test_a_painting_that_was_not_taken_is_shown_and_can_be_used(
    router: BridgeRouter, job: Job, tmp_path: Path, comic: Path
) -> None:
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    project = ComicProject.open(tmp_path / "cache" / "tasks" / task_id / "project")
    page, box = project.canvases[0].id, (20, 20, 140, 60)
    project.save_detection(page, [Region("r0", box, box)])
    asked = {"task_id": task_id, "region": {"canvas_id": page, "region_id": "r0"}}
    with pytest.raises(BridgeError):
        router.dispatch("comic.refused_picture", asked)
    Image.new("RGBA", (130, 40), (255, 0, 0, 255)).save(project.directory / "assets" / "x.png")
    basis = project.region(page, "r0").basis("patch")
    project.save_refused(page, "r0", "x.png", (15, 20, 145, 60), "the painter left the text in place", basis)
    assert router.dispatch("comic.texts", {"task_id": task_id})["items"][0]["refused"] == "x.png"

    data = str(router.dispatch("comic.refused_picture", asked)["data_url"]).split(",")[1]
    shown = Image.open(io.BytesIO(base64.b64decode(data)))
    assert shown.getpixel((17, 40))[0] > 240 > 20 > shown.getpixel((17, 40))[2]
    router.dispatch("comic.use_refused", asked)
    item = router.dispatch("comic.texts", {"task_id": task_id})["items"][0]
    assert item["refused"] == "" and not any("paint" in issue for issue in item["issues"])
    with pytest.raises(BridgeError):
        router.dispatch("comic.use_refused", asked)


def test_a_picture_being_painted_is_not_called_a_failure(
    router: BridgeRouter, job: Job, tmp_path: Path, comic: Path
) -> None:
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan()})
    project = ComicProject.open(tmp_path / "cache" / "tasks" / task_id / "project")
    page = project.canvases[0].id
    project.save_detection(page, [Region("r0", (20, 20, 140, 60), (20, 20, 140, 60))])
    for result, text in (("source_text", "안녕"), ("translation", "你好")):
        project.save_result(page, "r0", result, text, project.region(page, "r0").basis(result))

    def seen() -> tuple[bool, list[str]]:
        item = router.dispatch("comic.texts", {"task_id": task_id})["items"][0]
        return item["painting"], [issue for issue in item["issues"] if "paint" in issue or "erased" in issue]

    job.hold.clear()
    router.dispatch("comic.start", {"task_id": task_id})
    assert seen() == (False, ["not_erased"])
    project.start_painting(page, "r0", project.region(page, "r0").basis("patch"))
    assert seen() == (True, [])
    job.error = RuntimeError("the app was closed")
    job.hold.set()
    _settled(router, task_id)
    assert seen() == (False, ["failed: painting was interrupted and may have been charged", "not_repainted"])

    basis = project.region(page, "r0").basis("patch")
    Image.new("RGB", (120, 40)).save(project.directory / "assets" / "old.png")
    project.save_result(page, "r0", "patch", "old.png", basis)
    assert seen() == (False, [])
    project.save_failure(page, "r0", "patch", "the painter left the text in place", basis)
    assert seen() == (False, ["failed: the painter left the text in place", "not_repainted"])


def test_a_comic_opens_where_it_was_left(router: BridgeRouter, tmp_path: Path, comic: Path) -> None:
    opened = router.dispatch("comic.open", {"path": str(comic)})
    task_id = str(opened["task_id"])
    assert opened["place"] is None
    place = {"screen": "texts", "book": "", "pages": {"": "Ch.1/2.png"}}
    before = router.dispatch("comic.list")["jobs"][0]["updated_at"]
    router.dispatch("comic.remember", {"task_id": task_id, "place": place})
    again = build_default_router(cache_root=tmp_path / "cache")
    assert again.dispatch("comic.snapshot", {"task_id": task_id})["place"] == place
    assert again.dispatch("comic.list")["jobs"][0]["updated_at"] == before

    for wrong in ({}, {**place, "screen": "x"}, {**place, "pages": {"": 1}}, {**place, "pages": {"": "x" * 200_000}}):
        with pytest.raises(BridgeError):
            router.dispatch("comic.remember", {"task_id": task_id, "place": wrong})
    folder = tmp_path / "cache" / "tasks" / task_id
    (folder / "place.json").write_text("broken")
    assert router.dispatch("comic.snapshot", {"task_id": task_id})["place"] is None
    router.dispatch("comic.delete", {"task_id": task_id})
    with pytest.raises(BridgeError):
        router.dispatch("comic.remember", {"task_id": task_id, "place": place})
    assert not folder.exists()


def _with_text(project: ComicProject) -> None:
    """The first page was read, and one of its scenes was refused."""
    first = project.canvases[0]
    box = (20, 20, 140, 60)
    project.save_detection(first.id, [Region("r0", box, box)])
    project.save_result(first.id, "r0", "source_text", "주윤아", project.region(first.id, "r0").basis("source_text"))
    project.save_scene_failure([(first.id, "r0")], "the model refused this scene")
    project.save_refusal(scenes(project)[0].key, "m")


def test_a_refused_scene_is_counted_and_another_model_may_try(
    router: BridgeRouter, comic: Path, job: Job, monkeypatch: pytest.MonkeyPatch
) -> None:
    def run(project, run, should_stop, report, enter) -> bool:
        _with_text(project)
        region = project.region("1.png", "r0")
        project.save_translation("1.png", "r0", "朱尹啊", region.basis("translation"), {}, mentions)
        basis = project.region("1.png", "r0").basis("patch")
        project.save_failure("1.png", "r0", "patch", "x", basis)
        return True

    monkeypatch.setattr(Job, "__call__", lambda self, *args: run(*args))
    task_id = _started(router, comic)
    done = _settled(router, task_id)
    text = _texts(router, task_id)["r0"]
    assert (done["counts"]["unread"], text["speaker_unread"]) == (1, True)
    assert "failed: the model refused this scene" not in text["issues"]
    assert done["waiting"] is False

    asked = router.dispatch("comic.plan", {"task_id": task_id, "plan": {**_plan(), "stages": {"story": {"profile_id": "other"}}}})
    assert asked["waiting"] is True

    router.dispatch("comic.add_person", {"task_id": task_id, "name": "朱尹"})
    person = router.dispatch("comic.snapshot", {"task_id": task_id})["people"][0]["id"]
    router.dispatch("comic.edit", {"task_id": task_id, "regions": _regions("r0"), "changes": {"speaker": person}})
    assert router.dispatch("comic.snapshot", {"task_id": task_id})["counts"]["unread"] == 0


def _tried(router: BridgeRouter, comic: Path) -> str:
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan(terms=True)})
    router.dispatch("comic.start", {"task_id": task_id, "trial": True})
    return task_id


def _is_current(router: BridgeRouter, task_id: str) -> list[bool]:
    return ["outdated" not in text["issues"] for text in _texts(router, task_id).values()]


def test_a_trial_ends_by_itself_and_can_be_repeated_or_gone_on_from(router: BridgeRouter, comic: Path, job: Job) -> None:
    task_id = _tried(router, comic)
    tried = _settled(router, task_id)
    assert (tried["status"], tried["paused_at"], tried["can_try"]) == ("stopped", "trial", True)
    assert (job.asked[-1].trial, job.asked[-1].until) == (True, "")

    # The same prompt again: what is there stays, and the job waits where the plan says.
    job.hold.clear()
    router.dispatch("comic.start", {"task_id": task_id})
    assert _is_current(router, task_id) == [True, True]
    job.hold.set()
    paused = _settled(router, task_id)
    assert (paused["paused_at"], paused["can_try"], job.asked[-1].trial) == ("terms", False, False)
    with pytest.raises(BridgeError) as refused:
        router.dispatch("comic.start", {"task_id": task_id, "trial": True})
    assert refused.value.code == "bridge.conflict"


@pytest.mark.parametrize("trial", [True, False])
def test_with_another_prompt_the_tried_lines_are_translated_again(
    router: BridgeRouter, comic: Path, job: Job, trial: bool
) -> None:
    task_id = _tried(router, comic)
    _settled(router, task_id)
    router.dispatch("comic.edit", {"task_id": task_id, "regions": _regions("r1"), "changes": {"translation": "我写的"}})
    router.dispatch("comic.plan", {"task_id": task_id, "plan": {**_plan(), "prompt": "口语一点"}})
    job.hold.clear()
    router.dispatch("comic.start", {"task_id": task_id, "trial": trial})
    assert _is_current(router, task_id) == [False, True]
    job.hold.set()
    _settled(router, task_id)
    assert _is_current(router, task_id) == [True, True]
    assert _texts(router, task_id)["r1"]["translation"] == "我写的"


def test_an_export_is_known_by_the_job_that_made_it(router: BridgeRouter, comic: Path) -> None:
    def made_from(path: Path) -> object:
        return router.dispatch("comic.made_from", {"paths": [str(path)]})["job"]

    task_id = _started(router, comic)
    _settled(router, task_id)
    assert made_from(comic) is None
    paths = []
    for _ in range(2):
        router.dispatch("comic.export", {"task_id": task_id})
        paths.append(Path(_settled(router, task_id)["exported"]))
    assert paths[0] != paths[1]
    assert [made_from(path) for path in paths] == [{"task_id": task_id, "title": "我的漫画"}] * 2
    router.dispatch("comic.delete", {"task_id": task_id})
    assert made_from(paths[1]) is None


def test_the_languages_can_be_changed_after_the_start(router: BridgeRouter, comic: Path, job: Job) -> None:
    task_id = _started(router, comic)
    done = _settled(router, task_id)
    assert (done["status"], done["counts"]["translated"], done["run"]) == ("completed", 2, "")
    to_english = {"task_id": task_id, "settings": {**SETTINGS, "target_language": "en"}}
    english = router.dispatch("comic.configure", to_english)
    assert (english["status"], english["waiting"], english["counts"]["translated"]) == ("stopped", True, 0)
    assert (english["settings"]["target_language"], english["can_try"]) == ("en", True)
    assert english["counts"]["texts"] == 2
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["status"] == "completed"

    back = router.dispatch("comic.configure", {"task_id": task_id, "settings": SETTINGS})
    assert (back["waiting"], back["counts"]["translated"]) == (False, 2)

    # Not under a run, which says what it was asked for.
    job.hold.clear()
    assert router.dispatch("comic.start", {"task_id": task_id})["run"] == "all"
    with pytest.raises(BridgeError):
        router.dispatch("comic.configure", to_english)
    router.dispatch("comic.stop", {"task_id": task_id})
    assert _settled(router, task_id)["settings"]["target_language"] == "zh"
    asked = {"task_id": task_id, "regions": _regions("r0"), "result": "translation"}
    assert router.dispatch("comic.redo", asked)["run"] == "part"
    job.hold.set()
    _settled(router, task_id)


def test_another_target_stops_again_for_the_terms_but_not_for_the_texts(router: BridgeRouter, comic: Path, job: Job) -> None:
    task_id = _started(router, comic, _plan(read=True, terms=True))
    _settled(router, task_id)
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["paused_at"] == "terms"
    changed = router.dispatch("comic.configure", {"task_id": task_id, "settings": {**SETTINGS, "target_language": "en"}})
    assert changed["paused_at"] == ""
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["paused_at"] == "terms"
    router.dispatch("comic.configure", {"task_id": task_id, "settings": {**SETTINGS, "source_language": "ja"}})
    router.dispatch("comic.start", {"task_id": task_id})
    assert _settled(router, task_id)["paused_at"] == "read"


def test_what_new_comics_started_with_before_is_the_first_preset(router: BridgeRouter, tmp_path: Path) -> None:
    (first,) = router.dispatch("comic.presets")["presets"]
    assert (first["name"], first["source_language"], first["target_language"], first["shape"]) == ("默认", "kr", "zh", "")
    before = {"source_language": "ja", "target_language": "en", "plan": {**_plan("m", story=True), "paint": True, "prompt": "x"}}
    file = tmp_path / "cache" / comic_service.DEFAULTS_FILE
    file.parent.mkdir(exist_ok=True)
    file.write_text(json.dumps(before))
    (tmp_path / "cache" / comic_service.IMAGE_MODEL_FILE).write_text(json.dumps({"image": {"profile_id": "art"}}))
    (first,) = router.dispatch("comic.presets")["presets"]
    assert (first["source_language"], first["target_language"]) == ("ja", "en")
    plan = first["plan"]
    assert (plan["profile_id"], plan["painter"], plan["paint"], plan["prompt"]) == ("m", "art", True, "")
    assert plan["stages"]["story"]["pause"] is True
    # Once there are presets, only they count.
    router.dispatch("comic.save_preset", {"id": first["id"], "preset": {**first, "name": "日漫"}})
    file.write_text(json.dumps({**before, "source_language": "en"}))
    assert [(p["name"], p["source_language"]) for p in router.dispatch("comic.presets")["presets"]] == [("日漫", "ja")]
    router.dispatch("comic.delete_preset", {"id": first["id"]})
    assert router.dispatch("comic.presets") == {"presets": [], "used": ""}


def test_a_broken_file_of_defaults_does_not_matter(router: BridgeRouter, tmp_path: Path, comic: Path) -> None:
    (tmp_path / "cache").mkdir(exist_ok=True)
    for text in ("[1]", "{", '{"plan": {"stages": {"later": {}}}}', '{"source_language": 5}'):
        (tmp_path / "cache" / comic_service.DEFAULTS_FILE).write_text(text)
        assert len(router.dispatch("comic.presets")["presets"]) == 1
        assert router.dispatch("comic.open", {"path": str(comic)})["plan"]["profile_id"] == ""


def test_a_comic_keeps_what_its_preset_said_and_the_next_starts_with_the_same_one(
    router: BridgeRouter, comic: Path
) -> None:
    first = router.dispatch("comic.presets")["used"]
    assert router.dispatch("comic.open", {"path": str(comic)})["preset"] == first
    mine = router.dispatch("comic.save_preset", {"id": "", "preset": {**PRESET, "plan": _plan("m", read=True)}})
    preset = next(item for item in mine["presets"] if item["id"] == mine["saved"])
    task_id = str(router.dispatch("comic.open", {"path": str(comic)})["task_id"])
    used = router.dispatch("comic.plan", {"task_id": task_id, "plan": preset["plan"], "preset_id": preset["id"]})
    assert (used["preset"], used["plan"]) == (preset["id"], preset["plan"])

    changed = {**preset, "plan": _plan("other")}
    router.dispatch("comic.save_preset", {"id": preset["id"], "preset": changed})
    assert router.dispatch("comic.snapshot", {"task_id": task_id})["plan"]["profile_id"] == "m"
    later = router.dispatch("comic.open", {"path": str(comic)})
    assert (later["preset"], later["plan"]["profile_id"]) == (preset["id"], "other")

    own = router.dispatch("comic.plan", {"task_id": task_id, "plan": _plan("m")})
    assert (own["preset"], router.dispatch("comic.presets")["used"]) == ("", preset["id"])
    assert router.dispatch("comic.delete_preset", {"id": preset["id"]})["used"] == first
    assert router.dispatch("comic.snapshot", {"task_id": task_id})["plan"]["profile_id"] == "m"


def test_taking_back_a_change_takes_back_the_decision(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)

    def terms() -> dict[str, tuple[str, bool]]:
        items = router.dispatch("comic.terms", {"task_id": task_id})["items"]
        return {item["src"]: (item["dst"], item["decided"]) for item in items}

    def put(written: str, is_decided: bool) -> None:
        entry = {"src": "주윤", "dst": written, "kind": "", "note": ""}
        router.dispatch("comic.set_terms", {"task_id": task_id, "entries": [entry], "decided": is_decided})

    put("周允", True)
    assert terms() == {"주윤": ("周允", True)}
    put("朱尹", False)
    assert terms() == {"주윤": ("朱尹", False)}


def _replace(router: BridgeRouter, task_id: str, old: str, new: str, *ids: str, **more: object) -> dict:
    payload = {"task_id": task_id, "regions": _regions(*ids), "result": "translation", "old": old, "new": new, **more}
    return dict(router.dispatch("comic.replace_texts", payload))


def _state(router: BridgeRouter, task_id: str) -> tuple[list, list]:
    texts = router.dispatch("comic.texts", {"task_id": task_id})["items"]
    return list(texts), list(router.dispatch("comic.terms", {"task_id": task_id})["items"])


def test_a_name_is_replaced_in_chosen_lines_and_all_of_it_can_be_taken_back(
    router: BridgeRouter, tmp_path: Path, comic: Path
) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    project = ComicProject.open(tmp_path / "cache" / "tasks" / task_id / "project")
    page = project.canvases[0].id
    project.save_failure(page, "r0", "translation", "refused", project.region(page, "r0").basis("translation"))
    before = _state(router, task_id)

    answer = _replace(router, task_id, "朱尹", "周允", "r0")
    assert (answer["replaced"], answer["terms"]) == (1, 0)
    texts, terms = _state(router, task_id)
    assert [item["translation"] for item in texts] == ["周允啊", "朱尹啊"]
    assert (texts[0]["typed"], texts[0]["history"][0], terms) == (True, "朱尹啊", before[1])

    router.dispatch("comic.undo_replace", {"task_id": task_id})
    assert _state(router, task_id) == before
    router.dispatch("comic.undo_replace", {"task_id": task_id})
    assert _state(router, task_id) == before


def test_with_the_terms_no_replaced_line_is_translated_again(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    before = _state(router, task_id)

    answer = _replace(router, task_id, "朱尹", "周允", "r0", "r1", with_terms=True)
    assert (answer["replaced"], answer["terms"]) == (2, 1)
    texts, terms = _state(router, task_id)
    assert [(item["dst"], item["decided"]) for item in terms] == [("周允", True)]
    assert not any("outdated" in item["issues"] or "name_differs" in item["issues"] for item in texts)
    router.dispatch("comic.start", {"task_id": task_id})
    _settled(router, task_id)
    assert [item["translation"] for item in _state(router, task_id)[0]] == ["周允啊", "周允啊"]

    router.dispatch("comic.undo_replace", {"task_id": task_id})
    assert _state(router, task_id) == before


def test_taking_a_replacement_back_leaves_what_was_written_since(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    _replace(router, task_id, "朱尹", "周允", "r0", "r1", with_terms=True)
    changes = {"translation": "周允！"}
    router.dispatch("comic.edit", {"task_id": task_id, "regions": _regions("r0"), "changes": changes})
    router.dispatch("comic.edit", {"task_id": task_id, "regions": _regions("r1"), "changes": {"wish": "短"}})

    router.dispatch("comic.undo_replace", {"task_id": task_id})
    texts, _ = _state(router, task_id)
    assert [item["translation"] for item in texts] == ["周允！", "朱尹啊"]
    assert (texts[0]["typed"], texts[1]["typed"], texts[1]["wish"]) == (True, False, "短")


def test_a_replacement_empties_no_line_and_needs_something_to_look_for(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    assert _replace(router, task_id, "朱尹啊", "", "r0")["replaced"] == 0
    assert _replace(router, task_id, "没有的字", "x", "r0")["replaced"] == 0
    assert _replace(router, task_id, "啊", "", "r0")["replaced"] == 1
    with pytest.raises(BridgeError):
        _replace(router, task_id, "", "x", "r0")


def test_a_misread_letter_is_replaced_in_the_originals(router: BridgeRouter, comic: Path) -> None:
    task_id = _started(router, comic)
    _settled(router, task_id)
    before = _state(router, task_id)
    assert _replace(router, task_id, "윤", "운", "r0", result="source_text", with_terms=True)["terms"] == 0
    texts, _ = _state(router, task_id)
    assert (texts[0]["source_text"], "outdated" in texts[0]["issues"], texts[1]["source_text"]) == ("주운아", True, "주윤아")
    router.dispatch("comic.undo_replace", {"task_id": task_id})
    assert _state(router, task_id) == before
