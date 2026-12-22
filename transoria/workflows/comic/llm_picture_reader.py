from __future__ import annotations

import base64
import io
from dataclasses import dataclass

from PIL import Image

from transoria.domain import Language, language_prompt_label
from transoria.llm.client import ChatRequest, LlmClient, LlmRequestError
from transoria.llm.config import ModelConfig, ProviderFormat
from transoria.workflows.comic.llm_translator import ask_model, is_filtered, json_objects
from transoria.workflows.comic.stages import Recognized


MAX_SIDE_PX = 1024
ENLARGED = 3
TOLD_KINDS = ("sfx", "sign")

PROMPT = """Each picture is a small cut-out of a comic page. Write exactly the text you can read in it, \
or an empty string when it holds only drawing. Most of it is {language}, but keep whatever language and letters are \
really there. Do not guess and do not translate.
kind: "sfx" for a drawn sound effect, "sign" for writing inside the scene, else "dialogue".
One JSON object per line and nothing else: {{"id": <number>, "kind": "<kind>", "text": "<text>"}}"""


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

    async def _read(self, pictures: dict[int, Image.Image], language: Language) -> dict[int, Recognized]:
        try:
            return _answers(await self._ask(pictures, language), pictures)
        except LlmRequestError as exc:
            if not is_filtered(exc):
                raise
        if len(pictures) == 1:
            return {}
        items = list(pictures.items())
        half = len(items) // 2
        return {
            **await self._read(dict(items[:half]), language),
            **await self._read(dict(items[half:]), language),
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
    """One wrong or repeated number means the numbering cannot be trusted at all."""
    answers: dict[int, Recognized] = {}
    for item in json_objects(raw):
        number, kind, text = item.get("id"), item.get("kind"), item.get("text")
        if type(number) is not int or number not in pictures or number in answers:
            return {}
        if isinstance(text, str):
            answers[number] = Recognized(" ".join(text.split()), kind=str(kind) if kind in TOLD_KINDS else "")
    return answers


def data_url(picture: Image.Image, quality: int = 90) -> str:
    data = io.BytesIO()
    picture.convert("RGB").save(data, "JPEG", quality=quality)
    return "data:image/jpeg;base64," + base64.b64encode(data.getvalue()).decode()


def _enlarged(picture: Image.Image) -> Image.Image:
    """Similar letters are told apart far better when small print is shown large."""
    scale = min(ENLARGED, MAX_SIDE_PX / max(picture.size))
    size = (max(1, round(picture.width * scale)), max(1, round(picture.height * scale)))
    return picture.resize(size, Image.Resampling.LANCZOS)
