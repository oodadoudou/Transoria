from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from transoria.domain import Language
from transoria.workflows.comic import typeface
from transoria.workflows.comic.canvas import PAGED, PageReader
from transoria.workflows.comic.pipeline import _erase
from transoria.workflows.comic.project import ComicProject, ComicSettings, Region
from transoria.workflows.comic.render import RenderedPages, lines_reaching_in
from transoria.workflows.comic.stages import FlatFillEraser
from transoria.workflows.comic.typeface import (
    Face,
    Look,
    choose_face,
    ink_colours,
    inside_of,
    read_look,
    removed_strokes,
    sheared,
)


CHINESE = Language.CHINESE_SIMPLIFIED
KOREAN = Language.KOREAN
SIZE = (420, 260)
NOWHERE = Face(Path("none"))


@pytest.fixture(params=["plain", "serif"])
def faces(request: pytest.FixtureRequest) -> tuple[str, tuple[Face, ...]]:
    found = typeface._faces(typeface.PLAIN_FONTS if request.param == "plain" else typeface.SERIF_FONTS, CHINESE)
    if not found:
        pytest.skip("no such Chinese font on this machine")
    return request.param, found


@pytest.fixture
def plain() -> Face:
    found = typeface._faces(typeface.PLAIN_FONTS, CHINESE)
    if not found:
        pytest.skip("no Chinese font on this machine")
    return found[0]


def _written(
    text: str, face: Face, px: int = 40, ink: str = "black", paper: str = "white", border: str | None = None
) -> tuple[Image.Image, Image.Image]:
    paper_only = Image.new("RGB", SIZE, paper)
    picture = paper_only.copy()
    font = ImageFont.truetype(str(face.path), px, index=face.index)
    ImageDraw.Draw(picture).multiline_text(
        (30, 30), text, font=font, fill=ink, spacing=2, stroke_width=4 if border else 0, stroke_fill=border
    )
    return picture, paper_only


def _strokes(text: str, face: Face, px: int = 40) -> Image.Image:
    return removed_strokes(*_written(text, face, px))[0]


@pytest.mark.parametrize("text", ["今天去？", "我更不爽，\n好吗？", "那，辛苦了，\n别出来了！\n太棒了……", "一"])
@pytest.mark.parametrize("px", [20, 40, 56])
def test_the_size_of_the_letters_is_measured(plain: Face, text: str, px: int) -> None:
    measured = read_look(_strokes(text, plain, px), text, CHINESE).font_px
    assert measured == pytest.approx(px, rel=0.4 if text == "一" else 0.15)


@pytest.mark.parametrize("px", [30, 40, 56])
@pytest.mark.parametrize("gap", [0.1, 0.17])
def test_the_size_is_measured_where_the_lines_nearly_touch(plain: Face, px: int, gap: float) -> None:
    lines = ["国，国国，", "国国国，", "国国，国，"]
    font, ink = ImageFont.truetype(str(plain.path), px, index=plain.index), Image.new("L", SIZE)
    _, high, _, low = font.getbbox("国", anchor="ls")
    step = low - high + round(gap * px)
    for index, line in enumerate(lines):
        ImageDraw.Draw(ink).text((20, px + 10 + step * index), line, font=font, fill=255, anchor="ls")
    assert read_look(ink, "\n".join(lines), CHINESE, False).font_px == pytest.approx(px, rel=0.08)


def test_single_hangul_letters_are_measured_like_whole_ones(plain: Face) -> None:
    ink = Image.new("L", SIZE)
    for top in (20, 63, 106):
        ImageDraw.Draw(ink).rectangle((20, top, 180, top + 42), fill=255)
    whole, single = (read_look(ink, "\n".join([text] * 3), KOREAN, False).font_px for text in ("가가가가", "ㅋㅋㅋㅋ"))
    assert whole == single


def test_text_in_columns_is_measured_by_its_columns(plain: Face) -> None:
    picture = paper = Image.new("RGB", SIZE, "white")
    picture = picture.copy()
    font = ImageFont.truetype(str(plain.path), 36, index=plain.index)
    for column, text in enumerate(("今天也很高", "兴见到你们")):
        for row, char in enumerate(text):
            ImageDraw.Draw(picture).text((200 - 48 * column, 20 + 37 * row), char, font=font, fill="black")
    strokes = removed_strokes(picture, paper)[0]
    assert read_look(strokes, "今天也很高兴见到你们", Language.JAPANESE).font_px == pytest.approx(36, rel=0.15)


