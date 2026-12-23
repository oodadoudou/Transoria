"""The presets a comic is started with, and which of them was used last."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from transoria.runtime.cache import atomic_write_text

_WRITING = threading.Lock()

# An empty shape is the one the comic seems to have.
SHAPES = ("", "ltr", "rtl", "strip")


@dataclass(frozen=True)
class ComicPreset:
    id: str
    name: str
    source_language: str
    target_language: str
    shape: str
    plan: Mapping[str, object]


@dataclass(frozen=True)
class ComicPresets:
    presets: tuple[ComicPreset, ...] = ()
    used: str = ""

    def find(self, preset_id: str) -> ComicPreset | None:
        return next((preset for preset in self.presets if preset.id == preset_id), None)

    def usual(self) -> ComicPreset | None:
        """What a new comic starts with."""
        return self.find(self.used) or next(iter(self.presets), None)

    def with_preset(self, preset: ComicPreset) -> ComicPresets:
        if self.find(preset.id) is None:
            return replace(self, presets=(*self.presets, preset))
        return replace(self, presets=tuple(preset if known.id == preset.id else known for known in self.presets))

    def without(self, preset_id: str) -> ComicPresets:
        return replace(self, presets=tuple(preset for preset in self.presets if preset.id != preset_id))


@dataclass(frozen=True)
class ComicPresetStore:
    path: Path
    # What there is before anything was saved.
    first: Callable[[], ComicPreset]

    def read(self) -> ComicPresets:
        try:
            known = json.loads(self.path.read_text(encoding="utf-8"))
            return ComicPresets(tuple(ComicPreset(**preset) for preset in known["presets"]), str(known["used"]))
        except (OSError, ValueError, TypeError, KeyError):
            return ComicPresets((self.first(),))

    def change(self, make: Callable[[ComicPresets], ComicPresets]) -> None:
        with _WRITING:
            before = self.read()
            after = make(before)
            if after == before:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, json.dumps(asdict(after), ensure_ascii=False, indent=1))
