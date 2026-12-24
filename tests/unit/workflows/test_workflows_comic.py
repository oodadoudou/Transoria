from __future__ import annotations

import asyncio
import hashlib
import itertools
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import replace
from pathlib import Path
from random import Random
from types import SimpleNamespace

import pytest
from PIL import Image, ImageChops, ImageDraw

from transoria.domain import Language
from transoria.formats.comic_folder import ComicFolderError, StripSlot, open_comic_folder
from transoria.workflows.comic import lettering, pipeline, reading
from transoria.workflows.comic.canvas import PAGED, STRIP, Canvas, PageReader
from transoria.workflows.comic.lettering import draw_lettering, fit_beside, fit_text, missing_glyphs
from transoria.workflows.comic.local_models import NoLocalReader
from transoria.workflows.comic.pipeline import ComicStages, run_comic
from transoria.workflows.comic.project import ComicProject, ComicProjectError, ComicSettings, Region
from transoria.workflows.comic.render import RenderedPages, export_comic, is_drawable, put_on, region_issues
from transoria.workflows.comic.stages import (
    ComicStageError,
    DetectedText,
    FlatFillEraser,
    PainterBusy,
    PainterUnavailable,
    PainterUnfit,
    Painting,
    PictureNotAccepted,
    PictureUnwelcome,
    Recognized,
    StoryNotes,
    TextLine,
    TranslationStopped,
    painted_patch,
)
from transoria.workflows.comic.typeface import Face
from transoria.workflows.comic.writing import is_in_target


FONTS = (
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)
INK = (10, 10, 10)
BLACK = Image.new("RGB", (1, 1))
PAPER = (255, 255, 255)
ART = (90, 140, 200)


@pytest.fixture
def font() -> Path:
    for name in FONTS:
        if Path(name).exists():
            return Path(name)
    pytest.skip("no Chinese font on this machine")


class FakeModels:
    """Finds the black blocks the test draws; each block's width names its text."""

    def __init__(self, texts: dict[int, str], answers: Callable[[TextLine], str | None] = lambda line: f"译{line.text}"):
        self.texts = texts
        self.answers = answers
        self.detected = 0
        self.recognized = 0
        self.batches: list[tuple[tuple[TextLine, ...], tuple[TextLine, ...]]] = []
        self.released: list[str] = []
        self.on_translate: Callable[[], None] = lambda: None

    def stages(self) -> ComicStages:
        return ComicStages(_Detector(self), _Recognizer(self), _Translator(self), _Eraser(self))


class _Stage:
    def __init__(self, models: FakeModels) -> None:
        self.models = models

    def release(self) -> None:
        self.models.released.append(type(self).__name__)


class _Detector(_Stage):
    def detect(self, image: Image.Image) -> list[DetectedText]:
        self.models.detected += 1
        return [DetectedText(box=_grow(box, 6), area=_grow(box, 30)) for box in _blocks(image)]


class _Recognizer(_Stage):
    def recognize(self, image: Image.Image, language: Language) -> Recognized:
        self.models.recognized += 1
        (left, _, right, _) = _blocks(image)[0]
        return Recognized(self.models.texts[right - left])


class _Translator(_Stage):
    async def translate(
        self,
        lines: tuple[TextLine, ...],
        before: tuple[TextLine, ...],
        source: Language,
        target: Language,
        notes: StoryNotes,
    ) -> dict[str, str]:
        self.models.batches.append((lines, before))
        self.models.on_translate()
        return {line.id: answer for line in lines if (answer := self.models.answers(line)) is not None}


class _Eraser(FlatFillEraser):
    def __init__(self, models: FakeModels) -> None:
        self.models = models

    def release(self) -> None:
        self.models.released.append("_Eraser")


def _grow(box: tuple[int, int, int, int], by: int) -> tuple[int, int, int, int]:
    return (box[0] - by, box[1] - by, box[2] + by, box[3] + by)


def _blocks(image: Image.Image) -> list[tuple[int, int, int, int]]:
    """Bounding boxes of the ink blocks, which the tests keep apart vertically."""
    ink = image.convert("L").point(lambda value: 255 if value < 40 else 0)
    rows = [ink.crop((0, y, ink.width, y + 1)).getbbox() is not None for y in range(ink.height)]
    boxes = []
    start: int | None = None
    for y, has_ink in enumerate([*rows, False]):
        if has_ink and start is None:
            start = y
        elif not has_ink and start is not None:
            left, _, right, _ = ink.crop((0, start, ink.width, y)).getbbox()
            boxes.append((left, start, right, y))
            start = None
    return boxes


def _picture(size: tuple[int, int], blocks: list[tuple[int, int, int, int]]) -> Image.Image:
    page = Image.new("RGB", size, ART)
    draw = ImageDraw.Draw(page)
    for box in blocks:
        draw.rectangle(_grow(box, 40), fill=PAPER)
        draw.rectangle((box[0], box[1], box[2] - 1, box[3] - 1), fill=INK)
    return page


def _strip(tmp_path: Path) -> Path:
    """One chapter cut into three slices; the 120 px wide text crosses the first cut."""
    root = tmp_path / "book"
    (root / "Ch.1").mkdir(parents=True)
    whole = _picture((400, 1800), [(100, 100, 200, 140), (100, 580, 220, 620), (100, 1500, 240, 1540)])
    for index in range(3):
        whole.crop((0, index * 600, 400, (index + 1) * 600)).save(root / "Ch.1" / f"{index + 1}.png")
    return root


TEXTS = {100: "HELLO", 120: "ACROSS", 140: "BYE"}


def _tree(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*") if path.is_file()
    }


def _project(tmp_path: Path, root: Path, layout: str = STRIP, **settings: object) -> ComicProject:
    return ComicProject.create(tmp_path / "task", root, ComicSettings(Language.ENGLISH, layout, **settings))


def _run(project: ComicProject, models: FakeModels, should_stop: Callable[[], bool] = lambda: False) -> bool:
    return asyncio.run(run_comic(project, models.stages(), should_stop))


def test_an_error_after_some_answers_saves_them_and_is_not_hidden(tmp_path: Path) -> None:
    project, models = _project(tmp_path, _strip(tmp_path)), FakeModels(TEXTS)

    def refuse() -> None:
        raise TranslationStopped({"1": "你好"}, RuntimeError("HTTP 402"))

    models.on_translate = refuse
    with pytest.raises(RuntimeError, match="402"):
        _run(project, models)
    assert [(r.translation, r.errors) for r in project.state("Ch.1").regions] == [("你好", {}), (None, {}), (None, {})]

    models.on_translate = lambda: None
    assert _run(project, models)
    assert [line.text for line in models.batches[-1][0]] == ["ACROSS", "BYE"]


def test_strip_is_translated_across_a_page_cut_and_written_back(tmp_path: Path, font: Path) -> None:
    root = _strip(tmp_path)
    before = _tree(root)
    project = _project(tmp_path, root)

    assert _run(project, FakeModels(TEXTS))
    out = export_comic(project, tmp_path / "out", font)

    regions = project.state("Ch.1").regions
    assert [r.source_text for r in regions] == ["HELLO", "ACROSS", "BYE"]
    assert regions[1].box[1] < 600 < regions[1].box[3]
    assert all(region_issues(project, project.canvases[0], r, font) == ("source_residue",) for r in regions)
    assert _tree(root) == before
    joined = Image.new("RGB", (400, 1800))
    for index in range(3):
        with Image.open(out / "Ch.1" / f"{index + 1}.png") as page:
            joined.paste(page, (0, index * 600))
    original = PageReader(project.folder).crop(project.canvases[0], (0, 0, 400, 1800))
    changed = ImageChops.difference(joined, original)
    for region in regions:
        assert ImageChops.difference(joined.crop(region.box), original.crop(region.box)).getbbox() is not None
        changed.paste((0, 0, 0), region.area)
    assert changed.getbbox() is None