def test_each_face_is_recognized_by_its_weight_and_kind(faces: tuple[str, tuple[Face, ...]]) -> None:
    kind, installed = faces
    text = "国有我道今\n天是中书的"
    for face in installed:
        if typeface._face_stem(face) < typeface._THINNEST_STEM:
            continue
        look = read_look(_strokes(text, face, 64), text, CHINESE)
        assert look.serif == (kind == "serif")
        chosen = choose_face(look, CHINESE, CHINESE, NOWHERE)
        assert abs(typeface._face_stem(chosen) - typeface._face_stem(face)) < 0.02


def test_slanted_letters_are_told_from_upright_ones(plain: Face) -> None:
    text = "国有我道今\n天是中书的"
    strokes = _strokes(text, plain)
    assert read_look(strokes, text, CHINESE).slant == 0
    assert read_look(sheared(strokes, 0.2), text, CHINESE).slant > 0.1


def test_letters_inside_a_border_are_the_letters(plain: Face) -> None:
    picture, paper = _written("国有我", plain, ink="black", paper="#a060e0", border="white")
    strokes, around = removed_strokes(picture, paper)
    assert around is not None
    assert max(ink_colours(picture, strokes).convert("L").getextrema()) < 60
    assert min(ink_colours(picture, around).convert("L").getextrema()) > 200


