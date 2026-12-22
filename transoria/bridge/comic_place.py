"""Where a person was in a comic, to go on from there. It lives and goes with the job's folder."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from transoria.bridge.errors import BridgeError
from transoria.runtime.cache import atomic_write_text

FILE = "place.json"
SCREENS = ("confirm", "texts", "terms", "translation", "export")
MAX_CHARS = 100_000


def read_place(folder: Path) -> dict[str, object] | None:
    try:
        return checked_place(json.loads((folder / FILE).read_text(encoding="utf-8")))
    except (OSError, ValueError, BridgeError):
        return None


def save_place(folder: Path, place: Mapping[str, object]) -> None:
    text = json.dumps(checked_place(place), ensure_ascii=False)
    if len(text) > MAX_CHARS:
        raise BridgeError.invalid_argument("Too many pages.", field="place")
    atomic_write_text(folder / FILE, text)


def checked_place(place: object) -> dict[str, object]:
    """The screen, the book, and the page that was shown last in each book."""
    raw = place if isinstance(place, Mapping) else {}
    screen, book, pages = raw.get("screen"), raw.get("book", ""), raw.get("pages")
    is_known = screen in SCREENS and isinstance(book, str) and isinstance(pages, Mapping)
    if not is_known or not all(isinstance(value, str) for item in pages.items() for value in item):
        raise BridgeError.invalid_argument("Unknown place in the comic.", field="place")
    return {"screen": screen, "book": book, "pages": dict(pages)}