def test_finished_work_is_not_repeated(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    counts = (models.detected, models.recognized, len(models.batches))

    _run(ComicProject.open(tmp_path / "task"), models)

    assert (models.detected, models.recognized, len(models.batches)) == counts


@pytest.mark.parametrize("stop_after", range(8))
def test_stopping_anywhere_and_resuming_gives_the_same_result(tmp_path: Path, font: Path, stop_after: int) -> None:
    root = _strip(tmp_path)
    models = FakeModels(TEXTS)
    calls = iter(range(100))
    finished = _run(_project(tmp_path, root), models, lambda: next(calls) >= stop_after)
    resumed = ComicProject.open(tmp_path / "task")
    assert _run(resumed, models)

    assert [r.translation for r in resumed.state("Ch.1").regions] == ["译HELLO", "译ACROSS", "译BYE"]
    assert all(r.patch for r in resumed.state("Ch.1").regions)
    assert (models.detected, models.recognized) == (1, 3)
    assert sum(len(lines) for lines, _ in models.batches) == 3
    assert finished is (stop_after >= 8)


def test_one_model_is_released_before_the_next_starts(tmp_path: Path) -> None:
    models = FakeModels(TEXTS)
    _run(_project(tmp_path, _strip(tmp_path)), models)

    assert list(dict.fromkeys(models.released)) == ["_Detector", "_Recognizer", "_Translator", "_Eraser"]


def test_edits_survive_a_rerun_and_source_edits_are_retranslated(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", translation="我的译文")
    project.edit("Ch.1", "r0002", source_text="FIXED")

    _run(project, models)

    first, second, third = project.state("Ch.1").regions
    assert first.translation == "我的译文"
    assert (second.source_text, second.translation) == ("FIXED", "译FIXED")
    assert [line.text for line in models.batches[-1][0]] == ["FIXED"]
    assert third.translation == "译BYE"


def test_changed_source_under_an_edited_translation_is_reported_not_overwritten(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", translation="我的译文")
    project.edit("Ch.1", "r0001", source_text="OTHER")

    _run(project, models)

    region = project.region("Ch.1", "r0001")
    assert region.translation == "我的译文"
    assert region_issues(project, project.canvases[0], region, font) == ("source_changed",)
    project.edit("Ch.1", "r0001", translation="新的译文")
    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ()


@pytest.mark.parametrize("change", [{"translation": "用户"}, {"source_text": "NEW"}, {"keep_original": True}])
def test_result_that_arrives_after_an_edit_is_dropped(tmp_path: Path, change: dict[str, object]) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    models.on_translate = lambda: project.edit("Ch.1", "r0001", **change)

    _run(project, models)

    # Only an answer to the text as it now stands may be kept.
    expected = "译NEW" if "source_text" in change else change.get("translation")
    assert project.region("Ch.1", "r0001").translation == expected
    assert project.region("Ch.1", "r0002").translation == "译ACROSS"


def test_missing_and_invented_answers_are_handled(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS, lambda line: None if line.text == "HELLO" else "好")
    _run(project, models)

    region = project.region("Ch.1", "r0001")
    assert region.translation is None
    assert region_issues(project, project.canvases[0], region, font) == (
        "failed: the translator returned no text", "not_translated",
    )
    out = export_comic(project, tmp_path / "out", font)
    with Image.open(out / "Ch.1" / "1.png") as page:
        assert page.getpixel((150, 120)) == INK

    models.answers = lambda line: "好"
    _run(project, models)
    assert [line.text for line in models.batches[-1][0]] == ["HELLO"]
    assert project.region("Ch.1", "r0001").errors == {}


def test_text_on_busy_artwork_keeps_the_original_picture(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    page = Image.effect_noise((300, 300), 90).point(lambda value: max(value, 60)).convert("RGB")
    ImageDraw.Draw(page).rectangle((100, 100, 199, 139), fill=(0, 0, 0))
    page.save(root / "1.png")
    project = _project(tmp_path, root, PAGED)
    _run(project, FakeModels(TEXTS))

    region = project.region("1.png", "r0001")
    assert "not_erased" in region_issues(project, project.canvases[0], region, font)
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)


def test_read_only_page_is_reported_and_copied(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    _picture((400, 300), [(100, 100, 200, 140)]).convert("P", palette=Image.Palette.ADAPTIVE).save(root / "1.png")
    project = _project(tmp_path, root, PAGED)
    _run(project, FakeModels(TEXTS, lambda line: "好"))

    region = project.region("1.png", "r0001")
    assert region_issues(project, project.canvases[0], region, font) == ("page_read_only",)
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)


def test_failed_detection_is_kept_apart_from_an_empty_page(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)

    def broken(self: object, image: Image.Image) -> list[DetectedText]:
        raise ComicStageError("out of memory")

    with monkeypatch.context() as patch:
        patch.setattr(_Detector, "detect", broken)
        _run(project, models)
    assert (project.state("Ch.1").detected, project.state("Ch.1").error) == (False, "out of memory")

    _run(project, models)
    assert (len(project.state("Ch.1").regions), project.state("Ch.1").error) == (3, "")


def test_long_strip_windows_find_each_text_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reading, "STRIP_WINDOW_PX", 700)
    monkeypatch.setattr(reading, "STRIP_WINDOW_OVERLAP_PX", 200)
    root = tmp_path / "book"
    root.mkdir()
    tops = [30, 470, 660, 960, 1180, 1490, 1690]
    _picture((400, 1800), [(100, top, 200, top + 40) for top in tops]).save(root / "1.png")
    project = _project(tmp_path, root)
    models = FakeModels(TEXTS)
    _run(project, models)

    assert models.detected > 1
    assert [region.box[1] for region in project.state("").regions] == [top - 6 for top in tops]
    assert all(region.box[3] - region.box[1] == 52 for region in project.state("").regions)


@pytest.mark.parametrize("right_to_left, expected", [(False, ["a", "b", "c"]), (True, ["b", "a", "c"])])
def test_paged_reading_order_follows_the_chosen_direction(right_to_left: bool, expected: list[str]) -> None:
    texts = [
        DetectedText((10, 100, 60, 150), (10, 100, 60, 150), "a"),
        DetectedText((200, 90, 260, 150), (200, 90, 260, 150), "b"),
        DetectedText((100, 300, 160, 350), (100, 300, 160, 350), "c"),
    ]
    assert [t.kind for t in reading.reading_order(texts, PAGED, right_to_left)] == expected


def test_translation_batches_carry_earlier_lines_as_context(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "TRANSLATION_BATCH", 2)
    models = FakeModels(TEXTS)
    _run(_project(tmp_path, _strip(tmp_path)), models)

    assert [[line.text for line in lines] for lines, _ in models.batches] == [["HELLO", "ACROSS"], ["BYE"]]
    assert [line.text for line in models.batches[1][1]] == ["HELLO", "ACROSS"]


def test_changed_book_stops_an_old_project(tmp_path: Path) -> None:
    root = _strip(tmp_path)
    _project(tmp_path, root)
    Image.new("RGB", (400, 600)).save(root / "Ch.1" / "2.png")

    with pytest.raises(ComicFolderError, match="changed since"):
        ComicProject.open(tmp_path / "task")


def test_project_refuses_bad_input(tmp_path: Path) -> None:
    root = _strip(tmp_path)
    with pytest.raises(ComicProjectError, match="source language"):
        ComicSettings(Language.RUSSIAN, STRIP)
    with pytest.raises(ComicProjectError, match="layout"):
        ComicSettings(Language.ENGLISH, "scroll")
    project = _project(tmp_path, root)
    with pytest.raises(ComicProjectError, match="already exists"):
        _project(tmp_path, root)
    project.save_detection("Ch.1", [Region("r0001", (0, 0, 9, 9), (0, 0, 9, 9))])
    with pytest.raises(ComicProjectError, match="Cannot edit: box"):
        project.edit("Ch.1", "r0001", box=(0, 0, 1, 1))
    with pytest.raises(ComicProjectError, match="kind"):
        project.edit("Ch.1", "r0001", kind="shout")
    with pytest.raises(ComicProjectError, match="Cannot edit: translation"):
        project.edit("Ch.1", "r0001", translation=None)
    with pytest.raises(ComicProjectError, match="Unknown region"):
        project.region("Ch.1", "r0009")
    with pytest.raises(ComicProjectError, match="outside the comic"):
        ComicProject.create(root / "Ch.1" / "task", root, ComicSettings(Language.ENGLISH, STRIP))
    assert not (root / "Ch.1" / "task").exists()
    (tmp_path / "task" / "project.db").write_bytes(b"not a database, but long enough to look at" * 40)
    with pytest.raises(ComicProjectError, match="Cannot use comic project data"):
        project.state("Ch.1")
    (tmp_path / "task" / "project.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ComicProjectError, match="damaged"):
        ComicProject.open(tmp_path / "task")


@pytest.mark.parametrize("text", ["你好，世界！这是一句比较长的对白，需要换好几行。", "他说：“别过来！”然后就跑了……", "FBI OPEN UP 开门"])
@pytest.mark.parametrize("size", [(90, 200), (160, 120), (300, 60)])
def test_lettering_fits_and_keeps_every_character(font: Path, text: str, size: tuple[int, int]) -> None:
    lettering = fit_text(text, size, Face(font), 80)

    assert lettering.fits
    assert "".join(lettering.lines).replace(" ", "") == text.replace(" ", "")
    assert not any(line[0] in "，。！？：…”" for line in lettering.lines)
    assert not any(line[-1] in "“（《" for line in lettering.lines)
    layer = draw_lettering(lettering, size, Face(font), BLACK)
    roomy = draw_lettering(lettering, (size[0] + 80, size[1] + 80), Face(font), BLACK)
    left, top, right, bottom = roomy.getchannel("A").getbbox()
    assert layer.size == size
    assert left >= 39 and top >= 39 and right <= size[0] + 41 and bottom <= size[1] + 41


def test_text_too_long_for_its_area_is_reported(font: Path) -> None:
    assert not fit_text("字" * 200, (60, 60), Face(font), 80).fits
    assert missing_glyphs("你好\U0001f9ff", Face(font)) == "\U0001f9ff"


def test_rendered_pages_are_drawn_one_at_a_time(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    _run(project, FakeModels(TEXTS))

    pages = RenderedPages(project, font)

    assert list(pages) == ["Ch.1/1.png", "Ch.1/2.png", "Ch.1/3.png"]
    assert not any(isinstance(value, Image.Image) for value in vars(pages).values())


@pytest.mark.parametrize("translation, issue", [("字" * 3000, "does_not_fit"), ("好\U0001f9ff", "missing_glyphs")])
def test_unprintable_translation_keeps_the_original_picture(
    tmp_path: Path, font: Path, translation: str, issue: str
) -> None:
    root = _strip(tmp_path)
    project = _project(tmp_path, root)
    _run(project, FakeModels(TEXTS, lambda line: translation))

    region = project.region("Ch.1", "r0001")
    assert region_issues(project, project.canvases[0], region, font) == (issue,)
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)


def test_repeated_detection_does_not_replace_saved_regions(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    _run(project, FakeModels(TEXTS))
    before = project.state("Ch.1")

    project.save_detection("Ch.1", [Region("r0001", (0, 0, 9, 9), (0, 0, 9, 9))])

    assert project.state("Ch.1") == before


def test_edited_fields_are_not_sent_to_the_models_again(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", translation="我的译文")
    project.edit("Ch.1", "r0001", source_text="OTHER")
    asked = len(models.batches)

    _run(project, models)

    assert len(models.batches) == asked


def test_wrong_patch_size_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    monkeypatch.setattr(_Eraser, "erase", lambda self, image: Image.new("RGB", (5, 5)))
    _run(project, FakeModels(TEXTS))

    region = project.region("Ch.1", "r0001")
    assert (region.patch, "5" in region.errors["patch"]) == ("", True)


def test_kept_region_keeps_the_original_picture(tmp_path: Path, font: Path) -> None:
    root = _strip(tmp_path)
    project = _project(tmp_path, root)
    _run(project, FakeModels(TEXTS, lambda line: "好"))
    for region in project.state("Ch.1").regions:
        project.edit("Ch.1", region.id, keep_original=True)
        assert region_issues(project, project.canvases[0], project.region("Ch.1", region.id), font) == ()

    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)


@pytest.mark.parametrize("mode", ["RGBA", "L", "LA"])
def test_grey_and_transparent_pages_keep_their_mode(tmp_path: Path, font: Path, mode: str) -> None:
    root = tmp_path / "book"
    root.mkdir()
    page = _picture((400, 300), [(100, 100, 200, 140)]).convert(mode)
    if "A" in mode:
        page.putalpha(Image.linear_gradient("L").resize(page.size).point(lambda value: 255 if value > 20 else 0))
    page.save(root / "1.png")
    project = _project(tmp_path, root, PAGED)
    _run(project, FakeModels(TEXTS, lambda line: "好"))

    out = export_comic(project, tmp_path / "out", font)

    with Image.open(out / "1.png") as written:
        assert written.mode == mode
        assert written.tobytes() != page.tobytes()
        if "A" in mode:
            assert written.getchannel("A").tobytes() == page.getchannel("A").tobytes()


def test_white_text_is_used_on_a_dark_background(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    Image.new("RGB", (400, 300), (50, 50, 60)).save(root / "1.png")
    project = _project(tmp_path, root, PAGED)
    project.save_detection("1.png", [Region("r0001", (100, 100, 300, 200), (100, 100, 300, 200))])
    project.edit("1.png", "r0001", source_text="HI", translation="好")
    _run(project, FakeModels(TEXTS))

    page = RenderedPages(project, font)["1.png"]

    assert page.crop((100, 100, 300, 200)).convert("L").getextrema()[1] > 240


@pytest.mark.parametrize("language, translation", [(Language.JAPANESE, "真的なの"), (Language.KOREAN, "真的네")])
def test_leftover_source_script_is_reported(tmp_path: Path, font: Path, language: Language, translation: str) -> None:
    project = ComicProject.create(tmp_path / "task", _strip(tmp_path), ComicSettings(language, STRIP))
    _run(project, FakeModels(TEXTS, lambda line: translation))

    issues = region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font)
    assert "source_residue" in issues


def test_opening_bracket_moves_to_the_next_line(font: Path) -> None:
    for width in range(60, 260, 7):
        lettering = fit_text("他低声说：“快跑（别回头）！”", (width, 400), Face(font), 30)
        assert not any(line[-1] in "“（" for line in lettering.lines), lettering.lines


def test_only_a_few_pages_stay_in_memory(tmp_path: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    for index in range(8):
        Image.new("RGB", (40, 40)).save(root / f"{index}.png")
    project = _project(tmp_path, root)
    reader = PageReader(project.folder)
    for slot in project.canvases[0].slots:
        reader.page(slot.page)

    assert len(reader._pages) == 4


@pytest.mark.parametrize("answer", [None, "HI", Recognized(7), Recognized("HI", None)])
def test_recognizer_must_return_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: object) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    with monkeypatch.context() as patch:
        patch.setattr(_Recognizer, "recognize", lambda self, image, language: answer)
        assert _run(project, models)
    assert "returned no text" in str(project.region("Ch.1", "r0001").errors)

    _run(project, models)
    assert project.region("Ch.1", "r0001").translation == "译HELLO"


@pytest.mark.parametrize(
    "found",
    [
        None,
        [((0, 0, 5, 5), "dialogue")],
        [DetectedText((0, 0, 9, 9), (0, 0, 9, 9), "shout")],
        [DetectedText((0, 0, float("nan"), 9), (0, 0, 9, 9))],
        [DetectedText((0, 0, 9), (0, 0, 9, 9))],
    ],
)
def test_malformed_detections_fail_only_their_canvas(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, found: object
) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    monkeypatch.setattr(_Detector, "detect", lambda self, image: found)

    assert _run(project, FakeModels(TEXTS))

    state = project.state("Ch.1")
    assert (state.detected, state.regions, bool(state.error)) == (False, (), True)


def test_detected_boxes_become_whole_pixels_inside_the_picture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    found = [
        DetectedText((99.6, 99.2, 200.1, 140.5), (-50.0, 60, 260, 180)),
        DetectedText((50, 50, 50, 90), (50, 50, 50, 90)),
        DetectedText((390, 10, 380, 20), (390, 10, 380, 20)),
        DetectedText((500, 10, 600, 20), (500, 10, 600, 20)),
    ]
    monkeypatch.setattr(_Detector, "detect", lambda self, image: found)
    _run(project, FakeModels(TEXTS))

    (region,) = project.state("Ch.1").regions
    assert (region.box, region.area) == ((99, 99, 201, 141), (0, 60, 260, 180))


@pytest.mark.parametrize("answers", [None, "译", ["译"]])
def test_translator_must_return_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: object) -> None:
    project = _project(tmp_path, _strip(tmp_path))

    async def reply(self: object, lines: object, before: object, source: object, target: object, notes: object) -> object:
        return answers

    monkeypatch.setattr(_Translator, "translate", reply)
    assert _run(project, FakeModels(TEXTS))
    assert "no answers" in str(project.region("Ch.1", "r0001").errors)


def test_each_page_is_drawn_once_and_drawing_errors_are_not_hidden(
    tmp_path: Path, font: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    _run(project, FakeModels(TEXTS, lambda line: "好"))
    drawn: list[str] = []
    real = RenderedPages.__getitem__

    def count(self: RenderedPages, relative: str) -> Image.Image:
        drawn.append(relative)
        return real(self, relative)

    monkeypatch.setattr(RenderedPages, "__getitem__", count)
    export_comic(project, tmp_path / "out", font)
    assert sorted(drawn) == ["Ch.1/1.png", "Ch.1/2.png", "Ch.1/3.png"]

    def broken(self: RenderedPages, relative: str) -> Image.Image:
        raise KeyError(relative)

    monkeypatch.setattr(RenderedPages, "__getitem__", broken)
    with pytest.raises(KeyError):
        export_comic(project, tmp_path / "again", font)
    assert not (tmp_path / "again").exists()


@pytest.mark.parametrize(
    "boxes",
    [
        [(50, 50, 150, 80), (60, 120, 160, 150)],
        [(20, 50, 100, 90), (140, 60, 220, 100)],
        [(50, 50, 150, 100), (60, 90, 160, 140)],
        [(100, 20, 120, 180), (20, 90, 200, 110)],
        [(50, 50, 150, 80), (60, 85, 160, 110), (55, 118, 150, 150)],
    ],
)
def test_texts_in_one_balloon_get_their_own_space(boxes: list[tuple[int, int, int, int]]) -> None:
    balloon = (10, 10, 240, 190)
    texts = reading._separate([DetectedText(box, balloon) for box in boxes])

    for index, text in enumerate(texts):
        assert reading.overlap(text.box, text.area) == text.box
        assert reading.area(text.box) > 0
        for other in texts[index + 1 :]:
            assert reading.overlap(text.area, other.area) is None


def test_narrow_pages_keep_text_on_the_page(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    _picture((600, 300), [(200, 100, 300, 140)]).save(root / "1.png")
    Image.new("RGB", (300, 300), PAPER).save(root / "2.png")
    project = _project(tmp_path, root)
    narrow = reading._on_pages(project.canvases[0], DetectedText((200, 400, 300, 440), (20, 320, 590, 580)))
    crossing = reading._on_pages(project.canvases[0], DetectedText((200, 280, 300, 320), (20, 200, 590, 420)))
    beside = reading._on_pages(project.canvases[0], DetectedText((10, 400, 100, 440), (0, 380, 140, 460)))

    assert narrow is not None and narrow.area == (150, 320, 450, 580)
    assert crossing is not None and crossing.area == (150, 200, 450, 420)
    assert beside is None


def test_late_failure_does_not_mark_an_edited_translation(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", source_text="FIXED")
    models.answers = lambda line: None
    models.on_translate = lambda: project.edit("Ch.1", "r0001", translation="我的译文")

    _run(project, models)

    region = project.region("Ch.1", "r0001")
    assert region.translation == "我的译文"
    assert region_issues(project, project.canvases[0], region, font) == ()


def test_changing_the_kind_does_not_question_a_typed_translation(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", translation="砰")
    project.edit("Ch.1", "r0001", kind="sfx")
    project.edit("Ch.1", "r0002", kind="sfx")
    _run(project, models)

    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ()
    assert [(line.text, line.kind) for line in models.batches[-1][0]] == [("ACROSS", "sfx")]


def _again(project: ComicProject, stages: ComicStages, result: str, *region_ids: str, canvas_id: str = "Ch.1") -> bool:
    only = frozenset((canvas_id, region_id) for region_id in region_ids)
    return asyncio.run(run_comic(project, stages, only=only, again=result))


def test_a_typed_text_is_replaced_only_by_a_new_result_that_was_asked_for(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", source_text="MINE", translation="我的译文")
    models.answers = lambda line: None
    assert _again(project, models.stages(), "translation", "r0001")
    models.answers = lambda line: "机器"
    _run(project, models)
    region = project.region("Ch.1", "r0001")
    assert (region.source_text, region.translation, region.locked) == ("MINE", "我的译文", ("source_text", "translation"))

    assert _again(project, models.stages(), "translation", "r0001")
    region = project.region("Ch.1", "r0001")
    assert (region.translation, region.locked, region.errors) == ("机器", ("source_text",), {})
    assert _again(project, models.stages(), "source_text", "r0001")
    region = project.region("Ch.1", "r0001")
    assert (region.source_text, region.translation, region.locked) == ("HELLO", "机器", ())


def test_what_is_typed_while_a_new_translation_is_made_stays(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", translation="一")
    models.on_translate = lambda: project.edit("Ch.1", "r0001", translation="二")
    asked = len(models.batches)
    assert _again(project, models.stages(), "translation", "r0001")
    assert (project.region("Ch.1", "r0001").translation, len(models.batches)) == ("二", asked + 1)


def test_a_failed_second_try_leaves_a_good_translation_in_use(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    models.answers = lambda line: None
    assert _again(project, models.stages(), "translation", "r0001")
    region = project.region("Ch.1", "r0001")
    assert region.is_current("translation") and "translation" in region.errors
    assert is_drawable(project, project.canvases[0], region, font)


def test_a_typed_sound_without_an_original_survives_another_try(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    project.edit("Ch.1", "r0001", source_text="", translation="砰")
    asked = len(models.batches)
    assert _again(project, models.stages(), "translation", "r0001")
    region = project.region("Ch.1", "r0001")
    assert (region.translation, len(models.batches)) == ("砰", asked)
    assert is_drawable(project, project.canvases[0], region, font)


def test_a_box_deleted_during_a_run_is_not_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "TRANSLATION_BATCH", 1)
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    models.on_translate = lambda: project.set_removed("Ch.1", "r0003", True) and None
    _run(project, models)
    assert [line.text for lines, _ in models.batches for line in lines] == ["HELLO", "ACROSS"]
    assert project.patch_path(project.region("Ch.1", "r0003")) is None


def test_paged_comics_share_batches_and_context_across_pages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "TRANSLATION_BATCH", 2)
    root = tmp_path / "book"
    root.mkdir()
    for index, width in enumerate(TEXTS, 1):
        _picture((400, 300), [(100, 100, 100 + width, 140)]).save(root / f"{index}.png")
    models = FakeModels(TEXTS)
    project = _project(tmp_path, root, PAGED)
    _run(project, models)

    assert [[line.text for line in lines] for lines, _ in models.batches] == [["HELLO", "ACROSS"], ["BYE"]]
    assert [(line.text, line.translation) for line in models.batches[1][1]] == [("HELLO", "译HELLO"), ("ACROSS", "译ACROSS")]
    assert [project.region(f"{n}.png", "r0001").translation for n in (1, 2, 3)] == ["译HELLO", "译ACROSS", "译BYE"]


@pytest.mark.parametrize("problem", ["stop", "failure"])
def test_finished_windows_of_a_long_strip_are_not_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    monkeypatch.setattr(reading, "STRIP_WINDOW_PX", 700)
    monkeypatch.setattr(reading, "STRIP_WINDOW_OVERLAP_PX", 200)
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    real, seen = _Detector.detect, []

    def third_fails(self: _Detector, image: Image.Image) -> list[DetectedText]:
        seen.append(image.size)
        if problem == "failure" and len(seen) == 2:
            raise ComicStageError("busy")
        return real(self, image)

    monkeypatch.setattr(_Detector, "detect", third_fails)
    _run(project, models, lambda: problem == "stop" and len(seen) == 2)
    windows = len(reading._windows(project.canvases[0], STRIP))
    first = len(seen)
    _run(project, models)

    assert len(seen) - first == (windows - 2 if problem == "stop" else 1)
    assert [r.source_text for r in project.state("Ch.1").regions] == ["HELLO", "ACROSS", "BYE"]


def test_missing_erased_picture_is_reported_and_made_again(tmp_path: Path, font: Path) -> None:
    root = _strip(tmp_path)
    project = _project(tmp_path, root)
    _run(project, FakeModels(TEXTS, lambda line: "好"))
    for asset in (tmp_path / "task" / "assets").iterdir():
        asset.unlink()
    region = project.region("Ch.1", "r0001")
    assert region_issues(project, project.canvases[0], region, font) == ("not_erased",)
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)

    _run(project, FakeModels(TEXTS))
    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ()


def test_edits_from_the_page_survive_a_busy_run(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    page = ComicProject.open(tmp_path / "task")
    region = project.region("Ch.1", "r0002")

    def job() -> None:
        for index in range(60):
            project.save_result("Ch.1", "r0002", "source_text", f"RUN{index}", region.basis("source_text"))

    worker = threading.Thread(target=job)
    worker.start()
    for index in range(60):
        page.edit("Ch.1", "r0001", translation=f"第{index}次")
        page.edit("Ch.1", "r0002", keep_original=False)
    worker.join()

    assert project.region("Ch.1", "r0001").translation == "第59次"
    assert project.region("Ch.1", "r0002").source_text == "RUN59"
    assert "keep_original" in project.region("Ch.1", "r0002").locked


def test_a_book_in_one_long_folder_stays_fast(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    page = Image.new("RGB", (40, 40), PAPER)
    for index in range(600):
        page.save(root / f"{index}.png")
    project = _project(tmp_path, root)
    boxes = [(5, top, 35, top + 8) for top in range(0, 24000, 10)]
    project.save_detection("", [Region(f"r{n}", box, box, patch="p.png") for n, box in enumerate(boxes)])
    started = time.perf_counter()
    for number in range(200):
        project.save_result("", f"r{number}", "translation", "好", project.region("", f"r{number}").basis("translation"))
    RenderedPages(project, font)

    assert time.perf_counter() - started < 10


def test_kept_regions_cost_nothing(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    box = (90, 90, 210, 150)
    project.save_detection("Ch.1", [Region("r0001", box, box)])
    project.edit("Ch.1", "r0001", keep_original=True)
    models = FakeModels(TEXTS)
    _run(project, models)

    assert (models.recognized, models.batches) == (0, [])


@pytest.mark.parametrize("answer", [7, "  ", ["好"]])
def test_translation_that_is_not_text_fails_only_that_line(tmp_path: Path, answer: object) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    _run(project, FakeModels(TEXTS, lambda line: answer if line.text == "HELLO" else "好"))

    first, second, _ = project.state("Ch.1").regions
    assert (first.translation, list(first.errors)) == (None, ["translation"])
    assert (second.translation, second.errors) == ("好", {})


def test_two_texts_in_one_balloon_are_both_readable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    balloon = (20, 20, 380, 240)
    found = [DetectedText((100, 60, 200, 100), balloon), DetectedText((100, 160, 220, 200), balloon)]
    monkeypatch.setattr(_Detector, "detect", lambda self, image: found)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("A"))
    _run(project, FakeModels(TEXTS))

    first, second = project.state("Ch.1").regions
    assert (first.area, second.area) == ((20, 20, 380, 130), (20, 130, 380, 240))


@pytest.mark.parametrize("mode", ["RGBA", "LA"])
def test_transparent_pages_are_read_on_white(tmp_path: Path, mode: str) -> None:
    root = tmp_path / "book"
    root.mkdir()
    page = Image.new(mode, (20, 20), (0,) * len(mode))
    page.save(root / "1.png")
    project = _project(tmp_path, root, PAGED)

    assert PageReader(project.folder).crop(project.canvases[0], (0, 0, 20, 20)).getpixel((5, 5)) == PAPER


def test_half_a_character_from_a_model_fails_only_that_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels({**TEXTS, 140: "BYE\ud83d"}, lambda line: "好\ud83d" if line.text == "HELLO" else "好")
    assert _run(project, models)

    first, second, third = project.state("Ch.1").regions
    assert (list(first.errors), second.translation, list(third.errors)) == (["translation"], "好", ["source_text"])
    with pytest.raises(ComicProjectError, match="broken characters"):
        project.edit("Ch.1", "r0002", translation="好\ud83d")


def test_clearing_the_source_removes_the_machine_translation(tmp_path: Path, font: Path) -> None:
    root = _strip(tmp_path)
    project = _project(tmp_path, root)
    _run(project, FakeModels(TEXTS, lambda line: "好"))
    for region in project.state("Ch.1").regions:
        project.edit("Ch.1", region.id, source_text="")
    region = project.region("Ch.1", "r0001")

    assert region_issues(project, project.canvases[0], region, font) == ("no_text_found",)
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)


@pytest.mark.parametrize(
    "change",
    [
        lambda project: project.edit("Ch.1", "r0001", kind="sfx"),
        lambda project: project.edit("Ch.1", "r0001", source_text="NEW"),
    ],
)
def test_machine_translation_of_old_input_is_marked_until_the_next_run(
    tmp_path: Path, font: Path, change: Callable[[ComicProject], Region]
) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS, lambda line: "好")
    _run(project, models)
    change(project)
    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ("outdated",)

    _run(project, models)
    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ()


def test_one_step_succeeding_does_not_hide_the_failure_of_another(
    tmp_path: Path, font: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS, lambda line: "好")
    _run(project, models)
    left, top, right, bottom = project.region("Ch.1", "r0001").box
    project.move("Ch.1", "r0001", box=(left - 2, top, right, bottom))
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: None)
    _run(project, models)

    issues = region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font)
    assert issues == ("failed: the recognizer returned no text", "outdated")


def test_edits_made_during_a_run_reach_the_batches_still_to_come(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "TRANSLATION_BATCH", 1)
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)

    def edit() -> None:
        if len(models.batches) == 1:
            project.edit("Ch.1", "r0002", translation="我的译文")
            project.edit("Ch.1", "r0003", source_text="LATER")

    models.on_translate = edit
    _run(project, models)

    assert [line.text for lines, _ in models.batches for line in lines] == ["HELLO", "LATER"]
    assert [r.translation for r in project.state("Ch.1").regions] == ["译HELLO", "我的译文", "译LATER"]


def test_separating_texts_never_leaves_part_of_one_behind() -> None:
    random = Random(7)
    for _ in range(3000):
        texts = []
        for _ in range(random.randint(2, 7)):
            left, top = random.randint(0, 200), random.randint(0, 200)
            box = (left, top, left + random.randint(5, 120), top + random.randint(5, 120))
            room = random.randint(0, 60)
            texts.append(DetectedText(box, (box[0] - room, box[1] - room, box[2] + room, box[3] + room)))
        result = reading._separate(texts)
        for index, text in enumerate(result):
            assert reading.overlap(text.box, text.area) == text.box
            assert all(reading.overlap(text.area, other.area) is None for other in result[index + 1 :])
        for text in texts:
            covered = [reading.overlap(text.box, other.box) for other in result]
            assert max(reading.area(box) for box in covered if box) >= 0.8 * reading.area(text.box)


def test_damaged_erased_picture_is_named_and_made_again(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    _run(project, models)
    path = project.patch_path(project.region("Ch.1", "r0001"))
    assert path is not None
    path.write_bytes(path.read_bytes()[:40])
    with pytest.raises(ComicProjectError, match="r0001 is damaged"):
        export_comic(project, tmp_path / "out", font)

    _run(project, models)
    assert export_comic(project, tmp_path / "out", font).is_dir()


def test_texts_that_barely_touch_stay_two_texts() -> None:
    upper = DetectedText((100, 100, 200, 151), (90, 90, 210, 160))
    lower = DetectedText((100, 150, 200, 200), (90, 140, 210, 210))
    found = [upper]
    reading._merge(found, lower)

    assert found == [upper, lower]
    assert [text.box for text in reading._separate(found)] == [(100, 100, 200, 150), (100, 150, 200, 200)]


@pytest.mark.parametrize(
    ("text", "lines"),
    [
        ("有点难选，是不是？", ("有点难选，", "是不是？")),
        ("就选这个吧，我知道你喜欢这个颜色。", ("就选这个吧，", "我知道你喜欢", "这个颜色。")),
        ("好\n有点难选，是不是？", ("好", "有点难选，是不是？")),
        ("好", ("好",)),
    ],
)
def test_lines_are_broken_into_even_lengths(font: Path, text: str, lines: tuple[str, ...]) -> None:
    assert fit_text(text, (250, 300), Face(font), 30).lines == lines


class _PictureReader(_Stage):
    def __init__(self, models: FakeModels, answers: dict[int, Recognized]) -> None:
        super().__init__(models)
        self.answers = answers
        self.asked: list[int] = []

    async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
        self.asked.append(len(pictures))
        return self.answers


def _run_unsure(project: ComicProject, models: FakeModels, picture_reader: _PictureReader | None) -> bool:
    return asyncio.run(run_comic(project, replace(models.stages(), picture_reader=picture_reader)))


def test_unsure_readings_are_looked_at_again_once(
    tmp_path: Path, font: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    readings = iter([Recognized("HELLO", 0.95), Recognized("Gralo", 0.6), Recognized("", 0.0)])
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: next(readings))
    models = FakeModels(TEXTS)
    second = _PictureReader(models, {0: Recognized("Grab", kind="sfx"), 1: Recognized("", kind="dialogue")})
    _run_unsure(project, models, second)
    _run_unsure(project, models, second)

    assert second.asked == [2]
    assert models.released.index("_PictureReader") < models.released.index("_Translator")
    sure, sound = project.state("Ch.1").regions
    assert sure.source_text == "HELLO"
    assert (sound.source_text, sound.kind, sound.translation) == ("Grab", "sfx", "译Grab")
    nothing = project.state("Ch.1", with_removed=True).regions[2]
    assert region_issues(project, project.canvases[0], nothing, font) == ("no_text_found",)


def test_a_box_without_text_goes_away_unless_a_person_touched_it_or_nobody_is_sure(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    box = (20, 20, 80, 80)
    project.save_detection("Ch.1", [Region(f"r{number}", box, box) for number in range(7)])

    def read(region_id: str, text: str = "", confidence: float = 1.0) -> None:
        basis = project.region("Ch.1", region_id).basis("source_text")
        project.save_result("Ch.1", region_id, "source_text", text, basis, confidence=confidence)

    def shown() -> list[str]:
        return [region.id for region in project.state("Ch.1").regions]

    assert len(shown()) == 7
    read("r0")
    read("r1", confidence=0.0)
    read("r2", "HI")
    project.move("Ch.1", "r3", box=(30, 30, 90, 90))
    read("r3")
    project.edit("Ch.1", "r4", keep_original=True)
    project.edit("Ch.1", "r5", source_text="")
    basis = project.region("Ch.1", "r6").basis("source_text")
    project.save_failure("Ch.1", "r6", "source_text", "no answer", basis)
    drawn = project.add_region("Ch.1", (100, 100, 160, 160), lambda regions: regions).id
    read(drawn)
    assert sorted(shown()) == ["r1", "r2", "r3", "r4", "r5", "r6", drawn]

    scenes_before = project.state("Ch.1", with_removed=True).regions
    assert len(scenes_before) == 8


def _overlapping(tmp_path: Path) -> ComicProject:
    root = tmp_path / "pages"
    root.mkdir()
    for number in range(6):
        _picture((400, 300), [(100, 30, 200, 70), (100, 150, 200, 190)]).save(root / f"{number}.png")
    return _project(tmp_path, root, layout=PAGED)


def test_a_page_is_read_and_looked_at_while_others_are_still_searched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reading, "PICTURES_PER_LOOK", 2)
    project = _overlapping(tmp_path)
    looked, searched_on = threading.Event(), threading.Event()
    seen = itertools.count()
    real = _Detector.detect

    def detect(self: _Detector, image: Image.Image) -> list[DetectedText]:
        # The last page is not found before the first ones have been looked at.
        number = next(seen)
        if number == 2:
            searched_on.set()
        assert number < 5 or looked.wait(10)
        return real(self, image)

    def recognize(self: _Recognizer, image: Image.Image, language: Language) -> Recognized:
        assert searched_on.wait(10)
        return Recognized("U", 0.6)

    class Reader(_PictureReader):
        async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
            looked.set()
            return await super().read(pictures, language)

    monkeypatch.setattr(_Detector, "detect", detect)
    monkeypatch.setattr(_Recognizer, "recognize", recognize)
    models = FakeModels(TEXTS)
    reader = Reader(models, {0: Recognized("A"), 1: Recognized("B")})
    steps: list[tuple[str, int, int]] = []
    stages = replace(models.stages(), picture_reader=reader, find_at_once=2, read_at_once=2)
    assert asyncio.run(run_comic(project, stages, report=lambda *step: steps.append(step), until="read"))

    assert reader.asked == [2] * 6
    texts = [region for canvas in project.canvases for region in project.state(canvas.id).regions]
    assert sorted(text.source_text for text in texts) == ["A"] * 6 + ["B"] * 6
    assert [text.confidence for text in texts] == [1.0] * 12
    names = [name for name, _, _ in steps]
    assert names == sorted(names)
    found = dict.fromkeys(step for step in steps if step[0] == "find")
    assert list(found) == [("find", done, 6) for done in range(6)]
    assert all(done < total for _, done, total in steps)
    done = [done for name, done, _ in steps if name == "read"]
    assert done == sorted(done)


def test_unsure_texts_of_several_pages_share_a_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _overlapping(tmp_path)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.6))
    models = FakeModels(TEXTS)
    reader = _PictureReader(models, {})
    asyncio.run(run_comic(project, replace(models.stages(), picture_reader=reader), until="read"))
    assert sorted(reader.asked) == [2, 5, 5]


def test_the_models_on_this_computer_do_not_wait_for_the_one_online(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reading, "PICTURES_PER_LOOK", 100)
    project = _overlapping(tmp_path)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.6))
    models = FakeModels(TEXTS)
    released: list[list[str]] = []

    class Reader(_PictureReader):
        async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
            released.append(sorted(models.released))
            return {}

    asyncio.run(run_comic(project, replace(models.stages(), picture_reader=Reader(models, {})), until="read"))
    assert released == [["_Detector", "_Recognizer"]]


def test_an_error_lets_what_has_begun_finish_and_begins_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reading, "PICTURES_PER_LOOK", 1)
    project = _overlapping(tmp_path)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.6))
    models = FakeModels(TEXTS)

    class Reader(_PictureReader):
        async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
            self.asked.append(1)
            if len(self.asked) == 1:
                raise RuntimeError("no more credit")
            await asyncio.sleep(0.05)
            return {0: Recognized("SEEN")}

    reader = Reader(models, {})
    stages = replace(models.stages(), picture_reader=reader, look_at_once=3)
    with pytest.raises(RuntimeError, match="no more credit"):
        asyncio.run(run_comic(project, stages, until="read"))
    texts = [region.source_text for canvas in project.canvases for region in project.state(canvas.id).regions]
    assert len(reader.asked) <= 3
    assert texts.count("SEEN") == len(reader.asked) - 1
    assert set(models.released) >= {"_Detector", "_Recognizer", "Reader"}

    asyncio.run(run_comic(project, stages, until="read"))
    texts = [region.source_text for canvas in project.canvases for region in project.state(canvas.id).regions]
    assert texts == ["SEEN"] * 12


