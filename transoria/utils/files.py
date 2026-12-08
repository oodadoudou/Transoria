from __future__ import annotations

import hashlib
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory


def file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


@contextmanager
def stage_revision(path: Path, expected_hash: str) -> Iterator[Path]:
    """Publish a complete file next to the original after checking its read baseline."""
    with TemporaryDirectory(dir=path.parent) as temp:
        candidate = Path(temp) / path.name
        yield candidate
        if file_sha256(path) != expected_hash:
            raise ValueError(f"{path.name}: 文件已变化，请重新预览。")
        os.replace(candidate, path)


def publish_file(source: Path, output: Path, *, overwrite: bool = False) -> None:
    """Publish a closed candidate without clobbering unconfirmed destinations."""
    if overwrite:
        os.replace(source, output)
        return
    try:
        os.link(source, output)
        return
    except FileExistsError:
        raise
    except OSError:
        # Windows rename refuses existing targets, including on non-NTFS disks.
        if sys.platform == "win32":
            os.rename(source, output)
            return

    # Some mounted filesystems support neither hard links nor no-clobber rename.
    created = None
    try:
        with source.open("rb") as reader, output.open("xb") as writer:
            created = os.fstat(writer.fileno())
            shutil.copyfileobj(reader, writer)
    except BaseException:
        if created is not None:
            try:
                if os.path.samestat(created, output.stat()):
                    output.unlink()
            except OSError:
                pass
        raise
