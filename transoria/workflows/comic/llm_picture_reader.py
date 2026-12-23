from __future__ import annotations

import base64
import io
from dataclasses import dataclass

from PIL import Image

from transoria.domain import Language, language_prompt_label
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.workflows.comic.lines import tidy
from transoria.workflows.comic.llm_translator import ask_model, is_filtered, json_objects
from transoria.workflows.comic.stages import Recognized


MAX_SIDE_PX = 1024
ENLARGED = 3
TOLD_KINDS = ("sfx", "sign")

PROMPT = """Each picture is a small cut-out of a comic page. Write exactly the text you can read in it, \
or an empty string when it holds only drawing. Most of it is {language}, but keep whatever language and letters are \
really there. Do not guess and do not translate.
Break the text into lines as in the picture, with \\n between them. When it is written downwards, each column is a line, \
from right to left. Leave out the small readings printed beside or above other letters.
kind: "sfx" for a drawn sound effect, "sign" for writing inside the scene, else "dialogue".
Exactly one JSON object for each picture, one per line and nothing else: \
{{"id": <number>, "kind": "<kind>", "text": "<text>"}}"""


@dataclass(frozen=True)
class LlmPictureReader:
    client: LlmClient
    model: ModelConfig

    def __post_init__(self) -> None:
        require_pictures(self.model)

    async def read(self, pictures: tuple[Image.Image, ...], language: Language) -> dict[int, Recognized]:
        answers = await self._read(dict(enumerate(pictures, 1)), language)
        return {number - 1: answer for number, answer in answers.items()}

    def release(self) -> None:
        return None

    async def _read(
        self, pictures: dict[int, Image.Image], language: Language, may_split: bool = True
    ) -> dict[int, Recognized]:
        """A refused picture is narrowed down to; an answer that cannot be used is asked for again once, in halves."""
        try:
            if answers := _answers(await self._ask(pictures, language), pictures):
                return answers
            if not may_split:
                return {}
            may_split = False
        except LlmRequestError as exc:
            if not is_filtered(exc):
                raise
        if len(pictures) == 1:
            return {}
        items = list(pictures.items())
        half = len(items) // 2
        return {
            **await self._read(dict(items[:half]), language, may_split),
            **await self._read(dict(items[half:]), language, may_split),
        }

    async def _ask(self, pictures: dict[int, Image.Image], language: Language) -> str:
        parts: list[dict[str, object]] = []
        for index, picture in pictures.items():
            parts.append({"type": "text", "text": f"Picture {index}:"})
            parts.append({"type": "image_url", "image_url": {"url": data_url(_enlarged(picture))}})
        parts.append({"type": "text", "text": PROMPT.format(language=language_prompt_label(language))})
        # The client passes the prompt through untouched, so OpenAI-style picture parts can go in its place.
        request = ChatRequest(model=self.model, system_prompt="", user_prompt=parts, log_label="comic reading")  # type: ignore[arg-type]
        return await ask_model(self.client, request)


def require_pictures(model: ModelConfig) -> None:
    if model.provider_format not in (ProviderFormat.OPENAI, ProviderFormat.CUSTOM):
        raise ValueError(f"Pictures cannot be sent to a {model.provider_format.value} model")


def _answers(raw: str, pictures: dict[int, Image.Image]) -> dict[int, Recognized]:
    """One wrong number means the numbering cannot be trusted at all.

    Neither can a repeated one, unless every picture has its answer: then one picture holds several texts.
    """
    found: dict[int, list[Recognized]] = {}
    for item in json_objects(raw):
        number, kind, text = item.get("id"), item.get("kind"), item.get("text")
        if type(number) is not int or number not in pictures:
            return {}
        if isinstance(text, str):
            found.setdefault(number, []).append(Recognized(tidy(text), kind=str(kind) if kind in TOLD_KINDS else ""))
    if len(found) < len(pictures) and any(len(texts) > 1 for texts in found.values()):
        return {}
    return {number: _joined(texts) for number, texts in found.items()}


def _joined(texts: list[Recognized]) -> Recognized:
    written = [text for text in texts if text.text] or texts[:1]
    return Recognized("\n".join(text.text for text in written), kind=min(text.kind for text in written))


def data_url(picture: Image.Image, quality: int = 90) -> str:
    data = io.BytesIO()
    picture.convert("RGB").save(data, "JPEG", quality=quality)
    return "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode()


def _enlarged(picture: Image.Image) -> Image.Image:
    """Similar letters are told apart far better when small print is shown large."""
    scale = min(ENLARGED, MAX_SIDE_PX / max(picture.size))
    size = (max(1, round(picture.width * scale)), max(1, round(picture.height * scale)))
    return picture.resize(size, Image.Resampling.LANCZOS)
