from __future__ import annotations

import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import TYPE_CHECKING

from PIL import Image, ImageOps
from pypdf.generic import (
    ArrayObject,
    ContentStream,
    DictionaryObject,
    NameObject,
    NumberObject,
    StreamObject,
)

if TYPE_CHECKING:
    from pypdf import PageObject


# How much of a page may stay as it is without a word.
MAX_LEFT_OUT = 0.1
# Longer contents are not read just to learn that a page is blank.
MAX_BLANK_BYTES = 10_000
MAX_FORM_DEPTH = 8
# Forms that draw each other can multiply without end in a file of a few kilobytes.
MAX_FORMS = 2000
# Pictures that lie on each other are one picture to the eye, and none of them shows it alone.
MAX_COVERED = 0.2
WHOLE_PAGE = 0.8
JPEG_QUALITY = 95
_IDENTITY = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
_INVISIBLE_TEXT = {3, 7}
_SHOW_TEXT = {b"Tj", b"TJ", b"'", b'"'}
_PAINT = {b"f", b"F", b"f*", b"S", b"s", b"B", b"B*", b"b", b"b*", b"sh", b"INLINE IMAGE"}
_STREAM_KEYS = ("/Filter", "/DecodeParms", "/F", "/FFilter", "/FDecodeParms", "/DL", "/Length")
_GRAY, _RGB = "L", "RGB"
# (where the stored right side points, where the stored bottom points) on the shown page -> EXIF orientation
_ORIENTATIONS = {
    ((1, 0), (0, 1)): 1,
    ((-1, 0), (0, 1)): 2,
    ((-1, 0), (0, -1)): 3,
    ((1, 0), (0, -1)): 4,
    ((0, 1), (1, 0)): 5,
    ((0, 1), (-1, 0)): 6,
    ((0, -1), (-1, 0)): 7,
    ((0, -1), (1, 0)): 8,
}

Matrix = tuple[float, float, float, float, float, float]
Frame = tuple[float, float, float, float]


class UnusablePicture(ValueError):
    pass


class _TooManyForms(ValueError):
    pass


@dataclass(frozen=True, eq=False)
class PlacedPicture:
    stream: StreamObject
    frame: Frame
    orientation: int
    is_straight: bool

    @property
    def key(self) -> int:
        reference = getattr(self.stream, "indirect_reference", None)
        return reference.idnum if reference is not None else id(self.stream)

    @property
    def shown_size(self) -> tuple[int, int]:
        size = int(self.stream["/Width"]), int(self.stream["/Height"])
        return (size[1], size[0]) if self.orientation >= 5 else size


@dataclass(frozen=True)
class PageContent:
    pictures: tuple[PlacedPicture, ...]
    has_other_content: bool
    area: float


@dataclass
class _Seen:
    pictures: list[PlacedPicture]
    view: Frame
    inline_area: float = 0.0
    has_text: bool = False
    has_drawing: bool = False
    forms: int = 0


def read_page_content(page: PageObject) -> PageContent:
    """The pictures in the order they are drawn, and whether visible text or drawings lie beside them."""
    start = _turned(_IDENTITY, int(page.rotation) % 360)
    seen = _Seen([], _view(page, start))
    page_area = area(seen.view) or 1.0
    contents = page.get_contents()
    # Reading every stroke of a drawing takes long, and without pictures nothing depends on it.
    if contents is not None and not _leads_to_picture(page.get("/Resources"), set()):
        if len(contents.get_data()) > MAX_BLANK_BYTES:
            return PageContent((), True, page_area)
    try:
        if contents is not None:
            _walk(contents, page.get("/Resources"), start, seen, 0, frozenset())
    except _TooManyForms:
        return PageContent((), True, page_area)
    is_drawn = seen.has_drawing and not seen.pictures
    has_other = seen.has_text or is_drawn or seen.inline_area > MAX_LEFT_OUT * page_area
    return PageContent(tuple(seen.pictures), has_other, page_area)