def test_a_stop_while_reading_loses_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _overlapping(tmp_path)
    models = FakeModels(TEXTS)
    stages = replace(models.stages(), find_at_once=2, read_at_once=2)
    assert not asyncio.run(run_comic(project, stages, lambda: models.recognized >= 3, until="read"))
    read = [region for canvas in project.canvases for region in project.state(canvas.id).regions if region.source_text]
    assert 3 <= len(read) == models.recognized <= 4

    assert asyncio.run(run_comic(project, stages, until="read"))
    assert (models.detected, models.recognized) == (6, 12)


def test_a_box_deleted_or_typed_while_others_are_looked_at_is_not_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(reading, "PICTURES_PER_LOOK", 1)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.6))
    project = _project(tmp_path, _strip(tmp_path))

    class Reader(_PictureReader):
        async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
            project.set_removed("Ch.1", "r0002", True)
            project.edit("Ch.1", "r0003", source_text="MINE")
            return await super().read(pictures, language)

    models = FakeModels(TEXTS)
    reader = Reader(models, {0: Recognized("GRAB")})
    assert _run_unsure(project, models, reader)
    assert reader.asked == [1]


def test_unsure_reading_without_a_better_answer_leaves_the_picture_alone(
    tmp_path: Path, font: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _strip(tmp_path)
    project = _project(tmp_path, root)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.6))
    models = FakeModels(TEXTS, lambda line: "好")
    _run_unsure(project, models, _PictureReader(models, {}))

    region = project.region("Ch.1", "r0001")
    issues = region_issues(project, project.canvases[0], region, font)
    assert issues == ("failed: the picture reader gave no answer", "unsure_reading")
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)

    project.edit("Ch.1", "r0001", source_text="YOU", translation="你")
    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ()


