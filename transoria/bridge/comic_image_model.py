"""Which model paints pictures. It lends its address and key from a model profile."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from transoria.bridge.errors import BridgeError
from transoria.llm.config import effective_concurrency_limit
from transoria.model_profiles.store import ModelProfileStore
from transoria.runtime.cache import atomic_write_text

ENDPOINT = "/images/generations"
MAX_NAME_CHARS = 200


@dataclass(frozen=True)
class ImageModel:
    path: Path
    profiles: ModelProfileStore

    def chosen(self) -> dict[str, str] | None:
        data = self._read()
        if not data.get("key_from_profile_id") or not data.get("model_id"):
            return None
        return {"profile_id": str(data["key_from_profile_id"]), "model_id": str(data["model_id"])}

    def connection(self) -> dict[str, str] | None:
        """None when it was not set up, or its profile or key is gone."""
        chosen, data = self.chosen(), self._read()
        profile = self.profiles.get(chosen["profile_id"]) if chosen else None
        if chosen is None or profile is None or not profile.api_keys:
            return None
        url = str(data.get("base_url") or profile.base_url).rstrip("/") + str(data.get("endpoint") or ENDPOINT)
        return {"url": url, "model_id": chosen["model_id"], "api_key": profile.api_keys[0]}

    def at_once(self) -> int:
        chosen = self.chosen()
        profile = self.profiles.get(chosen["profile_id"]) if chosen else None
        return effective_concurrency_limit(profile) if profile else 1

    def choose(self, profile_id: str, model_id: str) -> None:
        """Without a profile there is none."""
        name = model_id.strip()
        if profile_id and self.profiles.get(profile_id) is None:
            raise BridgeError.invalid_argument("Unknown model profile.", field="profile_id")
        if profile_id and not 0 < len(name) <= MAX_NAME_CHARS:
            raise BridgeError.invalid_argument("Write the name of the image model.", field="model_id")
        before = self._read()
        # An address that was written into the file by hand belongs to that profile.
        kept = before if before.get("key_from_profile_id") == profile_id else {}
        image = {**kept, "key_from_profile_id": profile_id, "model_id": name} if profile_id else None
        rest = {key: value for key, value in self._file().items() if key != "image"}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps({**rest, **({"image": image} if image else {})}, ensure_ascii=False, indent=2))

    def _read(self) -> dict[str, object]:
        image = self._file().get("image")
        return image if isinstance(image, dict) else {}

    def _file(self) -> dict[str, object]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}
