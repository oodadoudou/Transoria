from __future__ import annotations

import io
from collections.abc import Callable
from random import Random

import pytest
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageStat

from transoria.workflows.comic import local_eraser
from transoria.workflows.comic.local_eraser import LocalEraser, is_dotted
from transoria.workflows.comic.stages import ComicStageError


SIZE = (260, 120)


def _gradient(start: int, end: int) -> Image.Image:
    ramp = Image.linear_gradient("L").rotate(90).resize(SIZE)
    return ramp.point(lambda value: start + (end - start) * value // 255).convert("RGB")


def _write(picture: Image.Image, ink: str, border: str | None = None) -> Image.Image:
    written = picture.copy()
    draw = ImageDraw.Draw(written)
    for left in range(40, 210, 30):
        shape = [(left, 40), (left + 18, 40), (left + 4, 78), (left + 20, 78)]
        if border:
            draw.line(shape, fill=border, width=13, joint="curve")
        draw.line(shape, fill=ink, width=5)
    return written


def _worst(one: Image.Image, other: Image.Image) -> int:
    return max(high for _, high in ImageChops.difference(one, other).getextrema())


@pytest.mark.parametrize(
    ("start", "end", "ink", "border"),
    [(150, 250, "black", None), (150, 250, "black", "white"), (90, 10, "white", None), (190, 90, "#701030", "white")],
)
def test_text_on_a_soft_background_is_replaced_by_that_background(
    start: int, end: int, ink: str, border: str | None
) -> None:
    background = _gradient(start, end)
    erased = LocalEraser().erase(_write(background, ink, border))
    assert _worst(erased, background) <= 16


def test_a_faint_drawing_behind_the_text_stays_where_nothing_covered_it() -> None:
    background = _gradient(200, 240)
    ImageDraw.Draw(background).line([(0, 100), (259, 104)], fill=(190, 200, 210), width=2)
    erased = LocalEraser().erase(_write(background, "black", "white"))
    below = (0, 92, 260, 120)
    assert _worst(erased.crop(below), background.crop(below)) == 0


def test_a_balloon_outline_is_kept() -> None:
    background = _gradient(200, 250)
    ImageDraw.Draw(background).arc((-30, -20, 290, 180), 180, 360, fill="black", width=3)
    picture = _write(background, "black")
    corner = (0, 0, 30, 30)
    assert LocalEraser().erase(picture).crop(corner).tobytes() == picture.crop(corner).tobytes()


def test_a_line_that_runs_through_the_text_is_not_cut() -> None:
    background = _gradient(200, 250)
    ImageDraw.Draw(background).line([(0, 110), (259, 20)], fill="black", width=4)
    with pytest.raises(ComicStageError):
        LocalEraser().erase(_write(background, "black", "white"))


def test_a_busy_drawing_is_left_alone() -> None:
    random = Random(3)
    background = _gradient(120, 200)
    draw = ImageDraw.Draw(background)
    for _ in range(70):
        x, y = random.randrange(260), random.randrange(120)
        colour = tuple(random.randrange(256) for _ in range(3))
        draw.rectangle((x, y, x + random.randrange(5, 40), y + random.randrange(5, 30)), fill=colour)
    with pytest.raises(ComicStageError):
        LocalEraser().erase(_write(background, "black", "white"))


def test_a_picture_without_text_is_not_called_erased() -> None:
    with pytest.raises(ComicStageError):
        LocalEraser().erase(_gradient(60, 220))


@pytest.mark.parametrize("size", [(1, 1), (2, 40), (7, 5), (40, 3)])
def test_a_tiny_picture_is_erased_or_refused_but_never_breaks(size: tuple[int, int]) -> None:
    picture = Image.effect_noise(size, 90).convert("RGB")
    try:
        assert LocalEraser().erase(picture).size == size
    except ComicStageError:
        pass


def test_nothing_of_the_letters_is_left_behind() -> None:
    background = _gradient(170, 230)
    erased = LocalEraser().erase(_write(background, "black", "white"))
    middle = (30, 30, 230, 90)
    miss = ImageChops.difference(erased.crop(middle), background.crop(middle)).convert("L")
    assert ImageStat.Stat(miss).mean[0] < 3


def _outline(picture: Image.Image) -> None:
    ImageDraw.Draw(picture).ellipse((8, 8, 250, 112), outline="black", width=3)


def _second_line(ink: tuple[int, int, int]) -> Callable[[Image.Image], None]:
    def draw(picture: Image.Image) -> None:
        for left in range(60, 190, 24):
            ImageDraw.Draw(picture).line([(left, 90), (left + 12, 90), (left + 2, 110), (left + 14, 110)], fill=ink, width=4)

    return draw


def _tight_frame(picture: Image.Image) -> None:
    ImageDraw.Draw(picture).rectangle((26, 28, 226, 90), outline="black", width=2)


def _underline(picture: Image.Image) -> None:
    ImageDraw.Draw(picture).line([(34, 85), (222, 85)], fill=(60, 60, 60), width=2)


def _thin_line(picture: Image.Image) -> None:
    ImageDraw.Draw(picture).line([(0, 60), (259, 60)], fill=(70, 70, 70), width=1)


def _cut_line(picture: Image.Image) -> None:
    for left in range(60, 190, 30):
        ImageDraw.Draw(picture).line([(left, 0), (left + 4, 22), (left + 20, 22), (left + 20, 0)], fill="black", width=5)


@pytest.mark.parametrize("extra", [_outline, _tight_frame, _underline, _thin_line, _second_line((165, 165, 165)), _cut_line])
def test_what_cannot_be_told_from_the_letters_or_would_stay_is_refused(extra: Callable[[Image.Image], None]) -> None:
    picture = _write(_gradient(200, 245), "black")
    extra(picture)
    with pytest.raises(ComicStageError):
        LocalEraser().erase(picture)


@pytest.mark.parametrize("by", [1, 2, 7, 16])
def test_growing_is_what_a_filter_of_that_size_does(by: int) -> None:
    picture = Image.effect_noise((50, 41), 90)
    assert local_eraser.grown(picture, by).tobytes() == picture.filter(ImageFilter.MaxFilter(2 * by + 1)).tobytes()


def test_connected_parts_are_found() -> None:
    mask = Image.new("L", (30, 20))
    draw = ImageDraw.Draw(mask)
    draw.rectangle((2, 2, 12, 12), outline=255)
    draw.rectangle((5, 5, 7, 7), fill=255)
    draw.line([(20, 5), (25, 10)], fill=255)
    assert sorted((p.left, p.top, p.right, p.bottom, p.area) for p in local_eraser.pieces(mask)) == [
        (2, 2, 13, 13, 40), (5, 5, 8, 8, 9), (20, 5, 26, 11, 6),
    ]


def test_a_pattern_of_dots_is_not_filled_with_the_paper_colour() -> None:
    background = Image.new("RGB", SIZE, "white")
    draw = ImageDraw.Draw(background)
    for row, y in enumerate(range(0, SIZE[1], 7)):
        for x in range(row % 2 * 3, SIZE[0], 7):
            draw.ellipse((x - 1, y - 1, x + 1, y + 1), fill=(90, 90, 90))
    picture = _write(background, "black", "white")
    try:
        erased = LocalEraser().erase(picture)
    except ComicStageError:
        return  # Left to the model that redraws patterns.
    corner = (0, 0, 30, 30)
    assert _worst(erased.crop(corner), background.crop(corner)) == 0


def test_a_slight_gradient_leaves_no_block_of_one_colour() -> None:
    background = _gradient(150, 168)
    erased = LocalEraser().erase(_write(background, "#c02020", "white"))
    assert _worst(erased, background) <= 4


def _dots(sizes: tuple[float, float], step: int) -> Image.Image:
    picture = Image.new("RGB", (240, 110), "white")
    draw = ImageDraw.Draw(picture)
    for row, y in enumerate(range(0, 115, step)):
        size = sizes[0] if y < 55 else sizes[1]
        for x in range(row % 2 * step // 2, 245, step):
            draw.ellipse((x - size, y - size, x + size, y + size), fill=(90, 90, 90))
    draw.rectangle((90, 40, 150, 46), fill="black")
    return picture


@pytest.mark.parametrize(("sizes", "step"), [((1, 1), 6), ((1, 2.5), 6), ((3, 3), 9), ((5, 5), 14)])
def test_dots_of_any_size_are_a_pattern(sizes: tuple[float, float], step: int) -> None:
    assert is_dotted(_dots(sizes, step))


@pytest.mark.parametrize("quality", [12, 20, 30, 60, 85, 95])
def test_small_print_in_a_jpeg_is_no_pattern_of_dots(quality: int) -> None:
    picture = Image.new("RGB", (300, 160), "white")
    draw = ImageDraw.Draw(picture)
    for row in range(12):
        draw.text((8, 4 + 13 * row), "i did, really... but: if it is so, then why?", fill="black", font_size=10)
    file = io.BytesIO()
    picture.save(file, "JPEG", quality=quality)

    assert not is_dotted(Image.open(file))
