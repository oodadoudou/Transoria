"""Bridge calls run one at a time; a handler may step out while it waits on a model."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager

_held = threading.local()


@contextmanager
def holding(lock: threading.Lock) -> Iterator[None]:
    with lock:
        _held.lock = lock
        try:
            yield
        finally:
            _held.lock = None


@contextmanager
def released() -> Iterator[None]:
    lock = getattr(_held, "lock", None)
    if lock is None:
        yield
        return
    _held.lock = None
    lock.release()
    try:
        yield
    finally:
        lock.acquire()
        _held.lock = lock
