from __future__ import annotations

import json
import logging
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Generic, TypeVar

from PIL import Image

from transoria.domain import Language
from transoria.workflows.comic.canvas import Box, area, overlap, union
from transoria.workflows.comic.stages import ComicStageError, DetectedText, Recognized, split_surroundings


logger = logging.getLogger(__name__)

START_TIMEOUT_SECONDS = 60
PICTURE_TIMEOUT_SECONDS = 120
LOG_TAIL_BYTES = 600
# Hand-drawn sounds score this low; what is no text at all is caught by its uncertain reading.
MIN_SCORE = 0.12
SAME_BOX_OVERLAP = 0.5
TRUSTED_SCORE = 0.4
TEXT_PADDING_PX = 6
# Letters drawn over the picture carry a white rim that the detector leaves out.
FREE_TEXT_PADDING_PX = 14
BALLOON_MARGIN = 0.12
_BALLOON, _TEXT_IN_BALLOON = 0, 1
_SPLIT_WORD = re.compile(r"(?<=[A-Za-z]{2})-\n(?=[A-Za-z]{2})")


class ComponentError(RuntimeError):
    """The image component itself is broken or missing, so the whole run stops."""


class ComponentWontStart(ComponentError):
    """Its files are damaged, or something on this computer blocks it."""


@dataclass(frozen=True)
class Component:
    command: tuple[str, ...]
    models: Path
    max_memory_mb: int = 3072


class LocalModel:
    """One model in one process; releasing it ends the process and frees all its memory."""

    def __init__(self, component: Component, task: str, model: str) -> None:
        self._component = component
        self._command = [*component.command, task, str(component.models / model)]
        self._process: subprocess.Popen[bytes] | None = None
        self._log: IO[bytes] | None = None
        self.peak_memory_mb = 0

    def ask(self, image: Image.Image, mask: Image.Image | None = None) -> object:
        process = self._started()
        assert process.stdin is not None
        picture = image.convert("RGB")
        header = json.dumps({"width": picture.width, "height": picture.height, "mask": mask is not None}).encode()
        marked = mask.tobytes() if mask else b""
        try:
            process.stdin.write(len(header).to_bytes(4, "big") + header + picture.tobytes() + marked)
            process.stdin.flush()
        except OSError as exc:
            raise self._stopped() from exc
        reply = self._receive(process, PICTURE_TIMEOUT_SECONDS)
        if "error" in reply:
            raise ComicStageError(str(reply["error"]))
        self.peak_memory_mb = max(self.peak_memory_mb, int(str(reply["memory_mb"])))
        if self.peak_memory_mb > self._component.max_memory_mb:
            self.release()
            raise ComponentError(f"The image component used {self.peak_memory_mb} MB, over its limit")
        return reply["picture"] if "picture" in reply else reply["result"]

    def release(self) -> None:
        process, self._process = self._process, None
        if process is not None:
            process.kill()
            process.communicate()
        log, self._log = self._log, None
        if log is not None:
            log.close()

    def _stopped(self) -> ComponentError:
        said = ""
        if self._log is not None:
            if self._process is not None:
                self._process.kill()
                self._process.wait()
            self._log.seek(0)
            said = self._log.read()[-LOG_TAIL_BYTES:].decode(errors="replace").strip()
        self.release()
        return ComponentError(f"The image component stopped unexpectedly. {said}".strip())

    def _started(self) -> subprocess.Popen[bytes]:
        if self._process is None:
            try:
                return self._start()
            except ComponentWontStart:
                logger.warning("The image component did not start; trying once more", exc_info=True)
            return self._start()
        return self._process

    def _start(self) -> subprocess.Popen[bytes]:
        self._log = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            self.release()
            raise ComponentWontStart(f"The image component cannot start: {exc}") from exc
        started = time.monotonic()
        try:
            self._receive(self._process, START_TIMEOUT_SECONDS)
        except ComponentError as exc:
            # The watchdog can fire one coarse Windows clock tick before the full time shows.
            if time.monotonic() - started >= START_TIMEOUT_SECONDS - 0.1:
                raise ComponentError("The image component took too long to start. Continue to try again.") from exc
            raise ComponentWontStart(str(exc)) from exc
        return self._process

    def _receive(self, process: subprocess.Popen[bytes], timeout: float) -> dict[str, object]:
        assert process.stdout is not None
        watchdog = threading.Timer(timeout, process.kill)
        watchdog.start()
        try:
            head = process.stdout.read(4)
            reply = json.loads(process.stdout.read(int.from_bytes(head, "big")) if len(head) == 4 else b"")
            if not (made := reply.get("picture")):
                return dict(reply)
            size = (made["width"], made["height"])
            pixels = process.stdout.read(size[0] * size[1] * len(made["mode"]))
            return {**reply, "picture": Image.frombytes(made["mode"], size, pixels)}
        except ValueError as exc:
            raise self._stopped() from exc
        finally:
            watchdog.cancel()


