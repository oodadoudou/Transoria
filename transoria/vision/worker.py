"""Runs one local image model in its own process.

Started by path with the image component's Python, so it must not import the main program.
Request: length-prefixed JSON {width, height, mask}, then raw RGB bytes and, if `mask`, one byte for each pixel.
Reply: length-prefixed JSON; one with `picture` {width, height, mode} is followed by its raw bytes.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import BinaryIO

import numpy as np
import onnxruntime as ort
from PIL import Image


DETECTOR_SIDE = 640
LINE_HEIGHT = 48
MIN_LINE_WIDTH = 320
MAX_LINE_WIDTH = 3200
INK_CONTRAST = 60
SPARSE_ROW = 0.2
LINE_PADDING_PX = 4


def main() -> None:
    task, model = sys.argv[1], Path(sys.argv[2])
    source, reply = sys.stdin.buffer, sys.stdout.buffer
    sys.stdout = sys.stderr
    run = {"detect": Detector, "recognize": LineReader, "strokes": Strokes, "fill": Filler}[task](model)
    _send(reply, {"ready": True})
    while (request := _receive(source)) is not None:
        try:
            size = request["height"], request["width"]
            given = [_pixels(source, *size, 3), *([_pixels(source, *size, 1)] if request.get("mask") else [])]
            result = run(*given)
            if isinstance(result, np.ndarray):
                made = {"width": result.shape[1], "height": result.shape[0], "mode": "RGB" if result.ndim == 3 else "L"}
                _send(reply, {"picture": made, "memory_mb": _memory_mb()}, result.tobytes())
            else:
                _send(reply, {"result": result, "memory_mb": _memory_mb()})
        except Exception as exc:  # onnxruntime errors share no other base class
            _send(reply, {"error": f"{type(exc).__name__}: {exc}"})


class Detector:
    def __init__(self, model: Path) -> None:
        self._session = _session(model)

    def __call__(self, picture: np.ndarray) -> list[dict[str, object]]:
        height, width, _ = picture.shape
        small = Image.fromarray(picture).resize((DETECTOR_SIDE, DETECTOR_SIDE), Image.Resampling.BILINEAR)
        tensor = (np.asarray(small, np.float32) / 255).transpose(2, 0, 1)[None]
        labels, boxes, scores = self._session.run(
            ["labels", "boxes", "scores"],
            {"images": tensor, "orig_target_sizes": np.array([[width, height]], np.int64)},
        )
        return [
            {"label": int(label), "box": [float(value) for value in box], "score": float(score)}
            for label, box, score in zip(labels[0], boxes[0], scores[0], strict=True)
        ]


class LineReader:
    def __init__(self, model: Path) -> None:
        self._session = _session(model)
        self._input = self._session.get_inputs()[0].name
        self._characters = ["", *_characters(model.with_suffix(".yml")), " "]

    def __call__(self, picture: np.ndarray) -> list[dict[str, object]]:
        found = []
        for top, bottom in text_lines(picture):
            text, confidence = self._read(_padded(picture, top, bottom))
            if text:
                found.append({"text": text, "confidence": confidence})
        return found

    def _read(self, line: np.ndarray) -> tuple[str, float]:
        width = min(MAX_LINE_WIDTH, max(1, round(line.shape[1] * LINE_HEIGHT / line.shape[0])))
        resized = Image.fromarray(line).resize((width, LINE_HEIGHT), Image.Resampling.BILINEAR)
        values = (np.asarray(resized, np.float32)[:, :, ::-1] / 255 - 0.5) / 0.5
        tensor = np.zeros((1, 3, LINE_HEIGHT, max(width, MIN_LINE_WIDTH)), np.float32)
        tensor[0, :, :, :width] = values.transpose(2, 0, 1)
        (scores,) = self._session.run(None, {self._input: tensor})
        return decode(scores[0], self._characters)


class Strokes:
    """How surely each pixel belongs to the letters in the marked place. Sides are multiples of 32."""

    def __init__(self, model: Path) -> None:
        self._session = _session(model)

    def __call__(self, picture: np.ndarray, place: np.ndarray) -> np.ndarray:
        (found,) = self._session.run(None, {"input": np.concatenate([_tensor(picture), _tensor(place)], 1)})
        return _levels(found[0, 0])


class Filler:
    """Draws what the marked pixels cover, from what is around them. Sides are multiples of 64."""

    def __init__(self, model: Path) -> None:
        self._session = _session(model)

    def __call__(self, picture: np.ndarray, holes: np.ndarray) -> np.ndarray:
        (filled,) = self._session.run(None, {"image": _tensor(picture), "mask": _tensor(holes)})
        return _levels(filled[0].transpose(1, 2, 0))


def _tensor(pixels: np.ndarray) -> np.ndarray:
    return (np.asarray(pixels, np.float32) / 255).transpose(2, 0, 1)[None]


def _levels(values: np.ndarray) -> np.ndarray:
    return (values * 255).clip(0, 255).round().astype(np.uint8)


def decode(scores: np.ndarray, characters: list[str]) -> tuple[str, float]:
    best = scores.argmax(axis=1)
    kept = (best != 0) & np.concatenate(([True], best[1:] != best[:-1]))
    if not kept.any():
        return "", 0.0
    text = "".join(characters[index] for index in best[kept])
    return text.strip(), float(scores.max(axis=1)[kept].mean())


def text_lines(picture: np.ndarray) -> list[tuple[int, int]]:
    """Rows of ink against the background seen along the edge of the picture."""
    colours = picture.astype(np.int16)
    edge = np.concatenate((colours[0], colours[-1], colours[:, 0], colours[:, -1]))
    ink = (np.abs(colours - np.median(edge, axis=0)).max(axis=2) > INK_CONTRAST).sum(axis=1)
    rows = [part for top, bottom in _runs(ink > 0) for part in _split_touching(ink, top, bottom)]
    if not rows:
        return []
    tallest = max(bottom - top for top, bottom in rows)
    lines: list[tuple[int, int]] = []
    for top, bottom in rows:
        # Dots, hyphens and accents stand apart from their line.
        small = bottom - top < tallest * 0.5 or (lines and lines[-1][1] - lines[-1][0] < tallest * 0.5)
        if lines and small and bottom - lines[-1][0] <= tallest * 1.4:
            lines[-1] = (lines[-1][0], bottom)
        else:
            lines.append((top, bottom))
    return lines


def _split_touching(ink: np.ndarray, top: int, bottom: int) -> list[tuple[int, int]]:
    """Tails of one line reach into the next, and a balloon edge joins them all: cut where ink is thinnest."""
    part = ink[top:bottom]
    dense = _runs(part > np.percentile(part, 90) * SPARSE_ROW)
    tallest = max(end - start for start, end in dense)
    bodies = [(start, end) for start, end in dense if end - start >= tallest * 0.5]
    cuts = [end + int(part[end:start].argmin()) for (_, end), (start, _) in zip(bodies, bodies[1:])]
    return list(zip([top, *(top + cut for cut in cuts)], [*(top + cut for cut in cuts), bottom]))


def _runs(rows: np.ndarray) -> list[tuple[int, int]]:
    changes = np.flatnonzero(np.diff(np.concatenate(([False], rows, [False])).astype(np.int8)))
    return [(int(start), int(end)) for start, end in changes.reshape(-1, 2)]


def _padded(picture: np.ndarray, top: int, bottom: int) -> np.ndarray:
    return picture[max(0, top - LINE_PADDING_PX) : bottom + LINE_PADDING_PX]


def _characters(config: Path) -> list[str]:
    lines = config.read_text(encoding="utf-8").split("\n")
    start = next(index for index, line in enumerate(lines) if line.strip() == "character_dict:") + 1
    characters = []
    for line in lines[start:]:
        if not line.startswith("  - "):
            break
        value = line[4:]
        if len(value) > 1 and value[0] == value[-1] == "'":
            value = value[1:-1].replace("''", "'")
        elif len(value) > 1 and value[0] == value[-1] == '"':
            value = json.loads(value)
        characters.append(value)
    return characters


def _session(model: Path) -> ort.InferenceSession:
    options = ort.SessionOptions()
    options.intra_op_num_threads = 4
    options.enable_cpu_mem_arena = False
    return ort.InferenceSession(str(model), options, providers=["CPUExecutionProvider"])


def _memory_mb() -> int:
    if sys.platform == "win32":
        return 0
    import resource

    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak // (2**20 if sys.platform == "darwin" else 2**10)


def _pixels(source: BinaryIO, height: int, width: int, channels: int) -> np.ndarray:
    return np.frombuffer(source.read(height * width * channels), np.uint8).reshape(height, width, channels)


def _receive(source: BinaryIO) -> dict[str, int] | None:
    head = source.read(4)
    return json.loads(source.read(int.from_bytes(head, "big"))) if len(head) == 4 else None


def _send(reply: BinaryIO, message: dict[str, object], pixels: bytes = b"") -> None:
    data = json.dumps(message).encode()
    reply.write(len(data).to_bytes(4, "big") + data + pixels)
    reply.flush()


if __name__ == "__main__":
    main()
