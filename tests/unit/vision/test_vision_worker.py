from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image, ImageDraw, ImageFont


np = pytest.importorskip("numpy", reason="only the image component has numpy")
pytest.importorskip("onnxruntime", reason="only the image component has onnxruntime")
worker = pytest.importorskip("worker", reason="run with transoria/vision on the path")

FONTS = (Path("/System/Library/Fonts/Supplemental/Comic Sans MS Bold.ttf"), Path("C:/Windows/Fonts/comicbd.ttf"))
FONT = next(filter(Path.exists, FONTS), FONTS[0])


def _picture(lines: list[str], pitch: int = 38, ink: str = "black", paper: str = "white", arc: bool = False):
    if not FONT.exists():
        pytest.skip("no comic font on this machine")
    image = Image.new("RGB", (400, 28 + pitch * len(lines)), paper)
    draw = ImageDraw.Draw(image)
    for index, line in enumerate(lines):
        draw.text((200, 14 + pitch * index), line, font=ImageFont.truetype(str(FONT), 30), fill=ink, anchor="mt")
    if arc:
        draw.arc((2, -40, 398, image.height + 40), 100, 260, fill=ink, width=4)
    return np.asarray(image)


@pytest.mark.parametrize(
    ("lines", "count"),
    [
        (["HELLO"], 1),
        (["ARE YOU SURE?", "I DON'T...", "KNOW!"], 3),
        (["...", "WHAT?"], 2),
        (["Is it, really", "a good-by?", "yes; i: j"], 3),
        (["in it lit", "ill till"], 2),
        (["-", "HM"], 2),
    ],
)
@pytest.mark.parametrize("pitch", [32, 34, 38, 44])
def test_each_line_is_found_once(lines: list[str], count: int, pitch: int) -> None:
    assert len(worker.text_lines(_picture(lines, pitch))) == count


@pytest.mark.parametrize("lines", [["ARE YOU SURE?", "I DON'T...", "KNOW!"], ["Is it, really", "a good-by?", "yes; i: j"]])
def test_balloon_edge_in_the_picture_does_not_join_the_lines(lines: list[str]) -> None:
    assert len(worker.text_lines(_picture(lines, arc=True))) == 3


@pytest.mark.parametrize(
    ("ink", "paper"),
    [("yellow", "white"), ("pink", "white"), ("blue", "black"), ("white", "black"), ("red", "#606060")],
)
def test_coloured_letters_are_seen(ink: str, paper: str) -> None:
    assert len(worker.text_lines(_picture(["HELLO", "THERE"], ink=ink, paper=paper))) == 2


def test_empty_picture_has_no_lines() -> None:
    assert worker.text_lines(np.full((50, 50, 3), 255, np.uint8)) == []


def test_repeated_letters_need_a_gap_between_them() -> None:
    scores = np.zeros((6, 4))
    scores[range(6), [1, 1, 0, 1, 2, 0]] = 0.9
    assert worker.decode(scores, ["", "A", "B", " "]) == ("AAB", pytest.approx(0.9))
