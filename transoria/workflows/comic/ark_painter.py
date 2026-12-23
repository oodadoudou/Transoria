from __future__ import annotations

import asyncio
import base64
import io
from dataclasses import dataclass

import httpx
from PIL import Image

from transoria.workflows.comic.canvas import Box
from transoria.workflows.comic.stages import (
    ComicStageError,
    PainterBusy,
    PainterUnavailable,
    PictureNotAccepted,
    PictureUnwelcome,
)


MIN_SIDE_PX = 1024
MAX_SIDE_PX = 2048
NOT_CHARGED = frozenset({401, 402, 403, 404, 429})
# Also answered with 429, but no waiting helps.
USED_UP = ("quota", "setlimit")
TIMEOUT_SECONDS = 180

PROMPT = """Remove only the hand-drawn lettering {text}in the area <bbox>{area}</bbox>, together with its outline and glow. \
Fill the place it covered with the drawing that belongs behind it, in the same line art and flat colours. \
If the lettering is inside a speech balloon or a frame, keep that balloon or frame with all its lines and leave it empty. \
Keep everything outside this area exactly as it is: same framing, position, size and colours. Add no text."""
# Areas are given in thousandths of the picture, up to this.
AREA_END = 999


class PaintingError(RuntimeError):
    """The service failed on its side, and the call may have been charged."""


@dataclass(frozen=True)
class ArkPainter:
    client: httpx.AsyncClient
    url: str
    model_id: str
    api_key: str

    async def remove_text(self, picture: Image.Image, text: str, box: Box) -> Image.Image:
        width, height = _sent_size(picture.size)
        sent = await asyncio.to_thread(_encoded, picture, (width, height))
        body = {
            "model": self.model_id,
            "prompt": PROMPT.format(text=f'"{" ".join(text.split())}" ' if text else "", area=_area(box, picture.size)),
            "image": "data:image/png;base64," + sent,
            "size": f"{width}x{height}",
            "response_format": "b64_json",
            "watermark": False,
        }
        try:
            answer = await self.client.post(
                self.url, headers={"Authorization": f"Bearer {self.api_key}"}, json=body, timeout=TIMEOUT_SECONDS
            )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise PainterUnavailable(f"The image service cannot be reached: {type(exc).__name__}") from exc
        except httpx.HTTPError as exc:
            raise PaintingError(f"The image service did not answer: {type(exc).__name__}") from exc
        if answer.status_code == 400:
            refused = PictureUnwelcome if "sensitivecontent" in answer.text.casefold() else PictureNotAccepted
            raise refused(f"the image service refused this picture: {answer.text[:200]}")
        if answer.status_code in NOT_CHARGED:
            is_busy = answer.status_code == 429 and not any(word in answer.text.casefold() for word in USED_UP)
            raise (PainterBusy if is_busy else PainterUnavailable)(f"The image service answered HTTP {answer.status_code}: {answer.text[:300]}")
        if answer.status_code != 200:
            raise PaintingError(f"The image service answered HTTP {answer.status_code}: {answer.text[:300]}")
        try:
            return await asyncio.to_thread(_decoded, answer.json()["data"][0]["b64_json"], picture.size)
        except (KeyError, IndexError, TypeError, ValueError, OSError) as exc:
            raise ComicStageError("the image service returned no picture") from exc

    def release(self) -> None:
        return None


def _encoded(picture: Image.Image, size: tuple[int, int]) -> str:
    sent = io.BytesIO()
    picture.convert("RGB").resize(size, Image.Resampling.LANCZOS).save(sent, "PNG")
    return base64.b64encode(sent.getvalue()).decode()


def _decoded(data: str, size: tuple[int, int]) -> Image.Image:
    with Image.open(io.BytesIO(base64.b64decode(data))) as painted:
        return painted.convert("RGB").resize(size, Image.Resampling.LANCZOS)


def _area(box: Box, size: tuple[int, int]) -> str:
    sides = zip(box, (*size, *size), strict=True)
    return " ".join(str(min(AREA_END, max(0, round(side * 1000 / whole)))) for side, whole in sides)


def _sent_size(size: tuple[int, int]) -> tuple[int, int]:
    """The service refuses small outputs and charges more for very large ones."""
    scale = max(MIN_SIDE_PX / min(size), 1.0)
    scale = min(scale, MAX_SIDE_PX / max(size))
    return round(size[0] * scale), round(size[1] * scale)
