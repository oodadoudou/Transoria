"""The image models from the model page, as painters."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from transoria.llm.config import ModelConfig, ModelPurpose, effective_concurrency_limit
from transoria.model_profiles.store import ModelProfileStore

ENDPOINT = "/images/generations"


@dataclass(frozen=True)
class ImageModels:
    path: Path
    profiles: ModelProfileStore

    def usual(self) -> str:
        """The one for every comic, from before each plan named its own."""
        try:
            return str(json.loads(self.path.read_text(encoding="utf-8"))["image"]["profile_id"])
        except (OSError, ValueError, TypeError, KeyError):
            return ""

    def connection(self, profile_id: str) -> dict[str, str] | None:
        """None when it cannot be used, for example without a key."""
        profile = self._get(profile_id)
        if profile is None or not profile.api_keys or not profile.base_url or not profile.model_id:
            return None
        url = profile.base_url.rstrip("/") + ENDPOINT
        return {"url": url, "model_id": profile.model_id, "api_key": profile.api_keys[0]}

    def at_once(self, profile_id: str) -> int:
        profile = self._get(profile_id)
        return effective_concurrency_limit(profile) if profile else 1

    def _get(self, profile_id: str) -> ModelConfig | None:
        profile = self.profiles.get(profile_id) if profile_id else None
        return profile if profile and profile.purpose is ModelPurpose.IMAGE else None
