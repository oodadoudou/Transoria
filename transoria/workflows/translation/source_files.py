"""Source-file fingerprints, so a finished task can find its books after they move."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from pathlib import Path

from transoria.domain import DocumentFile
from transoria.formats.scanner import scan_input_directory

_READ_BLOCK_BYTES = 1 << 20


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(_READ_BLOCK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def source_fingerprints(paths: Sequence[Path], input_dir: Path) -> list[dict[str, object]]:
    fingerprints: list[dict[str, object]] = []
    for path in paths:
        try:
            relative = path.relative_to(input_dir).as_posix()
        except ValueError:
            relative = path.name
        fingerprints.append(
            {"path": relative, "size": path.stat().st_size, "sha256": file_sha256(path)}
        )
    return fingerprints


def locate_sources(
    input_dir: Path, recorded: Sequence[Mapping[str, object]]
) -> list[DocumentFile] | None:
    """Return the folder's files matching ``recorded`` by content, in recorded order.

    Matching by hash keeps segment ids stable even when files were renamed or the
    folder holds other books. ``None`` means at least one recorded file is absent.
    """

    if not input_dir.is_dir():
        return None
    candidates = scan_input_directory(input_dir)
    by_size: dict[int, list[DocumentFile]] = {}
    for document in candidates:
        try:
            by_size.setdefault(document.path.stat().st_size, []).append(document)
        except OSError:
            continue
    hashes: dict[Path, str] = {}
    located: list[DocumentFile] = []
    used: set[Path] = set()
    for entry in recorded:
        size = entry.get("size")
        expected = entry.get("sha256")
        if not isinstance(size, int) or not isinstance(expected, str):
            return None
        match = None
        for document in by_size.get(size, []):
            if document.path in used:
                continue
            if document.path not in hashes:
                hashes[document.path] = file_sha256(document.path)
            if hashes[document.path] == expected:
                match = document
                break
        if match is None:
            return None
        used.add(match.path)
        located.append(match)
    return located


__all__ = ["file_sha256", "locate_sources", "source_fingerprints"]
