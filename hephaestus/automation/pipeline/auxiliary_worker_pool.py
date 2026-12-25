"""Closed worker lane for host learning and terminal cleanup."""

from __future__ import annotations

import queue
import subprocess
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace

from hephaestus.automation.athena_jobs import (
    AthenaSkillExecutor,
    AthenaSkillJob,
    AthenaSkillResult,
    athena_workspace_lease,
    cleanup_athena_workspace,
)
from hephaestus.automation.mnemosyne.delivery import valid_delivery_receipt
from hephaestus.git.source_worktree import _PreparationDeadline
from hephaestus.utils import subprocess_registry

from .git_jobs import GitJob
from .job_results import JobHandle, JobResult
from .worker_completion import resolve_worker_future

AuxiliaryJob = AthenaSkillJob | GitJob
CleanupRunner = Callable[[GitJob], JobResult]
_CLEANUP_OPS = frozenset({"remove_worktree", "cleanup_impl_lane", "release_branch_reservation"})


class AuxiliaryWorkerPool:
    """Execute a strict auxiliary-job allowlist on independent threads."""

    def __init__(
        self,
        *,
        size: int,
        shutdown: threading.Event,
        completion_q: queue.Queue[tuple[JobHandle, JobResult]],
        athena_skill_executor: AthenaSkillExecutor | None,
        cleanup_runner: CleanupRunner | None = None,
    ) -> None:
        """Create a bounded host-only executor."""
        if size < 1:
            raise ValueError("auxiliary worker size must be positive")
        self._shutdown = shutdown
        self._completion_q = completion_q
        self.completion_q = completion_q
        self._athena_skill_executor = athena_skill_executor
        self._cleanup_runner = cleanup_runner
        self._executor = ThreadPoolExecutor(
            max_workers=size,
            thread_name_prefix="hephaestus-learning-worker-",
        )
        self._completion_wakeup: threading.Event | None = None
        self._completion_saturation: threading.Event | None = None
        self._futures: set[Future[JobResult]] = set()
        self._futures_guard = threading.Lock()

    def set_completion_notifiers(
        self, *, wakeup: threading.Event, saturation: threading.Event
    ) -> None:
        """Install coordinator latches without adding a data channel."""
        self._completion_wakeup = wakeup
        self._completion_saturation = saturation

    def submit(self, job: object, on_done_state: str) -> JobHandle:
        """Submit one allowlisted auxiliary job."""
        if isinstance(job, AthenaSkillJob):
            if job.request.kind != "learn":
                raise TypeError("auxiliary worker pool accepts only Athena learn jobs")
            if self._athena_skill_executor is None:
                raise RuntimeError("auxiliary learning is disabled")
        elif isinstance(job, GitJob):
            if job.op not in _CLEANUP_OPS:
                raise TypeError("auxiliary worker pool accepts only cleanup Git jobs")
        else:
            raise TypeError(f"auxiliary worker pool does not accept {type(job).__name__}")
        handle = JobHandle(job=job, on_done_state=on_done_state)
        future = self._executor.submit(self._run, job)
        with self._futures_guard:
            self._futures.add(future)
        future.add_done_callback(lambda completed: self._publish(handle, completed))
        return handle

    def _run(self, job: AuxiliaryJob) -> JobResult:
        start = time.monotonic()
        if self._shutdown.is_set():
            result = JobResult(ok=False, interrupted=True, error="interrupted_before_start")
            return self._cleanup_cancelled_learning(job, result)
        host_started = False
        try:
            if isinstance(job, AthenaSkillJob):
                result, host_started = self._run_learning(job, start)
            else:
                if self._cleanup_runner is None:
                    raise RuntimeError("cleanup job submitted without a cleanup runner")
                result = self._cleanup_runner(job)
        except (Exception, KeyboardInterrupt, SystemExit, GeneratorExit) as exc:
            result = JobResult(
                ok=False,
                interrupted=host_started,
                error=f"{type(exc).__name__}: {exc}",
            )
        if self._shutdown.is_set() and not (
            isinstance(job, AthenaSkillJob)
            and isinstance(result.value, AthenaSkillResult)
            and result.value.ok
            and valid_delivery_receipt(result.value.delivery_receipt)
        ):
            if isinstance(job, AthenaSkillJob) and not host_started:
                result = replace(
                    result,
                    error="interrupted_before_start",
                    stderr_tail=result.error or "",
                )
            result = replace(result, ok=False, interrupted=True)
        return replace(
            result,
            duration_s=time.monotonic() - start,
            worker_id=threading.current_thread().name,
        )

    def _run_learning(self, job: AthenaSkillJob, start: float) -> tuple[JobResult, bool]:
        """Run one learning delivery and always release its exact workspace."""
        if self._athena_skill_executor is None:
            raise RuntimeError("auxiliary learning is disabled")
        deadline = _PreparationDeadline(start + job.timeout_s, time.monotonic, self._shutdown)
        host_started = False
        value: AthenaSkillResult | None = None
        execution_error: BaseException | None = None
        try:
            with athena_workspace_lease(job, deadline=deadline):
                remaining = int(deadline.remaining())
                if remaining <= 0:
                    raise subprocess.TimeoutExpired("Athena operation deadline", 0)
                host_started = True
                value = self._athena_skill_executor.execute(
                    replace(job.request, timeout_s=remaining)
                )
        except (Exception, KeyboardInterrupt, SystemExit, GeneratorExit) as exc:
            execution_error = exc

        cleanup_error = self._learning_cleanup_error(job)
        if execution_error is not None:
            return (
                JobResult(
                    ok=False,
                    interrupted=host_started,
                    error=f"{type(execution_error).__name__}: {execution_error}",
                    stderr_tail=cleanup_error or "",
                ),
                host_started,
            )
        if value is None:
            raise RuntimeError("auxiliary learning returned no result")
        if cleanup_error is not None:
            if value.ok:
                return JobResult(ok=False, value=value, error=cleanup_error), host_started
            return (
                JobResult(ok=False, value=value, error=value.error, stderr_tail=cleanup_error),
                host_started,
            )
        return JobResult(ok=value.ok, value=value, error=value.error), host_started

    @staticmethod
    def _learning_cleanup_error(job: AthenaSkillJob) -> str | None:
        """Return a stable cleanup failure without discarding its cause."""
        try:
            cleanup_athena_workspace(job)
        except (Exception, KeyboardInterrupt, SystemExit, GeneratorExit) as exc:
            return f"learning_workspace_cleanup_failed: {type(exc).__name__}: {exc}"
        return None

    @classmethod
    def _cleanup_cancelled_learning(cls, job: object, result: JobResult) -> JobResult:
        """Release a prepared workspace when its host job did not start."""
        if not isinstance(job, AthenaSkillJob):
            return result
        cleanup_error = cls._learning_cleanup_error(job)
        if cleanup_error is None:
            return result
        return replace(result, stderr_tail=cleanup_error)

    def _publish(self, handle: JobHandle, future: Future[JobResult]) -> None:
        result = resolve_worker_future(
            future,
            crash_result=lambda error: JobResult(
                ok=False,
                error=f"worker_crash: {type(error).__name__}: {error}",
            ),
            cancelled_result=JobResult(
                ok=False,
                interrupted=True,
                error="interrupted_before_start",
            ),
        )
        if result.error == "interrupted_before_start":
            result = self._cleanup_cancelled_learning(handle.job, result)
        with self._futures_guard:
            self._futures.discard(future)
        try:
            self._completion_q.put_nowait((handle, result))
        except queue.Full:
            if self._completion_saturation is not None:
                self._completion_saturation.set()
        finally:
            if self._completion_wakeup is not None:
                self._completion_wakeup.set()

    def shutdown(self, *, mark_interrupted: bool = True) -> None:
        """Stop pending work and wait for active work after an interruption.

        The learning lane owns the same child process groups as the main lane,
        so an interrupted shutdown applies the same bounded contract (#2966):
        ``SIGTERM``, a bounded wait, then ``SIGKILL`` for each survivor.
        """
        if mark_interrupted:
            self._shutdown.set()
            subprocess_registry.begin_shutdown()
        if self._athena_skill_executor is not None:
            self._athena_skill_executor.cancel()
        with self._futures_guard:
            futures = tuple(self._futures)
        for future in futures:
            future.cancel()
        if mark_interrupted:
            subprocess_registry.escalate(subprocess_registry.TERM_GRACE_S)
        self._executor.shutdown(wait=mark_interrupted, cancel_futures=True)
        if mark_interrupted:
            subprocess_registry.force_kill()
