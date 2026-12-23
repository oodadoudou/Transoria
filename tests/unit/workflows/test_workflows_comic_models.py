from __future__ import annotations

import asyncio
import base64
import io
import json
import sys
import textwrap
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import httpx
import pytest
from PIL import Image, ImageDraw

from transoria.domain import Language
from transoria.llm.client import (
    ChatRequest,
    ChatResponse,
    LlmFilteredResponseError,
    LlmRequestError,
    LlmTruncatedResponseError,
)
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.llm.retry import retry_async
from transoria.llm.usage import TokenUsage
from transoria.workflows.comic import llm_translator, local_models
from transoria.workflows.comic.ark_painter import ArkPainter, PaintingError
from transoria.workflows.comic.llm_picture_reader import LlmPictureReader
from transoria.workflows.comic.llm_translator import LlmComicTranslator, read_answers
from transoria.workflows.comic.local_models import (
    Component,
    ComponentError,
    ComponentWontStart,
    LocalDetector,
    LocalDetectors,
    LocalEnglishReader,
    NoLocalReader,
    texts_from_boxes,
)
from transoria.workflows.comic.stages import (
    ComicStageError,
    DetectedText,
    FlatFillEraser,
    PainterBusy,
    PainterUnavailable,
    PictureNotAccepted,
    PictureUnwelcome,
    Recognized,
    TranslationStopped,
    TextLine,
)


PICTURE = Image.new("RGB", (30, 20), (1, 2, 3))
LINES = (TextLine("1", "dialogue", "HELLO"), TextLine("2", "sfx", "BANG"))
MODEL = ModelConfig("m", "m", ProviderFormat.OPENAI, "https://model.test/v1", "m", ("key",))

FAKE_WORKER = """
import json, sys, time
source, reply = sys.stdin.buffer, sys.stdout.buffer
def send(message):
    data = json.dumps(message).encode()
    reply.write(len(data).to_bytes(4, "big") + data); reply.flush()
send({"ready": True})
while len(head := source.read(4)) == 4:
    size = json.loads(source.read(int.from_bytes(head, "big")))
    pixels = source.read(size["width"] * size["height"] * 3)
"""


@pytest.fixture
def component(tmp_path: Path) -> Callable[[str], Component]:
    def build(answer: str) -> Component:
        worker = tmp_path / "worker.py"
        worker.write_text(FAKE_WORKER + textwrap.indent(answer, "    "), encoding="utf-8")
        return Component((sys.executable, "-I", str(worker)), tmp_path, max_memory_mb=500)

    return build


def test_detector_receives_the_picture_and_its_process_ends_on_release(component: Callable[[str], Component]) -> None:
    detector = LocalDetector(
        component(
            "assert pixels == bytes((1, 2, 3)) * 600\n"
            'send({"result": [{"label": 1, "box": [10, 8, 20, 12], "score": 0.9},'
            ' {"label": 1, "box": [0, 0, 5, 5], "score": 0.1}], "memory_mb": 7})'
        )
    )
    assert detector.detect(PICTURE) == detector.detect(PICTURE) == [DetectedText((4, 2, 26, 18), (4, 2, 26, 18))]
    process = detector._process
    assert process is not None and process.poll() is None

    detector.release()
    assert process.poll() is not None
    detector.release()


def test_pictures_are_looked_at_side_by_side_by_as_many_processes_as_needed(
    component: Callable[[str], Component],
) -> None:
    made = component('import time; time.sleep(0.3)\nsend({"result": [], "memory_mb": 1})')
    detectors = LocalDetectors([LocalDetector(made), LocalDetector(made)])
    processes = lambda: [model._process for model in detectors._models]  # noqa: E731
    assert detectors.detect(PICTURE) == detectors.detect(PICTURE) == []
    assert sum(process is not None for process in processes()) == 1

    with ThreadPoolExecutor(4) as people:
        assert list(people.map(detectors.detect, [PICTURE] * 4)) == [[]] * 4
    started = [process for process in processes() if process is not None]
    assert len(started) == 2
    detectors.release()
    assert all(process.poll() is not None for process in started)


