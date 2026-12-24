from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import pairwise
from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont

from transoria.domain import Language
from transoria.workflows.comic import typeface
from transoria.workflows.comic.canvas import PAGED, Box, PageReader
from transoria.workflows.comic.columns import Columns
from transoria.workflows.comic.lettering import MIN_FONT_PX, Lettering, _balanced, _Letters, _phrase_ends, fit_text
from transoria.workflows.comic.lines import broken_like, on_one_line, swapped, tidy
from transoria.workflows.comic.pipeline import _erase
from transoria.workflows.comic.polish import is_too_long
from transoria.workflows.comic.project import ComicProject, ComicProjectError, ComicSettings, Region
from transoria.workflows.comic.render import RenderedPages, fits, runs_down, usual_shape
from transoria.workflows.comic.stages import FlatFillEraser
from transoria.workflows.comic.story import StoryIndex
from transoria.workflows.comic.typeface import Face, is_one_column, starts_even


CHINESE, JAPANESE, KOREAN, ENGLISH = (
    Language.CHINESE_SIMPLIFIED, Language.JAPANESE, Language.KOREAN, Language.ENGLISH,
)
PAGE = "1.png"


@pytest.fixture
def plain() -> Face:
    found = typeface._faces(typeface.PLAIN_FONTS, CHINESE)
    if not found:
        pytest.skip("no Chinese font on this machine")
    return found[0]


def _down(columns: list[str], face: Face, px: int = 30, step: int = 42) -> Image.Image:
    """Ink of a text written downwards, columns from right to left."""
    letters = Columns(_Letters(face, px))
    masks = [letters.mask(column, 0) for column in columns]
    ink = Image.new("L", (step * len(masks) + px, max(mask.height for mask in masks)))
    for index, mask in enumerate(masks):
        place = (step * (len(masks) - 1 - index), 0)
        ink.paste(255, (place[0], 0, place[0] + mask.width, mask.height), mask)
    return ink


def _across(text: str, face: Face, align: str) -> Image.Image:
    ink = Image.new("L", (400, 160))
    font, _ = _Letters(face, 40).parts("国")[0]
    ImageDraw.Draw(ink).multiline_text((30, 30), text, font=font, fill=255, align=align)
    return ink


def _comic(
    tmp_path: Path,
    texts: list[tuple[Image.Image, tuple[int, int], Box, Box]],
    source: Language = JAPANESE,
    target: Language = CHINESE,
    kind: str = "dialogue",
) -> ComicProject:
    """One page; each text is its ink, where that goes, and the box and the room it is said to have."""
    root = tmp_path / "book"
    root.mkdir(parents=True)
    page = Image.new("RGB", (900, 900), "white")
    for ink, place, _, _ in texts:
        page.paste("black", (*place, place[0] + ink.width, place[1] + ink.height), ink)
    page.save(root / PAGE)
    project = ComicProject.create(tmp_path / "p", root, ComicSettings(source, PAGED, True, target))
    project.save_detection(PAGE, [Region(f"r{index}", box, room, kind) for index, (*_, box, room) in enumerate(texts)])
    return project


def _made(project: ComicProject, region_id: str, source: str, translation: str) -> None:
    """As models do it, so nothing counts as typed by a person."""
    for result, text in (("source_text", source), ("translation", translation)):
        basis = project.region(PAGE, region_id).basis(result)
        project.save_result(PAGE, region_id, result, text, basis)
    _erase(
        project, project.canvases[0], project.region(PAGE, region_id), PageReader(project.folder), FlatFillEraser(), None
    )


def _ink(project: ComicProject, face: Face, box: Box) -> Image.Image:
    page = RenderedPages(project, face.path)[PAGE].convert("L")
    return page.crop(box).point(lambda value: 255 if value < 128 else 0)


def _columns(ink: Image.Image) -> int:
    row = ink.convert("F").resize((ink.width, 1), Image.Resampling.BOX)
    inked = [row.getpixel((x, 0)) > 0 for x in range(ink.width)]
    ends, last = 0, -99
    for x, (before, now) in enumerate(pairwise([False, *inked])):
        ends += now and not before and x - last > 6
        last = x if now else last
    return ends