@pytest.mark.parametrize(("ink", "border"), [("black", "white"), ("white", "black")])
def test_letters_with_a_border_on_a_shade_that_changes_are_the_letters(plain: Face, ink: str, border: str) -> None:
    shade = Image.linear_gradient("L").resize(SIZE).point(lambda value: 60 + value * 140 // 255)
    paper = Image.merge("RGB", (shade,) * 3)
    ImageDraw.Draw(paper).rectangle((60, 0, 110, SIZE[1]), fill=(35, 30, 28))
    picture = paper.copy()
    font = ImageFont.truetype(str(plain.path), 40, index=plain.index)
    ImageDraw.Draw(picture).text((30, 30), "国有我道\n是个好人", font=font, fill=ink, spacing=2, stroke_width=4, stroke_fill=border)
    strokes, around = removed_strokes(picture, paper)
    assert around is not None
    colours = ink_colours(picture, strokes).convert("L").getextrema()
    assert colours[1] < 60 if ink == "black" else colours[0] > 200


@pytest.mark.parametrize(
    ("ink", "ground", "line"), [("black", "white", "black"), ("white", "#777777", "black"), ("black", "#999999", "white")]
)
@pytest.mark.parametrize("lines", [1, 5])
def test_a_line_drawn_again_a_little_off_is_no_border(plain: Face, ink: str, ground: str, line: str, lines: int) -> None:
    def art(shift: int) -> Image.Image:
        paper = Image.new("RGB", (320, 200), ground)
        for index in range(lines):
            top = 70 + 22 * index + shift
            ImageDraw.Draw(paper).line((0, top, 320, top + 20), fill=line, width=3)
        return paper

    picture, covered = art(0), Image.new("L", (320, 200))
    font = ImageFont.truetype(str(plain.path), 60, index=plain.index)
    ImageDraw.Draw(picture).text((30, 30), "国会問題\n自由時間", font=font, fill=ink)
    ImageDraw.Draw(covered).text((30, 30), "国会問題\n自由時間", font=font, fill=255, stroke_width=4)
    strokes, _ = removed_strokes(picture, Image.composite(art(4), picture, covered))
    colours = ink_colours(picture, strokes).convert("L").getextrema()
    assert colours[1] < 90 if ink == "black" else colours[0] > 165


@pytest.mark.parametrize(
    ("ink", "border", "ground"), [(0, 255, 60), (0, 255, 128), (255, 0, 128), (255, 0, 200), (0, None, 200), (255, None, 60)]
)
@pytest.mark.parametrize("off", [0, 1, 7])
def test_letters_are_told_from_their_border_on_paper_filled_a_shade_off(
    plain: Face, ink: int, border: int | None, ground: int, off: int
) -> None:
    picture = Image.new("L", (360, 150), ground)
    paper = picture.copy()
    paper.paste(ground + off, (15, 15, 345, 135))
    font = ImageFont.truetype(str(plain.path), 36, index=plain.index)
    ImageDraw.Draw(picture).text(
        (30, 30), "国へ帰ろう", font=font, fill=ink, stroke_width=0 if border is None else 2, stroke_fill=border
    )
    strokes, around = removed_strokes(picture.convert("RGB"), paper.convert("RGB"))
    assert (around is None) == (border is None)
    assert ink_colours(picture.convert("RGB"), strokes).convert("L").getpixel((1, 1)) == pytest.approx(ink, abs=60)


def test_letters_as_bright_as_their_background_are_measured_too(plain: Face) -> None:
    picture, paper = _written("国有我", plain, ink="#dc5a5a", paper="#828282")
    strokes, _ = removed_strokes(picture, paper)
    assert read_look(strokes, "国有我", CHINESE).font_px == pytest.approx(40, rel=0.15)


def test_a_gradient_in_the_letters_is_kept(plain: Face) -> None:
    picture, paper = _written("国有我道\n国有我道\n国有我道", plain)
    shade = Image.linear_gradient("L").resize(SIZE)
    red = Image.merge("RGB", (shade, Image.new("L", SIZE), Image.new("L", SIZE)))
    strokes = removed_strokes(picture, paper)[0]
    colours = ink_colours(Image.composite(red, paper, strokes), strokes)
    assert colours.getpixel((1, 0))[0] + 60 < colours.getpixel((1, 3))[0]
    assert colours.getpixel((1, 3))[1] < 40


@pytest.mark.parametrize("text", ["一二", "抱紧", "哈啊——"])
def test_the_soft_rim_of_a_letter_is_not_taken_for_its_colour(plain: Face, text: str) -> None:
    large = Image.new("RGB", (900, 390), "white")
    font = ImageFont.truetype(str(plain.path), 78, index=plain.index)
    ImageDraw.Draw(large).text((50, 50), text, font=font, fill="black")
    picture = large.resize((300, 130), Image.Resampling.LANCZOS)
    strokes = removed_strokes(picture, Image.new("RGB", picture.size, "white"))[0]
    assert ink_colours(picture, strokes).convert("L").getextrema()[1] < 40


def test_the_rim_of_thin_strokes_is_not_taken_for_a_shade() -> None:
    strokes = Image.new("L", (80, 80))
    draw = ImageDraw.Draw(strokes)
    for y in range(5, 80, 20):
        draw.line((5, y, 75, y), fill=255)
        draw.rectangle((64, y + 5, 68, y + 9), fill=120)
    assert ink_colours(ImageChops.invert(strokes), strokes).convert("L").getextrema()[1] < 40


def test_hollow_letters_show_the_colour_they_enclose() -> None:
    strokes = Image.new("L", (100, 100))
    ImageDraw.Draw(strokes).rectangle((20, 20, 80, 80), outline=255, width=2)
    paper = Image.new("RGB", strokes.size, "white")
    filled = paper.copy()
    ImageDraw.Draw(filled).rectangle((20, 20, 80, 80), outline="black", fill="orange", width=2)
    inside = inside_of(strokes, filled, paper)
    assert inside is not None
    assert inside.getpixel((50, 50)) == 255
    assert inside.getpixel((5, 5)) == inside.getpixel((20, 50)) == 0
    assert inside_of(strokes, Image.composite(Image.new("RGB", paper.size), paper, strokes), paper) is None


def test_the_light_end_of_a_gradient_is_kept(plain: Face) -> None:
    picture, paper = _written("国有我道\n国有我道\n国有我道", plain, px=60)
    strokes = removed_strokes(picture, paper)[0]
    shade = Image.linear_gradient("L").rotate(180).resize(SIZE).point(lambda value: value * 2 // 3)
    faded = Image.composite(Image.merge("RGB", (shade,) * 3), paper, strokes)
    colours = ink_colours(faded, removed_strokes(faded, paper)[0]).convert("L")
    assert colours.getpixel((1, 0)) > 110
    assert colours.getpixel((1, 3)) < 70


def test_specks_that_went_away_with_the_letters_do_not_dim_them(plain: Face) -> None:
    picture, paper = _written("国有\n国有我道今天", plain, ink="white", paper="black")
    specks = Image.effect_noise(SIZE, 60).point(lambda value: max(0, value - 128) // 3).convert("RGB")
    speckled = ImageChops.lighter(picture, specks)
    colours = ink_colours(speckled, removed_strokes(speckled, paper)[0]).convert("L")
    assert colours.getextrema()[0] > 200


def test_noise_is_not_taken_for_letters() -> None:
    paper = Image.new("RGB", SIZE, "white")
    noisy = Image.effect_noise(SIZE, 4).point(lambda value: min(255, value + 124)).convert("RGB")
    assert removed_strokes(noisy, paper)[0].getbbox() is None


@pytest.mark.parametrize("text", ["今天", "", "今天也很高兴见到你"])
def test_a_corrected_source_text_does_not_make_letters_larger(plain: Face, text: str) -> None:
    strokes = _strokes("今天也很高兴见到你", plain, 36)
    assert read_look(strokes, text, KOREAN).font_px == pytest.approx(36, rel=0.15)


def test_two_lines_are_not_taken_for_one_when_the_source_text_was_cut_short(plain: Face) -> None:
    strokes = _strokes("今天也很高兴\n见到你们大家", plain, 36)
    assert read_look(strokes, "今天", KOREAN).font_px == pytest.approx(36, rel=0.15)


def test_small_readings_beside_the_columns_do_not_count(plain: Face) -> None:
    paper = Image.new("RGB", SIZE, "white")
    picture = paper.copy()
    draw = ImageDraw.Draw(picture)
    large, small = (ImageFont.truetype(str(plain.path), px, index=plain.index) for px in (36, 14))
    for column, text in enumerate(("今天也很高", "兴见到你们")):
        for row, char in enumerate(text):
            draw.text((200 - 66 * column, 20 + 37 * row), char, font=large, fill="black")
            draw.text((238 - 66 * column, 30 + 37 * row), "の", font=small, fill="black")
    strokes = removed_strokes(picture, paper)[0]
    assert read_look(strokes, "今天也很高兴见到你们", Language.JAPANESE).font_px == pytest.approx(36, rel=0.15)


@pytest.mark.parametrize("text", ["", "……", "?!", "国"])
def test_too_little_text_still_gets_a_usable_look(plain: Face, text: str) -> None:
    look = read_look(_strokes(text, plain), text, CHINESE)
    assert look.stem >= 0 and not look.is_hollow
    assert choose_face(look, KOREAN, CHINESE, NOWHERE) != NOWHERE


def test_without_an_installed_font_the_given_one_is_used(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(typeface, "PLAIN_FONTS", ("/nowhere/*.ttc",))
    monkeypatch.setattr(typeface, "SERIF_FONTS", ())
    assert choose_face(Look(30, 0.08, True), KOREAN, CHINESE, NOWHERE) == NOWHERE


def test_the_translation_is_as_large_and_as_red_as_the_original(tmp_path: Path, plain: Face) -> None:
    root = tmp_path / "book"
    root.mkdir()
    page = Image.new("RGB", (900, 900), "white")
    draw = ImageDraw.Draw(page)
    for top, px in ((100, 30), (500, 60)):
        font = ImageFont.truetype(str(plain.path), px, index=plain.index)
        draw.text((300, top), "国有我道", font=font, fill=(150, 0, 0))
    page.save(root / "1.png")
    project = ComicProject.create(tmp_path / "p", root, ComicSettings(Language.JAPANESE, PAGED, False, CHINESE))
    boxes = ((280, 80, 580, 160), (280, 480, 580, 600))
    project.save_detection("1.png", [Region(f"r{index}", box, box) for index, box in enumerate(boxes)])
    reader = PageReader(project.folder)
    for index in range(2):
        project.edit("1.png", f"r{index}", source_text="国有我道", translation="国国")
        _erase(project, project.canvases[0], project.region("1.png", f"r{index}"), reader, FlatFillEraser(), None)

    drawn = RenderedPages(project, plain.path)["1.png"].convert("RGB")

    heights = []
    for box in boxes:
        letters = drawn.crop(box).convert("L").point(lambda value: 255 if value < 160 else 0)
        left, top, right, bottom = letters.getbbox()
        heights.append(bottom - top)
        red, green, blue = min((colour for _, colour in drawn.crop(box).getcolors(1 << 20)), key=sum)
        assert red > 120 and green < 40 and blue < 40
    assert heights[0] == pytest.approx(28, abs=5)
    assert heights[1] == pytest.approx(56, abs=8)


@pytest.mark.parametrize(("radius", "step"), [(1.5, 6), (2, 7), (3, 7), (5, 14)])
@pytest.mark.parametrize(
    ("ink", "border"), [("black", None), ("white", None), ("black", "white"), ("white", "black")]
)
def test_letters_and_border_are_told_apart_on_dots(
    plain: Face, radius: float, step: int, ink: str, border: str | None
) -> None:
    def dots(shift: int) -> Image.Image:
        picture = Image.new("RGB", (220, 90), "white")
        draw = ImageDraw.Draw(picture)
        for row, y in enumerate(range(-shift, 100, step)):
            for x in range(row % 2 * step // 2 - shift, 230, step):
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(70, 70, 70))
        return picture

    def write(picture: Image.Image, ink: object, border: object, width: int) -> None:
        font = ImageFont.truetype(str(plain.path), 44, index=plain.index)
        place = ImageDraw.Draw(picture)
        place.text((20, 18), "好きでし", font=font, fill=ink, stroke_width=width, stroke_fill=border)

    width = 4 if border else 0
    written, covered = dots(0), Image.new("L", (220, 90))
    write(written, ink, border, width)
    write(covered, 255, 255, width + 3)
    # A model draws the pattern on, but not in step.
    erased = Image.composite(dots(step // 3), written, covered)

    strokes, around = removed_strokes(written, erased)

    colour = ink_colours(written, strokes).resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    assert (max(colour) < 80) if ink == "black" else (min(colour) > 180)
    assert border is None or around is not None


@pytest.mark.parametrize(("radius", "phase"), [(1.5, 0), (1.5, 2), (1.5, 4), (2, 4), (2.5, 4)])
@pytest.mark.parametrize("step", [6, 7])
def test_paper_shut_in_by_letters_on_dots_is_no_letter(radius: float, step: int, phase: int) -> None:
    def dots(shift: int) -> Image.Image:
        picture = Image.new("RGB", (230, 80), "white")
        draw = ImageDraw.Draw(picture)
        for row, y in enumerate(range(-shift, 90, step)):
            for x in range(row % 2 * step // 2 - shift, 240, step):
                draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(70, 70, 70))
        return picture

    ink = Image.new("L", (230, 80))
    draw = ImageDraw.Draw(ink)
    for left in range(20, 200, 48):
        draw.rectangle((left, 20, left + 24, 44), outline=255, width=4)
    written = Image.composite(Image.new("RGB", ink.size), dots(phase), ink)
    erased = Image.composite(dots(phase + step // 2), written, ink.filter(ImageFilter.MaxFilter(7)))

    strokes, _ = removed_strokes(written, erased)

    colour = ink_colours(written, strokes).resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    assert max(colour) < 80


@pytest.mark.parametrize(("radius", "step"), [(1.5, 6), (3, 8), (5, 14)])
def test_dots_are_no_outline_text_must_keep_off(radius: float, step: int) -> None:
    picture = Image.new("RGB", (160, 80), "white")
    draw = ImageDraw.Draw(picture)
    for y in range(0, 90, step):
        for x in range(0, 170, step):
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=(90, 90, 90))

    lines = lines_reaching_in(picture)

    assert lines is None or lines.getbbox() is None


def test_the_outline_of_a_balloon_reaches_in() -> None:
    picture = Image.new("RGB", (160, 80), "white")
    ImageDraw.Draw(picture).ellipse((-10, -10, 169, 89), outline="black", width=3)

    lines = lines_reaching_in(picture)

    assert lines is not None and lines.getbbox() is not None
