"""TaskExecutor: walks a task's pending subtasks with concurrency, RPM
throttling, persistence, and cooperative cancellation.

The executor is provider-agnostic. Workflow layers (Translation, Glossary)
implement :class:`SubtaskRunner` to bridge subtask payloads to LLM calls.
The executor only knows: take pending subtasks → run them under limits →
persist progress → respond to stop.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Awaitable, Callable, Mapping, Protocol

from transoria.domain import SubtaskStatus, TaskStatus
from transoria.runtime.cache import TaskCache
from transoria.runtime.rate_limit import RpmLimiter, request_stop_scope
from transoria.runtime.request_log import request_log_scope
from transoria.runtime.subtask import Subtask
from transoria.runtime.task_record import TaskSnapshot
from transoria.runtime.task_timing import runtime_metadata_for_status


@dataclass(frozen=True)
class SubtaskResult:
    """What a runner returns when a subtask succeeds."""

    response_content: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    route_profile_id: str = ""


# Model-setting errors repeat on every subtask, so the first one stops the task.
_TASK_STOPPING_ERROR_CODES = frozenset({"llm.thinking_off_ignored", "llm.thinking_off_unsupported"})
# Rate limits and spent quota recover later, so the task pauses and its chunks stay pending.
_TASK_PAUSING_ERROR_CODES = frozenset({"llm.rate_limited"})
# One 429 is often a burst; pause only once the provider keeps refusing.
RATE_LIMIT_PAUSE_THRESHOLD = 20
RATE_LIMIT_COOLDOWN_SECONDS = 15.0
RATE_LIMIT_MAX_COOLDOWN_SECONDS = 60.0


class SubtaskFailedWithResult(RuntimeError):
    """Raised when a runner must fail while preserving a partial result."""

    code: str = "runtime.subtask_failed"

    def __init__(
        self,
        message: str,
        *,
        result: SubtaskResult,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.result = result
        if code is not None:
            self.code = code


class SubtaskRunner(Protocol):
    """Workflow-level adapter that knows how to execute one subtask payload."""

    async def run(self, subtask: Subtask) -> SubtaskResult: ...


@dataclass(frozen=True)
class ProgressEvent:
    snapshot: TaskSnapshot
    changed_subtask_id: str
    timestamp: str


ProgressListener = Callable[[ProgressEvent], None]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class TaskExecutor:
    cache: TaskCache
    runner: SubtaskRunner
    concurrency_limit: int = 2
    rpm_limit: int = 60
    progress: ProgressListener | None = None
    clock: Callable[[], str] = _utc_now_iso
    # Maximum seconds to wait for in-flight LLM calls to finish
    # naturally after Stop is requested. ``0`` = cancel immediately
    # (rolls in-flight subtasks back to PENDING, wastes any tokens
    # already produced — the historical default for tests). Production
    # orchestrators pass a real timeout so paid work can settle before
    # cancellation kicks in. The wait is bounded so a wedged HTTP call
    # cannot block Stop forever.
    stop_drain_seconds: float = 0.0
    # Optional hard ceiling for one RUNNING subtask. This is intentionally
    # executor-level so a stuck runner cannot hold a worker forever even if
    # the lower HTTP/client timeout fails to unwind.
    subtask_timeout_seconds: float = 0.0
    # Optional minimum gap between starting provider requests. Disabled by
    # default; high-concurrency LLM workflows can enable a tiny gap to avoid
    # sending a whole worker wave in the same instant.
    launch_spacing_seconds: float = 0.0
    launch_clock: Callable[[], float] = time.monotonic
    launch_sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    rate_limit_cooldown_seconds: float = RATE_LIMIT_COOLDOWN_SECONDS

    _stop_event: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False)
    _pause_request: asyncio.Event = field(
        default_factory=asyncio.Event, init=False, repr=False
    )
    _pause_gate: asyncio.Event = field(
        default_factory=asyncio.Event, init=False, repr=False
    )
    _active_runners: int = field(default=0, init=False, repr=False)
    _pause_observed: bool = field(default=False, init=False, repr=False)
    _stopping_error: str = field(default="", init=False, repr=False)
    _pause_reason: str = field(default="", init=False, repr=False)
    _rate_limited_failures: int = field(default=0, init=False, repr=False)
    _rate_limited_retried: set[str] = field(default_factory=set, init=False, repr=False)
    _admitted_limit: int = field(default=1, init=False, repr=False)
    _in_flight: int = field(default=0, init=False, repr=False)
    _launch_seq: int = field(default=0, init=False, repr=False)
    _cut_after_seq: int = field(default=0, init=False, repr=False)
    _cooldown_until: float = field(default=0.0, init=False, repr=False)
    _cooldown_step: float = field(default=0.0, init=False, repr=False)
    _slot_freed: asyncio.Condition = field(
        default_factory=asyncio.Condition, init=False, repr=False
    )
    _next_launch_at: float = field(default=0.0, init=False, repr=False)
    _launch_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _run_returned: bool = field(default=False, init=False, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, init=False, repr=False)
    _control_lock: threading.RLock = field(
        default_factory=threading.RLock, init=False, repr=False
    )

    def _signal_on_loop(self, signal: Callable[[], None]) -> None:
        with self._control_lock:
            loop = self._loop
            try:
                current = asyncio.get_running_loop()
            except RuntimeError:
                current = None
            if loop is None or loop.is_closed() or loop is current:
                signal()
            else:
                # asyncio.Event.set() alone cannot wake a loop in another thread.
                try:
                    loop.call_soon_threadsafe(signal)
                except RuntimeError:
                    if not loop.is_closed():
                        raise
                    signal()

    def request_stop(self) -> None:
        """Signal cooperative shutdown. Safe to call from any thread/coroutine."""

        def signal() -> None:
            self._stop_event.set()
            # If we are paused, wake the gate so workers can exit cleanly.
            self._pause_gate.set()

        self._signal_on_loop(signal)

    def request_pause(self) -> None:
        """Signal cooperative pause.

        Workers waiting at the pause gate stay there. In-flight subtasks
        (already past the gate, currently issuing the LLM call) finish
        naturally — the user-facing latency is bounded by the longest
        in-flight subtask. Once ``_active_runners`` settles to 0, the
        ``_handle_pause`` task flips status to ``PAUSED`` and signals
        ``run()`` to return.
        """

        def signal() -> None:
            self._pause_request.set()
            self._pause_gate.clear()

        self._signal_on_loop(signal)

    def release_pause(self) -> None:
        """Re-open the pause gate. Used by tests; production resumes via
        a fresh ``run()`` call after the executor exits."""

        def signal() -> None:
            self._pause_request.clear()
            self._pause_gate.set()

        self._signal_on_loop(signal)

    @property
    def is_stopping(self) -> bool:
        return self._stop_event.is_set()

    @property
    def is_pausing(self) -> bool:
        return self._pause_request.is_set()

    async def run(self, task_id: str) -> TaskSnapshot:
        """Execute all PENDING subtasks of ``task_id`` and return the final snapshot.

        Idempotent: a snapshot with no pending subtasks is returned unchanged
        and the task status is set to ``COMPLETED`` if every subtask is in a
        terminal state, ``FAILED`` if any subtask is in ``FAILED``, otherwise
        left as-is.
        """

        with self._control_lock:
            self._loop = asyncio.get_running_loop()
            if self._run_returned:
                self._stop_event = asyncio.Event()
                self._run_returned = False
        snapshot = self.cache.load(task_id)
        pending = [s for s in snapshot.subtasks if s.status is SubtaskStatus.PENDING]
        if not pending:
            result = self._finalize(task_id, stopped=False, paused=False)
            self._run_returned = True
            return result
        if self._stop_event.is_set():
            stopped = self._finalize(task_id, stopped=True, paused=False)
            self._run_returned = True
            return stopped

        self._pause_request = asyncio.Event()
        self._pause_gate = asyncio.Event()
        self._pause_gate.set()  # gate open by default
        self._active_runners = 0
        self._pause_observed = False
        self._stopping_error = ""
        self._pause_reason = ""
        self._rate_limited_failures = 0
        self._rate_limited_retried = set()
        self._admitted_limit = max(1, self.concurrency_limit)
        self._in_flight = 0
        self._launch_seq = 0
        self._cut_after_seq = 0
        self._cooldown_until = 0.0
        self._cooldown_step = 0.0
        self._slot_freed = asyncio.Condition()
        self._next_launch_at = 0.0
        self._launch_lock = asyncio.Lock()
        self._update_record_status(task_id, TaskStatus.RUNNING)

        await self._drive(task_id, pending)

        result = self._finalize(
            task_id, stopped=self._stop_event.is_set(), paused=self._pause_observed
        )
        self._run_returned = True
        return result

    async def rerun_failed(self, task_id: str) -> TaskSnapshot:
        """Reset every FAILED subtask to PENDING, then :meth:`run`."""

        for subtask in self.cache.load_subtasks(task_id):
            if subtask.status is SubtaskStatus.FAILED:
                self.cache.save_subtask(
                    replace(
                        subtask,
                        status=SubtaskStatus.PENDING,
                        last_error="",
                    )
                )
        return await self.run(task_id)

    async def _drive(self, task_id: str, pending: list[Subtask]) -> None:
        work_queue: asyncio.Queue[Subtask] = asyncio.Queue()
        for subtask in pending:
            work_queue.put_nowait(subtask)
        limiter = RpmLimiter(limit=self.rpm_limit)
        worker_count = min(max(1, self.concurrency_limit), len(pending))

        workers = [
            asyncio.create_task(self._worker_loop(task_id, work_queue, limiter))
            for _ in range(worker_count)
        ]
        stop_handler = asyncio.create_task(self._handle_stop(task_id, workers))
        pause_handler = asyncio.create_task(self._handle_pause(task_id, workers))

        try:
            await asyncio.gather(*workers, return_exceptions=True)
        finally:
            for handler in (stop_handler, pause_handler):
                handler.cancel()
                try:
                    await handler
                except asyncio.CancelledError:
                    pass

    async def _worker_loop(
        self,
        task_id: str,
        work_queue: asyncio.Queue[Subtask],
        limiter: RpmLimiter,
    ) -> None:
        while True:
            # A pause cancels workers waiting at the gate; they must not pick up the next chunk.
            if self._stop_event.is_set() or self._pause_observed:
                return
            try:
                subtask = work_queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            await self._execute_one(task_id, subtask, limiter, work_queue)

    async def _handle_stop(
        self, task_id: str, workers: list[asyncio.Task[None]]
    ) -> None:
        """Drain in-flight LLM calls before shutting down.

        Stop semantics — agreed with the user:

        - ``STOPPING`` flips immediately so the UI sees the transition.
        - No new LLM call fires after this point: workers waiting at
          the semaphore / pause gate / RPM limiter check
          ``_stop_event`` after each gate and self-exit without
          touching the runner. Workers that have already entered the
          LLM call (``_active_runners > 0``) finish naturally — we
          don't waste tokens the model already produced or roll those
          subtasks back to ``PENDING``.
        - Once every in-flight runner has settled, we cancel the
          workers still queued at a gate so ``asyncio.gather()`` can
          complete and ``run()`` returns. Those workers had not started
          their LLM call, so cancellation rolls back nothing.
        """

        await self._stop_event.wait()
        self._update_record_status(task_id, TaskStatus.STOPPING)
        # Wait up to ``stop_drain_seconds`` for in-flight LLM calls to
        # settle naturally. Once the deadline passes (or the count hits
        # zero) we cancel any remaining worker tasks so ``gather()`` can
        # complete and ``run()`` returns. Cancelled in-flight runners
        # roll back to PENDING so resume re-runs them.
        deadline = (
            asyncio.get_event_loop().time() + max(0.0, self.stop_drain_seconds)
            if self.stop_drain_seconds > 0
            else 0.0
        )
        while self._active_runners > 0:
            if self.stop_drain_seconds <= 0:
                break
            if asyncio.get_event_loop().time() >= deadline:
                break
            await asyncio.sleep(0.05)
        for worker in workers:
            if not worker.done():
                worker.cancel()

    async def _handle_pause(
        self, task_id: str, workers: list[asyncio.Task[None]]
    ) -> None:
        """When pause is requested, wait for in-flight runners to settle,
        flip status to ``PAUSED``, and cancel queued workers.

        Workers waiting at the pause gate are cancelled so the executor
        can exit cleanly; their subtasks remain in ``PENDING`` because
        no ``RUNNING`` write happened yet. Workers that already
        increment ``_active_runners`` finish their LLM call naturally
        (they are past the gate).
        """

        await self._pause_request.wait()
        if self._stop_event.is_set():
            return  # stop wins; let _handle_stop drive the shutdown.
        self._update_record_status(task_id, TaskStatus.PAUSING)
        # Wait for in-flight runners to drain.
        while self._active_runners > 0:
            await asyncio.sleep(0.05)
            if self._stop_event.is_set():
                return
        self._update_record_status(task_id, TaskStatus.PAUSED)
        self._pause_observed = True
        # Cancel workers still queued at the pause gate so the gather
        # can complete and ``run()`` returns.
        for worker in workers:
            if not worker.done():
                worker.cancel()

    async def _execute_one(
        self,
        task_id: str,
        subtask: Subtask,
        limiter: RpmLimiter,
        work_queue: asyncio.Queue[Subtask],
    ) -> None:
        if self._stop_event.is_set():
            return
        # Pause gate: workers waiting here have NOT started the LLM
        # call yet, so cancelling them rolls back nothing.
        try:
            await self._pause_gate.wait()
        except asyncio.CancelledError:
            return
        if self._stop_event.is_set():
            return
        try:
            await limiter.acquire()
        except asyncio.CancelledError:
            return
        if self._stop_event.is_set():
            return
        try:
            await self._pace_launch()
            await self._admit()
        except asyncio.CancelledError:
            return
        self._launch_seq += 1
        launch_seq = self._launch_seq
        try:
            await self._run_admitted(task_id, subtask, work_queue, launch_seq)
        finally:
            await self._release_slot()

    async def _run_admitted(
        self,
        task_id: str,
        subtask: Subtask,
        work_queue: asyncio.Queue[Subtask],
        launch_seq: int,
    ) -> None:
        if self._stop_event.is_set():
            return

        runner = self.runner
        prepare = getattr(runner, "prepare", None)
        if callable(prepare):
            try:
                runner = await prepare()
            except asyncio.CancelledError:
                return
            if self._stop_event.is_set() or self._pause_request.is_set():
                runner.close()
                return

        running = replace(
            subtask,
            status=SubtaskStatus.RUNNING,
            attempt_count=subtask.attempt_count + 1,
            started_at=self.clock(),
            last_error="",
            last_error_at="",
        )
        try:
            self.cache.save_subtask(running)
            self._fire_progress(task_id, running.id)
        except BaseException:
            if runner is not self.runner:
                runner.close()
            raise

        self._active_runners += 1
        try:
            try:
                with request_stop_scope(self._stop_event.is_set), request_log_scope(
                    self.cache,
                    task_id=task_id,
                    subtask_id=running.id,
                    subtask_attempt=running.attempt_count,
                    clock=self.clock,
                ):
                    if self.subtask_timeout_seconds > 0:
                        try:
                            result = await asyncio.wait_for(
                                runner.run(running),
                                timeout=self.subtask_timeout_seconds,
                            )
                        except TimeoutError as exc:
                            raise TimeoutError(
                                "Subtask exceeded "
                                f"{self.subtask_timeout_seconds:.0f}s timeout"
                            ) from exc
                    else:
                        result = await runner.run(running)
            except asyncio.CancelledError:
                # Stop requested while in-flight: leave the subtask in
                # PENDING so the next run picks it up. Re-raise so the
                # executor knows this worker did not complete naturally.
                rolled_back = replace(
                    running,
                    status=SubtaskStatus.PENDING,
                )
                self.cache.save_subtask(rolled_back)
                self._fire_progress(task_id, rolled_back.id)
                raise
            except Exception as exc:
                # Prefix the structured ``code`` (set by
                # LlmRequestError and subclasses) when present so the
                # frontend can localise without parsing the
                # human-readable message.
                failed_result = (
                    exc.result if isinstance(exc, SubtaskFailedWithResult) else None
                )
                code_prefix = ""
                code = getattr(exc, "code", None)
                if isinstance(code, str) and code:
                    code_prefix = f"[{code}] "
                if code in _TASK_PAUSING_ERROR_CODES:
                    self._back_off(launch_seq)
                    if running.id not in self._rate_limited_retried:
                        self._rate_limited_retried.add(running.id)
                        retry = replace(
                            running,
                            status=SubtaskStatus.PENDING,
                            last_error=f"{code_prefix}{type(exc).__name__}: {exc}",
                            last_error_at=self.clock(),
                            started_at="",
                        )
                        self.cache.save_subtask(retry)
                        self._fire_progress(task_id, retry.id)
                        work_queue.put_nowait(retry)
                        return
                failed = replace(
                    running,
                    status=SubtaskStatus.FAILED,
                    response_content=(
                        failed_result.response_content
                        if failed_result is not None
                        else running.response_content
                    ),
                    input_tokens=(
                        failed_result.input_tokens
                        if failed_result is not None
                        else running.input_tokens
                    ),
                    output_tokens=(
                        failed_result.output_tokens
                        if failed_result is not None
                        else running.output_tokens
                    ),
                    cached_input_tokens=(
                        failed_result.cached_input_tokens
                        if failed_result is not None
                        else running.cached_input_tokens
                    ),
                    route_profile_id=(
                        failed_result.route_profile_id
                        if failed_result is not None
                        else running.route_profile_id
                    ),
                    last_error=f"{code_prefix}{type(exc).__name__}: {exc}",
                    last_error_at=self.clock(),
                    started_at="",
                )
                self.cache.save_subtask(failed)
                self._fire_progress(task_id, failed.id)
                if code in _TASK_STOPPING_ERROR_CODES and not self._stopping_error:
                    self._stopping_error = failed.last_error
                    self.request_stop()
                if code in _TASK_PAUSING_ERROR_CODES:
                    self._rate_limited_failures += 1
                    if (
                        self._rate_limited_failures >= RATE_LIMIT_PAUSE_THRESHOLD
                        and not self._pause_reason
                    ):
                        self._pause_reason = failed.last_error
                        self.request_pause()
                return

            completed = replace(
                running,
                status=SubtaskStatus.COMPLETED,
                response_content=result.response_content,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                cached_input_tokens=result.cached_input_tokens,
                route_profile_id=result.route_profile_id,
                last_error="",
                started_at="",
            )
            self.cache.save_subtask(completed)
            self._fire_progress(task_id, completed.id)
            self._recover_after_success()
        finally:
            self._active_runners -= 1
            if runner is not self.runner:
                runner.close()

    async def _admit(self) -> None:
        while True:
            wait_for = self._cooldown_until - self.launch_clock()
            if wait_for > 0:
                await self.launch_sleep(wait_for)
                continue
            if self._in_flight < self._admitted_limit:
                self._in_flight += 1
                return
            async with self._slot_freed:
                await self._slot_freed.wait()

    async def _release_slot(self) -> None:
        self._in_flight -= 1
        async with self._slot_freed:
            self._slot_freed.notify_all()

    def _back_off(self, launch_seq: int) -> None:
        # One cut per wave: replies from requests launched before the last cut say nothing new.
        if launch_seq <= self._cut_after_seq:
            return
        self._cut_after_seq = self._launch_seq
        self._admitted_limit = max(1, self._admitted_limit // 2)
        base = max(0.0, self.rate_limit_cooldown_seconds)
        self._cooldown_step = (
            min(self._cooldown_step * 2, RATE_LIMIT_MAX_COOLDOWN_SECONDS) if self._cooldown_step else base
        )
        self._cooldown_until = self.launch_clock() + self._cooldown_step

    def _recover_after_success(self) -> None:
        self._cooldown_step = 0.0
        if self._admitted_limit < max(1, self.concurrency_limit):
            self._admitted_limit += 1

    async def _pace_launch(self) -> None:
        spacing = max(0.0, self.launch_spacing_seconds)
        if spacing <= 0:
            return
        async with self._launch_lock:
            now = self.launch_clock()
            wait_for = self._next_launch_at - now
            if wait_for > 0:
                await self.launch_sleep(wait_for)
                now = self.launch_clock()
            self._next_launch_at = max(now, self._next_launch_at) + spacing

    def _update_record_status(self, task_id: str, status: TaskStatus) -> None:
        record = self.cache.load_record(task_id)
        if record.status is status:
            return
        now = self.clock()
        self.cache.save_task(
            replace(
                record,
                status=status,
                updated_at=now,
                metadata=self._with_pause_reason(
                    runtime_metadata_for_status(record, status, now), status
                ),
            )
        )

    def _with_pause_reason(
        self, metadata: dict[str, object], status: TaskStatus
    ) -> dict[str, object]:
        if status is TaskStatus.PAUSED and self._pause_reason:
            metadata["pause_reason"] = self._pause_reason
        else:
            metadata.pop("pause_reason", None)
        return metadata

    def _finalize(
        self, task_id: str, *, stopped: bool, paused: bool
    ) -> TaskSnapshot:
        snapshot = self.cache.load(task_id)
        if not stopped and not paused:
            repaired = False
            for subtask in snapshot.subtasks:
                if subtask.status is SubtaskStatus.PENDING:
                    self.cache.save_subtask(
                        replace(
                            subtask,
                            status=SubtaskStatus.FAILED,
                            last_error=(
                                "[executor.dangling_pending] "
                                "Executor finished while this subtask was still pending."
                            ),
                            last_error_at=self.clock(),
                        )
                    )
                    repaired = True
            if repaired:
                snapshot = self.cache.load(task_id)
        progress = snapshot.progress()
        # Stop wins over pause if both fired.
        if self._stopping_error:
            final = TaskStatus.FAILED
        elif stopped:
            final = TaskStatus.STOPPED
        elif paused:
            final = TaskStatus.PAUSED
        elif progress.failed > 0 and progress.pending == 0 and progress.running == 0:
            final = TaskStatus.FAILED
        elif progress.pending == 0 and progress.running == 0 and progress.failed == 0:
            final = TaskStatus.COMPLETED
        else:
            # Mixed terminal/non-terminal — keep current status.
            return snapshot
        now = self.clock()
        metadata = self._with_pause_reason(
            runtime_metadata_for_status(snapshot.record, final, now), final
        )
        if self._stopping_error:
            metadata["last_error"] = self._stopping_error
        self.cache.save_task(
            replace(
                snapshot.record,
                status=final,
                updated_at=now,
                metadata=metadata,
            )
        )
        return self.cache.load(task_id)

    def _fire_progress(self, task_id: str, subtask_id: str) -> None:
        if self.progress is None:
            return
        snapshot = self.cache.load(task_id)
        try:
            self.progress(
                ProgressEvent(
                    snapshot=snapshot,
                    changed_subtask_id=subtask_id,
                    timestamp=self.clock(),
                )
            )
        except Exception:  # pragma: no cover — listener errors must not break runtime
            pass


__all__ = [
    "ProgressEvent",
    "ProgressListener",
    "SubtaskResult",
    "SubtaskRunner",
    "TaskExecutor",
]
