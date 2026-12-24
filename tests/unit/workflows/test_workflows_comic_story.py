from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from PIL import Image

from transoria.domain import Language
from transoria.llm.client import ChatRequest, ChatResponse
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.usage import TokenUsage
from transoria.workflows.comic.canvas import PAGED, STRIP
from transoria.workflows.comic.llm_story import UNSPOKEN, LlmStoryReader, LlmTermReader
from transoria.workflows.comic.llm_translator import user_prompt
from transoria.workflows.comic.pipeline import ComicStages, run_comic
from transoria.workflows.comic.project import Character, ComicProject, ComicSettings, Region, Term
from transoria.workflows.comic.stages import (
    ComicStageError,
    FlatFillEraser,
    SceneRead,
    SceneView,
    StoryNotes,
    StoryReview,
    TextLine,
)
from transoria.workflows.comic.story import _is_named, missing_names, name_rules, scenes
from transoria.workflows.comic.terms import mentions


PEOPLE = {"주윤": Character("c1", "주윤", "安静的男生"), "현재경": Character("c2", "현재경", "爱缠着朱尹")}


@dataclass
class Models:
    """Answers from the text alone, so each line's speaker is known in advance."""

    said_by: dict[str, str]
    names: dict[str, str] = field(default_factory=dict)
    fail_scene: Callable[[int], bool] = lambda number: False
    scenes: list[tuple[tuple[str, ...], tuple[Character, ...], tuple[str, ...]]] = field(default_factory=list)
    correction: StoryReview = StoryReview()
    novels: list[str] = field(default_factory=list)
    casts: list[str] = field(default_factory=list)
    reviewed: list[tuple[tuple[TextLine, ...], tuple[Character, ...], tuple[str, ...]]] = field(default_factory=list)
    words: set[str] = field(default_factory=set)
    used_in: dict[str, tuple[str, ...]] = field(default_factory=dict)
    asked_names: list[tuple[tuple[str, ...], str]] = field(default_factory=list)
    translated: list[tuple[tuple[TextLine, ...], StoryNotes]] = field(default_factory=list)
    terms: dict[str, Term] = field(default_factory=dict)
    searched: list[tuple[tuple[str, ...], dict[str, str]]] = field(default_factory=list)

    async def read_scene(self, views, known, earlier, novel, source, target) -> SceneRead:
        self.casts.append(novel)
        lines = [line for view in views for line in view.lines]
        self.scenes.append((tuple(line.text for line in lines), known, earlier))
        if self.fail_scene(len(self.scenes)):
            raise ComicStageError("refused")
        people = {name: PEOPLE[name] for line in lines if (name := self.said_by.get(line.text))}
        return SceneRead(
            summary=f"第{len(self.scenes)}场",
            characters=tuple(people.values()),
            names=("주윤", "없는이름"),
            speakers={line.id: PEOPLE[name].id for line in lines if (name := self.said_by.get(line.text))},
        )

    async def meet_cast(self, novel, target) -> str:
        self.novels.append(novel)
        return "朱尹；韩在庆"

    async def review(self, lines, people, scenes, novel, source, target) -> StoryReview:
        self.reviewed.append((lines, people, scenes))
        return self.correction

    async def ordinary_words(self, names, source) -> set[str]:
        self.used_in.update(names)
        return self.words

    async def choose_names(self, names, people, novel, source, target) -> dict[str, str]:
        self.asked_names.append((tuple(names), novel))
        return {name: self.names[name] for name in names if name in self.names}

    async def find_terms(self, lines, known, novel, source, target) -> dict[str, Term]:
        self.searched.append((lines, dict(known)))
        return self.terms

    async def translate(self, lines, before, source, target, notes) -> dict[str, str]:
        self.translated.append((lines, notes))
        return {line.id: f"译{line.text}" for line in lines}

    def release(self) -> None:
        return None


def _project(
    tmp_path: Path, texts: list[list[str]], layout: str = PAGED, source: Language = Language.KOREAN
) -> ComicProject:
    book = tmp_path / "book"
    book.mkdir()
    for number in range(1, len(texts) + 1):
        Image.new("RGB", (300, 400), "white").save(book / f"{number:03}.png")
    project = ComicProject.create(tmp_path / "task", book, ComicSettings(source, layout))
    for canvas, lines in zip(project.canvases, texts, strict=True):
        regions = [Region(f"r{i}", (10, 40 * i, 90, 40 * i + 30), (10, 40 * i, 90, 40 * i + 30)) for i in range(len(lines))]
        project.save_detection(canvas.id, regions)
        for region, text in zip(regions, lines, strict=True):
            project.save_result(canvas.id, region.id, "source_text", text, region.basis("source_text"))
    return project