class LocalDetector(LocalModel):
    def __init__(self, component: Component) -> None:
        super().__init__(component, "detect", "detector/detector_int8.onnx")

    def detect(self, image: Image.Image) -> list[DetectedText]:
        answer = self.ask(image)
        assert isinstance(answer, list)
        found = sorted((item for item in answer if item["score"] >= MIN_SCORE), key=lambda item: -item["score"])
        return texts_from_boxes(
            [(item["label"], tuple(item["box"]), item["score"]) for item in found], image.size
        )


class LocalEnglishReader(LocalModel):
    def __init__(self, component: Component) -> None:
        super().__init__(component, "recognize", "ocr_en/inference.onnx")

    def recognize(self, image: Image.Image, language: Language) -> Recognized:
        if language is not Language.ENGLISH:
            raise ComponentError(f"No local reader for {language.value}")
        lines = self.ask(_without_surroundings(image))
        assert isinstance(lines, list)
        text = join_lines([str(line["text"]) for line in lines])
        if not text:
            return Recognized("", 0.0)
        words = [line for line in lines if any(char.isalnum() for char in str(line["text"]))]
        # Writing it does not know, such as Chinese, comes out as bare punctuation.
        confidence = min((float(line["confidence"]) for line in words), default=0.0)
        return Recognized(text, confidence)


_Model = TypeVar("_Model", bound=LocalModel)


class _SideBySide(Generic[_Model]):
    """The same model in several processes, each looking at another picture."""

    def __init__(self, models: Sequence[_Model]) -> None:
        self._models = tuple(models)
        # The one used last comes first, so a process that is not needed is never started.
        self._idle: queue.LifoQueue[_Model] = queue.LifoQueue()
        for model in self._models:
            self._idle.put(model)

    @contextmanager
    def _one(self) -> Iterator[_Model]:
        model = self._idle.get()
        try:
            yield model
        finally:
            self._idle.put(model)

    def release(self) -> None:
        for model in self._models:
            model.release()


class LocalDetectors(_SideBySide[LocalDetector]):
    def detect(self, image: Image.Image) -> list[DetectedText]:
        with self._one() as model:
            return model.detect(image)


class LocalEnglishReaders(_SideBySide[LocalEnglishReader]):
    def recognize(self, image: Image.Image, language: Language) -> Recognized:
        with self._one() as model:
            return model.recognize(image, language)


class NoLocalReader:
    """For languages without a local model: every text is left to the model that sees the picture."""

    def recognize(self, image: Image.Image, language: Language) -> Recognized:
        return Recognized("", 0.0)

    def release(self) -> None:
        return None


def texts_from_boxes(
    found: list[tuple[int, tuple[float, ...], float]], size: tuple[int, int]
) -> list[DetectedText]:
    """`found` comes surest first."""
    frame = (0, 0, *size)
    balloons = [_pixels(box) for label, box, _ in found if label == _BALLOON]
    kept: list[tuple[int, Box]] = []
    for label, raw, score in found:
        box = overlap(_pixels(raw), frame)
        if label == _BALLOON or box is None:
            continue
        same = [index for index, (_, other) in enumerate(kept) if _same(box, other)]
        if not same:
            kept.append((label, box))
        elif len(same) == 1 and score >= TRUSTED_SCORE and area(box) > area(kept[same[0]][1]):
            # The surer box may be just one line of this text.
            kept[same[0]] = (kept[same[0]][0], union(kept[same[0]][1], box))
    return [_text(label, box, balloons, frame) for label, box in kept]


def _text(label: int, box: Box, balloons: list[Box], frame: Box) -> DetectedText:
    padding = TEXT_PADDING_PX if label == _TEXT_IN_BALLOON else FREE_TEXT_PADDING_PX
    padded = overlap(_grow(box, padding), frame) or box
    around = [balloon for balloon in balloons if _covered(box, balloon) > 0.8]
    if label != _TEXT_IN_BALLOON:
        return DetectedText(padded, padded, "aside")
    return DetectedText(padded, _inside(min(around, key=area)) if around else padded, "dialogue")


def join_lines(lines: list[str]) -> str:
    return _SPLIT_WORD.sub("", "\n".join(lines)).replace("\n", " ").strip()


def _pixels(box: tuple[float, ...]) -> Box:
    left, top, right, bottom = (round(value) for value in box)
    return (left, top, right, bottom)


def _grow(box: Box, by: int) -> Box:
    return (box[0] - by, box[1] - by, box[2] + by, box[3] + by)


def _inside(balloon: Box) -> Box:
    """The part of a round balloon that a rectangle of text can use."""
    dx = round((balloon[2] - balloon[0]) * BALLOON_MARGIN)
    dy = round((balloon[3] - balloon[1]) * BALLOON_MARGIN)
    return (balloon[0] + dx, balloon[1] + dy, balloon[2] - dx, balloon[3] - dy)


def _without_surroundings(image: Image.Image) -> Image.Image:
    cleaned = split_surroundings(image)
    if cleaned is None:
        return image
    colour, outside = cleaned
    return Image.composite(Image.new("RGB", image.size, colour), image.convert("RGB"), outside)


def _same(box: Box, other: Box) -> bool:
    return max(_covered(box, other), _covered(other, box)) >= SAME_BOX_OVERLAP


def _covered(box: Box, by: Box) -> float:
    shared = overlap(box, by)
    return area(shared) / area(box) if shared else 0.0