@pytest.mark.parametrize(
    ("lines", "text"),
    [
        ("I UNDER-\nSTAND", "I UNDERSTAND"),
        ("WAIT -\nWHAT?", "WAIT - WHAT?"),
        ("I-\nI DON'T", "I- I DON'T"),
        ("今日は\n雨だ", "今日は雨だ"),
        ("그날\n밤", "그날 밤"),
        ("", ""),
    ],
)
def test_lines_become_one_text(lines: str, text: str) -> None:
    assert on_one_line(lines) == text


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        (" 好 \n\n  的  吧 \n", "好\n的 吧"),
        ("真的\n？！", "真的？！"),
        ("「\n好的\n」", "「好的」"),
        ("……\n好的", "……\n好的"),
    ],
)
def test_marks_do_not_stand_on_lines_of_their_own(raw: str, text: str) -> None:
    assert tidy(raw) == text


@pytest.mark.parametrize(
    ("text", "earlier", "lines"),
    [
        ("プロフェッサーと彼は観た？", "プロフェソルと\n彼は\n観た？", "プロフェッサーと\n彼は\n観た？"),
        ("YEAH, RIGHT. NICE GOING.", "YEAH,RIGHT.\nICE GOING.", "YEAH, RIGHT.\nNICE GOING."),
        ("UNBELIEVABLE!", "UNBELIEV-\nABLE.", "UNBELIEV-\nABLE!"),
        ("UNBELIEVABLE.", "UNBELIEV-\nABLE.", "UNBELIEV-\nABLE."),
        ("全く別の言葉", "あい\nうえお", ""),
        ("あい\nう", "あいう", "あい\nう"),
        ("あいう", "", ""),
    ],
)
def test_a_corrected_text_keeps_its_lines(text: str, earlier: str, lines: str) -> None:
    assert broken_like(text, earlier) == lines


def test_lines_go_to_the_translator_and_nowhere_else(tmp_path: Path) -> None:
    project = _comic(tmp_path, [(Image.new("L", (9, 9)), (0, 0), (0, 0, 90, 90), (0, 0, 90, 90))])
    _made(project, "r0", "これは\n本だ", "这是\n书")
    region = project.region(PAGE, "r0")
    assert (region.source_text, region.source_lines) == ("これは本だ", "これは\n本だ")
    assert StoryIndex(project).line("1", region).text == "これは\n本だ"

    assert project.replace_in([(PAGE, "r0")], "translation", "是书", "很好")
    assert project.region(PAGE, "r0").translation == "这很好"
    replaced = project.replace_in([(PAGE, "r0")], "source_text", "本", "雑誌")
    assert project.region(PAGE, "r0").source_lines == "これは\n雑誌だ"
    project.put_back(replaced, "source_text")
    region = project.region(PAGE, "r0")
    assert (region.source_text, region.source_lines) == ("これは本だ", "これは\n本だ")


@pytest.mark.parametrize(
    ("text", "old", "new", "result"),
    [
        ("我很喜\n欢你", "喜欢", "爱", "我很爱你"),
        ("you would\ncome", "would come", "went", "you went"),
        ("a.b\nab", "a.b", r"\1", "\\1\nab"),
        ("好\n的", "坏", "x", "好\n的"),
    ],
)
def test_words_are_replaced_across_a_line_end(text: str, old: str, new: str, result: str) -> None:
    assert swapped(text, old, new) == result


def test_long_signs_and_brackets_turn_and_marks_share_a_cell(plain: Face) -> None:
    letters = Columns(_Letters(plain, 40))
    assert letters.getlength("好！？") == letters.getlength("好的") == 80
    assert letters.getlength("12") == letters.getlength("！") == 40
    assert letters.getlength("《好》") == 80
    for sign in ("—", "…", "《", "（", "ー"):
        across, upright = letters.mask(sign, 0).getbbox(), _Letters(plain, 40)
        assert across is not None
        font, _ = upright.parts(sign)[0]
        drawn = Image.new("L", (120, 120))
        ImageDraw.Draw(drawn).text((40, 80), sign, font=font, fill=255, anchor="ls")
        level = drawn.getbbox()
        assert (level[2] - level[0] > level[3] - level[1]) == (across[2] - across[0] < across[3] - across[1])


