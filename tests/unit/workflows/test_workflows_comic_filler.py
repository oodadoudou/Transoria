from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from PIL import Image, ImageChops, ImageDraw

from transoria.workflows.comic.canvas import Box
from transoria.workflows.comic.local_filler import LocalFiller
from transoria.workflows.comic.local_models import Component, LocalModel
from transoria.workflows.comic.stages import ComicStageError, Painting


INK, ART, NEW = (10, 10, 10), (90, 140, 200), (120, 160, 210)
BOX = (100, 100, 220, 180)


class _Strokes:
    """Sees dark pixels as letters."""

    def ask(self, picture: Image.Image, place: Image.Image) -> Image.Image:
        assert picture.size == place.size and all(side % 32 == 0 and side <= 768 for side in picture.size)
        return picture.convert("L").point(lambda value: 255 if value < 40 else 0)

    def release(self) -> None:
        return None


class _Fill:
    def __init__(self, colour: Callable[[int], tuple[int, int, int]] = lambda turn: ART) -> None:
        self.colour = colour
        self.turns = 0

    def ask(self, picture: Image.Image, holes: Image.Image) -> Image.Image:
        assert picture.size == holes.size and all(side % 64 == 0 and side <= 768 for side in picture.size)
        self.turns += 1
        return Image.new("RGB", picture.size, self.colour(self.turns))

    def release(self) -> None:
        return None


def _filler(fill: _Fill | None = None) -> LocalFiller:
    filler = LocalFiller(Component(("none",), Path("none")))
    filler._strokes, filler._fill = _Strokes(), fill or _Fill()  # type: ignore[assignment]
    return filler


def _picture(*blocks: tuple[int, int, int, int], size: tuple[int, int] = (400, 300)) -> Image.Image:
    picture = Image.new("RGB", size, ART)
    for block in blocks:
        ImageDraw.Draw(picture).rectangle(block, fill=INK)
    return picture


def _shown(picture: Image.Image, painting: Painting) -> Image.Image:
    shown = picture.copy()
    shown.paste(painting.picture.convert("RGB"), painting.box[:2], painting.picture.getchannel("A"))
    return shown


def _furthest(one: Image.Image, other: Image.Image) -> int:
    return max(high for _, high in ImageChops.difference(one, other).getextrema())


def test_only_what_the_strokes_cover_is_drawn_anew() -> None:
    picture = _picture((110, 110, 130, 170))
    painting = _filler(_Fill(lambda turn: NEW)).fill(picture, BOX)
    shown = _shown(picture, painting)
    assert painting.problem == "" and shown.getpixel((120, 140)) == NEW
    assert shown.crop((150, 0, 400, 300)).tobytes() == picture.crop((150, 0, 400, 300)).tobytes()


def test_strokes_go_on_a_little_outside_the_box_but_not_into_other_texts() -> None:
    beside = (222, 100, 300, 180)
    picture = _picture((110, 95, 212, 170), (225, 110, 290, 170))
    shown = _shown(picture, _filler().fill(picture, BOX, [beside]))
    assert _furthest(shown.crop((0, 0, 221, 300)), _picture().crop((0, 0, 221, 300))) <= 2
    assert shown.crop(beside).tobytes() == picture.crop(beside).tobytes()


def test_the_missed_core_of_a_thick_stroke_goes_too() -> None:
    picture = _picture((110, 110, 200, 170))
    # Not dark enough to be seen as a part of the letter.
    ImageDraw.Draw(picture).rectangle((140, 130, 170, 150), fill=(70, 60, 60))
    assert _furthest(_shown(picture, _filler().fill(picture, BOX)), _picture()) <= 2


def test_a_second_try_takes_what_the_first_one_left() -> None:
    fill = _Fill(lambda turn: INK if turn == 1 else ART)
    picture = _picture((110, 110, 130, 170))
    assert _furthest(_shown(picture, _filler(fill).fill(picture, BOX)), _picture()) <= 2
    assert fill.turns == 2


def test_nothing_is_taken_when_letters_stay_or_are_not_found() -> None:
    fill = _Fill(lambda turn: INK)
    with pytest.raises(ComicStageError, match="would stay"):
        _filler(fill).fill(_picture((110, 110, 130, 170)), BOX)
    assert fill.turns == 2
    with pytest.raises(ComicStageError, match="cannot be told"):
        _filler().fill(_picture(), BOX)


def test_letters_that_are_left_or_made_up_are_noticed() -> None:
    before, filler = _picture((110, 110, 130, 170)), _filler()
    assert filler.is_left(before, before, BOX)
    assert filler.is_left(before, _picture((170, 120, 190, 150)), BOX)
    assert not filler.is_left(before, _picture(), BOX)