def _view(page: PageObject, start: Matrix) -> Frame:
    """The part of the page a reader sees, measured like the frames of the pictures."""
    boxes = []
    for box in (page.mediabox, page.cropbox):
        size = float(box.width), float(box.height)
        boxes.append(_frame(_times((size[0], 0.0, 0.0, size[1], float(box.left), float(box.bottom)), start)))
    shared = _shared(*boxes)
    return shared if area(shared) else boxes[0]


def _frame(matrix: Matrix) -> Frame:
    a, b, c, d, e, f = matrix
    # The page counts upwards, a picture downwards.
    corners = [(e + x, -(f + y)) for x, y in ((0, 0), (a, b), (c, d), (a + c, b + d))]
    xs, ys = [x for x, _ in corners], [y for _, y in corners]
    return min(xs), min(ys), max(xs), max(ys)


def _shared(a: Frame, b: Frame) -> Frame:
    return max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])


def _leads_to_picture(resources: object, seen: set[int]) -> bool:
    resources = _value(resources)
    objects = _value(resources.get("/XObject")) if isinstance(resources, DictionaryObject) else None
    for item in (_value(item) for item in (objects or {}).values()):
        if not isinstance(item, StreamObject) or id(item) in seen:
            continue
        seen.add(id(item))
        if item.get("/Subtype") == "/Image" or _leads_to_picture(item.get("/Resources"), seen):
            return True
    return False