def test_trouble_with_one_picture_keeps_the_process(component: Callable[[str], Component]) -> None:
    detector = LocalDetector(component('send({"error": "bad picture"})'))
    with pytest.raises(ComicStageError, match="bad picture"):
        detector.detect(PICTURE)
    assert detector._process is not None
    detector.release()


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("sys.exit(1)", "stopped unexpectedly"),
        ('raise ImportError("no numpy")', "(?s)stopped unexpectedly.*no numpy"),
        ('reply.write(b"\\x00\\x00\\x00\\x09half"); reply.flush(); sys.exit()', "stopped unexpectedly"),
        ("time.sleep(60)", "stopped unexpectedly"),
        ('send({"result": [], "memory_mb": 501})', "501 MB, over its limit"),
    ],
)
def test_broken_component_stops_the_run_and_leaves_no_process(
    component: Callable[[str], Component], monkeypatch: pytest.MonkeyPatch, answer: str, message: str
) -> None:
    monkeypatch.setattr(local_models, "PICTURE_TIMEOUT_SECONDS", 1)
    detector = LocalDetector(component(answer))
    with pytest.raises(ComponentError, match=message):
        detector.detect(PICTURE)
    assert detector._process is None


def _starting(tmp_path: Path, start: str) -> LocalDetector:
    worker = tmp_path / "worker.py"
    ready = 'send({"ready": True})\n'
    answer = '    send({"result": [], "memory_mb": 1})'
    worker.write_text(FAKE_WORKER.replace(ready, start + ready) + answer, encoding="utf-8")
    return LocalDetector(Component((sys.executable, "-I", str(worker)), tmp_path))


def test_one_failed_start_does_not_condemn_the_component(tmp_path: Path) -> None:
    mark = tmp_path / "tried"
    start = f"import pathlib\nmark = pathlib.Path({str(mark)!r})\nif not mark.exists(): mark.touch(); sys.exit(1)\n"
    detector = _starting(tmp_path, start)
    assert detector.detect(PICTURE) == []
    detector.release()


def test_a_component_that_never_starts_is_told_from_a_slow_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ComponentWontStart):
        _starting(tmp_path, "sys.exit(1)\n").detect(PICTURE)
    monkeypatch.setattr(local_models, "START_TIMEOUT_SECONDS", 0.5)
    with pytest.raises(ComponentError, match="too long") as slow:
        _starting(tmp_path, "time.sleep(30)\n").detect(PICTURE)
    assert not isinstance(slow.value, ComponentWontStart)


def test_missing_component_is_reported(tmp_path: Path) -> None:
    with pytest.raises(ComponentError, match="cannot start"):
        LocalDetector(Component((str(tmp_path / "python"),), tmp_path)).detect(PICTURE)


def test_reader_keeps_lines_and_reports_its_least_certain_one(component: Callable[[str], Component]) -> None:
    reader = LocalEnglishReader(
        component(
            'send({"result": [{"text": "YOU PICK,", "confidence": 0.99},'
            ' {"text": "HYUNG...", "confidence": 0.7}],'
            ' "memory_mb": 1})'
        )
    )
    assert reader.recognize(PICTURE, Language.ENGLISH) == Recognized("YOU PICK,\nHYUNG...", 0.7)
    dots = LocalEnglishReader(
        component(
            'send({"result": [{"text": "...", "confidence": 0.2},'
            ' {"text": "NO", "confidence": 0.9}], "memory_mb": 1})'
        )
    )
    assert dots.recognize(PICTURE, Language.ENGLISH) == Recognized("...\nNO", 0.9)
    dots.release()
    signs = LocalEnglishReader(component('send({"result": [{"text": "~!", "confidence": 0.99}], "memory_mb": 1})'))
    assert signs.recognize(PICTURE, Language.ENGLISH) == Recognized("~!", 0.0)
    signs.release()
    empty = LocalEnglishReader(component('send({"result": [], "memory_mb": 1})'))
    assert empty.recognize(PICTURE, Language.ENGLISH) == Recognized("", 0.0)
    empty.release()
    with pytest.raises(ComponentError, match="No local reader"):
        reader.recognize(PICTURE, Language.KOREAN)
    reader.release()


