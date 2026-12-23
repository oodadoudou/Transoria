from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from glob import glob
from itertools import pairwise
from pathlib import Path
from statistics import median

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageStat

from transoria.domain import Language
from transoria.workflows.comic.local_eraser import grown, pieces
from transoria.workflows.comic.stages import reached_from_edge


MAX_FACES = 32
PLAIN_FONTS = (
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*/AssetData/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "C:/Windows/Fonts/msyh*.ttc",
    "C:/Windows/Fonts/msjh*.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-*.ttc",
)
SERIF_FONTS = (
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/mingliu.ttc",
    "/usr/share/fonts/opentype/noto/NotoSerifCJK-*.ttc",
)
KAI_FONTS = (
    "/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*/AssetData/Kaiti.ttc",
    "C:/Windows/Fonts/simkai.ttf",
    "C:/Windows/Fonts/kaiu.ttf",
)
ROUND_FONTS = ("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*/AssetData/Yuanti.ttc",)
STYLES = {"sans": PLAIN_FONTS, "serif": SERIF_FONTS, "kai": KAI_FONTS, "round": ROUND_FONTS}
_REGIONS = {"SC": "SC", "GB": "SC", "YaHei": "SC", "SimSun": "SC", "TC": "TC", "JhengHei": "TC", "MingLiU": "TC", "KaiTi": "SC", "DFKai": "TC"}
_FACE_SAMPLE = "国是有我道"