def test_other_texts_and_drawings_do_not_count_as_letters_left() -> None:
    filler = _filler()
    beside = (180, 100, 260, 180)
    words = (190, 110, 250, 170)
    assert not filler.is_left(_picture((110, 110, 130, 170), words), _picture(words), BOX, [beside])
    # It did not see the text, so what it sees afterwards is something in the drawing.
    assert not filler.is_left(_picture(), _picture((110, 110, 130, 170)), BOX)


@pytest.mark.parametrize("size", [(1, 1), (30, 900), (2500, 90)])
def test_pictures_of_any_shape_are_brought_to_a_size_the_models_take(size: tuple[int, int]) -> None:
    picture = Image.new("RGB", size, INK)
    painting = _filler().fill(picture, (0, 0, *size))
    assert painting.picture.size == size and painting.box == (0, 0, *size)


def test_a_picture_and_its_marks_go_to_the_process_and_a_picture_comes_back(tmp_path: Path) -> None:
    worker = tmp_path / "worker.py"
    worker.write_text(
        """
import json, sys
source, reply = sys.stdin.buffer, sys.stdout.buffer
def send(message, pixels=b""):
    data = json.dumps(message).encode()
    reply.write(len(data).to_bytes(4, "big") + data + pixels); reply.flush()
send({"ready": True})
while len(head := source.read(4)) == 4:
    size = json.loads(source.read(int.from_bytes(head, "big")))
    count = size["width"] * size["height"]
    pixels, marks = source.read(count * 3), source.read(count) if size["mask"] else b""
    made = {"width": size["width"], "height": size["height"], "mode": "L" if marks else "RGB"}
    send({"picture": made, "memory_mb": 1}, marks or pixels)
""",
        encoding="utf-8",
    )
    model = LocalModel(Component((sys.executable, "-I", str(worker)), tmp_path), "strokes", "model")
    picture, marks = _picture(size=(30, 20)), Image.linear_gradient("L").resize((30, 20))
    answers = [model.ask(picture, marks), model.ask(picture)]
    model.release()
    assert [(answer.mode, answer.tobytes()) for answer in answers if isinstance(answer, Image.Image)] == [
        ("L", marks.tobytes()),
        ("RGB", picture.tobytes()),
    ]


LETTERS = tuple((110 + 26 * index, 120, 124 + 26 * index, 150) for index in range(4))


def _without(picture: Image.Image, *blocks: Box, colour: tuple[int, int, int] = NEW) -> Painting:
    erased = Image.new("RGBA", picture.size, (0, 0, 0, 0))
    for block in blocks:
        ImageDraw.Draw(erased).rectangle(block, fill=(*colour, 255))
    return Painting(erased.crop(BOX), BOX)


def test_a_letter_that_stayed_at_an_outline_goes_too_and_nothing_else_changes() -> None:
    picture = _picture(*LETTERS)
    erased = _without(picture, *LETTERS[:3])
    shown = _shown(picture, _filler().finished(picture, erased, BOX))
    assert _furthest(shown.crop((180, 110, 215, 160)), _picture().crop((180, 110, 215, 160))) <= 2
    assert all(shown.getpixel((left + 7, 135)) == NEW for left, *_ in LETTERS[:3])


def test_ink_beside_the_box_is_not_searched() -> None:
    picture = _picture(*LETTERS[:3], (222, 120, 236, 150))
    erased = _without(picture, *LETTERS[:3])
    assert _filler().finished(picture, erased, BOX) is erased


def test_a_clean_painting_stays_the_very_same() -> None:
    picture = _picture(*LETTERS)
    erased = _without(picture, *LETTERS)
    assert _filler().finished(picture, erased, BOX) is erased


def test_ink_that_is_less_surely_a_letter_or_belongs_to_another_text_stays() -> None:
    class Unsure(_Strokes):
        def ask(self, picture: Image.Image, place: Image.Image) -> Image.Image:
            return picture.convert("L").point(lambda value: 255 if value < 20 else 160 if value < 40 else 0)

    picture = _picture(*LETTERS[:3])
    ImageDraw.Draw(picture).rectangle(LETTERS[3], fill=(30, 30, 30))
    erased = _without(picture, *LETTERS[:3])
    filler = _filler()
    filler._strokes = Unsure()  # type: ignore[assignment]
    assert filler.finished(picture, erased, BOX) is erased
    assert _filler().finished(picture, erased, BOX, [(184, 100, 220, 180)]) is erased


def test_the_soft_edge_of_a_redrawn_letter_does_not_reach_the_text_beside_it() -> None:
    picture = _picture(*LETTERS, (203, 110, 230, 170))
    beside = (203, 100, 260, 180)
    painting = _filler().finished(picture, _without(picture, *LETTERS[:3]), BOX, [beside])
    assert painting.box[2] >= 200
    assert _shown(picture, painting).crop(beside).tobytes() == picture.crop(beside).tobytes()