def test_stops_sit_to_the_upper_right() -> None:
    for face in typeface._faces((*typeface.PLAIN_FONTS, *typeface.SERIF_FONTS), CHINESE):
        for sign in "，、。":
            mask = Columns(_Letters(face, 40)).mask(sign, 0)
            left, top, right, bottom = mask.getbbox()
            assert (left + right) / 2 > mask.width / 2 and (top + bottom) / 2 < mask.height / 2, (face, sign)


def test_given_lines_are_kept_unless_the_letters_would_get_small(plain: Face) -> None:
    assert fit_text("今天\n天气很好", (300, 300), plain, 40).lines == ("今天", "天气很好")
    assert fit_text("今天\n天气很好", (300, 300), plain, 40, (), True).lines == ("今天", "天气很好")
    low = fit_text("I never\nthought\nyou would\ncome\nback", (244, 70), plain, 40)
    assert low.fits and len(low.lines) < 5
    narrow = fit_text("今天\n天气真的非常非常非常好", (120, 300), plain, 40)
    assert len(narrow.lines) > 2 and narrow.font_px > 12


def test_a_text_without_lines_gets_as_many_as_the_original(plain: Face) -> None:
    text, room = "快跑！我来挡住他们！", (600, 200)
    assert fit_text(text, room, plain, 30).lines == (text,)
    assert fit_text(text, room, plain, 30, (), False, 2).lines == ("快跑！", "我来挡住他们！")
    assert fit_text("好的呀", room, plain, 30, (), False, 3).lines == ("好的呀",)
    # Smaller letters are better than a sound cut in two.
    assert len(fit_text("一哆嗦", (222, 193), plain, 90).lines) == 2
    assert fit_text("一哆嗦", (222, 193), plain, 90, (), False, 1).lines == ("一哆嗦",)


@pytest.mark.parametrize("text", ["你好\n\n今天的天气真的非常好，我们一起出去玩吧", "国\n\n国", "\n \n国有我道国有我道国有我道"])
@pytest.mark.parametrize("is_vertical", [False, True])
def test_empty_lines_do_no_harm(plain: Face, text: str, is_vertical: bool) -> None:
    for size in ((160, 300), (100, 160)):
        found = fit_text(text, size, plain, 60, (), is_vertical)
        assert found.fits and "".join(found.lines) == "".join(text.split())


def test_lines_the_original_lacks_do_not_make_letters_small(tmp_path: Path, plain: Face) -> None:
    ink = _down(["国有我道国有"], plain, px=40)
    box = (300, 200, 300 + ink.width, 220 + ink.height)
    project = _comic(tmp_path, [(ink, (300, 205), box, box)])
    _made(project, "r0", "国有我道国有", "国国\n国国\n国国国")
    drawn = _ink(project, plain, box)
    assert _columns(drawn) == 1 and drawn.getbbox()[3] > ink.height // 2

    project.edit(PAGE, "r0", translation="国国\n国国\n国国")
    assert _columns(_ink(project, plain, box)) == 3


@pytest.mark.parametrize("rows", range(5))
def test_wherever_a_text_is_cut_nothing_is_lost_and_no_mark_is_misplaced(plain: Face, rows: int) -> None:
    for text in ("他低声说：“快跑（别回头）！”然后，就没有然后了……", "WAIT, YOU DON'T MEAN (THAT)... RIGHT?!"):
        for width in range(130, 400, 11):
            for is_vertical in {False, "，" in text}:
                room = (400, width) if is_vertical else (width, 400)
                lettering = fit_text(text, room, plain, 30, (), is_vertical, rows)
                assert "".join("".join(lettering.lines).split()) == "".join(text.split())
                assert not any(line[-1] in "“（(" or line[0] in "，。！”）…?!)" for line in lettering.lines), lettering
                if lettering.fits:
                    letters = _Letters(plain, lettering.font_px)
                    writing = Columns(letters) if is_vertical else letters
                    assert max(map(writing.getlength, lettering.lines)) <= width


