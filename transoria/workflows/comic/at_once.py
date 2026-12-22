from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import TypeVar


_Result = TypeVar("_Result")


class Halted(Exception):
    pass


class Overlap:
    """Many things at once. After a stop or an error nothing more begins, but what has begun is finished and saved."""

    def __init__(self, should_stop: Callable[[], bool]) -> None:
        self._should_stop = should_stop
        self._error: Exception | None = None

    async def do(self, slots: asyncio.Semaphore, work: Callable[[], Awaitable[_Result]]) -> _Result:
        async with slots:
            if self._error is not None or self._should_stop():
                raise Halted
            return await self._watched(work())

    async def all(self, works: Iterable[Awaitable[_Result]]) -> list[_Result]:
        results = await asyncio.gather(*(self._watched(work) for work in works), return_exceptions=True)
        done = [result for result in results if not isinstance(result, BaseException)]
        if len(done) < len(results):
            raise Halted
        return done

    async def is_finished(self, work: Awaitable[None]) -> bool:
        """False when stopped early."""
        try:
            await self._watched(work)
        except Halted:
            if self._error is not None:
                raise self._error from None
            return False
        return True

    async def _watched(self, work: Awaitable[_Result]) -> _Result:
        try:
            return await work
        except Halted:
            raise
        except Exception as exc:
            self._error = self._error or exc
            raise Halted from exc
