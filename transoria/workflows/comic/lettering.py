from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont

from transoria.workflows.comic.typeface import Face, sheared


MIN_FONT_PX = 12
LINE_SPACING = 1.25
OUTLINE_SHARE = 0.08
ROOM_SHARES = (1.0, 0.92, 0.84, 0.76, 0.68, 0.6)
SMALLEST_SHARE = 0.6
# Hearts and notes are common in comics and rare in text fonts.
SYMBOL_FONTS = (
    Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
    Path("/System/Library/Fonts/Apple Symbols.ttf"),
    Path("C:/Windows/Fonts/seguisym.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
)
_EMOJI_STYLE = "\ufe0f"
_NOT_AT_LINE_START = frozenset("，。、；：！？…⋯—～·）》」』】〉”’,.;:!?)]}%")
_NOT_AT_LINE_END = frozenset("（《「『【〈“‘([{")
_WORD = r"[A-Za-z0-9\u00c0-\u024f\u0300-\u036f]+"
_UNBREAKABLE = re.compile(rf"[\"']?{_WORD}(?:['’.\-]{_WORD})*(?:[,.!?…]*[\"'])?|…+|⋯+|—+|\s|.", re.S)
_UNASSIGNED = "\U0010fffe"


@dataclass(frozen=True)
class Lettering:
    lines: tuple[str, ...]
    font_px: int
    fits: bool


@dataclass(frozen=True)
class _Letters:
    """The text font, with another one for the signs it lacks."""

    face: Face
    size: int

    def getlength(self, text: str) -> float:
        return sum(font.getlength(part) for font, part in self.parts(text))

    def parts(self, text: str) -> list[tuple[ImageFont.FreeTypeFont, str]]:
        found: list[tuple[ImageFont.FreeTypeFont, str]] = []
        for char in text.replace(_EMOJI_STYLE, ""):
            font = _font(_font_with(char, self.face) or self.face, self.size)
            if found and found[-1][0] is font:
                found[-1] = (font, found[-1][1] + char)
            else:
                found.append((font, char))
        return found


@lru_cache(maxsize=20000)
def fit_text(
    text: str, size: tuple[int, int], face: Face, max_font_px: int, whole: tuple[str, ...] = ()
) -> Lettering:
    """Largest font at which the text fits the area; `fits` is False if even the smallest does not.

    The words in `whole` are never split between two lines.
    """
    low, high = MIN_FONT_PX, max(MIN_FONT_PX, min(max_font_px, size[1]))
    best = _measure(text, size, face, low, whole)
    while best.fits and low < high:
        middle = (low + high + 1) // 2
        attempt = _measure(text, size, face, middle, whole)
        if attempt.fits:
            best, low = attempt, middle
        else:
            high = middle - 1
    if not best.fits:
        return best
    return replace(best, lines=_balanced(text, size[0], _Letters(face, best.font_px), whole))


def fit_beside(
    lines: Image.Image,
    usual: Lettering,
    text: str,
    room: tuple[int, int],
    face: Face,
    whole: tuple[str, ...] = (),
    has_border: bool = False,
) -> Lettering:
    """The largest text in the middle of the room that touches none of the lines; the usual one if there is none."""
    if not _touches(lines, usual, face, has_border):
        return usual
    best = usual
    size = SMALLEST_SHARE * usual.font_px - 1
    for width in ROOM_SHARES:
        for height in ROOM_SHARES:
            smaller = (max(1, round(room[0] * width)), max(1, round(room[1] * height)))
            attempt = fit_text(text, smaller, face, usual.font_px, whole)
            if attempt.fits and attempt.font_px > size and not _touches(lines, attempt, face, has_border):
                best, size = attempt, attempt.font_px
    return best


def _touches(lines: Image.Image, lettering: Lettering, face: Face, has_border: bool) -> bool:
    letters = _line_masks(lettering, lines.size, face, 0.0, _border_px(lettering) if has_border else 0)
    return ImageChops.multiply(letters, lines).getbbox() is not None


def _border_px(lettering: Lettering) -> int:
    return max(2, round(lettering.font_px * OUTLINE_SHARE))


def draw_lettering(
    lettering: Lettering,
    size: tuple[int, int],
    face: Face,
    colours: Image.Image,
    border: tuple[int, int, int] | None = None,
    slant: float = 0.0,
) -> Image.Image:
    """`colours` is stretched over the letters."""
    stroke = _border_px(lettering) if border else 0
    ink = _line_masks(lettering, size, face, slant, 0)
    painted = Image.new("RGB", size, border or (0, 0, 0))
    if box := ink.getbbox():
        spread = colours.resize((box[2] - box[0], box[3] - box[1]), Image.Resampling.BICUBIC)
        painted.paste(spread, box[:2], ink.crop(box) if border else None)
    layer = painted.convert("RGBA")
    layer.putalpha(_line_masks(lettering, size, face, slant, stroke) if stroke else ink)
    return layer


def _line_masks(lettering: Lettering, size: tuple[int, int], face: Face, slant: float, stroke: int) -> Image.Image:
    whole = Image.new("L", size)
    letters = _Letters(face, lettering.font_px)
    step = _line_height(lettering.font_px)
    top = (size[1] - step * len(lettering.lines)) / 2 + step / 2
    for index, line in enumerate(lettering.lines):
        strip = Image.new("L", (size[0], 2 * step))
        draw = ImageDraw.Draw(strip)
        left = (size[0] - letters.getlength(line)) / 2
        for font, part in letters.parts(line):
            draw.text((left, step), part, font=font, fill=255, anchor="lm", stroke_width=stroke)
            left += font.getlength(part)
        if slant:
            leaning = sheared(strip, slant)
            extra = (leaning.width - size[0]) // 2
            strip = leaning.crop((extra, 0, extra + size[0], strip.height))
        place = (0, round(top + index * step) - step)
        line_mask = Image.new("L", size)
        line_mask.paste(strip, place)
        whole = ImageChops.lighter(whole, line_mask)
    return whole


@lru_cache(maxsize=20000)
def missing_glyphs(text: str, face: Face) -> str:
    return "".join(sorted({char for char in text if char != _EMOJI_STYLE and _font_with(char, face) is None}))


@lru_cache(maxsize=20000)
def _font_with(char: str, face: Face) -> Face | None:
    faces = (face, *(Face(font) for font in SYMBOL_FONTS if font.is_file()))
    return face if char.isspace() else next((other for other in faces if _has(other, char)), None)


def _has(face: Face, char: str) -> bool:
    font = _font(face, 32)
    return bytes(font.getmask(char)) != bytes(font.getmask(_UNASSIGNED))


def _measure(text: str, size: tuple[int, int], face: Face, font_px: int, whole: tuple[str, ...]) -> Lettering:
    font = _Letters(face, font_px)
    lines: list[str] = []
    for paragraph in text.splitlines():
        lines.extend(_wrap(paragraph.strip(), size[0], font, whole))
    fits = _line_height(font_px) * len(lines) <= size[1] and all(font.getlength(line) <= size[0] for line in lines)
    return Lettering(tuple(lines), font_px, fits)


@lru_cache(maxsize=256)
def _tokens(whole: tuple[str, ...]) -> re.Pattern[str]:
    words = sorted(whole, key=len, reverse=True)
    return re.compile("|".join([*map(re.escape, words), _UNBREAKABLE.pattern]), re.S) if words else _UNBREAKABLE


def _wrap(text: str, width: int, font: _Letters, whole: tuple[str, ...]) -> list[str]:
    lines: list[list[str]] = [[]]
    for token in _tokens(whole).findall(text):
        line = lines[-1]
        if line and font.getlength("".join(line) + token) > width:
            carried = _carry(line, token)
            lines.append(carried)
            if token.isspace():
                continue
        lines[-1].append(token)
    return [joined for line in lines if (joined := "".join(line).strip())]


def _balanced(text: str, width: int, font: _Letters, whole: tuple[str, ...]) -> tuple[str, ...]:
    """The narrowest wrapping with as few lines, so no single character is left on the last line."""
    lines: list[str] = []
    for paragraph in text.splitlines():
        best = _wrap(paragraph.strip(), width, font, whole)
        low, high = 1, width
        while low < high:
            middle = (low + high) // 2
            attempt = _wrap(paragraph.strip(), middle, font, whole)
            if len(attempt) <= len(best) and all(font.getlength(line) <= middle for line in attempt):
                best, high = attempt, middle
            else:
                low = middle + 1
        lines.extend(best)
    return tuple(lines)


def _carry(line: list[str], token: str) -> list[str]:
    """Tokens that must move down with `token` so no line starts or ends with the wrong punctuation."""
    count = 0
    first = token
    while count < len(line) - 1 and (first[0] in _NOT_AT_LINE_START or line[-1 - count][-1] in _NOT_AT_LINE_END):
        count += 1
        first = line[-count]
    if not count:
        return []
    carried = line[-count:]
    del line[-count:]
    return carried


def _line_height(font_px: int) -> int:
    return round(font_px * LINE_SPACING)


@lru_cache(maxsize=64)
def _font(face: Face, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(face.path), size, index=face.index)