def test_columns_are_counted_on_the_picture(plain: Face) -> None:
    assert is_one_column(_down(["…ん？"], plain), "…\nん？")
    assert is_one_column(_down(["顔、真っ赤"], plain), "顔、\n真っ赤")
    assert not is_one_column(_down(["顔、", "真っ赤"], plain), "顔、\n真っ赤")
    assert not is_one_column(_down(["顔、本当", "真っ赤だ"], plain, step=30), "顔、本当\n真っ赤だ")
    assert not is_one_column(Image.new("L", (50, 50)), "顔、\n真っ赤")
    # Where only a piece was found, nothing can be said.
    assert not is_one_column(_down(["顔、"], plain), "顔、本当\n真っ赤だ")


def test_lines_that_begin_at_the_same_place(plain: Face) -> None:
    assert starts_even(_across("国有\n国有我道国有我道", plain, "left"))
    assert not starts_even(_across("国有\n国有我道国有我道", plain, "center"))
    assert not starts_even(_across("国有\n国有我道国有我道", plain, "right"))
    assert not starts_even(_across("国有我道\n国有我道", plain, "left"))


@pytest.mark.parametrize("align", ["left", "center"])
def test_lines_begin_where_the_original_ones_did(tmp_path: Path, plain: Face, align: str) -> None:
    ink = _across("国有我道国有我道\n国有", plain, align)
    box = (100, 100, 100 + ink.width, 100 + ink.height)
    project = _comic(tmp_path, [(ink, (100, 100), box, box)], KOREAN)
    _made(project, "r0", "국유아도국유아도\n국유", "国国国国国国\n国国")
    drawn = _ink(project, plain, box)
    left, top, right, bottom = drawn.getbbox()
    middle = (top + bottom) // 2
    first, second = drawn.crop((0, 0, drawn.width, middle)).getbbox(), drawn.crop((0, middle, *drawn.size)).getbbox()
    assert (abs(first[0] - second[0]) < 5) is (align == "left")


def test_a_sound_stays_in_one_piece(tmp_path: Path, plain: Face) -> None:
    ink = _down(["国有"], plain, 90)
    box = (100, 100, 260, 390)
    for kind, count in (("sfx", 1), ("dialogue", 2)):
        project = _comic(tmp_path / kind, [(ink, (90, 60), box, box)])
        project.save_result(PAGE, "r0", "source_text", "国有", project.region(PAGE, "r0").basis("source_text"), kind=kind)
        _made(project, "r0", "国有", "国国国国国")
        assert project.region(PAGE, "r0").kind == kind
        assert _columns(_ink(project, plain, box)) == count


@pytest.mark.parametrize(
    ("source", "target", "direction", "is_down"),
    [
        (JAPANESE, CHINESE, "", True),
        (JAPANESE, Language.CHINESE_TRADITIONAL, "", True),
        (JAPANESE, ENGLISH, "", False),
        (JAPANESE, ENGLISH, "vertical", False),
        (JAPANESE, CHINESE, "horizontal", False),
        (KOREAN, CHINESE, "", False),
        (KOREAN, CHINESE, "vertical", True),
    ],
)
def test_the_translation_runs_like_the_original(
    tmp_path: Path, plain: Face, source: Language, target: Language, direction: str, is_down: bool
) -> None:
    ink = _down(["国有我道国", "国有我道"], plain)
    box = (290, 190, 310 + ink.width, 210 + ink.height)
    project = _comic(tmp_path, [(ink, (300, 200), box, box)], source, target)
    text = "GO ON\nTHEN" if target is ENGLISH else "国国国国国\n国国国"
    _made(project, "r0", "国有我道国\n国有我道", text)
    if direction:
        project.edit(PAGE, "r0", direction=direction)

    left, top, right, bottom = _ink(project, plain, box).getbbox()
    assert (bottom - top > right - left) is is_down
    assert fits(project.region(PAGE, "r0"), text, plain.path, project.settings)