def _run(project: ComicProject, models: Models, novel: str = "", should_stop: Callable[[], bool] = lambda: False) -> bool:
    stages = ComicStages(models, models, models, FlatFillEraser(), story_reader=models, term_reader=models, novel=novel)
    return asyncio.run(run_comic(project, stages, should_stop))


def test_the_whole_comic_is_read_before_the_first_line_is_translated(tmp_path: Path) -> None:
    pages = [[f"대사{number}"] for number in range(14)]
    pages[13] = ["주윤아 안녕"]
    models = Models({"대사0": "주윤", "주윤아 안녕": "현재경"}, {"주윤": "朱尹", "현재경": "韩在庆"})

    assert _run(_project(tmp_path, pages), models, novel="朱尹看着韩在庆。")

    assert [len(texts) for texts, _, _ in models.scenes] == [6, 6, 2]
    assert models.scenes[2][1] == (PEOPLE["주윤"],)
    assert models.scenes[2][2] == ("第1场", "第2场")
    assert models.asked_names == [(("주윤",), "朱尹看着韩在庆。")]
    lines, notes = models.translated[0]
    assert (lines[0].speaker, lines[1].speaker, lines[13].speaker) == ("朱尹", "", "현재경")
    assert notes.names == (("주윤", "朱尹"),)
    assert notes.scenes == ("第1场", "第2场", "第3场")
    assert [person.name for person in notes.people] == ["朱尹", "현재경"]


