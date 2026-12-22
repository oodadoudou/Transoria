"""What a person can change on the way: where to stop, single texts, boxes, terms, prompts and typesetting."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from tests.unit.workflows.test_workflows_comic import FakeModels, _picture, font  # noqa: F401
from tests.unit.workflows.test_workflows_comic_story import LANGUAGES, MODEL, PEOPLE, FakeClient, Models, _project
from transoria.domain import Language
from transoria.prompts import PromptKind, PromptPreset, default_preset, seeded_presets
from transoria.workflows.comic import pipeline, terms
from transoria.workflows.comic.asked import Only
from transoria.workflows.comic.canvas import PAGED, STRIP
from transoria.workflows.comic.guide import Guide
from transoria.workflows.comic.llm_story import LlmStoryReader, LlmTermReader
from transoria.workflows.comic.llm_translator import LlmComicTranslator
from transoria.workflows.comic.pipeline import STOPS, ComicStages, run_comic
from transoria.workflows.comic.reading import reading_order
from transoria.workflows.comic.project import Character, ComicProject, ComicProjectError, ComicSettings, Term
from transoria.workflows.comic.render import RenderedPages
from transoria.workflows.comic.stages import ComicStageError, FlatFillEraser, TextLine
from transoria.workflows.comic.terms import mentions


def _go(project: ComicProject, models: Models, until: str = "", only: frozenset[tuple[str, str]] = frozenset(), again: str = "") -> bool:
    stages = ComicStages(models, models, models, FlatFillEraser(), story_reader=models, term_reader=models)
    return asyncio.run(run_comic(project, stages, until=until, only=only, again=again))


def _in_order(regions):
    return reading_order(regions, PAGED, False)


def _translations(project: ComicProject) -> list[str | None]:
    return [region.translation for canvas in project.canvases for region in project.state(canvas.id).regions]


def test_a_run_ends_where_it_is_told_to(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤아 안녕"]])
    models = Models({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"})
    seen = []
    for stage in STOPS:
        assert _go(project, models, until=stage)
        seen.append((len(models.scenes), len(models.asked_names), len(models.translated)))
    assert seen == [(0, 0, 0), (1, 0, 0), (1, 1, 0), (1, 1, 1)]
    assert project.patch_path(project.state(project.canvases[0].id).regions[0]) is None
    assert _go(project, models)
    assert project.patch_path(project.state(project.canvases[0].id).regions[0])
    with pytest.raises(ValueError):
        _go(project, models, until="erase")


def test_translating_one_text_again_leaves_the_others_alone(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나", "둘", "셋"]])
    models = Models({})
    assert _go(project, models)
    page = project.canvases[0].id
    # Out of date as well, but nobody asked for it now.
    project.edit(page, "r2", source_text="넷")
    project.edit(page, "r1", wish="更口语")
    asked = len(models.scenes)
    models.translate = _answer(models, "新的")  # type: ignore[method-assign]
    assert _go(project, models, only=frozenset({(page, "r1")}), again="translation")
    assert _translations(project) == ["译하나", "新的", "译셋"]
    assert len(models.scenes) == asked
    (line,) = models.translated[-1][0]
    assert (line.text, line.translation, line.wish) == ("둘", "译둘", "更口语")
    assert project.region(page, "r1").history == ("译둘",)


def _answer(models: Models, text: str):
    async def translate(lines, before, source, target, notes) -> dict[str, str]:
        models.translated.append((lines, notes))
        return {line.id: text for line in lines}

    return translate


def test_a_normal_run_does_not_show_the_old_translation(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나"]])
    models = Models({})
    assert _go(project, models)
    project.edit(project.canvases[0].id, "r0", source_text="둘")
    assert _go(project, models)
    assert models.translated[-1][0][0].translation == ""


def test_earlier_translations_can_be_taken_back(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나"]])
    page = project.canvases[0].id
    for text in ("一", "二", "一", "三"):
        project.edit(page, "r0", translation=text)
    assert project.region(page, "r0").history == ("一", "二")
    project.edit(page, "r0", translation="二")
    assert project.region(page, "r0").history == ("三", "一")
    for number in range(40):
        project.edit(page, "r0", translation=str(number))
    assert len(project.region(page, "r0").history) == 20


def test_a_drawn_box_does_not_disturb_what_is_known_about_the_others(tmp_path: Path) -> None:
    # More texts than fit in one scene, so one more would push the others into the next.
    pages = [["주윤아 안녕"] * 8] * 6
    book = _project(tmp_path, pages)
    models = Models({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"})
    assert _go(book, models)
    scenes, reviews, first = len(models.scenes), len(models.reviewed), book.canvases[0].id
    models.said_by["주윤아 안녕"] = "현재경"
    models.correction = replace(models.correction, speakers={"1": ""})
    region = book.add_region(first, (100, 45, 200, 70), _in_order)
    book.edit(first, region.id, source_text="새로운 말")
    models.said_by["새로운 말"] = "현재경"
    before = _translations(book)
    assert _go(book, models)
    assert len(models.scenes) == scenes + 1
    assert len(models.reviewed) == reviews
    assert book.region(first, region.id).speaker == "c2"
    others = [r for canvas in book.canvases for r in book.state(canvas.id).regions if not r.added]
    assert {r.speaker for r in others} == {"c1"}
    assert [r.translation for r in others] == [text for text in before if text]


def test_strip_scenes_stay_the_same(tmp_path: Path) -> None:
    from transoria.workflows.comic.story import scenes

    folder = tmp_path / "book" / "1"
    folder.mkdir(parents=True)
    for number in range(8):
        Image.new("RGB", (300, 1000), "white").save(folder / f"{number}.png")
    project = ComicProject.create(tmp_path / "task", tmp_path / "book", ComicSettings(Language.KOREAN, STRIP))
    (canvas,) = project.canvases
    from transoria.workflows.comic.project import Region

    boxes = [(10, 60 + 190 * i, 200, 100 + 190 * i) for i in range(40)]
    project.save_detection(canvas.id, [Region(f"r{i:02}", box, box) for i, box in enumerate(boxes)])
    before = [scene.key for scene in scenes(project)]
    assert len(before) == 2
    for top in (5, 700, 3100, 7950):
        project.add_region(canvas.id, (210, top, 290, top + 40), lambda found: reading_order(found, STRIP, False))
    project.move(canvas.id, "r08", (10, 1200, 200, 1300))
    project.set_removed(canvas.id, "r00", True)
    after = scenes(project)
    assert [scene.key for scene in after] == before
    listed = [region.id for scene in after for _, region in scene.items]
    assert "r00" not in listed and sum(name.startswith("u") for name in listed) == 4
    assert all(view.box[3] - view.box[1] <= 2200 for scene in after for view in scene.views)


def test_a_moved_box_is_read_and_erased_again(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나"]])
    page = project.canvases[0].id
    assert _go(project, Models({}))
    project.move(page, "r0", area=(100, 100, 250, 200))
    kept = project.region(page, "r0")
    assert kept.is_current("source_text") and project.patch_path(kept) and kept.area == (100, 100, 250, 200)
    project.move(page, "r0", box=(20, 20, 120, 60))
    moved = project.region(page, "r0")
    assert not moved.is_current("source_text") and project.patch_path(moved) is None
    assert moved.area == (20, 20, 120, 60)
    with pytest.raises(ComicProjectError):
        project.move(page, "r0", box=(500, 500, 600, 600))


def test_terms_are_looked_for_once_and_checked(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤아 안녕", "마법검이다"]])
    terms = {
        "주윤": Term("别的名字", "人名", "主角"),
        "마법검": Term("魔法剑", "物品", ""),
        "없는말": Term("没有", "其他", ""),
        "안녕": Term("안녕", "其他", ""),
    }
    models = Models({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"}, terms=terms)
    assert _go(project, models, until="terms")
    story = project.story()
    assert story.names == {"주윤": "朱尹", "마법검": "魔法剑"}
    assert (story.kinds, story.term_notes) == ({"주윤": "人名", "마법검": "物品"}, {"주윤": "主角"})
    assert models.searched == [(("주윤아 안녕", "마법검이다"), {"주윤": "朱尹"})]

    project.edit(project.canvases[0].id, "r1", source_text="마법검 최고")
    assert _go(project, models)
    assert models.searched[1][0] == ("마법검 최고",)
    assert _go(project, models)
    assert len(models.searched) == 2


def test_a_deleted_term_stays_deleted_and_a_chosen_one_stays_chosen(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤아 안녕", "마법검이다"]])
    terms = {"마법검": Term("魔法剑", "物品", "")}
    models = Models({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"}, terms=terms)
    assert _go(project, models)
    project.drop_terms(["주윤"], mentions)
    project.set_terms({"마법검": Term("圣剑", "武器", "主角的剑")}, mentions)
    stale = [region.is_current("translation") for region in project.state(project.canvases[0].id).regions]
    assert stale == [False, False]
    project.search_again()
    assert _go(project, models)
    story = project.story()
    assert story.names == {"마법검": "圣剑"}
    assert (story.kinds["마법검"], story.term_notes["마법검"]) == ("武器", "主角的剑")
    assert len(models.asked_names) == 1

    # Changing only the note does not touch any line.
    project.set_terms({"마법검": Term("圣剑", "武器", "剑")}, mentions)
    assert all(region.is_current("translation") for region in project.state(project.canvases[0].id).regions)
    project.set_terms({"주윤": Term("周允")}, mentions)
    assert project.story().dropped == ()


def _searched(tmp_path: Path) -> tuple[ComicProject, Models]:
    """Three found words, one of them decided by a person, and every line translated with them."""
    project = _project(tmp_path, [["주윤아 안녕", "마법검이다", "성검이다"]])
    terms = {"마법검": Term("魔法剑", "物品", "旧"), "성검": Term("圣剑", "物品", ""), "안녕": Term("你好", "拟声词", "")}
    models = Models({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"}, terms=terms)
    assert _go(project, models)
    project.set_terms({"성검": Term("神剑", "物品", "")}, mentions)
    assert _go(project, models)
    models.searched.clear()
    return project, models


def _current(project: ComicProject) -> list[bool]:
    return [region.is_current("translation") for region in project.state(project.canvases[0].id).regions]


def test_a_new_search_replaces_what_only_a_model_had_found(tmp_path: Path) -> None:
    project, models = _searched(tmp_path)
    models.terms = {"마법검": Term("魔剑", "武器", ""), "성검": Term("别的", "武器", "")}
    project.search_again()
    assert set(project.story().names) == {"주윤", "마법검", "성검", "안녕"}
    assert _current(project) == [True, True, True]
    assert _go(project, models, until="terms")
    story = project.story()
    assert story.names == {"주윤": "朱尹", "마법검": "魔剑", "성검": "神剑"}
    assert (dict(story.kinds), dict(story.term_notes), story.stale) == ({"마법검": "武器", "성검": "物品"}, {"성검": ""}, ())
    # Not shown to the model as decided, and only the lines whose words changed are translated again.
    assert models.searched[0][1] == {"주윤": "朱尹", "성검": "神剑"}
    assert _current(project) == [False, False, True]


def test_a_new_search_that_finds_the_same_costs_no_translation(tmp_path: Path) -> None:
    project, models = _searched(tmp_path)
    before = project.story().names
    project.search_again()
    assert _go(project, models, until="terms")
    assert project.story().names == before
    assert _current(project) == [True, True, True]


def test_a_search_that_fails_or_is_stopped_loses_nothing(tmp_path: Path) -> None:
    project, models = _searched(tmp_path)
    before = project.story().names

    async def refuse(*args: object) -> dict[str, Term]:
        raise ComicStageError("refused")

    project.search_again()
    broken = Models({}, {}, terms={})
    broken.find_terms = broken.choose_names = refuse  # type: ignore[method-assign]
    assert _go(project, broken, until="terms")
    assert project.story().names == before
    assert _current(project) == [True, True, True]
    assert _go(project, models, until="terms")
    assert project.story().stale == ()


def test_a_part_that_is_refused_keeps_only_its_own_old_terms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(terms, "LINES_PER_SEARCH", 1)
    project = _project(tmp_path, [["안녕 친구", "마법검이다", "쾅"]])
    project.edit(project.canvases[0].id, "r2", kind="sfx")
    old = {"안녕": Term("你好"), "마법검": Term("魔剑"), "쾅": Term("쾅")}
    project.set_terms(old, mentions, is_decided=False)
    project.search_again()

    class Shy(Models):
        async def find_terms(self, texts, *rest):  # type: ignore[no-untyped-def]
            if any("마법검" in text for text in texts):
                raise ComicStageError("refused")
            return {}

    assert _go(project, Shy({}, {}, terms={}), until="terms")
    assert (dict(project.story().names), project.story().stale) == ({"마법검": "魔剑"}, ("마법검",))


def test_a_search_of_a_few_texts_leaves_the_old_terms_of_the_others(tmp_path: Path) -> None:
    project, models = _searched(tmp_path)
    before = project.story().names
    project.search_again()
    models.terms = {}
    only = Only(frozenset({(project.canvases[0].id, "r0")}))
    assert asyncio.run(terms.settle_terms(project, models, "", lambda: False, lambda *_: None, only))
    assert project.story().names == before


def test_sounds_are_not_searched_and_a_copy_is_no_translation(tmp_path: Path) -> None:
    project = _project(tmp_path, [["TWITCH", "HELLO TOM", "THE RMA AND BULL"]], source=Language.ENGLISH)
    project.edit(project.canvases[0].id, "r0", kind="sfx")
    terms = {"RMA": Term("rma", "组织", ""), "BULL": Term("公牛", "外号", "")}
    models = Models({}, {"TOM": "TOM"}, terms=terms)
    project.add_person("TOM")
    assert _go(project, models, until="terms")
    assert models.searched[0][0] == ("HELLO TOM", "THE RMA AND BULL")
    assert project.story().names == {"BULL": "公牛"}


def test_a_term_that_is_put_back_needs_no_new_translation(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤아 안녕", "마법검이다"]])
    page = project.canvases[0].id
    models = Models({"주윤아 안녕": "주윤"}, {"주윤": "朱尹"})
    assert _go(project, models)
    before, asked = project.story(), len(models.translated)
    project.drop_terms(["주윤"], mentions)
    assert not project.region(page, "r0").is_current("translation")
    project.set_terms({"주윤": Term("朱尹")}, mentions, is_decided=False)
    assert (project.story().renamed, project.story().dropped) == (before.renamed, before.dropped)
    project.set_terms({"주윤": Term("周允")}, mentions)
    project.set_terms({"주윤": Term("朱尹")}, mentions)
    assert _go(project, models)
    assert len(models.translated) == asked


def test_a_term_added_during_the_translation_reaches_its_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, [["마법검이다", "응"]])
    asked: list[tuple[str, ...]] = []

    async def translate(self, lines, before, source, target, notes) -> dict[str, str]:
        asked.append(tuple(line.text for line in lines))
        if len(asked) == 1:
            project.set_terms({"마법검": Term("圣剑")}, mentions)
        return {line.id: "".join(written for _, written in notes.names) or "嗯" for line in lines}

    monkeypatch.setattr(Models, "translate", translate)
    assert _go(project, Models({}))
    assert _translations(project) == ["圣剑", "嗯"]
    assert asked == [("마법검이다", "응"), ("마법검이다",)]


def test_a_new_translation_is_asked_for_again_when_a_term_changed_meanwhile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path, [["마법검이다", "응"]])
    page = project.canvases[0].id
    assert _go(project, Models({}))
    for region_id in ("r0", "r1"):
        project.edit(page, region_id, translation="MINE")
    asked: list[tuple[str, ...]] = []

    async def translate(self, lines, before, source, target, notes) -> dict[str, str]:
        asked.append(tuple(line.text for line in lines))
        if len(asked) == 1:
            project.set_terms({"마법검": Term("圣剑")}, mentions)
        return {line.id: "".join(written for _, written in notes.names) or "嗯" for line in lines}

    monkeypatch.setattr(Models, "translate", translate)
    assert _go(project, Models({}), only=frozenset({(page, "r0"), (page, "r1")}), again="translation")
    assert _translations(project) == ["圣剑", "嗯"]
    assert asked == [("마법검이다", "응"), ("마법검이다",)]


@pytest.mark.parametrize("batch", [30, 1])
def test_what_is_typed_before_the_second_request_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, batch: int
) -> None:
    monkeypatch.setattr(pipeline, "TRANSLATION_BATCH", batch)
    project = _project(tmp_path, [["마법검이다", "응"]])
    page = project.canvases[0].id
    assert _go(project, Models({}))
    project.edit(page, "r0", translation="MINE")
    asked: list[int] = []

    async def translate(self, lines, before, source, target, notes) -> dict[str, str]:
        asked.append(len(lines))
        if len(asked) == 1:
            project.set_terms({"마법검": Term("圣剑")}, mentions)
        if len(asked) == (1 if batch > 1 else 2):
            project.edit(page, "r0", translation="LATER")
        return {line.id: "MODEL" for line in lines}

    monkeypatch.setattr(Models, "translate", translate)
    assert _go(project, Models({}), only=frozenset({(page, "r0"), (page, "r1")}), again="translation")
    region = project.region(page, "r0")
    assert (region.translation, region.locked) == ("LATER", ("translation",))


def test_people_added_while_the_model_reads_are_kept(tmp_path: Path) -> None:
    project = _project(tmp_path, [["a", "b"]])
    page = project.canvases[0].id
    project.save_scene("k", "s", [Character("c1", "A")], [], {(page, "r0"): "c1"}, {})
    told = project.story().characters
    added = project.add_person("店员")
    project.edit(page, "r1", speaker=added.id)
    # The model did not know of them and gives the same id to somebody new.
    project.save_scene("k2", "s", [Character(added.id, "路人")], [], {(page, "r0"): added.id}, {}, met=told)
    people = {person.id: person.name for person in project.story().characters}
    assert people[project.region(page, "r0").speaker] == "路人"
    assert people[project.region(page, "r1").speaker] == "店员"

    told = project.story().characters
    waiting = project.add_person("老板")
    renamed = [replace(person, name="别人", about="围裙") if person.id == added.id else person for person in told]
    project.save_review("key", renamed, [], {}, {}, {}, met=told)
    people = {person.id: person for person in project.story().characters}
    assert (people[added.id].name, people[added.id].about, people[waiting.id].name) == ("店员", "围裙", "老板")


@pytest.mark.parametrize("kind", [PromptKind.COMIC_STORY, PromptKind.COMIC_TERMS, PromptKind.COMIC_TRANSLATION])
def test_the_usual_prompts_name_the_languages(kind: PromptKind) -> None:
    for preset in seeded_presets(kind):
        assert preset.is_system and "{" not in preset.system_prompt
        for target in (Language.CHINESE_SIMPLIFIED, Language.CHINESE_TRADITIONAL, Language.ENGLISH):
            rules = Guide(preset).rules(Language.KOREAN, target)
            assert "{" not in rules and "Korean" in rules and rules.endswith(preset.system_prompt)
    assert default_preset(kind).kind is kind


def test_a_rewritten_prompt_cannot_break_the_form_of_the_answer() -> None:
    preset = PromptPreset("x", "x", PromptKind.COMIC_TRANSLATION, 'Answer in prose. {"a": 1} {target_language}')
    client = FakeClient('{"1": "嗯"}')
    translator = LlmComicTranslator(client, MODEL, Guide(preset))  # type: ignore[arg-type]
    line = TextLine("1", "dialogue", "응", "哦", wish="更撒娇")
    assert asyncio.run(translator.translate((line,), (), *LANGUAGES)) == {"1": "嗯"}
    prompt = client.requests[0].system_prompt
    assert prompt.startswith("你是漫画译者，把Korean")
    assert prompt.index("Korean") < prompt.index('Answer in prose. {"a": 1} ') < prompt.index("Answer every id")
    assert '{"<id>": "<translation>"}' in prompt
    assert '"before": "哦", "wish": "更撒娇"' in client.requests[0].user_prompt


def test_rules_of_ones_own_reach_the_story_and_the_terms() -> None:
    client = FakeClient('{"speakers": {}, "characters": []}')
    story = LlmStoryReader(client, MODEL, Guide(PromptPreset("x", "x", PromptKind.COMIC_STORY, "RULES OF MY OWN")))  # type: ignore[arg-type]
    asyncio.run(story.read_scene((), (), (), "", *LANGUAGES))
    asyncio.run(story.review((), (), (), "", *LANGUAGES))
    terms = LlmTermReader(client, MODEL, Guide(PromptPreset("x", "x", PromptKind.COMIC_TERMS, "RULES OF MY OWN")))  # type: ignore[arg-type]
    asyncio.run(terms.choose_names({"주윤": ("주윤아",)}, (PEOPLE["주윤"],), "", *LANGUAGES))
    asyncio.run(terms.find_terms(("주윤아",), {}, "", *LANGUAGES))
    assert all("RULES OF MY OWN" in request.system_prompt for request in client.requests)


def test_the_terms_that_come_back_are_read_line_by_line() -> None:
    raw = '{"src": "검", "dst": "剑", "type": "物品", "note": " 两把 "}\n{"src": 5, "dst": "x"}\n{}'
    reader = LlmTermReader(FakeClient(raw), MODEL)  # type: ignore[arg-type]
    assert asyncio.run(reader.find_terms(("검",), {}, "", Language.KOREAN, Language.CHINESE_TRADITIONAL)) == {
        "검": Term("劍", "物品", "兩把")
    }
    assert asyncio.run(LlmTermReader(FakeClient("{}"), MODEL).find_terms((), {}, "", *LANGUAGES)) == {}  # type: ignore[arg-type]


def test_size_and_place_of_one_text_can_be_chosen(tmp_path: Path, font: Path) -> None:  # noqa: F811
    root = tmp_path / "book"
    root.mkdir()
    _picture((400, 400), [(150, 150, 250, 190)]).save(root / "1.png")
    project = ComicProject.create(tmp_path / "task", root, ComicSettings(Language.KOREAN, PAGED))
    models = FakeModels({}, lambda line: "你好")
    models.texts = _Any("안녕")  # type: ignore[assignment]
    assert asyncio.run(run_comic(project, models.stages()))
    page = project.canvases[0].id
    region = project.state(page).regions[0]

    def ink() -> tuple[int, int, int, int]:
        picture = RenderedPages(project, font)["1.png"].convert("L").point(lambda value: 255 if value < 128 else 0)
        box = picture.getbbox()
        assert box
        return box

    usual = ink()
    project.edit(page, region.id, size=50)
    small = ink()
    assert small[3] - small[1] < 0.7 * (usual[3] - usual[1])
    assert "translation" not in project.region(page, region.id).locked
    project.move(page, region.id, area=(10, 300, 200, 390))
    project.edit(page, region.id, size=100)
    placed = ink()
    assert placed[1] >= 300 and placed[2] <= 200


class _Any(dict):
    def __init__(self, value: str) -> None:
        super().__init__()
        self._value = value

    def __getitem__(self, key: object) -> str:
        return self._value

    def get(self, key: object, default: object = None) -> str:
        return self._value

    def __contains__(self, key: object) -> bool:
        return True