@pytest.mark.parametrize(("target", "has_room"), [(CHINESE, True), (ENGLISH, False)])
def test_only_chinese_has_room_downwards(target: Language, has_room: bool) -> None:
    settings, narrow = ComicSettings(JAPANESE, PAGED, True, target), (0, 0, 30, 400)
    face = Path(typeface._faces(typeface.PLAIN_FONTS, CHINESE)[0].path)
    region = Region("r", narrow, narrow)
    assert fits(region, "UNBELIEVABLE", face, settings) is has_room
    assert fits(replace(region, direction="vertical"), "UNBELIEVABLE", face, settings) is has_room
    assert not fits(replace(region, direction="horizontal"), "UNBELIEVABLE", face, settings)


def test_a_comic_decides_where_a_shape_does_not() -> None:
    down, across = ComicSettings(JAPANESE, PAGED, True, CHINESE), ComicSettings(KOREAN, PAGED, True, CHINESE)
    square = Region("r", (0, 0, 100, 95), (0, 0, 100, 95), source_text="はい")
    assert runs_down(square, down, 0.5) and not runs_down(square, down, -0.5)
    assert not runs_down(square, across, 0.5)
    columns = Region("r", (0, 0, 202, 160), (0, 0, 202, 160), source_text="はい" * 6, source_lines="はいは\nいはい\nはいは\nいはい")
    assert runs_down(columns, down, 0)
    rows = replace(columns, source_lines="はいはいはい\nはいはいはい")
    assert not runs_down(rows, down, 0)
    latin = Region("r", (0, 0, 100, 200), (0, 0, 100, 200), source_text="LAPD署")
    assert not runs_down(latin, down, 0.5)


def test_the_usual_shape_leaves_out_what_holds_no_text(tmp_path: Path) -> None:
    dot = Image.new("L", (9, 9))
    wide, tall = (0, 0, 200, 50), (300, 300, 340, 600)
    project = _comic(tmp_path, [(dot, (0, 0), wide, wide), (dot, (0, 0), wide, wide), (dot, (300, 300), tall, tall)])
    assert usual_shape(project) == 0
    project.edit(PAGE, "r2", source_text="はい")
    assert usual_shape(project) > 0


def test_a_wrong_line_break_is_not_believed(tmp_path: Path, plain: Face) -> None:
    ink = _down(["…国有我"], plain)
    box = (290, 190, 310 + ink.width, 210 + ink.height)
    project = _comic(tmp_path, [(ink, (300, 200), box, (250, 150, 500, 460))])
    _made(project, "r0", "…\n国有我", "…\n国国国")
    assert _columns(_ink(project, plain, (250, 150, 500, 460))) == 1

    project.edit(PAGE, "r0", translation="国国国\n国国国")
    assert _columns(_ink(project, plain, (250, 150, 500, 460))) == 2


def _middle(ink: Image.Image) -> tuple[float, float]:
    left, top, right, bottom = ink.getbbox()
    return (left + right) / 2, (top + bottom) / 2


@pytest.mark.parametrize("kind", ["aside", "sfx"])
def test_a_text_without_a_balloon_goes_where_the_original_was(tmp_path: Path, plain: Face, kind: str) -> None:
    ink = _down(["国有我道国有", "国有我道"], plain)
    box = (100, 100, 400, 600)
    project = _comic(tmp_path, [(ink, (270, 160), box, box)], kind=kind)
    _made(project, "r0", "国有我道国有\n国有我道", "国国国\n国国")
    (x, y), after = _middle(ink), _middle(_ink(project, plain, box))
    assert after == pytest.approx((x + 170, y + 60), abs=6)


