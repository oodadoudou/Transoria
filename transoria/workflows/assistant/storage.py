"""Atomic JSON snapshots shared by the assistant and its recheck queue."""

import json
from pathlib import Path

from transoria.runtime.cache import atomic_write_text, retry_file_access

_LOCK_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.4, 0.8)


class StorageError(OSError):
    """Assistant state could not be read or saved. Do not retry the model request."""


def write_json(path: Path, data: object) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(data, ensure_ascii=False), delays=_LOCK_DELAYS)
    except OSError as exc:
        raise StorageError(f"Cannot save {path.name}") from exc


def read_json(path: Path) -> dict:
    try:
        raw = json.loads(retry_file_access(lambda: path.read_text(encoding="utf-8"), _LOCK_DELAYS))
    except (FileNotFoundError, ValueError):
        return {}
    except OSError as exc:
        # Treating a locked file as empty would allow the next update to erase its contents.
        raise StorageError(f"Cannot read {path.name}") from exc
    return raw if isinstance(raw, dict) else {}
