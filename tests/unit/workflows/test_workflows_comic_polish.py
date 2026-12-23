"""What happens to a translation after it was written, and what is read or tried of a long comic."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from tests.unit.workflows.test_workflows_comic import FONTS
from tests.unit.workflows.test_workflows_comic_story import LANGUAGES, MODEL, FakeClient, Models, _project
from transoria.domain import Language
from transoria.workflows.comic.llm_polish import LlmComicPolisher
from transoria.workflows.comic.pipeline import ComicStages, run_comic
from transoria.workflows.comic.project import Character, ComicProject
from transoria.workflows.comic.render import can_be_lettered, region_issues
from transoria.workflows.comic.stages import (
    ComicStageError,
    FlatFillEraser,
    SceneRead,
    SceneRefused,
    StoryNotes,
    StoryReview,
    TextLine,
    TightLine,
)
from transoria.workflows.comic.trial import TRIAL_LINES, try_comic


@dataclass
class Polisher:
    fixes: dict[str, str] = field(default_factory=dict)
    shorter: Callable[[TightLine], str | tuple[str, ...]] = lambda line: line.translation[: line.most]
    refuses: bool = False
    checked: list[tuple[TextLine, ...]] = field(default_factory=list)
    tight: list[tuple[TightLine, ...]] = field(default_factory=list)
    on_check: Callable[[], None] = lambda: None

    async def check(self, lines, before, source, target, notes) -> dict[str, str]:
        self.checked.append(lines)
        self.on_check()
        if self.refuses:
            raise ComicStageError("refused")
        return {line.id: self.fixes[line.text] for line in lines if line.id and line.text in self.fixes}

    async def shorten(self, lines, source, target, notes) -> dict[str, tuple[str, ...]]:
        self.tight.append(lines)
        if self.refuses:
            raise ComicStageError("refused")
        texts = {line.id: self.shorter(line) for line in lines}
        return {number: (text,) if isinstance(text, str) else text for number, text in texts.items()}

    def release(self) -> None:
        return None


@pytest.fixture
def font() -> Path:
    for name in FONTS:
        if Path(name).exists():
            return Path(name)
    pytest.skip("no Chinese font on this machine")


def _stages(models: Models, polisher: Polisher | None = None, font: Path | None = None, **more: object) -> ComicStages:
    stages = ComicStages(models, models, models, FlatFillEraser(), story_reader=models, term_reader=models, **more)
    return replace(stages, checker=polisher, shortener=polisher if font else None, font_path=font)


def _run(project: ComicProject, stages: ComicStages, **how: object) -> bool:
    return asyncio.run(run_comic(project, stages, **how))


def _lines(project: ComicProject) -> list[tuple[str | None, bool, str]]:
    return [
        (region.translation, region.checked, region.note)
        for canvas in project.canvases
        for region in project.state(canvas.id).regions
    ]


# Checking


def test_only_wrong_lines_are_changed_and_each_is_checked_once(tmp_path: Path) -> None:
    project = _project(tmp_path, [["안녕", "잘 가"]])
    polisher = Polisher({"안녕": "你好 "})
    assert _run(project, _stages(Models({}), polisher))
    assert _lines(project) == [("你好", True, "corrected"), ("译잘 가", True, "")]
    assert project.region("001.png", "r0").history == ("译안녕",)

    assert _run(project, _stages(Models({}), polisher))
    assert len(polisher.checked) == 1

    project.edit("001.png", "r1", source_text="또 봐")
    assert _run(project, _stages(Models({}), polisher))
    # The other line goes along, so that the context is there, but nothing is asked about it.
    assert [(line.id, line.translation) for line in polisher.checked[1]] == [("1", "译또 봐")]


@pytest.mark.parametrize("fix", ["", "  ", "译안녕", "朱尹안녕", "你好", "周润，你好"])
def test_a_fix_that_makes_it_worse_is_not_taken(tmp_path: Path, fix: str) -> None:
    project = _project(tmp_path, [["주윤 안녕"]])
    models = Models({"주윤 안녕": "주윤"}, {"주윤": "朱尹"})
    models.translate = _answers({"주윤 안녕": "朱尹，你好"})  # type: ignore[method-assign]
    assert _run(project, _stages(models, Polisher({"주윤 안녕": fix})))
    assert _lines(project) == [("朱尹，你好", True, "")]


def _answers(texts: dict[str, str]):
    async def translate(lines, before, source, target, notes) -> dict[str, str]:
        return {line.id: texts[line.text] for line in lines}

    return translate


def test_what_a_person_typed_or_asked_for_is_not_checked(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나", "둘", "셋"]])
    models = Models({})
    assert _run(project, _stages(models))
    project.edit("001.png", "r0", translation="我写的")
    polisher = Polisher({"하나": "改了", "둘": "改了"})
    asked = frozenset({("001.png", "r1")})
    assert _run(project, _stages(models, polisher), only=asked, again="translation")
    assert polisher.checked == []
    assert _run(project, _stages(models, polisher))
    assert [(line.id, line.text) for line in polisher.checked[0]] == [("1", "셋")]
    assert [text for text, _, _ in _lines(project)] == ["我写的", "译둘", "译셋"]


def test_typed_meanwhile_wins_over_the_check(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나"]])
    polisher = Polisher({"하나": "改了"})
    polisher.on_check = lambda: project.edit("001.png", "r0", translation="我写的")
    assert _run(project, _stages(Models({}), polisher))
    assert project.region("001.png", "r0").translation == "我写的"


def test_a_refused_check_stops_nothing_and_does_not_count_as_checked(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나"]])
    assert _run(project, _stages(Models({}), Polisher(refuses=True)))
    assert _lines(project) == [("译하나", False, "")]
    assert project.region("001.png", "r0").patch


def test_a_long_comic_is_checked_in_parts_that_overlap_nowhere(tmp_path: Path) -> None:
    project = _project(tmp_path, [[f"대사{page}-{line}" for line in range(7)] for page in range(13)])
    polisher = Polisher()
    assert _run(project, _stages(Models({}), polisher, check_at_once=4))
    asked = [line.text for lines in polisher.checked for line in lines if line.id]
    assert len(asked) == len(set(asked)) == 91
    assert max(len(lines) for lines in polisher.checked) == 40


# Shortening


LONG = "这句话实在太长了根本不可能放进这么小的一个气泡里面去无论怎么排版都是放不下的所以一定要改短才行"


def _too_long(tmp_path: Path, texts: list[str]) -> tuple[ComicProject, Models]:
    models = Models({})
    models.translate = _answers(dict.fromkeys(texts, LONG))  # type: ignore[method-assign]
    return _project(tmp_path, [texts]), models


def test_what_does_not_fit_is_shortened_and_then_drawn(tmp_path: Path, font: Path) -> None:
    project, models = _too_long(tmp_path, ["하나"])
    polisher = Polisher()
    assert _run(project, _stages(models, polisher, font))
    region = project.region("001.png", "r0")
    assert region.translation == LONG[: polisher.tight[0][0].most]
    assert (region.history, region.note, region.checked) == ((LONG,), "too_long", True)
    assert region_issues(project, project.canvases[0], region, font) == ()
    assert can_be_lettered(project, project.canvases[0], region, font)
    assert _run(project, _stages(models, polisher, font))
    assert len(polisher.tight) == 1


def test_the_longest_version_that_fits_is_taken(tmp_path: Path, font: Path) -> None:
    project, models = _too_long(tmp_path, ["하나"])
    polisher = Polisher(shorter=lambda line: (LONG[:-1], "", "短", "短一点", "하나"))
    assert _run(project, _stages(models, polisher, font))
    assert project.region("001.png", "r0").translation == "短一点"


def test_the_second_time_starts_from_the_shortest_version(tmp_path: Path, font: Path) -> None:
    project, models = _too_long(tmp_path, ["하나"])
    polisher = Polisher(shorter=lambda line: (LONG[:-1], LONG[:-3], LONG[:-2]))
    assert _run(project, _stages(models, polisher, font))
    assert [lines[0].translation for lines in polisher.tight] == [LONG, LONG[:-3]]


def test_one_that_is_still_too_long_is_asked_once_more_from_there(tmp_path: Path, font: Path) -> None:
    project, models = _too_long(tmp_path, ["하나", "둘"])
    answers = iter(["短句", LONG[:-1], "也短"])
    polisher = Polisher(shorter=lambda line: next(answers))
    assert _run(project, _stages(models, polisher, font))
    assert [[line.translation for line in lines] for lines in polisher.tight] == [[LONG, LONG], [LONG[:-1]]]
    assert [text for text, _, _ in _lines(project)] == ["短句", "也短"]


@pytest.mark.parametrize("answer", ["", LONG, LONG + "啊", LONG[:-1], "하나"])
def test_without_a_shorter_one_the_old_stays_and_is_not_asked_for_again(tmp_path: Path, font: Path, answer: str) -> None:
    project, models = _too_long(tmp_path, ["하나"])
    polisher = Polisher(shorter=lambda line: answer)
    assert _run(project, _stages(models, polisher, font))
    assert project.region("001.png", "r0").translation == LONG
    assert len(polisher.tight) == 2
    assert _run(project, _stages(models, polisher, font))
    assert len(polisher.tight) == 2

    project.move("001.png", "r0", area=(10, 0, 110, 30))
    assert _run(project, _stages(models, polisher, font))
    assert len(polisher.tight) == 4


def test_a_refusal_to_shorten_is_final_and_typed_lines_are_left_alone(tmp_path: Path, font: Path) -> None:
    project, models = _too_long(tmp_path, ["하나", "둘"])
    assert _run(project, _stages(models))
    project.edit("001.png", "r1", translation=LONG)
    polisher = Polisher(refuses=True)
    for _ in range(2):
        assert _run(project, _stages(models, replace(polisher), font))
    assert [[line.text for line in lines] for lines in polisher.tight] == [["하나"]]
    assert [text for text, _, _ in _lines(project)] == [LONG, LONG]


def test_a_line_translated_again_is_made_to_fit_too(tmp_path: Path, font: Path) -> None:
    project, models = _too_long(tmp_path, ["하나", "둘"])
    assert _run(project, _stages(models))
    polisher = Polisher()
    asked = frozenset({("001.png", "r0")})
    assert _run(project, _stages(models, polisher, font), only=asked, again="translation")
    assert [[line.text for line in lines] for lines in polisher.tight] == [["하나"]]
    assert project.region("001.png", "r1").translation == LONG


# Reading the story side by side


class Reader(Models):
    """Counts how many scenes it reads at once, and refuses those that mention what it does not like."""

    def __init__(self, refuses: str = "", **more: object) -> None:
        super().__init__({}, **more)
        self.refuses = refuses
        self.now = 0
        self.most: list[int] = []

    async def read_scene(self, views, known, earlier, novel, source, target) -> SceneRead:
        self.now += 1
        self.most.append(self.now)
        await asyncio.sleep(0.01)
        self.now -= 1
        texts = [line.text for view in views for line in view.lines]
        self.scenes.append((tuple(texts), known, earlier))
        if self.refuses and any(self.refuses in text for text in texts):
            raise SceneRefused("no")
        who = Character(f"c{len(known) + 1}", "현재경", f"看过{texts[0]}")
        return SceneRead(texts[0], (who,), (), {"1": who.id}, {})


PAGES = [[f"대사{number}"] for number in range(48)]


def test_scenes_are_read_side_by_side_once_the_first_people_are_known(tmp_path: Path) -> None:
    project = _project(tmp_path, PAGES)
    reader = Reader()
    assert _run(project, _stages(reader, story_at_once=4), until="story")
    assert reader.most[:3] == [1, 1, 1]
    assert max(reader.most) == 4
    assert len(reader.scenes) == 8 and len(project.story().scenes) == 8


def test_one_person_met_in_two_scenes_at_once_is_one_person(tmp_path: Path) -> None:
    project = _project(tmp_path, PAGES)
    told = (Character("c1", "주윤", "学生"),)
    project.save_scene("a", "", told, (), {}, {})
    project.save_scene("b", "", [Character("c1", "주윤", "学生，左撇子"), Character("c2", "현재경", "高个")], (), {("001.png", "r0"): "c2"}, {}, met=told)
    project.save_scene("c", "", [Character("c1", "주윤", "学生，戴眼镜"), Character("c2", "현재경", "爱笑")], (), {("002.png", "r0"): "c2"}, {}, met=told)
    project.save_scene("d", "", [Character("c2", "남자", "路人")], (), {("003.png", "r0"): "c2"}, {}, met=told)
    assert project.story().characters == (
        Character("c1", "주윤", "学生，左撇子"),
        Character("c2", "현재경", "高个"),
        Character("c3", "남자", "路人"),
    )
    assert [project.region(f"00{page}.png", "r0").speaker for page in (1, 2, 3)] == ["c2", "c2", "c3"]


def test_a_refused_scene_is_asked_of_another_model_only_and_keeps_nothing_from_the_review(tmp_path: Path) -> None:
    project = _project(tmp_path, PAGES)
    reader = Reader(refuses="대사7")
    assert _run(project, _stages(reader, story_at_once=4, story_by="a"))
    assert project.region("008.png", "r0").errors == {"speaker": "no"}
    assert project.region("008.png", "r0").translation == "译대사7"
    assert len(reader.reviewed) == 1
    assert "대사7" not in [line.text for line in reader.reviewed[0][0]]

    assert _run(project, _stages(reader, story_at_once=4, story_by="a"))
    assert (len(reader.scenes), len(reader.reviewed)) == (8, 1)

    other = Reader()
    assert _run(project, _stages(other, story_at_once=4, story_by="b"))
    assert [texts[1] for texts, _, _ in other.scenes] == ["대사7"]
    assert project.region("008.png", "r0").errors == {}
    assert project.story().refused == {}


def test_scenes_with_nothing_to_translate_are_not_read(tmp_path: Path) -> None:
    project = _project(tmp_path, [[f"已经是中文{number}"] for number in range(12)] + PAGES[:6])
    reader = Reader(correction=StoryReview())
    assert _run(project, _stages(reader))
    assert [texts[0] for texts, _, _ in reader.scenes] == ["대사0"]
    assert len(reader.reviewed) == 1


@pytest.mark.parametrize("stop_after", [0, 1, 4, 6])
def test_reading_side_by_side_can_be_stopped_and_goes_on(tmp_path: Path, stop_after: int) -> None:
    project = _project(tmp_path, PAGES)
    reader = Reader()
    assert not _run(project, _stages(reader, story_at_once=4), should_stop=lambda: len(reader.scenes) >= stop_after)
    assert _run(project, _stages(reader, story_at_once=4))
    assert len(reader.scenes) == 8 == len({texts for texts, _, _ in reader.scenes})


# A trial


def test_a_trial_translates_the_first_scenes_and_the_whole_run_goes_on_from_there(tmp_path: Path) -> None:
    pages = [["하나", "둘", "셋", "넷"] for _ in range(30)]
    texts = [[f"{text}{page}" for text in lines] for page, lines in enumerate(pages)]
    project = _project(tmp_path, texts)
    models, polisher = Models({}), Polisher()
    assert asyncio.run(try_comic(project, _stages(models, polisher)))
    done = [text for text, _, _ in _lines(project) if text]
    assert TRIAL_LINES <= len(done) <= 30
    assert done == [f"译{text}" for lines in texts for text in lines][: len(done)]
    assert models.reviewed == []
    assert all(project.region(f"00{page}.png", "r0").patch for page in range(1, 6))

    tried = [line.text for lines, _ in models.translated for line in lines]
    read = len(models.scenes)
    assert _run(project, _stages(models, polisher))
    texts_translated = [line.text for lines, _ in models.translated for line in lines]
    assert len(texts_translated) == len(set(texts_translated)) == 120
    assert texts_translated[: len(tried)] == tried
    assert not {texts for texts, _, _ in models.scenes[:read]} & {texts for texts, _, _ in models.scenes[read:]}


def test_a_trial_skips_what_is_translated_already_and_a_short_comic_is_tried_whole(tmp_path: Path) -> None:
    project = _project(tmp_path, [[f"已经是中文{number}"] for number in range(12)] + PAGES[:3])
    models = Models({})
    assert asyncio.run(try_comic(project, _stages(models)))
    assert [line.text for line in models.translated[0][0]] == ["대사0", "대사1", "대사2"]
    assert [texts[0] for texts, _, _ in models.scenes] == ["대사0"]


def test_forgotten_translations_are_made_again_but_not_what_was_typed(tmp_path: Path) -> None:
    project = _project(tmp_path, [["하나", "둘"]])
    models = Models({})
    assert _run(project, _stages(models))
    project.edit("001.png", "r0", translation="我写的")
    project.forget_translations()
    assert _run(project, _stages(models))
    assert [[line.text for line in lines] for lines, _ in models.translated] == [["하나", "둘"], ["둘"]]
    assert models.translated[1][0][0].translation == ""


# What the model is asked


class Answers(FakeClient):
    """One answer after the other."""

    def __init__(self, *answers: str) -> None:
        super().__init__("")
        self.answers = list(answers)

    async def chat(self, request):
        self.answer = self.answers.pop(0)
        return await super().chat(request)


CHECKED = (
    TextLine("1", "dialogue", "갔어", "他走了", speaker="朱尹"),
    TextLine("", "dialogue", "응", "嗯"),
    TextLine("2", "dialogue", "왔어", "他来了"),
    TextLine("3", "dialogue", "하나", "一"),
)
FOUND = '{"id": "1", "problem": "人称", "translation": "她走開了"}\n{"id": "2", "problem": "人称", "translation": "她来了"}\n'


def _checked(client: FakeClient) -> dict[str, str]:
    polisher = LlmComicPolisher(client, MODEL)  # type: ignore[arg-type]
    return asyncio.run(polisher.check(CHECKED, (), Language.KOREAN, Language.CHINESE_TRADITIONAL, StoryNotes()))


@pytest.mark.parametrize(
    ("verdict", "kept"),
    [
        # The new one is second for the first line and first for the next.
        ('{"1": "b", "2": "a"}', {"1": "她走開了", "2": "她來了"}),
        ('{"1": "a", "2": "b"}', {}),
        ('{"1": "b", "2": "same"}', {"1": "她走開了"}),
        ('{"2": "a"}', {"2": "她來了"}),
        ("sorry", {}),
    ],
)
def test_a_correction_counts_only_if_it_is_chosen_without_knowing_which_is_new(verdict: str, kept: dict[str, str]) -> None:
    client = Answers(FOUND + '{"id": "3", "translation": " 一 "}\n{"id": "9", "translation": "x"}', verdict)
    assert _checked(client) == kept
    first, second = (request.user_prompt for request in client.requests)
    assert '{"id": "1", "kind": "dialogue", "text": "갔어", "translation": "他走了", "speaker": "朱尹"}' in first
    assert '{"kind": "dialogue", "text": "응", "translation": "嗯"}' in first
    assert '{"id": "1", "kind": "dialogue", "text": "갔어", "a": "他走了", "b": "她走開了", "speaker": "朱尹"}' in second
    assert '{"id": "2", "kind": "dialogue", "text": "왔어", "a": "她來了", "b": "他来了"}' in second
    assert '{"kind": "dialogue", "text": "하나", "translation": "一"}' in second


def test_a_correction_keeps_its_lines() -> None:
    client = Answers('{"id": "1", "problem": "人称", "translation": "她\\n\\n走開了\\n！"}', '{"1": "b"}')
    assert _checked(client) == {"1": "她\n走開了！"}


def test_without_corrections_nobody_is_asked_to_choose() -> None:
    client = Answers("{}")
    assert _checked(client) == {}
    assert len(client.requests) == 1


@pytest.mark.parametrize("answer", ["", "没有问题", "[]"])
def test_an_unusable_check_is_none(answer: str) -> None:
    with pytest.raises(ComicStageError):
        asyncio.run(LlmComicPolisher(FakeClient(answer), MODEL).check((), (), *LANGUAGES, StoryNotes()))  # type: ignore[arg-type]
    assert asyncio.run(LlmComicPolisher(FakeClient("{}"), MODEL).check((), (), *LANGUAGES, StoryNotes())) == {}  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("answer", "versions"),
    [
        ('{"1": ["一起走開", " 走吧 ", 3]}', {"1": ("一起走開", "走吧")}),
        ('{"1": ["走\\n吧\\n！"]}', {"1": ("走\n吧！",)}),
        ('```json\n{"1": "走吧"}\n```', {"1": ("走吧",)}),
        ('{"1": null, "2": ["走"]}', {"1": ()}),
        ("sorry", {}),
    ],
)
def test_shortening_says_how_much_room_there_is(answer: str, versions: dict[str, tuple[str, ...]]) -> None:
    client = FakeClient(answer)
    polisher = LlmComicPolisher(client, MODEL)  # type: ignore[arg-type]
    line = TightLine("1", "가자", "我们一起走吧", 4)
    assert asyncio.run(polisher.shorten((line,), Language.KOREAN, Language.CHINESE_TRADITIONAL, StoryNotes())) == versions
    assert '"most": 4' in client.requests[0].user_prompt