@pytest.mark.parametrize("wider", [0, 12, 60])
@pytest.mark.parametrize(
    ("source", "text", "translation"),
    [(JAPANESE, "国有我道国有\n国有我道", "国国国\n国国"), (KOREAN, "국국국국국국\n국국국국", "国国国\n国国")],
)
def test_a_text_in_a_balloon_stands_in_its_middle(
    tmp_path: Path, plain: Face, source: Language, text: str, translation: str, wider: int
) -> None:
    ink = _down(text.replace("국", "国").splitlines(), plain) if source is JAPANESE else _across("国国国国国国\n国国国国", plain, "left")
    box = (200, 200, 500, 500)
    room = (box[0] - wider, box[1] - wider, box[2] + wider, box[3] + wider)
    project = _comic(tmp_path, [(ink, (210, 205), box, room)], source)
    _made(project, "r0", text, translation)
    assert _middle(_ink(project, plain, room)) == pytest.approx((150 + wider, 150 + wider), abs=5)


def test_a_text_a_person_framed_loosely_stays_where_it_was(tmp_path: Path, plain: Face) -> None:
    ink = _down(["国有我道国有"], plain)
    box = (100, 100, 400, 600)
    project = _comic(tmp_path, [(ink, (270, 160), (800, 800, 860, 860), (800, 800, 860, 860))])
    region = project.add_region(PAGE, box, lambda regions: regions)
    _made(project, region.id, "国有我道国有", "国国国")
    (x, y), after = _middle(ink), _middle(_ink(project, plain, box))
    assert after == pytest.approx((x + 170, y + 60), abs=6)


@dataclass(frozen=True)
class _Lopsided(_Letters):
    """Signs drawn at the left of their room, as in several fonts."""

    def parts(self, text: str) -> list[tuple[ImageFont.FreeTypeFont, str]]:
        return [(_LeftHalf(font), chars) for font, chars in super().parts(text)]


class _LeftHalf:
    def __init__(self, font: ImageFont.FreeTypeFont) -> None:
        self._font = font

    def __getattr__(self, name: str) -> object:
        return getattr(self._font, name)

    def getlength(self, text: str, *args: object, **options: object) -> float:
        return 2 * self._font.getlength(text) if text in ("！", "？", "!", "?") else self._font.getlength(text)


@pytest.mark.parametrize("sign", ["！", "？", "!", "?"])
@pytest.mark.parametrize("stroke", [0, 3])
def test_a_single_mark_stands_in_the_middle_of_its_column(plain: Face, sign: str, stroke: int) -> None:
    even, lopsided = (Columns(letters(plain, 40)).mask(f"国{sign}国", stroke) for letters in (_Letters, _Lopsided))
    top, bottom = 40 + stroke + 44, 40 + stroke + 76
    marks = [mask.crop((0, top, mask.width, bottom)).getbbox() for mask in (even, lopsided)]
    for left, _, right, _ in marks:
        assert (left + right) / 2 == pytest.approx(even.width / 2, abs=1.5)
    assert marks[0][1::2] == marks[1][1::2]


@pytest.mark.parametrize("whole", [(), ("CONNERS", "ROB")])
def test_no_mark_is_left_alone_in_a_narrow_room(plain: Face, whole: tuple[str, ...]) -> None:
    for text in ("OH... (SIGH) I SEE, CONNERS.", "HMPH. EVERYTHING, ROB... EVERYTHING!"):
        for width in range(60, 200, 5):
            lettering = fit_text(text, (width, 400), plain, 30, whole)
            if lettering.fits and lettering.font_px > MIN_FONT_PX:
                assert not any(line[0] in ",.!)" or line[-1] == "(" for line in lettering.lines), lettering


@pytest.mark.parametrize("is_vertical", [False, True])
def test_english_words_do_not_make_chinese_smaller(plain: Face, is_vertical: bool) -> None:
    for width in range(40, 200, 10):
        room = (300, width) if is_vertical else (width, 300)
        english, chinese = (
            fit_text(f"国国国，{word}，国国……国", room, plain, 30, (), is_vertical) for word in ("Love", "国国")
        )
        assert english.font_px >= min(chinese.font_px, 17), (width, english, chinese)