# As parts of the font size: how tall a line's ink is, and how far each kind of letter moves the pen.
_TALL_INK, _LATIN_INK = 0.92, 0.83
_PEN = (
    (re.compile(r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]"), 0.92),
    (re.compile(r"[\u3041-\u9fff]"), 1.0),
    (re.compile(r"[^\W_]"), 0.6),
    (re.compile(r"."), 0.32),
)
_GAP_INSIDE_A_LETTER = 0.22
_LEAST_INK_PX = 0.6
_BRIDGE = 0.15
_DOT = 0.12
_SERIF_BELOW = 0.77
_SMALLEST_SERIF_PX = 16
_SLANTS = (0.1, 0.17, 0.25)
_SLANTED_FROM = 1.2
_FEWEST_STROKES = 12
_ADDS_UP = 1.6
_FLAT = 5
_MOST_LINES = 8
_FEW_LETTERS = 3
# Han letters are full of thin strokes and look lighter than Hangul or Latin ones with the same stems.
_LIGHTER = 1.15
_USUAL_STEM = 0.08
_THINNEST_STEM = 0.045
_STRONG_CONTRAST = 40
PATTERN_PX = 6
_PATTERN_CONTRAST = 20
_LARGEST_DOT_PX = 14
_CLEAN = 0.85
_NEARLY_ALL = 0.9
_LEAST_BESIDE = 0.33
_FAR_MORE = 3
_LEAST_WHOLE = 0.3
_A_FEW_SPOTS = 0.02
_WIDEST_BORDER_PX = 10
_MOSTLY = 0.7
_HALF = 0.5
_NEARLY_HALF = 0.4
_ONE_COLUMN = 0.6
_COLOUR_GRID = 4
_LIKE_THE_REST = 40
_HOLLOW_STEM = 0.04
_FAINTEST_INK = 64
HAN_LANGUAGES = frozenset({Language.JAPANESE, Language.CHINESE_SIMPLIFIED, Language.CHINESE_TRADITIONAL})


@dataclass(frozen=True)
class Face:
    path: Path
    index: int = 0


@dataclass(frozen=True)
class Look:
    """How the original letters are drawn; zero where it could not be measured."""

    font_px: int = 0
    stem: float = 0.0
    serif: bool = False
    slant: float = 0.0

    @property
    def is_hollow(self) -> bool:
        return 0 < self.stem < _HOLLOW_STEM


def read_look(strokes: Image.Image, text: str, language: Language, is_vertical: bool | None = None) -> Look:
    """Whether the text runs downwards is measured too if it is not told."""
    ink = _solid(strokes)
    font_px = _font_px(ink, text, language, is_vertical)
    upright, level = _widths(strokes), _widths(strokes.transpose(Image.Transpose.TRANSPOSE))
    if not font_px or not any(map(str.isalnum, text)) or min(len(upright), len(level)) < _FEWEST_STROKES:
        return Look(font_px)
    stem = _typical(upright)
    serif = font_px >= _SMALLEST_SERIF_PX and _typical(level) / stem < _SERIF_BELOW
    return Look(font_px, stem / font_px, serif, _slant(ink))


def removed_strokes(original: Image.Image, erased: Image.Image) -> tuple[Image.Image, Image.Image | None]:
    """What the eraser took away is exactly the lettering: its letters, full strength 255, and any border around them."""
    before, after = original.convert("L"), erased.convert("L")
    unchanged = _STRONG_CONTRAST if _is_filled_anew(ImageChops.difference(before, after)) else 0
    found = (ImageChops.subtract(after, before), ImageChops.subtract(before, after))
    letters, other = sorted(
        (ImageChops.multiply(image, _above(image, unchanged)) for image in found),
        key=lambda image: ImageStat.Stat(image).sum[0],
        reverse=True,
    )
    strong = [ImageStat.Stat(_above(image, _STRONG_CONTRAST)).sum[0] for image in (letters, other)]
    is_two_coloured = strong[1] > (_A_FEW_SPOTS * strong[0] if unchanged else 0)
    is_dotted = is_patterned(erased)
    if (is_two_coloured or is_dotted) and (bordered := _bordered_strokes(before, after, is_dotted, unchanged)):
        return bordered
    if min(letters.getextrema()[1], other.getextrema()[1]) > _STRONG_CONTRAST:
        letters, other = _full(letters), _full(other)
        if _surrounds(letters, other):
            return other, letters
        return letters, other if _surrounds(other, letters) else None
    if letters.getextrema()[1] <= _STRONG_CONTRAST:
        # Red on an equally bright green shows in the colours only.
        red, green, blue = ImageChops.difference(original.convert("RGB"), erased.convert("RGB")).split()
        letters = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        if letters.getextrema()[1] <= _STRONG_CONTRAST:
            return Image.new("L", letters.size), None
    return _full(letters), None


def _is_filled_anew(difference: Image.Image) -> bool:
    """Whether the paper far from the letters changed too, by a shade or a little grain."""
    far = ImageChops.invert(grown(_above(difference, _STRONG_CONTRAST), PATTERN_PX))
    return far.getbbox() is not None and ImageStat.Stat(_above(difference, 0), far).mean[0] / 255 > _HALF


def _full(strokes: Image.Image) -> Image.Image:
    strongest = strokes.getextrema()[1]
    return strokes.point(lambda value: value * 255 // strongest) if strongest else strokes


def _surrounds(outer: Image.Image, inner: Image.Image) -> bool:
    enclosed = ImageChops.invert(reached_from_edge(ImageChops.invert(_solid(outer))))
    within = ImageStat.Stat(ImageChops.multiply(_solid(inner), enclosed)).sum[0]
    return within > _MOSTLY * ImageStat.Stat(_solid(inner)).sum[0]


def _bordered_strokes(before: Image.Image, after: Image.Image, is_dotted: bool, unchanged: int) -> tuple[Image.Image, Image.Image] | None:
    """Letters and border on dots, which can be as dark or light as either.

    What lies right beside the letters tells: a border is clean, without one the dots go on up to them.
    """
    difference = ImageChops.difference(before, after)
    covered = _above(difference, unchanged)
    covered = ImageChops.invert(grown(ImageChops.invert(grown(covered, PATTERN_PX)), PATTERN_PX))
    sides = ImageChops.invert(before), before
    found = [without_dots(ImageChops.multiply(_solid(side), covered)) for side in sides]
    # Letters with a border lie within what was erased; the paper goes on beyond.
    beyond = ImageChops.invert(covered)
    inner = [ImageChops.subtract(ink, reached_from_edge(ImageChops.lighter(ink, beyond))) for ink in found]
    best, cleanest = None, _CLEAN
    for strength, ink, others, all_ink, other in zip(sides, inner, reversed(inner), found, reversed(found), strict=True):
        beside = ImageChops.multiply(ImageChops.subtract(grown(ink, 3), grown(ink, 1)), covered)
        if ImageStat.Stat(beside).sum[0] <= _LEAST_BESIDE * ImageStat.Stat(ink).sum[0]:
            continue
        # Paper between the strokes is still there; of dots many are as light or dark as the letters.
        gone = ImageStat.Stat(_above(difference, _FLAT), ink).mean[0] / 255
        if gone <= (_NEARLY_HALF if is_dotted else _HALF):
            continue
        # Paper shut in between strokes lies near some of them only, letters near all of a narrow border.
        # Where the border runs into light paper there are still far more letters than anything shut in,
        # though on dots both can be little: most of the letters have run into those.
        amount = ImageStat.Stat(ink).sum[0]
        is_most = gone > _HALF and amount > _FAR_MORE * ImageStat.Stat(others).sum[0] > 0
        is_whole = not is_dotted or amount > _LEAST_WHOLE * ImageStat.Stat(all_ink).sum[0]
        if not (is_most and is_whole) and _share_near(ink, other) <= _NEARLY_ALL:
            continue
        clean = ImageStat.Stat(other, beside).mean[0] / 255
        if clean > cleanest:
            border = ImageChops.multiply(grown(ink, 4), other)
            best, cleanest = (_full(ImageChops.multiply(strength, grown(ink, 1))), border), clean
    return best


def _share_near(ink: Image.Image, other: Image.Image) -> float:
    amount = ImageStat.Stat(other).sum[0]
    return ImageStat.Stat(ImageChops.multiply(grown(ink, _WIDEST_BORDER_PX), other)).sum[0] / amount if amount else 1.0


def without_dots(ink: Image.Image) -> Image.Image:
    left = ink.copy()
    for piece in pieces(ink):
        if max(piece.right - piece.left, piece.bottom - piece.top) <= _LARGEST_DOT_PX:
            left.paste(0, (piece.left, piece.top, piece.right, piece.bottom))
    return left


def is_patterned(background: Image.Image) -> bool:
    """Whether light and dark alternate closely nearly everywhere, as in the shades of a printed comic."""
    grey = background.convert("L")
    blur = ImageFilter.GaussianBlur(PATTERN_PX)
    return ImageStat.Stat(ImageChops.difference(grey, grey.filter(blur)).filter(blur)).median[0] > _PATTERN_CONTRAST


def inside_of(strokes: Image.Image, original: Image.Image, erased: Image.Image) -> Image.Image | None:
    """What letters drawn as outlines enclose; None for thin letters, which enclose little or only background."""
    ink = _solid(strokes)
    gaps = ImageChops.invert(ink)
    inside = ImageChops.subtract(gaps, reached_from_edge(gaps))
    if ImageStat.Stat(inside).sum[0] < ImageStat.Stat(ink).sum[0]:
        return None
    painted = ImageStat.Stat(ImageChops.difference(original.convert("RGB"), erased.convert("RGB")), inside).mean
    return inside if max(painted) > _STRONG_CONTRAST else None


def ink_colours(original: Image.Image, strokes: Image.Image) -> Image.Image:
    """A few colours by position, so that letters that shade from red to black still do."""
    ink = _above(strokes, 200)
    box = _above(strokes, _FAINTEST_INK).getbbox() or (0, 0, *ink.size)
    rgb = original.convert("RGB")
    usual = tuple(round(value) for value in ImageStat.Stat(rgb, ink).mean)
    grid = Image.new("RGB", (_COLOUR_GRID, _COLOUR_GRID), usual)
    # Soft rims are mixed with the background and do not tell the colour.
    even = ImageChops.subtract(strokes.filter(ImageFilter.MinFilter(3)), strokes.point(lambda value: value * 4 // 5))
    cores = ImageChops.multiply(strokes, _above(even, 0))
    width, height = box[2] - box[0], box[3] - box[1]
    for index in range(_COLOUR_GRID * _COLOUR_GRID):
        row, column = divmod(index, _COLOUR_GRID)
        cell = (
            box[0] + width * column // _COLOUR_GRID,
            box[1] + height * row // _COLOUR_GRID,
            box[0] + width * (column + 1) // _COLOUR_GRID,
            box[1] + height * (row + 1) // _COLOUR_GRID,
        )
        if cell[0] >= cell[2] or cell[1] >= cell[3]:
            continue
        # One end of a gradient may be faint, so each part has its own idea of a full stroke.
        part = cores.crop(cell)
        fullest = part.getextrema()[1]
        # Thin strokes have no even middle, only a rim here and there that looks like one.
        is_middle = fullest > strokes.crop(cell).getextrema()[1] * 4 // 5
        if fullest > _FAINTEST_INK and is_middle:
            colour = ImageStat.Stat(rgb.crop(cell), _above(part, fullest * 4 // 5)).mean
            grid.putpixel((column, row), tuple(round(value) for value in colour))
    # Real shading runs over several parts; a few odd ones were measured wrong, on small readings for example.
    grid = grid.filter(ImageFilter.MedianFilter(3))
    middle = tuple(int(value) for value in ImageStat.Stat(grid).median)
    apart = ImageChops.difference(grid, Image.new("RGB", grid.size, middle)).split()
    odd = _above(ImageChops.lighter(ImageChops.lighter(apart[0], apart[1]), apart[2]), _LIKE_THE_REST)
    if ImageStat.Stat(odd).sum[0] / 255 < _COLOUR_GRID:
        grid.paste(middle, (0, 0), odd)
    return grid


def installed_styles(target: Language) -> tuple[str, ...]:
    return tuple(style for style, patterns in STYLES.items() if _faces(patterns, target))


def choose_face(look: Look, source: Language, target: Language, otherwise: Face, style: str = "") -> Face:
    """The installed face whose strokes are as heavy as the original ones, of the `style` a person chose if any."""
    chosen = _faces(STYLES[style], target) if style in STYLES else ()
    faces = chosen or (_faces(SERIF_FONTS, target) if look.serif else ()) or _faces(PLAIN_FONTS, target)
    faces = tuple(face for face in faces if _face_stem(face) >= _THINNEST_STEM)
    wanted = (look.stem or _USUAL_STEM) * (1 if look.serif or source in HAN_LANGUAGES else _LIGHTER)
    return min(faces, key=lambda face: abs(_face_stem(face) - wanted), default=otherwise)


def _font_px(ink: Image.Image, text: str, language: Language, is_vertical: bool | None) -> int:
    """From the height of the lines, or the width of the columns where that explains the text better."""
    if is_vertical and (known := _px_in_columns(ink, text)):
        return known
    pens = [next(pen for kind, pen in _PEN if kind.match(char)) for char in text if not char.isspace()]
    latin = not any(kind.match(char) for kind, _ in _PEN[:2] for char in text)
    tall = _LATIN_INK if latin else _TALL_INK
    # Han lines that touch stand one letter apart, so each holds the space between them too.
    touching = 1.0 if _PEN[1][1] in pens else tall
    if (box := ink.getbbox()) and pens and set(text) <= set(".… "):
        return round((box[3] - box[1]) / _DOT)
    guesses = []
    down = [ink.transpose(Image.Transpose.TRANSPOSE)] if language in HAN_LANGUAGES else []
    for turned in {True: down, False: [ink], None: [ink, *down]}[is_vertical]:
        # Small readings printed beside the columns are close to them, but no part of them.
        lines = _lines(turned, joins=turned is ink or len(pens) <= _FEW_LETTERS)
        if not lines:
            continue
        if not pens:
            return round(_line_height(lines) / _TALL_INK)
        guess = _guess(turned, lines, sum(pens), tall)
        if guess[0] >= _ADDS_UP:
            # Lines that lean into each other look like one tall line.
            top, bottom = lines[0][0], lines[-1][1]
            for count in range(len(lines), min(_MOST_LINES, len(pens)) + 1):
                step = (bottom - top) / count
                even = [(round(top + step * index), round(top + step * (index + 1))) for index in range(count)]
                ratio, px = _guess(turned, even, sum(pens), tall)
                if (ratio, px) < guess:
                    guess = ratio, _guess(turned, even, sum(pens), touching)[1] if count > 1 else px
        guesses.append(guess)
    return round(min(guesses)[1]) if guesses else 0


def _px_in_columns(ink: Image.Image, text: str) -> int:
    """Letters written downwards all take the same room, so it is enough to know how many each column has."""
    letters = [len(column) for line in text.splitlines() if (column := "".join(line.split()))]
    box = ink.getbbox()
    if box is None or not letters:
        return 0
    width, height = box[2] - box[0], box[3] - box[1]
    if len(letters) == 1 and height < _HALF * letters[0] * width:
        return 0  # The text is known, but not where its columns end.
    turned = ink.transpose(Image.Transpose.TRANSPOSE)
    found = _lines(turned, joins=False)
    widest = max((right - left for left, right in found), default=0)
    columns = [(left, right) for left, right in found if (right - left) * 2 >= widest]
    by_longest, by_width = height / max(letters), _line_height(columns or [(0, turned.height)])
    if len(columns) < len(letters) and by_longest < _ADDS_UP * by_width:
        return round(by_longest)  # The columns are too close to be told apart.
    ends = [part for left, right in columns if (part := turned.crop((0, left, turned.width, right)).getbbox())]
    by_total = sum(part[2] - part[0] for part in ends) / sum(letters)
    return round(max(min(by_longest, by_total), by_width))


def is_one_column(strokes: Image.Image, text: str) -> bool:
    """Whether a text said to be written in several columns surely has only one."""
    ink = _solid(strokes)
    box = ink.getbbox()
    if box is None:
        return False
    found = _lines(ink.transpose(Image.Transpose.TRANSPOSE), joins=False)
    widest = max(right - left for left, right in found) if found else 0
    letters = len("".join(text.split()))
    return (
        sum((right - left) * 2 >= widest for left, right in found) == 1
        and box[3] - box[1] > _ONE_COLUMN * letters * widest
    )


def starts_even(strokes: Image.Image) -> bool:
    """Whether the lines begin at the same place but end at different ones, unlike lines around a middle."""
    ink = _solid(strokes)
    lines = _lines(ink)
    tallest = max((bottom - top for top, bottom in lines), default=0)
    boxes = [
        box
        for top, bottom in lines
        if (bottom - top) * 2 >= tallest and (box := ink.crop((0, top, ink.width, bottom)).getbbox())
    ]
    starts, ends = [box[0] for box in boxes], [box[2] for box in boxes]
    return len(boxes) > 1 and max(starts) - min(starts) < tallest / 4 and max(ends) - min(ends) > tallest


def _guess(ink: Image.Image, lines: list[tuple[int, int]], pens: float, tall: float) -> tuple[float, float]:
    """The font size, after how far its height and the length of the text disagree about it."""
    # A line of dots only, or of small readings, does not count.
    tallest = max(bottom - top for top, bottom in lines)
    lines = [(top, bottom) for top, bottom in lines if (bottom - top) * 2 >= tallest]
    boxes = [ink.crop((0, top, ink.width, bottom)).getbbox() for top, bottom in lines]
    by_length = max(1, sum(box[2] - box[0] for box in boxes if box)) / pens
    by_height = _line_height(lines) / tall
    ratio = max(by_length, by_height) / min(by_length, by_height)
    if by_length > by_height:
        # Letters are never wider than tall, unless there is only a stroke such as a dash.
        parts = sum(_parts(ink.crop((0, top, ink.width, bottom))) for top, bottom in lines)
        return ratio, by_length if ratio > _FLAT and parts <= max(1, pens) else by_height
    return ratio, by_height if ratio < _ADDS_UP else by_length


def _parts(line: Image.Image) -> int:
    row = line.convert("F").resize((line.width, 1), Image.Resampling.BOX)
    inked = [row.getpixel((x, 0)) > 0 for x in range(line.width)]
    return sum(now and not before for before, now in pairwise([False, *inked]))


def _line_height(lines: list[tuple[int, int]]) -> float:
    return max(1, median(bottom - top for top, bottom in lines))


def _lines(ink: Image.Image, joins: bool = True) -> list[tuple[int, int]]:
    """Rows with ink, where the narrow gaps inside one letter do not count."""
    share = ink.convert("F").resize((1, ink.height), Image.Resampling.BOX)
    amounts = [share.getpixel((0, y)) * ink.width / 255 for y in range(ink.height)]
    # A comma or a leaning tail may bridge the space between two lines.
    least = max(_LEAST_INK_PX, _BRIDGE * median([amount for amount in amounts if amount > _LEAST_INK_PX] or [0]))
    inked = [amount > least for amount in amounts]
    lines: list[tuple[int, int]] = []
    start = 0
    for y, (before, now) in enumerate(pairwise([False, *inked, False])):
        if now and not before:
            start = y
        elif before and not now:
            tallest = max(y - start, *(bottom - top for top, bottom in lines[-1:]), 0)
            if joins and lines and start - lines[-1][1] < _GAP_INSIDE_A_LETTER * tallest:
                start = lines.pop()[0]
            lines.append((start, y))
    return lines


def _widths(strokes: Image.Image) -> list[float]:
    """How thick each stroke is along the rows, counting its soft rims by how dark they are."""
    pixels, width = strokes.tobytes(), strokes.width
    found = []
    for start in range(0, len(pixels), width):
        total = strongest = 0
        for value in (*pixels[start : start + width], 0):
            if value > 50:
                total += value
                strongest = max(strongest, value)
            else:
                if strongest > 115:
                    found.append(total / 255)
                total = strongest = 0
    return found


def _typical(widths: list[float]) -> float:
    """Strokes that run along the rows are far longer than thick; the lower part is not disturbed by them."""
    return sorted(widths)[len(widths) * 35 // 100]


def _slant(ink: Image.Image) -> float:
    """Upright strokes line up in columns only once the slant is undone."""
    upright = _raggedness(ink, 0)
    best = max(_SLANTS, key=lambda slant: _raggedness(ink, slant))
    return best if _raggedness(ink, best) > _SLANTED_FROM * upright else 0.0


def _raggedness(ink: Image.Image, slant: float) -> float:
    straight = sheared(ink, -slant)
    columns = straight.convert("F").resize((straight.width, 1), Image.Resampling.BOX)
    values = [columns.getpixel((x, 0)) for x in range(straight.width)]
    return sum((one - other) ** 2 for one, other in pairwise(values))


def sheared(image: Image.Image, slant: float) -> Image.Image:
    """Leans to the right around the middle row; the picture gets wider so that nothing is cut off."""
    extra = image.height
    matrix = (1, slant, -extra / 2 - slant * image.height / 2, 0, 1, 0)
    size = (image.width + extra, image.height)
    return image.transform(size, Image.Transform.AFFINE, matrix, Image.Resampling.BICUBIC)


def _solid(strokes: Image.Image) -> Image.Image:
    return _above(strokes, 127)


def _above(image: Image.Image, least: int) -> Image.Image:
    return image.point(lambda value: 255 if value > least else 0)


@lru_cache(maxsize=8)
def _faces(patterns: tuple[str, ...], target: Language) -> tuple[Face, ...]:
    """Those of the first installed family made for the target's script."""
    wanted = "TC" if target is Language.CHINESE_TRADITIONAL else "SC"
    installed = [[path for path in sorted(glob(pattern))] for pattern in patterns]
    found = [[face for path in paths for face in _made_for(Path(path), wanted)] for paths in installed]
    return next((tuple(faces) for faces in found if faces), ())


def _made_for(path: Path, wanted: str) -> list[Face]:
    faces = []
    for index in range(MAX_FACES):
        try:
            family = ImageFont.truetype(str(path), 16, index=index).getname()[0] or ""
        except OSError:
            break
        regions = {_REGIONS[word] for word in re.split(r"[\s-]+", family) if word in _REGIONS}
        if wanted in regions and not family.startswith("."):
            faces.append(Face(path, index))
    return faces


@lru_cache(maxsize=64)
def _face_stem(face: Face) -> float:
    size = 100
    sheet = Image.new("L", (size * len(_FACE_SAMPLE), 2 * size))
    font = ImageFont.truetype(str(face.path), size, index=face.index)
    ImageDraw.Draw(sheet).text((0, size), _FACE_SAMPLE, font=font, fill=255, anchor="lm")
    return _typical(_widths(sheet)) / size
