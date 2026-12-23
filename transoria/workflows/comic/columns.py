from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, replace
from functools import lru_cache
from typing import Protocol

from PIL import Image, ImageChops, ImageDraw, ImageFont


_LETTER = r"[A-Za-z0-9\u00c0-\u024f]"
_CELL = re.compile(
    rf"(?P<line>[—–―─]+|[…⋯]+|\.{{2,}}|[～〜~]+|ー+)"
    r"|(?P<bracket>[「」『』（）()《》〈〉【】〔〕［］\[\]{}“”‘’\"])"
    r"|(?P<turned>[：；:;])"
    rf"|(?P<together>[!?！？]{{2,3}}(?![!?！？])|[!?！？]{{2}}|(?<!{_LETTER})\d{{2,3}}(?![%.,]?{_LETTER}|%))"
    rf"|(?P<stacked>(?<!{_LETTER})[A-Z]{{1,4}}(?!['’&\- ]?{_LETTER}))"
    rf"|(?P<word>{_LETTER}+(?:[ '’.,\-&/]+{_LETTER}+)*%?)"
    r"|(?P<corner>[、。，．,.])"
    r"|(?P<dot>[·・•])"
    r"|(?P<upright>.)",
    re.S,
)
_TURNED_QUOTES = str.maketrans("“”‘’", "『』「」")
_NARROW = str.maketrans("！？", "!?")
_HALF_CELL = 0.5
_MARKS = frozenset("！？!?")
_ON_ITS_SIDE = ("line", "bracket", "turned", "word")
_TOGETHER = 0.96
_CORNER = 0.44


class Letters(Protocol):
    size: int

    def getlength(self, text: str) -> float: ...

    def parts(self, text: str) -> list[tuple[ImageFont.FreeTypeFont, str]]: ...


@dataclass(frozen=True)
class Columns:
    """Text written downwards: letters stand upright, long signs and words lie on their side."""

    letters: Letters

    def getlength(self, text: str) -> float:
        return sum(self._advance(kind, part) for kind, part in _cells(text))

    def mask(self, text: str, stroke: int) -> Image.Image:
        """One column, drawn from `margin` below the top."""
        size, margin = self.letters.size, self.margin(stroke)
        column = Image.new("L", (2 * margin, round(self.getlength(text)) + 2 * margin))
        top = float(margin)
        for kind, part in _cells(text):
            length = self._advance(kind, part)
            if not part.isspace():
                tile, is_on_ink = self._tile(kind, part, stroke)
                if kind in _ON_ITS_SIDE:
                    tile = tile.transpose(Image.Transpose.ROTATE_270)
                if kind == "bracket" and (box := tile.getbbox()):
                    tile = tile.crop((0, box[1], tile.width, box[3]))
                middle = top + length / 2
                if kind == "corner" and (box := tile.getbbox()) and box[0] + box[2] < 2 * margin + 0.8 * size:
                    # Below the line and to its left when written across, above and to its right when written down.
                    tile, middle = tile.crop(box), top
                    place = (round(margin + _CORNER * size + stroke) - tile.width, round(middle + 0.06 * size - stroke))
                else:
                    if part in _MARKS and (box := tile.getbbox()):
                        tile = tile.crop((box[0], 0, box[2], tile.height))
                    elif is_on_ink and (box := tile.getbbox()):
                        tile = tile.crop(box)
                    place = (round(margin - tile.width / 2), round(middle - tile.height / 2))
                _lay(column, tile, place)
            top += length
        return column

    def margin(self, stroke: int) -> int:
        return self.letters.size + stroke

    def _advance(self, kind: str, part: str) -> float:
        size = self.letters.size
        if kind in ("dot", "bracket"):
            return _HALF_CELL * size
        if kind in _ON_ITS_SIDE or part.isspace():
            return self.letters.getlength(part)
        return size

    def _tile(self, kind: str, part: str, stroke: int) -> tuple[Image.Image, bool]:
        """The part written across, the middle of a letter in the middle, and whether its ink is what is centred."""
        letters, text = self.letters, part
        if kind == "together":
            text = part.translate(_NARROW)
            too_wide = letters.getlength(text) / (_TOGETHER * letters.size)
            letters = replace(letters, size=max(1, int(letters.size / too_wide))) if too_wide > 1 else letters  # type: ignore[type-var]
        length = letters.getlength(text)
        tile = Image.new("L", (round(length) + 2 * self.margin(stroke), 2 * self.margin(stroke)))
        draw, left = ImageDraw.Draw(tile), (tile.width - length) / 2
        parts = letters.parts(text)
        for font, chars in parts:
            draw.text((left, tile.height / 2 - _middle(parts[0][0])), chars, font=font, fill=255, anchor="ls", stroke_width=stroke)
            left += font.getlength(chars)
        is_symbol = kind == "upright" and _is_ragged(parts[0][0], text)
        return tile, kind in ("line", "together", "dot") or is_symbol


def _cells(text: str) -> Iterator[tuple[str, str]]:
    for found in _CELL.finditer(text.translate(_TURNED_QUOTES)):
        kind = found.lastgroup or "upright"
        if kind == "stacked":
            yield from (("upright", letter) for letter in found.group())
        else:
            yield kind, found.group()


@lru_cache(maxsize=64)
def _middle(font: ImageFont.FreeTypeFont) -> float:
    """How far the middle of a full letter is from the line it stands on."""
    _, top, _, bottom = font.getbbox("国", anchor="ls")
    return (top + bottom) / 2


def _is_ragged(font: ImageFont.FreeTypeFont, char: str) -> bool:
    """Hearts, notes and Latin letters sit anywhere in their own room."""
    return not ("\u3040" <= char <= "\u9fff" or char in _MARKS)


def _lay(column: Image.Image, tile: Image.Image, place: tuple[int, int]) -> None:
    box = (place[0], place[1], place[0] + tile.width, place[1] + tile.height)
    column.paste(ImageChops.lighter(column.crop(box), tile), place)