@pytest.mark.parametrize("kind", ["narration", "aside", "sfx", "sign"])
def test_a_text_in_a_wide_frame_stays_where_the_original_was(tmp_path: Path, plain: Face, kind: str) -> None:
    ink = _down(["国有我道国有"], plain)
    box, room = (260, 150, 330, 430), (100, 100, 700, 700)
    project = _comic(tmp_path, [(ink, (270, 160), box, room)], kind=kind)
    _made(project, "r0", "国有我道国有", "国国国")
    (x, y), after = _middle(ink), _middle(_ink(project, plain, room))
    assert after == pytest.approx((x + 170, y + 60), abs=6)
    project.move(PAGE, "r0", area=(90, 90, 710, 710))
    assert _middle(_ink(project, plain, (90, 90, 710, 710))) == pytest.approx((310, 310), abs=6)


def test_a_place_counts_as_chosen_until_the_original_is_framed_elsewhere(tmp_path: Path, plain: Face) -> None:
    box = (260, 150, 330, 430)
    project = _comic(tmp_path, [(_down(["国有"], plain), (270, 160), box, box)], kind="aside")
    assert not project.move(PAGE, "r0", box=(250, 150, 330, 430)).placed
    assert project.move(PAGE, "r0", area=(200, 100, 400, 500)).placed
    assert project.move(PAGE, "r0", box=box).placed
    assert not project.move(PAGE, "r0", box=(600, 150, 670, 430)).placed


def test_a_place_a_person_chose_is_kept(tmp_path: Path, plain: Face) -> None:
    ink = _down(["国有我道国"], plain)
    box, chosen = (307, 220, 353, 440), (500, 220, 550, 440)
    project = _comic(tmp_path, [(ink, (300, 200), box, box)])
    _made(project, "r0", "国有我道国", "国国国")
    project.move(PAGE, "r0", area=chosen)
    left, _, right, _ = _ink(project, plain, chosen).getbbox()
    assert (left + right) / 2 == pytest.approx(25, abs=4)


def test_turning_a_text_is_no_wish_for_other_words(tmp_path: Path, plain: Face) -> None:
    wide = (100, 100, 400, 122)
    project = _comic(tmp_path, [(Image.new("L", (9, 9)), (0, 0), wide, wide)])
    text = "国" * 22
    for result, value in (("source_text", "はい"), ("translation", text)):
        project.save_result(PAGE, "r0", result, value, project.region(PAGE, "r0").basis(result))
    project.edit(PAGE, "r0", direction="vertical")
    region = project.region(PAGE, "r0")
    assert not fits(region, text, plain.path, project.settings)
    assert not is_too_long(project, region, plain.path)


def test_an_unknown_direction_is_refused(tmp_path: Path) -> None:
    box = (0, 0, 90, 90)
    project = _comic(tmp_path, [(Image.new("L", (9, 9)), (0, 0), box, box)])
    with pytest.raises(ComicProjectError):
        project.edit(PAGE, "r0", direction="sideways")
    project.edit(PAGE, "r0", direction="vertical")
    project.edit(PAGE, "r0", direction="")
    assert project.region(PAGE, "r0").locked == ()


def test_lettering_starts_centred() -> None:
    assert not Lettering(("好",), 12, True).starts_even


def test_a_line_ends_between_words_where_it_can(plain: Face) -> None:
    text = "喂，新来的，别去招惹他，那家伙喜欢一个人待着，是个怪人"
    lines = _balanced(text, 28 * 10, _Letters(plain, 28), (), 3)
    assert "".join(lines) == text and len(lines) == 3
    assert all(any(word in line for line in lines) for word in ("招惹", "喜欢", "一个", "怪人"))
    assert _balanced("绝对不会发生什么打乱这份平静生活的事", 28 * 11, _Letters(plain, 28), ()) == (
        "绝对不会发生什么", "打乱这份平静生活的事",
    )


@pytest.mark.parametrize(("room", "lines"), [(3, ("我们", "今天", "回家")), (2, ("我们今", "天回家"))])
def test_one_more_line_keeps_a_word_whole_only_where_there_is_room(
    plain: Face, room: int, lines: tuple[str, ...]
) -> None:
    assert _balanced("我们今天回家", 28 * 3, _Letters(plain, 28), (), 0, room) == lines


def test_traditional_words_stay_whole_too() -> None:
    assert _phrase_ends("他們終於發現了那個祕密") == {2, 4, 7, 9, 11}