def test_text_takes_the_room_of_the_smallest_balloon_around_it() -> None:
    found = [
        (0, (0.0, 0.0, 400.0, 400.0), 0.9),
        (0, (100.0, 100.0, 300.0, 200.0), 0.9),
        (1, (150.2, 130.4, 250.0, 170.0), 0.9),
        (2, (390.0, 380.0, 420.0, 399.0), 0.9),
        (1, (500.0, 500.0, 600.0, 600.0), 0.9),
    ]
    assert texts_from_boxes(found, (400, 400)) == [
        DetectedText((144, 124, 256, 176), (124, 112, 276, 188), "dialogue"),
        DetectedText((376, 366, 400, 400), (376, 366, 400, 400), "aside"),
    ]


class FakeClient:
    def __init__(self, *answers: str | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[ChatRequest] = []

    async def chat(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return ChatResponse(answer, TokenUsage())


def _translate(
    client: FakeClient, before: tuple[TextLine, ...] = (), target: Language = Language.CHINESE_SIMPLIFIED
) -> dict[str, str]:
    translator = LlmComicTranslator(client, MODEL)  # type: ignore[arg-type]
    return asyncio.run(translator.translate(LINES, before, Language.ENGLISH, target))


def test_translation_is_asked_once_with_context_and_languages() -> None:
    client = FakeClient('{"1": "你好"}\n{"2": "砰"}')
    assert _translate(client, (TextLine("", "dialogue", "HYUNG", "哥"),)) == {"1": "你好", "2": "砰"}

    (request,) = client.requests
    assert '{"text": "HYUNG", "translation": "哥"}' in request.user_prompt
    assert '{"id": "2", "kind": "sfx", "text": "BANG"}' in request.user_prompt
    assert "English" in request.system_prompt and "{" + "source}" not in request.system_prompt


def test_only_missing_lines_are_asked_again() -> None:
    client = FakeClient('{"1": "你好"}', '{"2": "砰"}')
    assert _translate(client) == {"1": "你好", "2": "砰"}
    assert "HELLO" not in client.requests[1].user_prompt


def test_lines_before_a_cut_off_are_kept() -> None:
    cut = LlmTruncatedResponseError('{"1": "你好"}\n{"2": "半句', TokenUsage(), finish_reason="length", model_id="m")
    assert _translate(FakeClient(cut, '{"2": "砰"}')) == {"1": "你好", "2": "砰"}


def test_shifted_answer_is_thrown_away_and_asked_again() -> None:
    client = FakeClient('["你好", "砰"]', '{"1": "你好"}\n{"2": "砰"}')
    assert _translate(client) == {"1": "你好", "2": "砰"}


def test_answer_without_lines_fails_the_batch_only() -> None:
    with pytest.raises(ComicStageError):
        _translate(FakeClient(*["Sorry."] * 6))


def test_a_batch_the_model_cannot_number_is_asked_for_in_halves() -> None:
    client = FakeClient('{"3": "?"}', '{"3": "?"}', '{"1": "你好"}', "Sorry.", '{"2": "砰"}')
    assert _translate(client) == {"1": "你好", "2": "砰"}
    assert "HELLO" in client.requests[2].user_prompt and "HELLO" not in client.requests[4].user_prompt


@pytest.mark.parametrize(
    "answers",
    [
        ("Sorry.", "Sorry.", '{"1": "你好"}'),
        ('{"1": "你好"}',),
        (LlmRequestError("HTTP 400: 1301", code="llm.content_filter"), '{"1": "你好"}'),
    ],
)
def test_what_was_answered_is_kept_when_the_rest_fails(answers: tuple[str | Exception, ...]) -> None:
    client = FakeClient(*answers, LlmRequestError("HTTP 401", code="llm.all_keys_failed"))
    with pytest.raises(TranslationStopped) as stopped:
        _translate(client)
    assert stopped.value.answers == {"1": "你好"} and "401" in str(stopped.value.cause)
    assert not client.answers


def test_rejected_key_stops_the_run() -> None:
    client = FakeClient(LlmRequestError("HTTP 401", code="llm.all_keys_failed"))
    with pytest.raises(LlmRequestError):
        _translate(client)
    assert len(client.requests) == 1


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ('{"1": "你好", "2": "砰"}', {"1": "你好", "2": "砰"}),
        ('```json\n{\n  "1": "你好",\n  "2": "砰"\n}\n```', {}),
        ('```json\n{"1": "你好"},\n{"2": "砰"}\n```', {"1": "你好", "2": "砰"}),
        ('["你好", "砰"]', {}),
        ('{"0": "你好"}\n{"1": "砰"}', {}),
        ('{"1": "你好"}\n{"1": "砰"}', {}),
        ('{"1": "你好", "1": "砰"}', {}),
        ('{"1": "你好", "2": "砰", "2": "砰"}', {"1": "你好", "2": "砰"}),
        ('{"1": "你好"}\n{"1": "你好"}\n{"2": "砰"}', {"1": "你好", "2": "砰"}),
        ('{"1": "第一句。\n第二句"}\n{"2": "砰"}', {"2": "砰"}),
        ('{"1": "你好"}\n{"2": "半', {"1": "你好"}),
        ('{"1": null}\n{"2": {"translation": "砰"}}', {}),
        ('{"1": "  "}\n{"2": "砰"}', {"2": "砰"}),
        ("", {}),
    ],
)
def test_only_complete_answers_under_their_own_id_are_kept(raw: str, kept: dict[str, str]) -> None:
    assert read_answers(raw, LINES) == kept