def test_names_and_scenes_are_settled_once(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤 왔어?"], ["응"]])
    models = Models({"응": "주윤"}, {"주윤": "朱尹"})
    assert _run(project, models)
    models.names["주윤"] = "周润"
    project.edit(project.canvases[0].id, "r0", source_text="주윤 갔어?")
    assert _run(project, models)

    assert len(models.scenes) == 1
    assert len(models.asked_names) == 1
    assert project.story().names == {"주윤": "朱尹"}
    assert models.translated[1][1].names == (("주윤", "朱尹"),)


@pytest.mark.parametrize("stop_after", range(1, 7))
def test_stopping_anywhere_gives_the_same_story(tmp_path: Path, stop_after: int) -> None:
    pages = [["주윤 왔어?"], *([f"말{number}"] for number in range(12))]
    project = _project(tmp_path, pages)
    models = Models({"말3": "주윤"}, {"주윤": "朱尹"})
    checks = iter(range(1, 100))
    _run(project, models, should_stop=lambda: next(checks) >= stop_after)
    assert _run(project, models)

    assert len(models.scenes) == 3
    assert project.story().names == {"주윤": "朱尹"}
    speakers = [project.region(canvas.id, "r0").speaker for canvas in project.canvases]
    assert speakers == ["", "", "", "", "c1", *[""] * 8]
    assert models.translated[-1][0][-1].text == "말11"


def test_a_refused_scene_is_reported_and_read_again_next_time(tmp_path: Path) -> None:
    project = _project(tmp_path, [["안녕"]])
    models = Models({"안녕": "주윤"}, fail_scene=lambda number: number == 1)
    assert _run(project, models)
    canvas = project.canvases[0].id
    assert project.region(canvas, "r0").errors == {"speaker": "refused"}
    assert project.region(canvas, "r0").translation == "译안녕"

    assert _run(project, models)
    region = project.region(canvas, "r0")
    assert (region.speaker, region.errors) == ("c1", {})
    assert region.is_current("translation")
    assert len(models.translated) == 2


def test_a_chosen_speaker_is_kept_and_its_line_translated_again(tmp_path: Path) -> None:
    project = _project(tmp_path, [["안녕", "응"]])
    models = Models({"안녕": "주윤", "응": "현재경"})
    assert _run(project, models)
    canvas = project.canvases[0].id
    project.edit(canvas, "r0", speaker="c2")
    assert _run(project, models)

    assert project.region(canvas, "r0").speaker == "c2"
    assert [line.text for line in models.translated[1][0]] == ["안녕"]
    assert models.translated[1][0][0].speaker == "현재경"


def test_renaming_translates_only_the_lines_with_that_name_again(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤 왔어?", "주윤!", "응"]])
    models = Models({}, {"주윤": "朱润"})
    assert _run(project, models)
    canvas = project.canvases[0].id
    project.edit(canvas, "r1", translation="朱润！")
    rules = name_rules({"주윤": "朱尹"})
    project.set_terms({"주윤": Term("朱尹")}, mentions)
    assert _run(project, models)

    assert [line.text for line in models.translated[1][0]] == ["주윤 왔어?"]
    assert models.translated[1][1].names == (("주윤", "朱尹"),)
    assert project.region(canvas, "r1").translation == "朱润！"


def test_invented_people_numbers_and_names_are_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(self, views, known, earlier, novel, source, target):
        return SceneRead("", (Character("boss", "x"), Character("c1", "주윤")), ("김철수",), {"1": "c9", "2": "c1", "77": "c1"})

    monkeypatch.setattr(Models, "read_scene", answer)
    project = _project(tmp_path, [["주윤 왔어?", "응"]])
    assert _run(project, Models({}))
    story = project.story()
    assert [person.id for person in story.characters] == ["c1"]
    assert story.found_names == ()
    assert [region.speaker for region in project.state(project.canvases[0].id).regions] == ["", "c1"]


def test_strip_scenes_show_every_text_with_room_around_it(tmp_path: Path) -> None:
    project = _project(tmp_path, [["a"] * 9])
    strip = ComicProject.create(tmp_path / "strip", tmp_path / "book", ComicSettings(Language.KOREAN, STRIP))
    canvas = strip.canvases[0]
    strip.save_detection(canvas.id, [Region("r1", (0, 10, 50, 60), (0, 10, 50, 60)), Region("r2", (0, 300, 50, 390), (0, 300, 50, 390))])
    (scene,) = scenes(strip)
    assert scene.views[0].box == (0, 0, 300, 400)
    assert [region.id for _, region in scene.items] == ["r1", "r2"]
    assert len(scenes(project)) == 1


def test_the_last_look_puts_people_and_misread_names_right(tmp_path: Path) -> None:
    project = _project(tmp_path, [["야, 주운!", "왜?", "주운은 내 거야"]])
    canvas = project.canvases[0].id
    project.edit(canvas, "r2", source_text="주운은 내 거야!")
    models = Models(
        {"야, 주운!": "주윤", "왜?": "현재경"},
        {"주윤": "朱尹"},
        correction=StoryReview(
            characters=(Character("c1", "주윤", "戴眼镜"), Character("bad", "x")),
            speakers={"1": "c2", "2": "c1", "3": "c9", "99": "c1"},
            spelling={"1": {"주운": "주윤"}, "2": {"왜": "전혀 다른 말"}, "3": {"주운": "주윤"}, "99": {"a": "b"}},
        ),
    )
    assert _run(project, models)
    first, second, typed = project.state(canvas).regions
    assert [(region.speaker, region.source_text) for region in (first, second, typed)] == [
        ("c2", "야, 주윤!"),
        ("c1", "왜?"),
        ("", "주운은 내 거야!"),
    ]
    assert first.is_current("source_text")
    assert project.story().characters[0] == Character("c1", "주윤", "戴眼镜")
    assert models.translated[0][0][0] == TextLine("1", "dialogue", "야, 주윤!", speaker="현재경")
    assert _run(project, models)
    assert len(models.reviewed) == len(models.translated) == 1


def _texts(project: ComicProject) -> list[str | None]:
    return [region.source_text for canvas in project.canvases for region in project.state(canvas.id).regions]


def test_a_misread_name_is_only_put_right_where_it_is_a_name(tmp_path: Path) -> None:
    project = _project(tmp_path, [["현재경아 와", "현재는 안 돼", "현재 씨", "주운 거야", "주운아"]])
    spelling = {"1": {"현재": "현재경"}, "3": {"현재": "현재경"}, "5": {"주운": "주윤"}}
    models = Models({"현재 씨": "현재경"}, correction=StoryReview(spelling=spelling))
    assert _run(project, models)
    assert _texts(project) == ["현재경아 와", "현재는 안 돼", "현재경 씨", "주운 거야", "주윤아"]


def test_a_speaker_a_person_chose_stays_in_the_cast(tmp_path: Path) -> None:
    project = _project(tmp_path, [["a", "b"]])
    canvas = project.canvases[0].id
    models = Models({"a": "주윤", "b": "현재경"}, correction=StoryReview(speakers={"2": "c1"}))
    _run(project, models, should_stop=lambda: bool(models.scenes))
    project.edit(canvas, "r1", speaker="c2")
    assert _run(project, models)
    assert [person.id for person in project.story().characters] == ["c1", "c2"]
    assert [line.speaker for line in models.translated[-1][0]] == ["주윤", "현재경"]


def test_a_rename_reaches_the_line_that_is_being_translated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _project(tmp_path, [["주윤아", "응"]])
    asked: list[tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = []

    async def find_terms(self, lines, known, novel, source, target) -> dict[str, Term]:
        self.searched.append((lines, dict(known)))
        return self.terms

    async def translate(self, lines, before, source, target, notes) -> dict[str, str]:
        asked.append((tuple(line.text for line in lines), notes.names))
        if len(asked) == 1:
            project.set_terms({"주윤": Term("周允")}, mentions)
        return {line.id: "".join(written for _, written in notes.names) or "嗯" for line in lines}

    monkeypatch.setattr(Models, "translate", translate)
    assert _run(project, Models({"주윤아": "주윤"}, {"주윤": "朱尹"}))
    assert [region.translation for region in project.state(project.canvases[0].id).regions] == ["周允", "朱尹"]
    assert asked == [(("주윤아", "응"), (("주윤", "朱尹"),)), (("주윤아",), (("주윤", "周允"),))]


def test_a_chosen_name_survives_a_later_spelling_correction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    failing = [True]

    async def review(self, lines, people, scenes, novel, source, target) -> StoryReview:
        if failing[0]:
            raise ComicStageError("refused")
        return StoryReview(spelling={line.id: {"현채경": "현재경", "주운": "주윤"} for line in lines})

    async def read_scene(self, views, known, earlier, novel, source, target) -> SceneRead:
        return SceneRead("x", (Character("c1", "현채경"),), ("현채경", "주운"), {"1": "c1"})

    monkeypatch.setattr(Models, "review", review)
    monkeypatch.setattr(Models, "read_scene", read_scene)
    project = _project(tmp_path, [["현채경아", "주운아"]])
    models = Models({}, {"현채경": "玄彩京", "현재경": "贤在京", "주운": "朱云", "주윤": "朱尹"})
    assert _run(project, models)
    project.set_terms({"현채경": Term("韩在庆")}, mentions)
    failing[0] = False
    assert _run(project, models)
    story = project.story()
    assert (story.names["현재경"], story.names["주윤"], "주운" in story.names) == ("韩在庆", "朱尹", False)
    assert story.characters == (Character("c1", "현재경"),)
    assert _texts(project) == ["현재경아", "주윤아"]


def test_a_misreading_in_one_line_leaves_another_person_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    people = (Character("c1", "민수"), Character("c2", "민주"))

    async def read_scene(self, views, known, earlier, novel, source, target) -> SceneRead:
        return SceneRead("x", people, ("민수", "민주"), {"1": "c1", "2": "c2", "3": "c1"})

    monkeypatch.setattr(Models, "read_scene", read_scene)
    project = _project(tmp_path, [["민수야", "민주야", "민수 누나"]])
    models = Models({}, {"민수": "民秀", "민주": "敏珠"}, correction=StoryReview(spelling={"3": {"민수": "민주"}}))
    assert _run(project, models)
    assert _texts(project) == ["민수야", "민주야", "민주 누나"]
    assert project.story().characters == people
    assert project.story().names == {"민수": "民秀", "민주": "敏珠"}


def test_a_half_translated_name_is_not_agreed(tmp_path: Path) -> None:
    project = _project(tmp_path, [["주윤아"]])
    assert _run(project, Models({"주윤아": "주윤"}, {"주윤": "朱윤"}))
    assert project.story().names == {}


async def _read_tricky(self, *context):
    people = (Character("c1", "TRICKY", "TRICKY，黑发青年，穿棕色外套"), Character("c2", "JUN", "少年，Tricky的弟弟"))
    return SceneRead("TRICKY和JUN在挑围巾", people, ("TRICKY",), {"1": "c1", "2": "c2", "3": "c1"})


def test_a_word_taken_for_a_name_is_taken_back_everywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Models, "read_scene", _read_tricky)
    project = _project(tmp_path, [["TRICKY, ISN'T IT?", "YOU DECIDE", "OK, JUN."]])
    models = Models({}, {"TRICKY": "特里基", "JUN": "俊"}, words={"TRICKY", "SOMETHING ELSE"})
    assert _run(project, models)
    story = project.story()
    assert story.characters == (
        Character("c1", "黑发青年，穿棕色外套", "黑发青年，穿棕色外套，黑发青年，穿棕色外套"),
        Character("c2", "JUN", "少年，黑发青年，穿棕色外套的弟弟"),
    )
    assert (story.names, story.found_names) == ({"JUN": "俊"}, ())
    assert [names for names, _ in models.asked_names] == [("JUN",)]
    lines, notes = models.translated[0]
    assert "TRICKY" not in str(notes) and [line.speaker for line in lines][0] == "黑发青年，穿棕色外套"
    assert _run(project, models)
    assert len(models.asked_names) == 1


def test_a_name_somebody_chose_is_not_taken_back(tmp_path: Path) -> None:
    project = _project(tmp_path, [["TRICKY, COME HERE"]])
    project.set_terms({"TRICKY": Term("机灵鬼")}, mentions)
    project.forget_names({"TRICKY": ""})
    assert project.story().names == {"TRICKY": "机灵鬼"}


def test_names_are_judged_by_the_lines_that_really_use_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(self, *context):
        return SceneRead("", (Character("c1", "JOY", "女孩"),), speakers={"1": "c1"})

    monkeypatch.setattr(Models, "read_scene", answer)
    project = _project(tmp_path, [["ENJOY YOUR MEAL", *(f"SUCH A JOY TO SEE NUMBER {n}" for n in range(9)), "WAIT, JOY!", "JOY?"]])
    models = Models({}, {"JOY": "乔伊"})
    assert _run(project, models)
    assert models.used_in["JOY"][:2] == ("JOY?", "WAIT, JOY!")
    assert len(models.used_in["JOY"]) == 6


def test_emptying_a_text_reads_nothing_again(tmp_path: Path) -> None:
    project = _project(tmp_path, [["a", "b"]])
    models = Models({"a": "주윤"})
    assert _run(project, models)
    project.edit(project.canvases[0].id, "r1", source_text="")
    assert _run(project, models)
    assert (len(models.scenes), len(models.reviewed)) == (1, 1)


def test_a_text_recognized_later_still_gets_its_speaker(tmp_path: Path) -> None:
    project = _project(tmp_path, [[""]])
    canvas = project.canvases[0].id
    models = Models({"안녕": "주윤"})
    assert _run(project, models)
    assert models.scenes == []
    project.edit(canvas, "r0", source_text="안녕")
    assert _run(project, models)
    assert project.region(canvas, "r0").speaker == "c1"


def test_the_novel_is_read_once_and_only_its_cast_goes_along(tmp_path: Path) -> None:
    project = _project(tmp_path, [["야, 주윤!"], ["왜?"]])
    models = Models({"야, 주윤!": "주윤"}, {"주윤": "朱尹"})
    assert _run(project, models, novel="朱尹看着韩在庆。")
    assert _run(project, models, novel="朱尹看着韩在庆。")
    assert models.novels == ["朱尹看着韩在庆。"]
    assert set(models.casts) == {"朱尹；韩在庆"}
    assert {novel for _, novel in models.asked_names} == {"朱尹看着韩在庆。"}


def test_someone_without_a_name_is_still_a_speaker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(self, views, known, earlier, novel, source, target):
        people = (Character("c1", "", "店员，穿蓝色围裙，很热情"), Character("c2", "", ""))
        return SceneRead("", characters=people, speakers={"1": "c1", "2": "c2"})

    monkeypatch.setattr(Models, "read_scene", answer)
    project = _project(tmp_path, [["어서 오세요", "네"]])
    assert _run(project, Models({}))
    assert project.story().characters == (Character("c1", "店员，穿蓝色围裙", "店员，穿蓝色围裙，很热情"),)
    assert [region.speaker for region in project.state(project.canvases[0].id).regions] == ["c1", ""]


def test_a_scene_may_correct_letters_but_not_replace_a_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(self, views, known, earlier, novel, source, target):
        return SceneRead("", corrections={"1": "오늘 콜?", "2": "완전히 새로운 문장", "3": " ", "8": "x"})

    monkeypatch.setattr(Models, "read_scene", answer)
    project = _project(tmp_path, [["오늘 클?", "응", "아"]])
    assert _run(project, Models({}))
    assert [region.source_text for region in project.state(project.canvases[0].id).regions] == ["오늘 콜?", "응", "아"]


@pytest.mark.parametrize(
    ("source", "translation", "missing"),
    [
        ("주윤아!", "朱尹！", ()),
        ("주윤아!", "周润！", ("주윤",)),
        ("Al, come", "阿尔，过来", ()),
        ("I ALSO came", "我也来了", ()),
        ("al!", "喂！", ("Al",)),
    ],
)
def test_lines_that_write_a_name_another_way_are_found(source: str, translation: str, missing: tuple[str, ...]) -> None:
    rules = name_rules({"주윤": "朱尹", "Al": "阿尔"})
    region = Region("r", (0, 0, 1, 1), (0, 0, 1, 1), source_text=source, translation=translation)
    assert missing_names(region, rules) == missing


class FakeClient:
    def __init__(self, answer: str) -> None:
        self.answer = answer
        self.requests: list[ChatRequest] = []

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        return ChatResponse(self.answer, TokenUsage())


MODEL = ModelConfig("m", "m", ProviderFormat.OPENAI, "https://model.test/v1", "m", ("key",))
LANGUAGES = (Language.KOREAN, Language.CHINESE_SIMPLIFIED)


def test_scene_request_shows_the_pictures_and_what_is_known() -> None:
    client = FakeClient('```json\n{"speakers": {"1": "c1", "2": ""}, "characters": [{"id": "c1"}], "summary": "见面"}\n```')
    view = SceneView(Image.new("RGB", (400, 1000), "white"), (TextLine("1", "dialogue", "안녕"),))
    read = asyncio.run(
        LlmStoryReader(client, MODEL).read_scene((view,), (PEOPLE["주윤"],), ("之前",), "", *LANGUAGES)  # type: ignore[arg-type]
    )

    assert read == SceneRead("见面", (Character("c1", ""),), (), {"1": "c1", "2": ""})
    parts = client.requests[0].user_prompt
    assert "安静的男生" in parts[0]["text"] and "之前" in parts[0]["text"]
    assert parts[2]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert "안녕" in parts[3]["text"]


def test_the_last_look_sees_which_lines_are_sounds() -> None:
    client = FakeClient('{"speakers": {"2": ""}, "characters": []}')
    lines = (TextLine("1", "dialogue", "안녕", speaker="c1"), TextLine("2", "sfx", "쾅", speaker="c1"))
    reader = LlmStoryReader(client, MODEL)  # type: ignore[arg-type]
    review = asyncio.run(reader.review(lines, (PEOPLE["주윤"],), (), "", *LANGUAGES))
    asyncio.run(reader.read_scene((), (), (), "", *LANGUAGES))

    assert review.speakers == {"2": ""}
    assert '{"number": "2", "speaker": "c1", "kind": "sfx", "text": "쾅"}' in client.requests[0].user_prompt
    assert '{"number": "1", "speaker": "c1", "text": "안녕"}' in client.requests[0].user_prompt
    assert all(UNSPOKEN in request.system_prompt for request in client.requests)


@pytest.mark.parametrize("answer", ["", "sorry", "[]", '{"summary": "x"}', '{"speakers": []}'])
def test_unusable_notes_fail_only_the_scene(answer: str) -> None:
    reader = LlmStoryReader(FakeClient(answer), MODEL)  # type: ignore[arg-type]
    with pytest.raises(ComicStageError):
        asyncio.run(reader.read_scene((), (), (), "", *LANGUAGES))


def test_names_are_asked_with_the_novel_and_written_in_the_target_script() -> None:
    client = FakeClient('{"주윤": "朱尹", "현재경": "韩在庆", "남": "x", "재경": 3}')
    reader = LlmTermReader(client, MODEL)  # type: ignore[arg-type]
    names = {"주윤": ("주윤아",), "현재경": ("현재경!",), "재경": ("재경아",)}
    assert asyncio.run(reader.choose_names(names, (), "朱尹说", Language.KOREAN, Language.CHINESE_TRADITIONAL)) == {
        "주윤": "朱尹",
        "현재경": "韓在慶",
    }
    assert "朱尹说" in client.requests[0].user_prompt
    assert "already translated" in client.requests[0].system_prompt


def test_words_are_judged_without_the_notes_on_people() -> None:
    client = FakeClient('{"TRICKY": "word", "JOY": "name", "OTHER": "word", "ACE": 1}')
    reader = LlmTermReader(client, MODEL)  # type: ignore[arg-type]
    names = {"TRICKY": ("TRICKY, ISN'T IT?",), "JOY": ("JOY!",), "ACE": ("ACE!",)}
    assert asyncio.run(reader.ordinary_words(names, Language.ENGLISH)) == {"TRICKY"}
    assert client.requests[0].user_prompt.splitlines()[0] == '{"word": "TRICKY", "lines": ["TRICKY, ISN\'T IT?"]}'


def test_translator_prompt_names_the_speaker_and_the_agreed_names() -> None:
    notes = StoryNotes(("两人见面",), (Character("c1", "朱尹", "安静"),), (("주윤", "朱尹"),))
    prompt = user_prompt((TextLine("1", "dialogue", "주윤아", speaker="韩在庆"), TextLine("2", "sfx", "쾅")), (), notes)
    assert '{"id": "1", "kind": "dialogue", "text": "주윤아", "speaker": "韩在庆"}' in prompt
    assert '{"id": "2", "kind": "sfx", "text": "쾅"}' in prompt
    assert '{"주윤": "朱尹"}' in prompt and "两人见面" in prompt and "安静" in prompt


def test_story_reader_rejects_text_only_formats() -> None:
    model = ModelConfig("m", "m", ProviderFormat.ANTHROPIC, "https://example.test", "m", ("k",))
    with pytest.raises(ValueError):
        LlmStoryReader(FakeClient(""), model)  # type: ignore[arg-type]


def test_a_mark_that_others_put_on_the_page_stays_unless_a_person_wants_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def answer(self, views, known, earlier, novel, source, target):
        lines = [line for view in views for line in view.lines]
        return SceneRead("x", outside={**{line.id: "Some Scans" for line in lines}, "77": "x"})

    monkeypatch.setattr(Models, "read_scene", answer)
    project = _project(tmp_path, [["왔어?", "SOME SCANS"]])
    canvas = project.canvases[0].id
    assert _run(project, Models({}))
    assert [region.keep_original for region in project.state(canvas).regions] == [False, True]
    assert project.region(canvas, "r1").translation is None

    project.edit(canvas, "r1", keep_original=False)
    project.save_scene("again", "", (), (), {}, {}, outside=[(canvas, "r1")])
    assert not project.region(canvas, "r1").keep_original
    assert _run(project, Models({}))
    assert project.region(canvas, "r1").translation == "译SOME SCANS"


@pytest.mark.parametrize(("given", "read"), [({"2": "x"}, {"2": "x"}), (None, {}), (["2"], {})])
def test_the_texts_of_others_are_read_from_the_answer(given: object, read: dict[str, str]) -> None:
    client = FakeClient(json.dumps({"speakers": {}, "outside": given}))
    view = SceneView(Image.new("RGB", (50, 50)), (TextLine("1", "sign", "x"),))
    scene = asyncio.run(LlmStoryReader(client, MODEL).read_scene((view,), (), (), "", *LANGUAGES))  # type: ignore[arg-type]
    assert scene.outside == read


@pytest.mark.parametrize(
    ("whose", "text", "is_named"),
    [
        ("Some Scans", "SOME SCANS", True),
        ("Some Scans", "S0ME SCANS", True),
        ("Some Scans", "SCANS", True),
        ("somesite", "read it at www.somesite.com", True),
        ("某某汉化组", "某某汉化组", True),
        ("a", "What a day", False),
        ("Rin", "Morning", False),
        ("Some Scans", "END", False),
        ("", "END", False),
    ],
)
def test_a_mark_has_to_name_its_owner(whose: str, text: str, is_named: bool) -> None:
    assert _is_named(whose, text) is is_named


def test_what_somebody_says_is_no_mark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def answer(self, views, known, earlier, novel, source, target):
        return SceneRead("x", (PEOPLE["주윤"],), speakers={"1": "c1"}, outside={"1": "주윤 왔어"})

    monkeypatch.setattr(Models, "read_scene", answer)
    project = _project(tmp_path, [["주윤 왔어?"]])
    assert _run(project, Models({}))
    assert not project.region(project.canvases[0].id, "r0").keep_original
