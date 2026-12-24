from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import accumulate
from math import inf
from pathlib import Path

import budoux
from PIL import Image, ImageChops, ImageDraw, ImageFont

from transoria.workflows.comic.columns import Columns
from transoria.workflows.comic.lines import on_one_line
from transoria.workflows.comic.typeface import Face, sheared
from transoria.workflows.comic.writing import converted


MIN_FONT_PX = 12
LINE_SPACING = 1.25
COLUMN_SPACING = 1.3
KEPT_LINES_SHARE = 0.8
SHORTEST_LINE = 3
# In squares of a letter, like how far each line is from the average.
CUT_AT_SPACE, CUT_IN_TEXT, CUT_IN_WORD = 1, 20, 80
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
_CLAUSE_END = frozenset("，。、；：！？…⋯—～,.;:!?")
_NOT_AT_LINE_END = frozenset("（《「『【〈“‘([{")
_PARTICLES = frozenset("的地得了着過过們们嗎吗呢吧啊呀嘛")
_WORD = r"[A-Za-z0-9\u00c0-\u024f\u0300-\u036f]+"
_HAN = r"[\u3041-\u9fff]"
_UNBREAKABLE = re.compile(rf"[\"']?{_WORD}(?:['’.\-]{_WORD})*(?:[,.!?…]*[\"'])?|…+|⋯+|—+|\s|.", re.S)
_UNASSIGNED = "\U0010fffe"