def _turned(matrix: Matrix, turn: int) -> Matrix:
    for _ in range(turn // 90):
        matrix = _times(matrix, (0.0, -1.0, 1.0, 0.0, 0.0, 0.0))
    return matrix


def _times(first: Matrix, then: Matrix) -> Matrix:
    a, b, c, d, e, f = first
    g, h, i, j, k, m = then
    return (a * g + b * i, a * h + b * j, c * g + d * i, c * h + d * j, e * g + f * i + k, e * h + f * j + m)


def _walk(
    contents: StreamObject, resources: object, start: Matrix, seen: _Seen, depth: int, inside: frozenset[int]
) -> None:
    resources = resources.get_object() if resources is not None else DictionaryObject()
    objects = resources.get("/XObject")
    objects = objects.get_object() if objects is not None else DictionaryObject()
    state: tuple[Matrix, int] = (start, 0)
    saved: list[tuple[Matrix, int]] = []
    for operands, operator in ContentStream(contents, None).operations:
        matrix, text_mode = state
        if operator == b"q":
            saved.append(state)
        elif operator == b"Q":
            state = saved.pop() if saved else state
        elif operator == b"cm":
            state = (_times(tuple(float(value) for value in operands), matrix), text_mode)
        elif operator == b"Tr":
            state = (matrix, int(operands[0]))
        elif operator in _SHOW_TEXT:
            seen.has_text = seen.has_text or text_mode not in _INVISIBLE_TEXT
        elif operator in _PAINT:
            seen.has_drawing = True
            if operator == b"INLINE IMAGE":
                seen.inline_area += area(_shared(_frame(matrix), seen.view))
        elif operator == b"Do" and operands[0] in objects:
            _draw(objects[operands[0]].get_object(), resources, matrix, seen, depth, inside)


def _draw(
    drawn: StreamObject, resources: DictionaryObject, matrix: Matrix, seen: _Seen, depth: int, inside: frozenset[int]
) -> None:
    if drawn.get("/Subtype") == "/Image":
        placed = _placed(drawn, matrix)
        shown = area(_shared(placed.frame, seen.view))
        if not shown:
            return
        seen.pictures.append(placed)
        # Recognised text is often laid under the scan it was read from.
        if shown >= WHOLE_PAGE * area(seen.view):
            seen.has_text, seen.inline_area = False, 0.0
    elif drawn.get("/Subtype") == "/Form" and depth < MAX_FORM_DEPTH and id(drawn) not in inside:
        seen.forms += 1
        if seen.forms > MAX_FORMS:
            raise _TooManyForms
        own = tuple(float(value) for value in drawn.get("/Matrix", _IDENTITY))
        _walk(drawn, drawn.get("/Resources", resources), _times(own, matrix), seen, depth + 1, inside | {id(drawn)})


def _placed(stream: StreamObject, matrix: Matrix) -> PlacedPicture:
    a, b, c, d = matrix[:4]
    if min(int(stream.get("/Width", 0)), int(stream.get("/Height", 0))) < 1:
        raise ValueError("a picture without a size")
    right, down = (a, -b), (-c, d)
    main = tuple(_main_direction(vector) for vector in (right, down))
    slant = max(min(abs(x), abs(y)) / (max(abs(x), abs(y)) or 1.0) for x, y in (right, down))
    return PlacedPicture(
        stream=stream,
        frame=_frame(matrix),
        orientation=_ORIENTATIONS.get(main, 1),
        is_straight=slant < 0.001 and main in _ORIENTATIONS,
    )


def _main_direction(vector: tuple[float, float]) -> tuple[int, int]:
    x, y = vector
    return (1 if x > 0 else -1, 0) if abs(x) >= abs(y) else (0, 1 if y > 0 else -1)


def area(frame: Frame) -> float:
    return max(0.0, frame[2] - frame[0]) * max(0.0, frame[3] - frame[1])


def separate(pictures: tuple[PlacedPicture, ...]) -> tuple[PlacedPicture, ...]:
    """Pictures that no other one covers or lies under."""
    hidden: set[int] = set()
    for one, other in _close_pairs(pictures, 0.0):
        a, b = pictures[one].frame, pictures[other].frame
        shared = area(_shared(a, b))
        hidden |= {index for index, own in ((one, a), (other, b)) if shared > MAX_COVERED * area(own)}
    return tuple(picture for index, picture in enumerate(pictures) if index not in hidden)


def _close_pairs(pictures: Sequence[PlacedPicture], margin: float) -> Iterator[tuple[int, int]]:
    """Sweeps down the page, so a page of a thousand strips does not compare each with all."""
    order = sorted(range(len(pictures)), key=lambda index: pictures[index].frame[1])
    for place, one in enumerate(order):
        a = pictures[one].frame
        for other in order[place + 1 :]:
            b = pictures[other].frame
            if b[1] > a[3] + margin:
                break
            if b[0] <= a[2] + margin and a[0] <= b[2] + margin:
                yield one, other


# Reading and writing one picture


def read_picture(stream: StreamObject) -> tuple[bytes, Image.Image]:
    """The JPEG file inside the PDF, or b"" when it is stored another way; and the picture as it is stored."""
    if stream.get("/ImageMask") or stream.get("/SMaskInData") or _value(stream.get("/Mask")):
        raise UnusablePicture("masked picture")
    mask = _value(stream.get("/SMask"))
    # What lies behind a see-through part is not known here, and letters drawn on it would not show.
    if isinstance(mask, StreamObject) and read_picture(mask)[1].getextrema() != (255, 255):
        raise UnusablePicture("see-through picture")
    kind = _last_filter(stream)
    if kind == "/JBIG2Decode":
        raise UnusablePicture(kind)
    size = int(stream["/Width"]), int(stream["/Height"])
    data = stream.get_data()
    if kind in ("/DCTDecode", "/JPXDecode"):
        picture = _open(data)
        if kind == "/DCTDecode" and picture.mode != _mode(stream.get("/ColorSpace")):
            raise UnusablePicture(f"{picture.mode} JPEG")
        # A JPEG 2000 file may leave the colours to itself.
        if picture.mode not in (_GRAY, _RGB) or picture.size != size or not _is_plain(stream):
            raise UnusablePicture(f"{picture.mode} picture")
        return (data if kind == "/DCTDecode" else b""), picture
    if kind == "/CCITTFaxDecode":
        picture = _open(data).convert("1")
        if picture.size != size:
            raise UnusablePicture("size differs")
        data = picture.tobytes()
    return b"", _samples(stream, data, size)


def write_picture(stream: StreamObject, picture: Image.Image) -> None:
    """Puts the picture in place of the stored one, in the same kind of colours."""
    kind, bits = _last_filter(stream), int(stream.get("/BitsPerComponent", 8))
    space = _value(stream.get("/ColorSpace"))
    if kind in ("/DCTDecode", "/JPXDecode"):
        encoded = BytesIO()
        picture.save(encoded, "JPEG", quality=JPEG_QUALITY, subsampling=0)
        return write_jpeg(stream, encoded.getvalue(), picture.mode)
    if _is_indexed(space):
        if picture.mode != _mode(space[1]):
            picture = picture.convert(_mode(space[1]))
        stream[NameObject("/ColorSpace")] = space[1]
        bits = 8
    elif bits == 1:
        picture = picture.point(lambda value: 255 if value >= 128 else 0).convert("1", dither=Image.Dither.NONE)
    else:
        bits = 8
    stream.pop("/Decode", None)
    stream[NameObject("/BitsPerComponent")] = NumberObject(bits)
    _replace_data(stream, zlib.compress(picture.tobytes()), "/FlateDecode")


def write_jpeg(stream: StreamObject, data: bytes, mode: str) -> None:
    if "/ColorSpace" not in stream:
        stream[NameObject("/ColorSpace")] = NameObject("/DeviceGray" if mode == _GRAY else "/DeviceRGB")
    stream[NameObject("/BitsPerComponent")] = NumberObject(8)
    _replace_data(stream, data, "/DCTDecode")


def _replace_data(stream: StreamObject, data: bytes, kind: str) -> None:
    for key in _STREAM_KEYS:
        stream.pop(key, None)
    stream[NameObject("/Filter")] = NameObject(kind)
    stream._data = data
    if hasattr(stream, "decoded_self"):
        stream.decoded_self = None


def _open(data: bytes) -> Image.Image:
    with Image.open(BytesIO(data)) as picture:
        picture.load()
        return picture.copy()


def _samples(stream: StreamObject, data: bytes, size: tuple[int, int]) -> Image.Image:
    bits = int(stream.get("/BitsPerComponent", 8))
    space = _value(stream.get("/ColorSpace"))
    is_indexed = _is_indexed(space)
    mode = _GRAY if is_indexed else _mode(space)
    if bits not in (1, 2, 4, 8) or (mode == _RGB and bits != 8):
        raise UnusablePicture(f"{bits} bits")
    decode = _value(stream.get("/Decode"))
    limits = [float(value) for value in decode] if decode is not None else None
    is_inverted = mode == _GRAY and not is_indexed and limits == [1.0, 0.0]
    if not is_inverted and not _is_plain(stream):
        raise UnusablePicture("unusual colours")
    try:
        if bits == 1:
            picture = Image.frombytes("1", size, data).convert(_GRAY)
        else:
            picture = Image.frombytes(mode, size, data, "raw", mode if bits == 8 else f"{mode};{bits}")
    except ValueError as exc:
        raise UnusablePicture("cut short") from exc
    if is_indexed:
        # Unpacked grey steps back to the numbers they stand for.
        step = 255 // (2**bits - 1)
        return _with_palette(picture.point(lambda value: value // step), space)
    return ImageOps.invert(picture) if is_inverted else picture


def _with_palette(numbers: Image.Image, space: ArrayObject) -> Image.Image:
    mode = _mode(space[1])
    table = _value(space[3])
    raw = table.get_data() if isinstance(table, StreamObject) else _bytes(table)
    bands = len(mode)
    entries = [raw[start : start + bands] for start in range(0, len(raw) - bands + 1, bands)]
    entries = (entries + [b"\0" * bands] * 256)[:256]
    channels = [numbers.point([entry[band] for entry in entries]) for band in range(bands)]
    return Image.merge(mode, channels) if bands > 1 else channels[0]


def _bytes(text: object) -> bytes:
    return bytes(getattr(text, "original_bytes", text))


def _value(item: object) -> object:
    return item.get_object() if hasattr(item, "get_object") else item


def _last_filter(stream: StreamObject) -> str:
    filters = _value(stream.get("/Filter"))
    names = list(filters) if isinstance(filters, ArrayObject) else [filters] if filters else []
    return str(_value(names[-1])) if names else ""


def _is_indexed(space: object) -> bool:
    return isinstance(space, ArrayObject) and len(space) == 4 and _value(space[0]) in ("/Indexed", "/I")


def _mode(space: object) -> str:
    space = _value(space)
    name = _value(space[0]) if isinstance(space, ArrayObject) and space else space
    if name == "/ICCBased":
        name = {1: "/DeviceGray", 3: "/DeviceRGB"}.get(int(_value(space[1]).get("/N", 0)))
    if name in ("/DeviceGray", "/CalGray", "/G"):
        return _GRAY
    if name in ("/DeviceRGB", "/CalRGB", "/RGB"):
        return _RGB
    raise UnusablePicture(f"colours {name}")


def _is_plain(stream: StreamObject) -> bool:
    decode = _value(stream.get("/Decode"))
    if decode is None:
        return True
    limits = [float(value) for value in decode]
    top = float(2 ** int(stream.get("/BitsPerComponent", 8)) - 1) if _is_indexed(_value(stream.get("/ColorSpace"))) else 1
    return limits == [0.0, top] * (len(limits) // 2)


# Pages cut into pieces


@dataclass(frozen=True)
class Piece:
    picture: PlacedPicture
    x: int
    y: int


@dataclass(frozen=True)
class Group:
    pieces: tuple[Piece, ...]
    width: int
    height: int


def join_pieces(pictures: Sequence[PlacedPicture], max_pixels: int) -> Iterator[Group]:
    """Pictures that touch and share a scale are one page cut into pieces."""
    head = list(range(len(pictures)))

    def find(index: int) -> int:
        while head[index] != index:
            head[index] = head[head[index]]
            index = head[index]
        return index

    margin = max((2 * max(_scale(picture)) for picture in pictures), default=0.0)
    for one, other in _close_pairs(pictures, margin):
        first, second = find(one), find(other)
        if first != second and _are_joined(pictures[one], pictures[other]):
            head[second] = first
    families: dict[int, list[PlacedPicture]] = {}
    for index, picture in enumerate(pictures):
        families.setdefault(find(index), []).append(picture)
    for members in families.values():
        group = _laid_out(members) if len(members) > 1 else None
        if group and group.width * group.height <= max_pixels:
            yield group
        else:
            yield from (_alone(member) for member in members)


def _alone(picture: PlacedPicture) -> Group:
    return Group((Piece(picture, 0, 0),), *picture.shown_size)


def _scale(picture: PlacedPicture) -> tuple[float, float]:
    """Page units per pixel."""
    x0, y0, x1, y1 = picture.frame
    width, height = picture.shown_size
    return (x1 - x0) / width, (y1 - y0) / height


def _are_joined(one: PlacedPicture, other: PlacedPicture) -> bool:
    scales = _scale(one), _scale(other)
    if not (one.is_straight and other.is_straight) or min(*scales[0], *scales[1]) <= 0:
        return False
    if any(abs(a - b) > 0.02 * b for a, b in zip(*scales, strict=True)):
        return False
    a, b = one.frame, other.frame
    for along, across in ((0, 1), (1, 0)):
        gap = max(a[along], b[along]) - min(a[along + 2], b[along + 2])
        shared = min(a[across + 2], b[across + 2]) - max(a[across], b[across])
        shorter = min(a[across + 2] - a[across], b[across + 2] - b[across])
        if abs(gap) <= 2 * scales[0][along] and shared >= 0.8 * shorter:
            return True
    return False


def _laid_out(members: list[PlacedPicture]) -> Group | None:
    if len({member.key for member in members}) < len(members):
        return None
    starts = [_starts(members, axis) for axis in (0, 1)]
    pieces = tuple(Piece(member, x, y) for member, x, y in zip(members, *starts, strict=True))
    width = max(piece.x + piece.picture.shown_size[0] for piece in pieces)
    height = max(piece.y + piece.picture.shown_size[1] for piece in pieces)
    return Group(pieces, width, height)


def _starts(members: list[PlacedPicture], axis: int) -> list[int]:
    """Pixel positions; rounding must not open a gap between two pieces that touch."""
    origin = min(member.frame[axis] for member in members)
    found: dict[int, int] = {}
    ends = {0}
    for index in sorted(range(len(members)), key=lambda place: members[place].frame[axis]):
        exact = (members[index].frame[axis] - origin) / _scale(members[index])[axis]
        nearest = min(ends, key=lambda end: abs(end - exact))
        found[index] = nearest if abs(nearest - exact) <= 2 else round(exact)
        ends.add(found[index] + members[index].shown_size[axis])
    return [found[index] for index in range(len(members))]