@pytest.mark.parametrize(
    "refusal",
    [
        LlmRequestError("HTTP 400: 1301", code="llm.content_filter"),
        LlmRequestError("HTTP 400 from x: {'message': 'Content Exists Risk'}", code="llm.http_error"),
        LlmRequestError("HTTP 400: {'code': 'InputTextSensitiveContentDetected'}", code="llm.http_error"),
        LlmFilteredResponseError("", TokenUsage(), finish_reason="content_filter", model_id="m"),
    ],
)
def test_refused_sentence_does_not_take_the_others_with_it(refusal: LlmRequestError) -> None:
    class Refusing(FakeClient):
        async def chat(self, request: ChatRequest) -> ChatResponse:
            self.requests.append(request)
            if "BANG" in request.user_prompt:
                raise refusal
            return ChatResponse('{"1": "你好"}', TokenUsage())

    client = Refusing()
    assert _translate(client, (TextLine("", "dialogue", "HYUNG", "哥"),)) == {"1": "你好"}
    assert len(client.requests) <= 6


def test_rate_limit_is_waited_out(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(llm_translator, "retry_async", partial(retry_async, sleep=sleep))
    limited = LlmRequestError("HTTP 429", code="llm.rate_limited")
    assert _translate(FakeClient(limited, limited, '{"1": "你好"}\n{"2": "砰"}')) == {"1": "你好", "2": "砰"}
    assert len(waits) == 2


@pytest.mark.parametrize(
    ("weaker", "boxes"),
    [
        ([(2, (102.0, 101.0, 199.0, 149.0), 0.9)], [(94, 94, 206, 156)]),
        ([(1, (90.0, 100.0, 200.0, 190.0), 0.3)], [(94, 94, 206, 156)]),
        ([(1, (90.0, 100.0, 200.0, 190.0), 0.5)], [(84, 94, 206, 196)]),
        (
            [(1, (100.0, 160.0, 200.0, 190.0), 0.9), (1, (90.0, 100.0, 200.0, 190.0), 0.5)],
            [(94, 94, 206, 156), (94, 154, 206, 196)],
        ),
    ],
)
def test_overlapping_boxes_are_one_text(
    weaker: list[tuple[int, tuple[float, ...], float]], boxes: list[tuple[int, int, int, int]]
) -> None:
    found = [(1, (100.0, 100.0, 200.0, 150.0), 0.95), *weaker]
    assert [text.box for text in texts_from_boxes(found, (400, 400))] == boxes


def _balloon_corner(letters: tuple[int, int, int, int]) -> Image.Image:
    picture = Image.new("RGB", (200, 100), "white")
    draw = ImageDraw.Draw(picture)
    draw.polygon(((160, 0), (199, 0), (199, 40)), fill="brown", outline="black")
    draw.rectangle(letters, fill="black")
    return picture


def test_balloon_outline_in_the_corner_is_kept_and_the_letters_erased() -> None:
    picture = _balloon_corner((60, 40, 120, 60))
    erased = FlatFillEraser().erase(picture)

    assert erased.crop((50, 30, 130, 70)).getcolors() == [(3200, (255, 255, 255))]
    assert erased.crop((180, 0, 200, 18)).tobytes() == picture.crop((180, 0, 200, 18)).tobytes()


@pytest.mark.parametrize("letters", [(60, 40, 199, 60), (60, 0, 120, 60)])
def test_letters_joined_to_the_surroundings_are_refused(letters: tuple[int, int, int, int]) -> None:
    with pytest.raises(ComicStageError):
        FlatFillEraser().erase(_balloon_corner(letters))


def _read(client: FakeClient, count: int = 2) -> dict[int, Recognized]:
    reader = LlmPictureReader(client, MODEL)  # type: ignore[arg-type]
    return asyncio.run(reader.read((PICTURE,) * count, Language.ENGLISH))


@pytest.mark.parametrize("count", [1, 2, 5, 16])
def test_unusable_answers_about_pictures_are_asked_for_in_halves_once(count: int) -> None:
    client = FakeClient(*["Sorry."] * 40)
    assert _read(client, count) == {}
    assert len(client.requests) == (1 if count == 1 else 3)


def test_pictures_are_sent_and_read_by_number() -> None:
    client = FakeClient('{"id": 2, "kind": "narration", "text": ""}\n{"id": 1, "kind": "sfx", "text": "Haha"}')
    assert _read(client) == {0: Recognized("Haha", kind="sfx"), 1: Recognized("")}

    parts = client.requests[0].user_prompt
    assert [part["type"] for part in parts] == ["text", "image_url"] * 2 + ["text"]  # type: ignore[index]
    assert "English" in parts[-1]["text"]  # type: ignore[index]


@pytest.mark.parametrize(
    "raw",
    [
        '{"id": 0, "kind": "sfx", "text": "A"}\n{"id": 1, "kind": "sfx", "text": "B"}',
        '{"id": 1, "kind": "sfx", "text": "A"}\n{"id": 1, "kind": "sfx", "text": "B"}',
        '{"id": true, "kind": "sfx", "text": "A"}',
        '{"id": 1, "kind": "sfx", "text": null}',
        "[]",
    ],
)
def test_picture_answers_that_cannot_be_trusted_are_dropped(raw: str) -> None:
    client = FakeClient(raw, raw, raw)
    answers = _read(client)
    assert len(client.requests) == 3
    # Alone, a picture can only be meant itself.
    assert set(answers) <= {0} and all(answer.text == "A\nB" for answer in answers.values())


def test_a_picture_with_two_texts_does_not_cost_the_others_their_answers() -> None:
    two = '{"id": 1, "text": "A"}\n{"id": 1, "kind": "sfx", "text": "B"}'
    client = FakeClient(two + '\n{"id": 2, "kind": "dialogue", "text": "C\\nD"}')
    assert _read(client) == {0: Recognized("A\nB"), 1: Recognized("C\nD")}
    assert len(client.requests) == 1

    # Nobody can tell which picture the second text belongs to, so each is asked for alone.
    client = FakeClient(two, '{"id": 1, "text": "A"}', '{"id": 2, "text": "B"}')
    assert _read(client) == {0: Recognized("A"), 1: Recognized("B")}


def test_refused_picture_does_not_take_the_others_with_it() -> None:
    refusal = LlmRequestError("HTTP 400: 1301", code="llm.content_filter")
    client = FakeClient(refusal, refusal, '{"id": 2, "kind": "sfx", "text": "Haha"}')
    assert _read(client) == {1: Recognized("Haha", kind="sfx")}


def test_a_translation_keeps_its_lines_but_no_stray_marks() -> None:
    assert _translate(FakeClient('{"1": "你好\\n\\n  世界\\n！"}\n{"2": "砰"}')) == {"1": "你好\n世界！", "2": "砰"}


def test_languages_reach_the_prompt_and_the_script_is_unified() -> None:
    client = FakeClient('{"1": "你好，头发"}\n{"2": "砰"}')
    assert _translate(client, target=Language.CHINESE_TRADITIONAL) == {"1": "你好，頭髮", "2": "砰"}
    assert "Traditional Chinese" in client.requests[0].system_prompt


def test_language_without_a_local_model_is_left_to_the_picture_reader() -> None:
    assert NoLocalReader().recognize(PICTURE, Language.KOREAN) == Recognized("", 0.0)


def _paint(handler: Callable[[httpx.Request], httpx.Response], size: tuple[int, int] = (420, 420)) -> Image.Image:
    async def go() -> Image.Image:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            painter = ArkPainter(client, "https://image.test/images/generations", "painter", "secret")
            return await painter.remove_text(Image.new("RGB", size, "red"), "GRAB", (0, 30, size[0] // 2, size[1]))

    return asyncio.run(go())


def _png(size: tuple[int, int]) -> str:
    data = io.BytesIO()
    Image.new("RGB", size, "blue").save(data, "PNG")
    return base64.b64encode(data.getvalue()).decode()


@pytest.mark.parametrize(
    ("size", "sent"), [((420, 420), "1024x1024"), ((420, 300), "1434x1024"), ((2000, 1000), "2048x1024")]
)
def test_painter_sends_a_large_enough_picture_and_returns_the_original_size(size: tuple[int, int], sent: str) -> None:
    bodies: list[dict[str, object]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"b64_json": _png((1024, 1024))}]})

    painted = _paint(answer, size)
    assert (painted.size, painted.getpixel((5, 5))) == (size, (0, 0, 255))
    assert (bodies[0]["size"], bodies[0]["watermark"], "GRAB" in str(bodies[0]["prompt"])) == (sent, False, True)
    assert f"<bbox>0 {round(30000 / size[1])} 500 999</bbox>" in str(bodies[0]["prompt"])
    assert "secret" not in str(bodies)


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(400, text="InputImageSensitiveContentDetected"), PictureUnwelcome),
        (httpx.Response(200, json={"data": []}), ComicStageError),
        (httpx.Response(200, json={"data": [{"b64_json": "AAAA"}]}), ComicStageError),
        (httpx.Response(401, text="no"), PainterUnavailable),
        (httpx.Response(429, text="AccountQuotaExceeded"), PainterUnavailable),
        (httpx.Response(429, text="RateLimitExceeded"), PainterBusy),
        (httpx.Response(400, text="bad size"), PictureNotAccepted),
        (httpx.Response(500, text="oops"), PaintingError),
    ],
)
def test_painter_errors_are_sorted_and_never_retried(response: httpx.Response, error: type[Exception]) -> None:
    calls: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return response

    with pytest.raises(error) as raised:
        _paint(answer)
    assert raised.type is error
    assert calls == [1]


@pytest.mark.parametrize(
    ("failure", "error"),
    [(httpx.ConnectError, PainterUnavailable), (httpx.ConnectTimeout, PainterUnavailable)]
    + [(httpx.ReadTimeout, PaintingError), (httpx.RemoteProtocolError, PaintingError)],
)
def test_only_a_call_that_never_left_counts_as_free(failure: type[Exception], error: type[Exception]) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        raise failure("no")

    with pytest.raises(error):
        _paint(answer)