@dataclass(frozen=True)
class Lettering:
    lines: tuple[str, ...]
    font_px: int
    fits: bool
    is_vertical: bool = False
    starts_even: bool = False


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
    text: str,
    size: tuple[int, int],
    face: Face,
    max_font_px: int,
    whole: tuple[str, ...] = (),
    is_vertical: bool = False,
    rows: int = 0,
) -> Lettering:
    """Largest font at which the text fits the area; `fits` is False if even the smallest does not.

    The words in `whole` are never split between two lines. Lines given by the text stay whole
    unless the letters would become much smaller by it. `rows` is how many the original has, if known.
    """
    high = max(MIN_FONT_PX, min(max_font_px, size[0] if is_vertical else size[1]))
    best = _largest(high, lambda font_px: _measure(text, size, face, font_px, whole, is_vertical))
    if not best.fits:
        return fit_text(on_one_line(text), size, face, max_font_px, whole, is_vertical, rows) if "\n" in text else best
    if text.count("\n") >= max(rows, 1):
        # Lines the original does not have are no reason for small letters.
        unbroken = fit_text(on_one_line(text), size, face, max_font_px, whole, is_vertical, rows)
        if best.font_px < KEPT_LINES_SHARE * unbroken.font_px:
            return unbroken
    kept = _largest(high, lambda font_px: _measure(text, size, face, font_px, None, is_vertical))
    if (rows == 1 or "\n" in text) and kept.fits and kept.font_px >= KEPT_LINES_SHARE * best.font_px:
        return kept
    length = size[1] if is_vertical else size[0]
    room = (size[0] - best.font_px) // _column_step(best.font_px) + 1 if is_vertical else size[1] // _line_height(best.font_px)
    wanted = 0 if "\n" in text else min(rows, room, len(text) // SHORTEST_LINE)
    return replace(best, lines=_balanced(text, length, _writing(face, best.font_px, is_vertical), whole, wanted, room))


def _largest(high: int, measure: Callable[[int], Lettering]) -> Lettering:
    low = MIN_FONT_PX
    best = measure(low)
    while best.fits and low < high:
        middle = (low + high + 1) // 2
        attempt = measure(middle)
        if attempt.fits:
            best, low = attempt, middle
        else:
            high = middle - 1
    return best


def fit_beside(
    lines: Image.Image,
    usual: Lettering,
    text: str,
    room: tuple[int, int],
    face: Face,
    whole: tuple[str, ...] = (),
    has_border: bool = False,
    rows: int = 0,
) -> Lettering:
    """The largest text in the middle of the room that touches none of the lines; the usual one if there is none."""
    if not _touches(lines, usual, face, has_border):
        return usual
    best = usual
    size = SMALLEST_SHARE * usual.font_px - 1
    for width in ROOM_SHARES:
        for height in ROOM_SHARES:
            smaller = (max(1, round(room[0] * width)), max(1, round(room[1] * height)))
            attempt = fit_text(text, smaller, face, usual.font_px, whole, usual.is_vertical, rows)
            if attempt.fits and attempt.font_px > size and not _touches(lines, attempt, face, has_border):
                best, size = attempt, attempt.font_px
    return best


def _touches(lines: Image.Image, lettering: Lettering, face: Face, has_border: bool) -> bool:
    letters = _line_masks(lettering, lines.size, face, 0.0, _border_px(lettering) if has_border else 0)
    return ImageChops.multiply(letters, lines).getbbox() is not None


def letters_box(lettering: Lettering, size: tuple[int, int], face: Face) -> tuple[int, int, int, int] | None:
    return _line_masks(lettering, size, face, 0.0, 0).getbbox()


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
    if lettering.is_vertical:
        return _column_masks(lettering, size, face, stroke)
    whole = Image.new("L", size)
    letters = _Letters(face, lettering.font_px)
    step = _line_height(lettering.font_px)
    top = (size[1] - step * len(lettering.lines)) / 2 + step / 2
    widest = max((letters.getlength(line) for line in lettering.lines), default=0)
    for index, line in enumerate(lettering.lines):
        strip = Image.new("L", (size[0], 2 * step))
        draw = ImageDraw.Draw(strip)
        left = (size[0] - (widest if lettering.starts_even else letters.getlength(line))) / 2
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


def _column_masks(lettering: Lettering, size: tuple[int, int], face: Face, stroke: int) -> Image.Image:
    """Columns from right to left that start at the same height."""
    whole = Image.new("L", size)
    columns = Columns(_Letters(face, lettering.font_px))
    step = _column_step(lettering.font_px)
    longest = max((columns.getlength(line) for line in lettering.lines), default=0)
    top = round((size[1] - longest) / 2) - columns.margin(stroke)
    right = (size[0] + step * (len(lettering.lines) - 1)) / 2
    for index, line in enumerate(lettering.lines):
        mask = Image.new("L", size)
        mask.paste(columns.mask(line, stroke), (round(right - index * step) - columns.margin(stroke), top))
        whole = ImageChops.lighter(whole, mask)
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


def _writing(face: Face, font_px: int, is_vertical: bool) -> _Letters | Columns:
    letters = _Letters(face, font_px)
    return Columns(letters) if is_vertical else letters


def _px(font: _Letters | Columns) -> int:
    return font.letters.size if isinstance(font, Columns) else font.size


def _measure(
    text: str, size: tuple[int, int], face: Face, font_px: int, whole: tuple[str, ...] | None, is_vertical: bool
) -> Lettering:
    """Without `whole` the lines are taken as they are."""
    font = _writing(face, font_px, is_vertical)
    length, depth = (size[1], size[0]) if is_vertical else size
    lines: list[str] = []
    for paragraph in text.splitlines():
        lines.extend([paragraph.strip()] if whole is None else _wrap(paragraph.strip(), length, font, whole))
    taken = _column_step(font_px) * (len(lines) - 1) + font_px if is_vertical else _line_height(font_px) * len(lines)
    fits = taken <= depth and all(font.getlength(line) <= length for line in lines)
    return Lettering(tuple(lines), font_px, fits, is_vertical)


@lru_cache(maxsize=256)
def _tokens(whole: tuple[str, ...]) -> re.Pattern[str]:
    words = sorted(whole, key=len, reverse=True)
    return re.compile("|".join([*map(re.escape, words), _UNBREAKABLE.pattern]), re.S) if words else _UNBREAKABLE


def _wrap(text: str, width: int, font: _Letters | Columns, whole: tuple[str, ...]) -> list[str]:
    lines: list[list[str]] = [[]]
    shrinks = _px(font) > MIN_FONT_PX and re.search(_WORD, text) and not re.search(_HAN, text)
    for token in _tokens(whole).findall(text):
        line = lines[-1]
        if line and font.getlength("".join(line) + token) > width:
            carried = _carry(line, token)
            rest = "".join([*carried, token])
            is_torn = rest[0] in _NOT_AT_LINE_START or line[-1][-1] in _NOT_AT_LINE_END
            if is_torn and shrinks:
                line.extend([*carried, token])  # Too long, so that smaller letters are tried.
                continue
            lines.append(carried)
            if token.isspace():
                continue
        lines[-1].append(token)
    return [joined for line in lines if (joined := "".join(line).strip())]


@lru_cache(maxsize=4096)
def _phrase_ends(text: str) -> frozenset[int]:
    """Where a phrase ends in a text written without spaces."""
    if not re.search(_HAN, text):
        return frozenset()
    is_simplified = converted(text, "t2s") == text
    phrases = _phrases(is_simplified).parse(text)
    ends = accumulate(map(len, phrases))
    return frozenset(end for end, after in zip(ends, [*phrases[1:], ""], strict=True) if after not in _PARTICLES)


@lru_cache(maxsize=2)
def _phrases(is_simplified: bool) -> budoux.Parser:
    if is_simplified:
        return budoux.load_default_simplified_chinese_parser()
    return budoux.load_default_traditional_chinese_parser()


def _balanced(
    text: str, width: int, font: _Letters | Columns, whole: tuple[str, ...], rows: int = 0, room: int = 0
) -> tuple[str, ...]:
    """As few lines as possible but at least `rows`, of about even length and cut where one would pause.

    One more line is better than a word in two pieces, if there is `room` for so many.
    """
    paragraphs = list(filter(None, map(str.strip, text.splitlines())))
    wrapped = [_wrap(paragraph, width, font, whole) for paragraph in paragraphs]
    spare = room - sum(max(rows, len(fewest)) for fewest in wrapped)
    lines: list[str] = []
    for paragraph, fewest in zip(paragraphs, wrapped, strict=True):
        tokens, wanted = _tokens(whole).findall(paragraph), max(rows, len(fewest))
        cut, is_torn = _cut(tokens, wanted, width, font)
        if (is_torn or not cut) and spare > 0:
            longer, is_still_torn = _cut(tokens, wanted + 1, width, font)
            if longer and not is_still_torn:
                cut, spare = longer, spare - 1
        lines.extend(cut or fewest)
    return tuple(lines)


def _cut(tokens: list[str], rows: int, width: int, font: _Letters | Columns) -> tuple[list[str], bool]:
    """The best way to make exactly so many lines, none if there is no allowed one, and whether it tears a word."""
    size = _px(font)
    ends = [0.0, *accumulate(map(font.getlength, tokens))]
    average = ends[-1] / rows
    costs = _cut_costs(tokens)
    best: dict[int, tuple[float, list[str], bool]] = {0: (0.0, [], False)}
    for row in range(rows):
        reached: dict[int, tuple[float, list[str], bool]] = {}
        for start, (cost, lines, is_torn) in best.items():
            for end in range(start + 1, len(tokens) + 1):
                if ends[end] - ends[start] > width + size:
                    break
                line = "".join(tokens[start:end]).strip()
                if not line or (end == len(tokens)) != (row == rows - 1) or font.getlength(line) > width:
                    continue
                total = cost + ((ends[end] - ends[start] - average) / size) ** 2 + costs[end]
                if total < reached.get(end, (inf,))[0]:
                    reached[end] = (total, [*lines, line], is_torn or costs[end] == CUT_IN_WORD)
        best = reached
    return best.get(len(tokens), (inf, [], False))[1:]


def _cut_costs(tokens: list[str]) -> list[float]:
    """What it costs to cut after so many tokens."""
    phrases = _phrase_ends("".join(tokens))
    places = [0, *accumulate(map(len, tokens))]
    costs = [_cut_cost(tokens, place) if place else 0 for place in range(len(tokens) + 1)]
    return [
        CUT_IN_WORD if cost == CUT_IN_TEXT and places[index] not in phrases and _is_han(tokens, index) else cost
        for index, cost in enumerate(costs)
    ]


def _is_han(tokens: list[str], place: int) -> bool:
    return all(re.fullmatch(_HAN, char) for char in (tokens[place - 1][-1], tokens[place][0]))


def _cut_cost(tokens: list[str], place: int) -> float:
    if place == len(tokens):
        return 0
    before, after = tokens[place - 1], tokens[place]
    if after[0] in _NOT_AT_LINE_START or before[-1] in _NOT_AT_LINE_END:
        return inf
    if before.isspace():
        return 0 if place > 1 and tokens[place - 2][-1] in _CLAUSE_END else CUT_AT_SPACE
    if after.isspace():
        return inf  # The space goes with the line before.
    return 0 if before[-1] in _CLAUSE_END or before[-1] in "）》」』】〉”’)]}" else CUT_IN_TEXT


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


def _column_step(font_px: int) -> int:
    return round(font_px * COLUMN_SPACING)


@lru_cache(maxsize=64)
def _font(face: Face, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(face.path), size, index=face.index)