def test_kind_chosen_by_a_person_is_not_changed_by_the_picture_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.6))
    models = FakeModels(TEXTS)
    _run_unsure(project, models, None)
    project.edit("Ch.1", "r0001", kind="sign")
    _run_unsure(project, models, _PictureReader(models, {0: Recognized("GRAB", kind="sfx")}))

    region = project.region("Ch.1", "r0001")
    assert (region.kind, region.source_text) == ("sign", "GRAB")


def test_typed_translation_is_drawn_even_if_the_original_could_not_be_read(
    tmp_path: Path, font: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _strip(tmp_path)
    project = _project(tmp_path, root)
    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("", 0.0))
    _run(project, FakeModels(TEXTS))
    project.edit("Ch.1", "r0001", translation="轰")
    _run(project, FakeModels(TEXTS))

    assert region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font) == ()
    assert _tree(export_comic(project, tmp_path / "out", font)) != _tree(root)


def test_many_texts_that_cannot_be_parted_become_one() -> None:
    texts = [DetectedText((0, y, 50, y + 40), (0, y, 50, y + 40)) for y in range(300)]
    assert [text.box for text in reading._separate(texts)] == [(0, 0, 50, 339)]


class _Painter(_Stage):
    def __init__(self, models: FakeModels, paint: Callable[[Image.Image], Image.Image], font: Path) -> None:
        super().__init__(models)
        self.paint = paint
        self.font = font
        self.asked: list[tuple[str, tuple[int, int]]] = []

    async def remove_text(self, picture: Image.Image, text: str, box: tuple[int, int, int, int]) -> Image.Image:
        self.asked.append((text, picture.size))
        return self.paint(picture)


