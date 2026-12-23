"""Which of the image models from the model page paints pictures."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from pathlib import Path

from transoria.bridge.errors import BridgeError
from transoria.llm.config import ModelConfig, ModelPurpose, ProviderFormat, effective_concurrency_limit
from transoria.model_profiles.store import ModelProfileStore
from transoria.runtime.cache import atomic_write_text

ENDPOINT = "/images/generations"


@dataclass(frozen=True)
class ImageModel:
    path: Path
    profiles: ModelProfileStore

    def chosen(self) -> ModelConfig | None:
        """None when there is none, or it was deleted on the model page."""
        profile = self.profiles.get(str(self._read().get("profile_id") or ""))
        return profile if profile and profile.purpose is ModelPurpose.IMAGE else None

    def connection(self) -> dict[str, str] | None:
        """None when it cannot be used, for example without a key."""
        profile = self.chosen()
        if profile is None or not profile.api_keys or not profile.base_url or not profile.model_id:
            return None
        url = profile.base_url.rstrip("/") + ENDPOINT
        return {"url": url, "model_id": profile.model_id, "api_key": profile.api_keys[0], "name": profile.display_name}

    def at_once(self) -> int:
        profile = self.chosen()
        return effective_concurrency_limit(profile) if profile else 1

    def choose(self, profile_id: str) -> None:
        """Without a profile there is none."""
        profile = self.profiles.get(profile_id) if profile_id else None
        if profile_id and (profile is None or profile.purpose is not ModelPurpose.IMAGE):
            raise BridgeError.invalid_argument("Unknown image model.", field="profile_id")
        rest = {key: value for key, value in self._file().items() if key != "image"}
        image = {"image": {"profile_id": profile_id}} if profile_id else {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps({**rest, **image}, ensure_ascii=False, indent=2))

    def adopt_borrowed(self) -> None:
        """An image model used to borrow a text profile's key; it becomes a profile of its own."""
        old = self._read()
        lender = self.profiles.get(str(old.get("key_from_profile_id") or ""))
        name = str(old.get("model_id") or "")
        if lender is None or not name:
            return
        profile = ModelConfig(
            id=f"image-{secrets.token_hex(3)}",
            display_name=name,
            provider_format=ProviderFormat.OPENAI,
            base_url=str(old.get("base_url") or lender.base_url),
            model_id=name,
            api_keys=lender.api_keys,
            concurrency_limit=lender.concurrency_limit,
            rpm_limit=lender.rpm_limit,
            purpose=ModelPurpose.IMAGE,
        )
        self.profiles.create(profile)
        self.choose(profile.id)

    def _read(self) -> dict[str, object]:
        image = self._file().get("image")
        return image if isinstance(image, dict) else {}

    def _file(self) -> dict[str, object]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}
