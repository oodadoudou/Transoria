"""The languages and the shape of a comic can be changed at any time, and nothing made before is lost."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from tests.unit.workflows.test_workflows_comic_choices import _go, _translations
from tests.unit.workflows.test_workflows_comic_story import Models, _project
from transoria.domain import Language
from transoria.workflows.comic.canvas import PAGED, STRIP
from transoria.workflows.comic.languages import READ, exchange
from transoria.workflows.comic.project import ComicProject, Term
from transoria.workflows.comic.reading import reading_order
from transoria.workflows.comic.stages import DetectedText, Recognized
from transoria.workflows.comic.terms import mentions

ENGLISH = {"target_language": Language.ENGLISH}
CHINESE = {"target_language": Language.CHINESE_SIMPLIFIED}


class Seeing(Models):
    """Also finds one text on every picture and reads the same words everywhere."""

    def detect(self, picture):
        return [DetectedText((10, 10, 90, 40), (10, 10, 90, 40))]

    def recognize(self, picture, language):
        return Recognized("読んだ" if language is Language.JAPANESE else "읽은 말", 0.99)


def _changed(project: ComicProject, **settings: object) -> ComicProject:
    wanted = replace(project.settings, **settings)
    project.change_settings(wanted, lambda regions: reading_order(regions, wanted.layout, wanted.right_to_left))
    reopened = ComicProject.open(project.directory)
    assert reopened.settings == wanted
    return reopened


def _state(project: ComicProject) -> list[object]:
    return [project.state(canvas.id) for canvas in project.canvases]


def _made(tmp_path: Path) -> tuple[ComicProject, Models]:
    project = _project(tmp_path, [["주윤아 안녕", "둘"], ["셋"]])
    models = Seeing({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"})
    assert _go(project, models)
    page = project.canvases[0].id
    project.edit(page, "r1", translation="我写的")
    project.set_terms({"주윤": Term("周允", "人名", "主角")}, mentions)
    return project, models


def test_another_target_starts_clean_and_the_first_comes_back_whole(tmp_path: Path) -> None:
    project, models = _made(tmp_path)
    assert _go(project, models)
    before, story, patches = _state(project), project.story(), [r.patch for r in _regions(project)]
    scenes = len(models.scenes)

    english = _changed(project, **ENGLISH)
    assert _translations(english) == [None, None, None]
    assert english.story().names == {} and english.story().renamed == ()
    assert [r.source_text for r in _regions(english)] == ["주윤아 안녕", "둘", "셋"]
    assert [r.patch for r in _regions(english)] == patches
    models.names = {"주윤": "Juyun"}
    assert _go(english, models)
    assert all(_translations(english)) and english.story().names == {"주윤": "Juyun"}
    # The pictures are not read again for another target.
    assert len(models.scenes) == scenes
    english.edit(english.canvases[0].id, "r0", translation="Mine")

    back = _changed(english, **CHINESE)
    assert (_state(back), back.story()) == (before, story)
    asked = len(models.translated)
    assert _go(back, models)
    assert len(models.translated) == asked
    assert _translations(_changed(back, **ENGLISH))[0] == "Mine"


def test_what_was_changed_meanwhile_is_translated_again_after_coming_back(tmp_path: Path) -> None:
    project, models = _made(tmp_path)
    assert _go(project, models)
    page = project.canvases[1].id
    english = _changed(project, **ENGLISH)
    english.edit(page, "r0", source_text="넷")
    english.set_removed(project.canvases[0].id, "r0", True)
    back = _changed(english, **CHINESE)
    region = back.region(page, "r0")
    assert (region.source_text, region.is_current("translation")) == ("넷", False)
    assert back.region(project.canvases[0].id, "r0").removed
    assert _go(back, models)
    assert back.region(page, "r0").translation == "译넷"


def test_another_source_reads_everything_again_but_what_was_typed(tmp_path: Path) -> None:
    project, models = _made(tmp_path)
    assert _go(project, models)
    page = project.canvases[0].id
    project.edit(page, "r1", source_text="내가 쓴 말")
    before, scenes = _state(project), len(models.scenes)
    japanese = _changed(project, source_language=Language.JAPANESE)
    assert [r.source_text for r in _regions(japanese)] == [None, "내가 쓴 말", None]
    assert _translations(japanese) == [None, None, None]
    assert _state(_changed(japanese, source_language=Language.KOREAN)) == before
    japanese = _changed(project, source_language=Language.JAPANESE)
    assert _go(japanese, models)
    assert len(models.scenes) > scenes
    assert all(_translations(japanese))
    assert [r.source_text for r in _regions(japanese)] == ["読んだ", "내가 쓴 말", "読んだ"]
    assert japanese.region(page, "r1").source_text == "내가 쓴 말"


@pytest.mark.parametrize("shape", [{"right_to_left": True}, {"layout": STRIP}])
def test_another_shape_and_back_leaves_the_comic_as_it_was(tmp_path: Path, shape: dict[str, object]) -> None:
    project, models = _made(tmp_path)
    assert _go(project, models)
    before, asked = _state(project), len(models.translated)
    changed = _changed(project, **shape)
    assert _go(changed, models)
    back = _changed(changed, layout=PAGED, right_to_left=False)
    assert [[r.id for r in s.regions] for s in _state(back)] == [[r.id for r in s.regions] for s in before]
    assert _translations(back) == [r.translation for s in before for r in s.regions]
    done = len(models.translated)
    assert _go(back, models)
    assert len(models.translated) == done >= asked


def test_right_to_left_turns_the_order_around(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나", "둘"]])
    assert _go(project, Models({}))
    page = project.canvases[0].id
    project.move(page, "r0", box=(10, 10, 60, 40))
    # Where they were found decides, so side by side there.
    regions = [replace(r, box=(10 + 150 * i, 10, 100 + 150 * i, 40), found=None) for i, r in enumerate(_regions(project))]
    from transoria.workflows.comic import project as module

    with project._transaction() as db:
        for region in regions:
            module._save_region(db, page, region)
    assert [r.id for r in _regions(_changed(project, right_to_left=True))] == ["r1", "r0"]
    assert [r.id for r in _regions(_changed(ComicProject.open(project.directory), right_to_left=False))] == ["r0", "r1"]


def test_a_change_that_fails_leaves_everything_as_it_was(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from transoria.workflows.comic import project as module

    project, _ = _made(tmp_path)
    before = _state(project)

    def broken(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(module, "atomic_write_text", broken)
    with pytest.raises(OSError):
        project.change_settings(replace(project.settings, **ENGLISH), list)
    assert _state(ComicProject.open(project.directory)) == before


def _regions(project: ComicProject):
    return [region for canvas in project.canvases for region in project.state(canvas.id).regions]


def test_lines_of_one_language_do_not_stay_for_another() -> None:
    new = {"source_text": None, "source_lines": "", "source_basis": "", "confidence": 1.0, "locked": [], "errors": {}}
    now = {**new, "source_text": "안녕", "source_lines": "안\n녕"}
    # Put aside by a version that knew no lines.
    earlier = {"values": {"source_text": "こんにちは", "source_basis": "", "confidence": 1.0}, "is_locked": False, "error": ""}
    changed, _, aside = exchange(replace(READ, of_story=()), {"r": now}, {}, {"regions": {"r": earlier}}, new, {})
    assert (changed["r"]["source_text"], changed["r"]["source_lines"]) == ("こんにちは", "")
    assert aside["regions"]["r"]["values"]["source_lines"] == "안\n녕"
