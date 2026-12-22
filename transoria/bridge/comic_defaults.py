"""The choices a new comic starts with."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path

from transoria.runtime.cache import atomic_write_text

_WRITING = threading.Lock()


@dataclass(frozen=True)
class ComicDefaults:
    path: Path

    def read(self) -> dict[str, object]:
        try:
            known = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return known if isinstance(known, dict) else {}

    def keep(self, **choices: object) -> None:
        with _WRITING:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(self.path, json.dumps({**self.read(), **choices}, ensure_ascii=False, indent=1))