def _busy_project(tmp_path: Path, texts: int = 1, page: str = "1.png") -> tuple[ComicProject, Path]:
    root = tmp_path / "book"
    root.mkdir(parents=True)
    picture = Image.new("RGB", (600, 900), PAPER)
    for y in range(0, 900, 6):
        ImageDraw.Draw(picture).line((0, y, 600, y), fill=ART, width=3)
    for index in range(texts):
        ImageDraw.Draw(picture).rectangle((200, 400 + 300 * index, 299, 439 + 300 * index), fill=INK)
    picture.save(root / page)
    return _project(tmp_path, root), root


def _without_ink(picture: Image.Image) -> Image.Image:
    clean = picture.copy()
    for block in _blocks(picture):
        ImageDraw.Draw(clean).rectangle(_grow(block, 1), fill=ART)
    return clean


def _painted_stages(models: FakeModels, painter: _Painter) -> ComicStages:
    return replace(models.stages(), painter=painter, font_path=painter.font)


def _run_painted(project: ComicProject, models: FakeModels, painter: _Painter) -> bool:
    return asyncio.run(run_comic(project, _painted_stages(models, painter)))


def test_the_same_word_beside_it_may_be_painted_away_too(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    picture = Image.new("RGB", (600, 900), PAPER)
    for y in range(0, 900, 6):
        ImageDraw.Draw(picture).line((0, y, 600, y), fill=ART, width=3)
    for top in (400, 520):
        ImageDraw.Draw(picture).rectangle((200, top, 299, top + 39), fill=INK)
    picture.save(root / "1.png")
    project = _project(tmp_path, root)
    models = FakeModels({100: "BADUM"}, lambda line: "扑通")
    painter = _Painter(models, _without_ink, font)
    assert _run_painted(project, models, painter)
    assert len(painter.asked) == 2 and _unpainted(project) == []

    def ruined(shown: Image.Image) -> Image.Image:
        clean = _without_ink(shown)
        ImageDraw.Draw(clean).rectangle((0, 0, 100, 100), fill=INK)
        return clean

    worse = _Painter(models, ruined, font)
    first = project.state("").regions[0]
    _again(project, _painted_stages(models, worse), "patch", first.id, canvas_id="")
    assert "around the text" in project.region("", first.id).errors["patch"]


@pytest.mark.parametrize("beside", [(0, 0, 200, 200), (-50, -50, 900, 900), (5000, 5000, 5100, 5100)])
def test_a_text_that_covers_the_whole_cutout_does_not_switch_the_check_off(beside: tuple[int, int, int, int]) -> None:
    picture = Image.new("RGB", (200, 200), ART)
    ImageDraw.Draw(picture).rectangle((80, 90, 120, 110), fill=INK)
    clean = Image.new("RGB", (200, 200), ART)
    painting = painted_patch(picture, clean, (70, 80, 130, 120), [beside])
    assert (painting.box, painting.problem) == ((70, 80, 130, 120), "")
    ImageDraw.Draw(clean).rectangle((0, 0, 60, 60), fill=INK)
    assert "around the text" in painted_patch(picture, clean, (70, 80, 130, 120), [beside]).problem


def _shown(picture: Image.Image, painting: Painting) -> Image.Image:
    return put_on(picture, (0, 0, *picture.size), painting.picture, painting.box)


def _furthest(one: Image.Image, other: Image.Image) -> int:
    return max(high for _, high in ImageChops.difference(one, other).getextrema())


def test_strokes_that_leave_the_box_go_too_and_words_beside_it_stay() -> None:
    clean = Image.new("RGB", (400, 400), ART)
    picture = clean.copy()
    draw = ImageDraw.Draw(picture)
    draw.rectangle((120, 150, 280, 250), fill=INK)
    draw.rectangle((118, 122, 281, 150), fill=INK)
    draw.rectangle((284, 110, 300, 260), fill=INK)
    box, beside = (110, 145, 282, 255), (284, 110, 301, 261)
    painting = painted_patch(picture, clean, box, [beside])
    assert painting.problem == "" and painting.box[1] < 122 and painting.box[3] == 255
    shown = _shown(picture, painting)
    left = (0, 0, 283, 400)
    assert _furthest(shown.crop(left), clean.crop(left)) <= 10
    assert shown.crop(beside).tobytes() == picture.crop(beside).tobytes()


def test_a_change_that_does_not_come_from_the_text_is_still_refused_and_left_out() -> None:
    clean = Image.new("RGB", (400, 400), ART)
    picture = clean.copy()
    ImageDraw.Draw(picture).rectangle((120, 150, 280, 250), fill=INK)
    ImageDraw.Draw(clean).rectangle((130, 262, 270, 330), fill=PAPER)
    painting = painted_patch(picture, clean, (110, 145, 290, 255))
    assert "around the text" in painting.problem and painting.box == (110, 145, 290, 255)
    assert _furthest(_shown(picture, painting), Image.new("RGB", (400, 400), ART)) <= 3


def test_a_change_that_goes_on_far_from_the_text_is_refused() -> None:
    clean = Image.new("RGB", (400, 400), ART)
    picture = clean.copy()
    ImageDraw.Draw(picture).rectangle((120, 150, 280, 250), fill=INK)
    ImageDraw.Draw(picture).rectangle((180, 250, 230, 399), fill=INK)
    assert "around the text" in painted_patch(picture, clean, (110, 145, 290, 255)).problem


def test_a_failed_repainting_leaves_the_picture_that_was_paid_for(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    _run_painted(project, models, _Painter(models, _without_ink, font))
    (region,) = project.state("").regions
    before = project.patch_path(region)
    refused = _Painter(models, lambda picture: picture, font)
    _again(project, _painted_stages(models, refused), "patch", region.id, canvas_id="")
    _run_painted(project, models, refused)
    assert len(refused.asked) == 1
    region = project.region("", region.id)
    assert project.patch_path(region) == before is not None
    assert "patch" in region.errors


def _without_ink_but_changed(picture: Image.Image) -> Image.Image:
    changed = _without_ink(picture)
    ImageDraw.Draw(changed).rectangle((0, 0, 150, 150), fill=PAPER)
    return changed


def test_a_text_erased_beside_another_does_not_come_back(tmp_path: Path, font: Path) -> None:
    root = tmp_path / "book"
    root.mkdir()
    picture = Image.new("RGB", (600, 600), PAPER)
    draw = ImageDraw.Draw(picture)
    draw.rectangle((100, 100, 199, 139), fill=INK)
    draw.rectangle((230, 100, 329, 139), fill=INK)
    picture.save(root / "1.png")
    project = _project(tmp_path, root)
    canvas = project.canvases[0]
    boxes = ((95, 95, 215, 145), (180, 95, 335, 145))
    project.save_detection(canvas.id, [Region(f"r{n}", box, (400, 400, 500, 500)) for n, box in enumerate(boxes)])
    for n, ink in enumerate(((100, 100, 199, 139), (230, 100, 329, 139))):
        region = project.region(canvas.id, f"r{n}")
        patch = picture.copy()
        # A painter draws the other text again, a hair off.
        patch = patch.point(lambda value: min(255, value + 9))
        ImageDraw.Draw(patch).rectangle(ink, fill=PAPER)
        patch.crop(region.box).save(project.directory / "assets" / f"{n}.png")
        project.save_patch(canvas.id, region.id, f"{n}.png", region.box, region.basis("patch"))
        project.edit(canvas.id, region.id, source_text="GRAB", translation="抓")
    out = RenderedPages(project, font)["1.png"].convert("RGB")
    assert out.crop((0, 0, 600, 390)).getcolors() == [(600 * 390, PAPER)]


def test_a_painting_that_was_not_taken_can_still_be_used(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    _run_painted(project, models, _Painter(models, _without_ink_but_changed, font))
    (region,) = project.state("").regions
    assert project.patch_path(region) is None and project.refused_path(region) is not None
    assert "not_repainted" in region_issues(project, project.canvases[0], region, font)

    # A call that costs nothing and brings nothing leaves it there.
    with pytest.raises(PainterUnavailable):
        _again(project, _painted_stages(models, _Painter(models, _unreachable, font)), "patch", region.id, canvas_id="")
    project.drop_unused_pictures()
    assert project.refused_path(project.region("", region.id)) is not None

    project.use_refused("", region.id)
    project.drop_unused_pictures()
    region = project.region("", region.id)
    assert project.patch_path(region) is not None and project.refused_path(region) is None
    assert region_issues(project, project.canvases[0], region, font) == ()
    out = Image.open(export_comic(project, tmp_path / "out", font) / "1.png").convert("RGB")
    # Only the text was taken from it.
    assert out.crop((0, 0, 600, 380)).tobytes() == PageReader(project.folder).crop(project.canvases[0], (0, 0, 600, 380)).tobytes()
    with pytest.raises(ComicProjectError):
        project.use_refused("", region.id)


def _unreachable(picture: Image.Image) -> Image.Image:
    raise PainterUnavailable("no connection")


def test_a_refused_painting_is_gone_when_the_box_moves_or_a_new_one_succeeds(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    _run_painted(project, models, _Painter(models, _without_ink_but_changed, font))
    (before,) = project.state("").regions
    project.move("", before.id, (before.box[0] - 5, *before.box[1:]))
    assert project.refused_path(project.region("", before.id)) is None
    project.move("", before.id, before.box)
    assert project.refused_path(project.region("", before.id)) is not None
    _again(project, _painted_stages(models, _Painter(models, _without_ink, font)), "patch", before.id, canvas_id="")
    after = project.region("", before.id)
    assert project.patch_path(after) is not None and project.refused_path(after) is None and not after.errors


def test_text_on_artwork_is_painted_away_once_and_lettered_with_an_outline(tmp_path: Path, font: Path) -> None:
    project, root = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    painter = _Painter(models, _without_ink, font)
    _run_painted(project, models, painter)
    _run_painted(project, models, painter)
    assert painter.asked == [("GRAB", (420, 420))]

    region = project.state("").regions[0]
    assert region_issues(project, project.canvases[0], region, font) == ()
    out = Image.open(export_comic(project, tmp_path / "out", font) / "1.png").convert("RGB")
    before = Image.open(root / "1.png").convert("RGB")
    colours = {colour for _, colour in out.crop(region.area).getcolors(100000)}
    assert INK in colours and (255, 255, 255) in colours
    changed = ImageChops.difference(before, out).getbbox()
    assert changed is not None and reading.overlap(changed, region.area) == changed


@pytest.mark.parametrize(
    "paint",
    [
        lambda picture: Image.new("RGB", picture.size, ART),
        lambda picture: _without_ink(picture).resize((99, 99)),
        lambda picture: picture,
    ],
)
def test_painting_that_changed_too_much_is_refused_and_not_paid_for_again(
    tmp_path: Path, font: Path, paint: Callable[[Image.Image], Image.Image]
) -> None:
    project, root = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    painter = _Painter(models, paint, font)
    _run_painted(project, models, painter)
    _run_painted(project, models, painter)
    assert len(painter.asked) == 1
    assert _tree(export_comic(project, tmp_path / "out", font)) == _tree(root)
    region = project.state("").regions[0]
    assert "the painter" in region.errors["patch"]

    _again(project, _painted_stages(models, painter), "patch", region.id, canvas_id="")
    assert len(painter.asked) == 2


def test_painter_is_not_asked_about_flat_or_unsure_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, font: Path
) -> None:
    flat = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    painter = _Painter(models, _without_ink, font)
    _run_painted(flat, models, painter)

    monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("U", 0.5))
    unsure, _ = _busy_project(tmp_path / "two")
    _run_painted(unsure, models, painter)
    assert painter.asked == []


@pytest.mark.parametrize("state", ["erased", "unsure", "does_not_fit", "typed"])
def test_a_person_can_have_any_text_painted(state: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, font: Path) -> None:
    if state == "unsure":
        monkeypatch.setattr(_Recognizer, "recognize", lambda self, image, language: Recognized("GRAB", 0.5))
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "放不下的长句子" * 90 if state == "does_not_fit" else "抓")
    _run(project, models)
    (region,) = project.state("").regions
    assert project.patch_path(region) is None
    if state == "typed":
        project.edit("", region.id, translation="手写")
    if state == "erased":
        _again(project, _painted_stages(models, _Painter(models, _without_ink, font)), "patch", region.id, canvas_id="")
    painter = _Painter(models, _without_ink, font)
    _again(project, _painted_stages(models, painter), "patch", region.id, canvas_id="")
    assert len(painter.asked) == 1
    assert project.patch_path(project.region("", region.id)) is not None


def test_a_page_that_cannot_change_is_never_paid_for(tmp_path: Path, font: Path) -> None:
    project, root = _busy_project(tmp_path)
    Image.open(root / "1.png").convert("P", palette=Image.Palette.ADAPTIVE).save(root / "1.png")
    project = _project(tmp_path / "again", root)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    _run(project, models)
    (region,) = project.state("").regions
    assert region.translation and "page_read_only" in region_issues(project, project.canvases[0], region, font)
    painter = _Painter(models, _without_ink, font)
    _again(project, _painted_stages(models, painter), "patch", region.id, canvas_id="")
    assert painter.asked == []


@pytest.mark.parametrize("refusal", [None, PictureNotAccepted("too small")])
def test_a_painting_that_failed_is_told_apart_and_can_be_asked_for_again(
    refusal: Exception | None, tmp_path: Path, font: Path
) -> None:
    def fail(picture: Image.Image) -> Image.Image:
        if refusal:
            raise refusal
        return picture

    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    _run(project, models)
    canvas = project.canvases[0]
    (region,) = project.state("").regions
    assert region_issues(project, canvas, region, font)[-1] == "not_erased"
    _again(project, _painted_stages(models, _Painter(models, fail, font)), "patch", region.id, canvas_id="")
    assert region_issues(project, canvas, project.region("", region.id), font)[-1] == "not_repainted"
    _again(project, _painted_stages(models, _Painter(models, _without_ink, font)), "patch", region.id, canvas_id="")
    assert region_issues(project, canvas, project.region("", region.id), font) == ()


def _written(source: str, target: str = "zh", layout: str = "paged") -> ComicSettings:
    return ComicSettings(Language(source), layout, target_language=Language(target))


@pytest.mark.parametrize(
    ("text", "source", "target", "expected"),
    [
        ("别跟我套近乎！", "kr", "zh", True),
        ("别跟我套近乎！", "en", "zh", True),
        ("OK，走吧", "en", "zh", True),
        ("GRAB", "kr", "zh", False),
        ("SITIZEN 表", "en", "zh", False),
        ("I REALLY CAN'T 这个加班班次我实在推不掉……", "en", "zh", False),
        ("주윤아", "kr", "zh", False),
        ("주윤 是谁", "kr", "zh", False),
        ("……！", "kr", "zh", False),
        ("先輩！", "ja", "zh", False),
        ("這樣啊", "zh-Hant", "zh", False),
        ("这样啊", "zh-Hant", "zh", True),
        ("这样啊", "zh", "zh-Hant", False),
        ("這樣啊", "zh", "zh-Hant", True),
        ("TEN BOOK", "kr", "en", True),
        ("TEN 책", "kr", "en", False),
        ("好 OK", "zh", "en", False),
    ],
)
def test_what_is_in_the_target_language_already(text: str, source: str, target: str, expected: bool) -> None:
    assert is_in_target(text, _written(source, target)) is expected


def test_a_text_in_the_target_language_stays_until_a_person_changes_it(tmp_path: Path, font: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    first, second = list(TEXTS)[:2]
    models = FakeModels({**TEXTS, first: "抓住他"})
    _run(project, models)
    canvas = project.canvases[0]
    done, other = (next(r for r in project.state(canvas.id).regions if r.source_text == text) for text in ("抓住他", TEXTS[second]))
    assert (done.translation, done.patch) == (None, "") and other.translation
    assert region_issues(project, canvas, done, font) == () and not is_drawable(project, canvas, done, font)
    assert "抓住他" not in {line.text for lines, _ in models.batches for line in lines}

    project.edit(canvas.id, done.id, translation="别让他跑了")
    _run(project, models)
    done = project.region(canvas.id, done.id)
    assert done.translation == "别让他跑了" and is_drawable(project, canvas, done, font)


def test_an_unavailable_painter_is_no_problem_of_the_text(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    _run_painted(project, models, _Painter(models, _without_ink, font))
    (region,) = project.state("").regions

    def fail(picture: Image.Image) -> Image.Image:
        raise PainterUnavailable("no credit")

    with pytest.raises(PainterUnavailable):
        _again(project, _painted_stages(models, _Painter(models, fail, font)), "patch", region.id, canvas_id="")
    region = project.region("", region.id)
    assert (region.errors, project.patch_path(region) is None) == ({}, False)


@pytest.mark.parametrize(
    ("error", "calls", "reason"),
    [(PainterUnavailable, 3, "background is not"), (RuntimeError, 1, "gone"), (KeyboardInterrupt, 1, "interrupted")],
)
def test_only_calls_that_cost_nothing_are_made_again(
    tmp_path: Path, font: Path, error: type[BaseException], calls: int, reason: str
) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"})

    def fail(picture: Image.Image) -> Image.Image:
        raise error("gone")

    painter = _Painter(models, fail, font)
    for _ in range(3):
        try:
            _run_painted(project, models, painter)
        except error:
            assert models.released[-1] == "_Painter"
    assert len(painter.asked) == calls
    assert reason in project.state("").regions[0].errors["patch"]


class _Service(_Painter):
    """Takes a while for each picture and turns away what is more than it can hold."""

    def __init__(self, models: FakeModels, font: Path, holds: int) -> None:
        super().__init__(models, _without_ink, font)
        self.holds = holds
        self.now = self.most = self.painted = 0
        self.takes = 0.02

    async def remove_text(self, picture: Image.Image, text: str, box: tuple[int, int, int, int]) -> Image.Image:
        if self.now >= self.holds:
            raise PainterBusy("HTTP 429")
        self.now += 1
        self.most = max(self.most, self.now)
        try:
            await asyncio.sleep(self.takes)
            self.painted += 1
            return await super().remove_text(picture, text, box)
        finally:
            self.now -= 1


def _many_to_paint(tmp_path: Path, count: int = 6) -> tuple[ComicProject, FakeModels]:
    root = tmp_path / "book"
    root.mkdir(parents=True)
    for number in range(count):
        _, source = _busy_project(tmp_path / str(number))
        (source / "1.png").rename(root / f"{number:02}.png")
    return _project(tmp_path, root), FakeModels({100: "GRAB"}, lambda line: "抓")


def _run_service(
    project: ComicProject, models: FakeModels, service: _Service, should_stop: Callable[[], bool] = lambda: False
) -> tuple[bool, list[tuple[str, int, int]]]:
    seen: list[tuple[str, int, int]] = []
    stages = replace(_painted_stages(models, service), paint_at_once=4)
    is_done = asyncio.run(run_comic(project, stages, should_stop, lambda *step: seen.append(step)))
    return is_done, [step for step in seen if step[0] == "paint"]


def _unpainted(project: ComicProject) -> list[str]:
    regions = [region for canvas in project.canvases for region in project.state(canvas.id).regions]
    return [region.id for region in regions if project.patch_path(region) is None or region.errors]


@pytest.mark.parametrize("holds", [9, 2, 1])
def test_pictures_are_painted_side_by_side_as_far_as_the_service_goes(tmp_path: Path, font: Path, holds: int) -> None:
    project, models = _many_to_paint(tmp_path, 12)
    service = _Service(models, font, holds)
    service.takes = 0.1
    is_done, steps = _run_service(project, models, service)
    assert is_done and _unpainted(project) == []
    assert (service.most, service.painted) == (min(4, holds), 12)
    assert steps == [("paint", done, 12) for done in range(13)]


def test_a_painter_that_is_no_use_is_not_paid_for_every_text(tmp_path: Path, font: Path) -> None:
    project, models = _many_to_paint(tmp_path, 8)
    service = _Service(models, font, 9)
    service.paint = lambda picture: picture
    with pytest.raises(PainterUnfit, match="painter_unfit"):
        _run_service(project, models, service)
    assert service.painted == 3

    # Going on is a decision of the person; what was refused is not asked for again.
    service.paint = _without_ink
    assert _run_service(project, models, service)[0]
    assert service.painted == 8 and len(_unpainted(project)) == 3


def test_the_other_books_are_finished_without_an_unfit_painter(tmp_path: Path, font: Path) -> None:
    ComicProject.create(tmp_path / "task", tmp_path, ComicSettings(Language.ENGLISH, STRIP), has_books=True)
    for name in ("one", "two"):
        _many_to_paint(tmp_path / name, 5)
        ComicProject.add_book(tmp_path / "task", name, open_comic_folder(tmp_path / name / "book"))
    project = ComicProject.open(tmp_path / "task", ("one", "two"))
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    service = _Service(models, font, 9)
    service.paint = lambda picture: picture
    with pytest.raises(PainterUnfit):
        _run_service(project, models, service)
    regions = [region for canvas in project.canvases for region in project.state(canvas.id).regions]
    assert service.painted == 3 and [region.translation for region in regions] == ["抓"] * 10


@pytest.mark.parametrize("failure", [ComicStageError("no picture"), PictureNotAccepted("bad size")])
def test_a_painter_that_brings_no_picture_is_no_use_either(tmp_path: Path, font: Path, failure: Exception) -> None:
    project, models = _many_to_paint(tmp_path, 8)
    service = _Service(models, font, 9)

    def fail(picture: Image.Image) -> Image.Image:
        raise failure

    service.paint = fail
    with pytest.raises(PainterUnfit):
        _run_service(project, models, service)
    assert service.painted == 3


def test_pictures_against_the_rules_and_single_failures_do_not_stop_the_painter(tmp_path: Path, font: Path) -> None:
    project, models = _many_to_paint(tmp_path, 10)
    service = _Service(models, font, 1)
    answers = iter("xx.xx.uuu.")

    def paint(picture: Image.Image) -> Image.Image:
        answer = next(answers)
        if answer == "u":
            raise PictureUnwelcome("against the rules")
        return _without_ink(picture) if answer == "." else picture

    service.paint = paint
    stages = replace(_painted_stages(models, service), paint_at_once=1)
    assert asyncio.run(run_comic(project, stages))
    assert service.painted == 10


class _Filler(_Stage):
    """Sees every block of ink as text."""

    def __init__(self, models: FakeModels, can_fill: bool = True) -> None:
        super().__init__(models)
        self.can_fill = can_fill
        self.filled = 0
        self.finishing = 0

    def fill(
        self, picture: Image.Image, box: tuple[int, int, int, int], others: Iterable[tuple[int, int, int, int]] = ()
    ) -> Painting:
        self.filled += 1
        if not self.can_fill:
            raise ComicStageError("part of the text would stay")
        return Painting(_without_ink(picture).convert("RGBA").crop(box), box)

    def finished(
        self,
        picture: Image.Image,
        painting: Painting,
        box: tuple[int, int, int, int],
        others: Iterable[tuple[int, int, int, int]] = (),
    ) -> Painting:
        self.finishing += 1
        return painting

    def is_left(
        self,
        before: Image.Image,
        after: Image.Image,
        box: tuple[int, int, int, int],
        others: Iterable[tuple[int, int, int, int]] = (),
    ) -> bool:
        return bool(_blocks(after.crop(box)))


def test_what_cannot_be_erased_is_filled_here_before_a_painter_is_paid(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    painter, filler = _Painter(models, _without_ink, font), _Filler(models)
    assert asyncio.run(run_comic(project, replace(_painted_stages(models, painter), filler=filler)))
    assert _unpainted(project) == [] and painter.asked == [] and filler.filled == 1
    assert "_Filler" in models.released

    # A person who likes it better painted still can have that.
    (region,) = project.state("").regions
    before = project.patch_path(region)
    stages = replace(_painted_stages(models, painter), filler=filler)
    assert _again(project, stages, "patch", region.id, canvas_id="")
    assert len(painter.asked) == 1 and project.patch_path(project.region("", region.id)) != before


def test_what_cannot_be_filled_well_is_left_to_the_painter(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")
    painter = _Painter(models, _without_ink, font)
    stages = replace(_painted_stages(models, painter), filler=_Filler(models, can_fill=False))
    assert asyncio.run(run_comic(project, stages))
    assert _unpainted(project) == [] and len(painter.asked) == 1


def test_text_the_eraser_left_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    monkeypatch.setattr(_Eraser, "erase", lambda self, image: image)
    filler = _Filler(models)
    asyncio.run(run_comic(project, replace(models.stages(), filler=filler)))
    regions = project.state("Ch.1").regions
    assert filler.finishing == 0
    assert "_Filler" in models.released
    assert filler.filled == len(regions) and all(project.patch_path(region) for region in regions)


def test_every_erased_text_is_searched_for_single_letters_that_stayed(tmp_path: Path) -> None:
    project = _project(tmp_path, _strip(tmp_path))
    models = FakeModels(TEXTS)
    filler = _Filler(models)
    asyncio.run(run_comic(project, replace(models.stages(), filler=filler)))
    assert filler.finishing == len(project.state("Ch.1").regions) and filler.filled == 0


def test_a_painting_with_letters_in_it_is_refused(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")

    def with_new_letters(picture: Image.Image) -> Image.Image:
        (block,) = _blocks(picture)
        painted = _without_ink(picture)
        ImageDraw.Draw(painted).rectangle((block[0] + 10, block[1] + 10, block[0] + 40, block[1] + 30), fill=INK)
        return painted

    painter = _Painter(models, with_new_letters, font)
    filler = _Filler(models, can_fill=False)
    asyncio.run(run_comic(project, replace(_painted_stages(models, painter), filler=filler)))
    region = project.state("").regions[0]
    assert "still letters" in region.errors["patch"] and project.refused_path(region) is not None

    # In a later run it can be filled after all. The painting stays on offer.
    filler.can_fill = True
    asyncio.run(run_comic(project, replace(_painted_stages(models, painter), filler=filler)))
    region = project.state("").regions[0]
    assert project.patch_path(region) is not None and not region.errors and len(painter.asked) == 1
    assert project.refused_path(region) is not None
    project.drop_unused_pictures()
    assert project.use_refused("", region.id).patch == region.refused


def test_pictures_asked_for_meanwhile_are_painted_beside_the_others(tmp_path: Path, font: Path) -> None:
    project, models = _many_to_paint(tmp_path)
    asyncio.run(run_comic(project, _painted_stages(models, _Service(models, font, 9)), until="translate"))
    places = [(canvas.id, region.id) for canvas in project.canvases for region in project.state(canvas.id).regions]
    waiting = deque(places[:1])
    service, steps = _Service(models, font, 9), []

    async def slow(picture: Image.Image, text: str, box: tuple[int, int, int, int]) -> Image.Image:
        waiting.extend(places[len(service.asked) + 1 :] if not service.asked else [])
        service.asked.append((text, picture.size))
        service.most = max(service.most, len(service.asked))
        await asyncio.sleep(0.4 if len(service.asked) == 1 else 0)
        return _without_ink(picture)

    service.remove_text = slow  # type: ignore[method-assign]
    stages = replace(_painted_stages(models, service), paint_at_once=4)
    seen = lambda *step: steps.append(step)  # noqa: E731
    assert asyncio.run(
        run_comic(project, stages, report=seen, only=frozenset(places[:1]), again="patch", waiting=waiting)
    )
    assert _unpainted(project) == [] and len(service.asked) == 6
    # The first one was not waited for.
    assert steps[0] == ("paint", 0, 1) and ("paint", 0, 6) in steps and steps[-1] == ("paint", 6, 6)


def test_a_service_that_stays_busy_is_waited_for_and_then_given_up(
    tmp_path: Path, font: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline, "BUSY_WAITS_SECONDS", (0.01, 0.01))
    project, models = _many_to_paint(tmp_path)
    service = _Service(models, font, 0)
    with pytest.raises(PainterBusy):
        _run_service(project, models, service)
    service.holds = 1
    assert _run_service(project, models, service)[0] and _unpainted(project) == []


def test_a_stop_or_an_error_while_painting_saves_what_was_begun(tmp_path: Path, font: Path) -> None:
    project, models = _many_to_paint(tmp_path)
    service = _Service(models, font, 9)
    assert not _run_service(project, models, service, lambda: service.now + service.painted >= 3)[0]
    assert (service.painted, len(_unpainted(project))) == (3, 3)

    def fail(picture: Image.Image) -> Image.Image:
        raise PainterUnavailable("no money left")

    service.paint = fail
    with pytest.raises(PainterUnavailable):
        _run_service(project, models, service)
    service.paint = _without_ink
    assert _run_service(project, models, service)[0] and _unpainted(project) == []


def test_a_rejected_request_costs_nothing_and_does_not_hold_up_the_others(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path, texts=2)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")

    def reject(picture: Image.Image) -> Image.Image:
        raise PictureNotAccepted("size is not supported")

    painter = _Painter(models, reject, font)
    assert _run_painted(project, models, painter)
    assert len(painter.asked) == 2
    assert all("size is not" in region.errors["patch"] for region in project.state("").regions)

    painter.paint = _without_ink
    assert _run_painted(project, models, painter)
    assert all(region_issues(project, project.canvases[0], r, font) == () for r in project.state("").regions)


def test_lost_picture_that_is_then_refused_is_paid_for_once_more_only(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"})
    _run_painted(project, models, _Painter(models, _without_ink, font))
    path = project.patch_path(project.state("").regions[0])
    assert path is not None
    path.unlink()
    refused = _Painter(models, lambda picture: picture, font)
    for _ in range(3):
        _run_painted(project, models, refused)
        assert "left the text" in project.state("").regions[0].errors["patch"]
    assert len(refused.asked) == 1


def test_choices_made_while_painting_are_respected(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path, texts=2)
    models = FakeModels({100: "GRAB"}, lambda line: "抓")

    def paint(picture: Image.Image) -> Image.Image:
        for region in project.state("").regions:
            project.edit("", region.id, keep_original=True)
        return _without_ink(picture)

    painter = _Painter(models, paint, font)
    _run_painted(project, models, painter)
    assert len(painter.asked) == 1

    first = project.state("").regions[0]
    project.edit("", first.id, keep_original=False)
    _run_painted(project, models, painter)
    assert len(painter.asked) == 1
    assert region_issues(project, project.canvases[0], project.region("", first.id), font) == ()


@pytest.mark.parametrize("translation", ["长" * 4000, "\U0010fffd"])
def test_background_is_not_paid_for_when_the_translation_cannot_be_drawn(
    tmp_path: Path, font: Path, translation: str
) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"}, lambda line: translation)
    painter = _Painter(models, _without_ink, font)
    _run_painted(project, models, painter)
    assert painter.asked == []


def test_a_slight_colour_shift_leaves_no_rectangle() -> None:
    picture = Image.new("RGB", (200, 200), (100, 100, 100))
    ImageDraw.Draw(picture).rectangle((90, 90, 110, 110), fill=INK)
    patch = _shown(picture, painted_patch(picture, Image.new("RGB", (200, 200), (118, 104, 91)), (70, 70, 130, 130)))
    assert all(abs(value - 100) <= 2 for _, colour in patch.getcolors() for value in colour)


@pytest.mark.parametrize("shift", [20, -20])
def test_a_colour_shift_beside_pure_white_and_black_leaves_no_seam(shift: int) -> None:
    clean = Image.new("RGB", (240, 200), (100, 100, 100))
    ImageDraw.Draw(clean).rectangle((0, 0, 79, 199), fill="white")
    ImageDraw.Draw(clean).rectangle((160, 0, 239, 199), fill="black")
    picture = clean.copy()
    ImageDraw.Draw(picture).rectangle((60, 90, 180, 110), fill=(200, 0, 0))
    painted = clean.point(lambda value: max(0, min(255, value + shift)))
    difference = ImageChops.difference(_shown(picture, painted_patch(picture, painted, (40, 70, 200, 130))), clean)
    assert max(high for _, high in difference.getextrema()) <= 2


@pytest.mark.parametrize(
    ("size", "box", "sent"),
    [
        ((690, 20000), (0, 5000, 690, 6000), (690, 1380)),
        ((690, 20000), (100, 0, 200, 40), (420, 420)),
        ((690, 20000), (200, 5000, 500, 7000), None),
        ((300, 200), (10, 10, 60, 60), (300, 200)),
    ],
)
def test_painted_area_holds_the_text_and_is_never_too_narrow(
    size: tuple[int, int], box: tuple[int, int, int, int], sent: tuple[int, int] | None
) -> None:
    page = SimpleNamespace(width=size[0], height=size[1])
    around = pipeline.surroundings(Canvas("", (StripSlot(page=page, x=0, y=0, joins_previous=False),)), box)
    if sent is None:
        assert around is None
    else:
        assert around is not None
        assert (around[2] - around[0], around[3] - around[1]) == sent
        assert reading.overlap(around, box) == box
        assert around[0] >= 0 and around[1] >= 0 and around[2] <= size[0] and around[3] <= size[1]


@pytest.mark.parametrize(
    ("box", "sent"),
    [
        ((200, 900, 500, 1000), (150, 680, 650, 1220)),
        # Taller than twice the page is wide.
        ((160, 500, 640, 1600), (0, 250, 800, 1850)),
    ],
)
def test_the_empty_sides_of_a_narrow_page_are_only_sent_when_needed(
    box: tuple[int, int, int, int], sent: tuple[int, int, int, int]
) -> None:
    narrow, wide = SimpleNamespace(width=500, height=2000), SimpleNamespace(width=800, height=2000)
    slots = (StripSlot(narrow, 150, 0, False), StripSlot(wide, 0, 2000, False))
    assert pipeline.surroundings(Canvas("", slots), box) == sent


def test_combinations_that_could_do_nothing_are_refused(font: Path) -> None:
    stages = FakeModels(TEXTS).stages()
    with pytest.raises(ValueError, match="font"):
        replace(stages, painter=_Painter(FakeModels(TEXTS), _without_ink, font))
    with pytest.raises(ValueError, match="picture reader"):
        replace(stages, recognizer=NoLocalReader())


HANGUL, KANA, HAN = "가", "の", "汉"


@pytest.mark.parametrize(
    ("source", "target", "translation", "residue"),
    [
        (Language.KOREAN, Language.CHINESE_TRADITIONAL, f"好{HANGUL}", True),
        (Language.KOREAN, Language.ENGLISH, "GOOD", False),
        (Language.JAPANESE, Language.CHINESE_SIMPLIFIED, HAN, False),
        (Language.JAPANESE, Language.CHINESE_SIMPLIFIED, f"{HAN}{KANA}", True),
        (Language.JAPANESE, Language.ENGLISH, f"GOOD {HAN}", True),
        (Language.CHINESE_SIMPLIFIED, Language.ENGLISH, f"GOOD {HAN}", True),
        (Language.CHINESE_SIMPLIFIED, Language.ENGLISH, "GOOD", False),
        (Language.CHINESE_SIMPLIFIED, Language.CHINESE_TRADITIONAL, "漢", False),
        (Language.CHINESE_TRADITIONAL, Language.CHINESE_SIMPLIFIED, HAN, False),
        (Language.CHINESE_TRADITIONAL, Language.CHINESE_SIMPLIFIED, "漢", True),
        (Language.CHINESE_TRADITIONAL, Language.ENGLISH, f"GOOD {HAN}", True),
        (Language.ENGLISH, Language.CHINESE_TRADITIONAL, "好 HELLO", True),
    ],
)
def test_every_language_pair_knows_its_leftovers(
    tmp_path: Path, font: Path, source: Language, target: Language, translation: str, residue: bool
) -> None:
    settings = ComicSettings(source, STRIP, target_language=target)
    project = ComicProject.create(tmp_path / "task", _strip(tmp_path), settings)
    written = {Language.KOREAN: HANGUL, Language.JAPANESE: KANA, Language.CHINESE_SIMPLIFIED: HAN}
    text = "HELLO" if source is Language.ENGLISH else written.get(source, "漢")
    _run(project, FakeModels(dict.fromkeys(TEXTS, text), lambda line: translation))
    project = ComicProject.open(project.directory)

    assert project.settings == settings
    issues = region_issues(project, project.canvases[0], project.region("Ch.1", "r0001"), font)
    assert ("source_residue" in issues) is residue


@pytest.mark.parametrize(
    ("source", "target"),
    [(Language.ENGLISH, Language.ENGLISH), (Language.ENGLISH, Language.JAPANESE), (Language.FRENCH, Language.ENGLISH)],
)
def test_unsupported_language_pairs_are_refused(source: Language, target: Language) -> None:
    with pytest.raises(ComicProjectError):
        ComicSettings(source, STRIP, target_language=target)


def test_english_lettering_breaks_between_words(font: Path) -> None:
    lines = fit_text("I don't know what you're talking about!", (260, 300), Face(font), 36).lines
    assert " ".join(lines) == "I don't know what you're talking about!"
    assert len(lines) > 1


def test_lost_painted_picture_is_painted_again(tmp_path: Path, font: Path) -> None:
    project, _ = _busy_project(tmp_path)
    models = FakeModels({100: "GRAB"})
    painter = _Painter(models, _without_ink, font)
    _run_painted(project, models, painter)
    path = project.patch_path(project.state("").regions[0])
    assert path is not None
    path.unlink()
    _run_painted(project, models, painter)

    assert len(painter.asked) == 2
    assert project.patch_path(project.state("").regions[0]) is not None


def test_accented_words_stay_whole(font: Path) -> None:
    for width in range(130, 300, 7):
        lines = fit_text('She said "voilà!" at the café⋯⋯', (width, 600), Face(font), 30).lines
        assert not any(line.startswith(("à", "é", "⋯", '" ')) or line.endswith(' "') for line in lines), lines


def test_a_heart_is_drawn_even_if_the_text_font_has_none(font: Path) -> None:
    if not any(path.is_file() for path in lettering.SYMBOL_FONTS):
        pytest.skip("no font with symbols on this machine")
    text = "谢谢♥\ufe0f"
    assert lettering.missing_glyphs(text, Face(font)) == ""
    fitted = lettering.fit_text(text, (300, 60), Face(font), 40)
    with_heart = lettering.draw_lettering(fitted, (300, 60), Face(font), BLACK)
    without = lettering.draw_lettering(replace(fitted, lines=("谢谢",)), (300, 60), Face(font), BLACK)
    assert fitted.fits
    assert with_heart.getbbox()[2] > without.getbbox()[2]
    assert lettering.missing_glyphs("\U0010fffd", Face(font)) == "\U0010fffd"


def test_specks_do_not_save_a_letter_from_being_erased() -> None:
    picture = Image.new("RGB", (200, 100), "black")
    draw = ImageDraw.Draw(picture)
    draw.rectangle((30, 40, 50, 60), fill="white")
    draw.rectangle((0, 90, 199, 99), outline="white", width=3)
    for step in range(31):
        draw.point((step, 40), fill="white")
    cleaned = FlatFillEraser().erase(picture)
    assert cleaned.crop((32, 40, 51, 61)).getbbox() is None
    assert cleaned.getpixel((100, 91)) == (255, 255, 255)


def test_a_name_stays_on_one_line(font: Path) -> None:
    size = (130, 90)
    split = fit_text("他叫柳河延。", size, Face(font), 40)
    whole = fit_text("他叫柳河延。", size, Face(font), 40, ("柳河延",))
    assert not any("柳河延" in line for line in split.lines)
    assert whole.fits and any("柳河延" in line for line in whole.lines)


def test_text_stays_off_the_outline_of_a_narrow_balloon(font: Path) -> None:
    size = (171, 249)
    outline = Image.new("L", size)
    ImageDraw.Draw(outline).ellipse((-8, -32, 182, 298), outline=255, width=4)
    text = "唔……这股魔力到底是……！？"
    usual = fit_text(text, size, Face(font), 40)

    lettering = fit_beside(outline, usual, text, size, Face(font))

    drawn = draw_lettering(lettering, size, Face(font), Image.new("RGB", (1, 1))).getchannel("A")
    before = draw_lettering(usual, size, Face(font), Image.new("RGB", (1, 1))).getchannel("A")
    assert ImageChops.multiply(before, outline).getbbox() is not None
    assert ImageChops.multiply(drawn, outline).getbbox() is None
    assert lettering.fits and lettering.font_px >= 0.6 * usual.font_px - 1


def test_text_that_touches_no_line_is_set_as_usual(font: Path) -> None:
    size = (200, 120)
    usual = fit_text("你好", size, Face(font), 30)
    corner = Image.new("L", size)
    corner.paste(255, (0, 0, 5, 5))
    assert fit_beside(corner, usual, "你好", size, Face(font)) == usual
