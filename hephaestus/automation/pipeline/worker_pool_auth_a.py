"""Helpers extracted from worker_pool.py: auth_a."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import cast

import hephaestus.git.git_utils as git_utils
import hephaestus.utils.subprocess_registry as subprocess_registry
from hephaestus.automation.pipeline.diagnostics import (
    _JOB_RESULT_ERROR_MAX as _ERR_MAX,
    _JOB_RESULT_TAIL as _TAIL,
    bounded_pipeline_diagnostic,
)
from hephaestus.automation.pipeline.host_verification_pyxis import (
    pyxis_help_supports_container_execution as _pyxis_help_supports_container_execution,
)
from hephaestus.automation.pipeline.jobs import (
    JobResult,
)
from hephaestus.automation.repository_validation_runtime import (
    AdmittedRuntime,
)

from .worker_pool_auth_b import _trusted_executable
from .worker_pool_environment_b import (
    _repository_validation_output,
)
from .worker_pool_errors import _HostVerificationBoundaryError
from .worker_pool_host import (
    _HOST_VERIFICATION_DIAGNOSTIC_PROCESSING_MAX_BYTES,
    _HOST_VERIFICATION_POLL_S,
    _HOST_VERIFICATION_SCRATCH_MAX_BYTES,
    _HOST_VERIFICATION_SETUP_TIMEOUT_S,
)
from .worker_pool_sealed_runtime import (
    _linux_resource_limited_command,
)
from .worker_pool_verification import _host_verification_env


def _prepare_host_output_aliases(
    source: Path, scratch: Path, *, repository_runtime: AdmittedRuntime | None = None
) -> None:
    """Route the generic ignored build output into bounded scratch.

    Pi smoke tests deliberately reject symlinked artifact roots.  Their
    ``pi-smoke-logs`` directory is instead a second quota-backed volume mounted
    directly at that source path by :func:`_quota_backed_pi_smoke_logs`.
    """
    alias = source / "build"
    if alias.exists() or alias.is_symlink():
        raise _HostVerificationBoundaryError("host_verification_output_alias_conflict")
    coverage_alias = source / "coverage.xml"
    if coverage_alias.exists() or coverage_alias.is_symlink():
        raise _HostVerificationBoundaryError("host_verification_output_alias_conflict")
    try:
        target = scratch / "build"
        target.mkdir()
        alias.symlink_to(target, target_is_directory=True)
        coverage_target = scratch / "coverage.xml"
        # Keep the source-tree alias non-dangling while pytest is still
        # running. Repository inventory tests may encounter it before the
        # coverage plugin writes its final report.
        coverage_target.touch(mode=0o600)
        coverage_alias.symlink_to(coverage_target)
    except OSError as exc:
        raise _HostVerificationBoundaryError("host_verification_output_alias_failed") from exc

    if repository_runtime is not None:
        _repository_validation_output(source, scratch)


def _scratch_usage_exceeds_limit(scratch: Path) -> bool:
    """Return whether the PR-visible writable tree crossed its fixed quota."""
    total = 0
    for root, directories, filenames in os.walk(scratch, followlinks=False):
        for name in (*directories, *filenames):
            try:
                stat_result = (Path(root) / name).lstat()
            except OSError:
                continue
            total += stat_result.st_size
            if total > _HOST_VERIFICATION_SCRATCH_MAX_BYTES:
                return True
    return False


def _tail_file(path: Path) -> str:
    """Read a bounded diagnostic tail from a resource-limited child log."""
    try:
        with path.open("rb") as output:
            output.seek(0, os.SEEK_END)
            size = output.tell()
            start = max(size - _HOST_VERIFICATION_DIAGNOSTIC_PROCESSING_MAX_BYTES, 0)
            output.seek(start)
            return bounded_pipeline_diagnostic(
                output.read(_HOST_VERIFICATION_DIAGNOSTIC_PROCESSING_MAX_BYTES),
                limit=_TAIL,
                prefix_truncated=start > 0,
            )
    except OSError:
        return ""


def _pyxis_runtime_available(*, shutdown: threading.Event) -> bool:
    """Check runtime capability without starting candidate code."""
    executable = _trusted_executable("srun", path="/usr/local/bin:/usr/bin:/bin")
    if executable is None or shutdown.is_set():
        return False
    try:
        root = Path.cwd() / "build" / "host-verification-preflight"
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as directory:
            scratch = Path(directory)
            environment = _host_verification_env(scratch, executable, Path(sys.prefix))
            argv = (executable, "--help")
            result = _run_bounded_host_command(
                _linux_resource_limited_command(argv, timeout_s=_HOST_VERIFICATION_SETUP_TIMEOUT_S),
                validation_argv=argv,
                source=scratch,
                scratch=scratch,
                environment=environment,
                timeout_s=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
                shutdown=shutdown,
            )
            if not result.ok:
                return False
            with (scratch / "outputs" / "stdout.log").open("rb") as output:
                help_bytes = output.read(65_537)
            if len(help_bytes) > 65_536:
                return False
            return _pyxis_help_supports_container_execution(help_bytes.decode("utf-8"))
    except (OSError, ValueError):
        return False


def _confirmed_pytest_failure(returncode: int, stdout: str, stderr: str) -> bool:
    """Return whether the fixed pytest command, not its runner, failed.

    ``sandbox-exec``/UV/bootstrap errors also surface as nonzero exits.  Only
    pytest's normal test-failure exit code plus either supported terminal
    summary format is safe to send to the implementation agent as a
    code-remediation task.
    """
    transcript = f"{stdout}\n{stderr}"
    return returncode == 1 and bool(
        re.search(
            r"(?m)^(?:=+ .*?\b[1-9]\d* failed\b.*?\bin [0-9.]+s =+|"
            r"[1-9]\d* failed(?:, [^\n]*)? in [0-9.]+s"
            r"(?: \(\d+:\d{2}(?::\d{2})?\))?)$",
            transcript,
        )
    )


def _host_validation_failure_kind(
    argv: tuple[str, ...], returncode: int, stdout: str, stderr: str
) -> str:
    """Classify fixed-tool failures without mistaking bootstrap faults for code work."""
    transcript = f"{stdout}\n{stderr}"
    if _confirmed_pytest_failure(returncode, stdout, stderr):
        return "validation"
    if len(argv) >= 3 and argv[:2] == ("uv", "run"):
        tool = argv[2]
        if (
            tool == "ruff"
            and returncode == 1
            and re.search(
                r"(?m)^(?:Found |Would reformat |unformatted: |"
                r"[1-9]\d* files? would be reformatted$)",
                transcript,
            )
        ):
            return "validation"
        if (
            tool == "mypy"
            and returncode == 1
            and re.search(r"(?m)^Found [1-9]\d* errors? in \d+ files?", transcript)
        ):
            return "validation"
    return "runner"


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    """Terminate a host-verification process tree after a hard boundary breach."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except OSError:
        process.kill()


def _run_bounded_host_command(
    command: tuple[str, ...],
    *,
    validation_argv: tuple[str, ...],
    source: Path,
    scratch: Path,
    environment: dict[str, str],
    timeout_s: int,
    shutdown: threading.Event,
    additional_writable_paths: tuple[Path, ...] = (),
    pre_launch: Callable[[], None] | None = None,
) -> JobResult:
    """Run the sandboxed child with bounded files, time, and scratch usage."""
    output = scratch / "outputs"
    output.mkdir()
    stdout_path = output / "stdout.log"
    stderr_path = output / "stderr.log"
    try:
        deadline = time.monotonic() + cast(float, git_utils.remaining_operation_timeout(timeout_s))
        with (
            git_utils.operation_deadline(deadline, shutdown=shutdown),
            stdout_path.open("wb") as stdout,
            stderr_path.open("wb") as stderr,
        ):
            git_utils.remaining_operation_timeout(timeout_s)
            if pre_launch is not None:
                pre_launch()
            git_utils.remaining_operation_timeout(timeout_s)
            process = subprocess.Popen(
                command,
                cwd=str(source),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            resource_breach = False
            with subprocess_registry.track_process_group(process.pid):
                while process.poll() is None:
                    if shutdown.is_set():
                        _terminate_process_group(process)
                        process.wait()
                        return JobResult(
                            ok=False,
                            error="interrupted",
                            value={"failure_kind": "runner"},
                            interrupted=True,
                        )
                    if any(
                        _scratch_usage_exceeds_limit(writable_path)
                        for writable_path in (scratch, *additional_writable_paths)
                    ):
                        resource_breach = True
                        _terminate_process_group(process)
                        break
                    if time.monotonic() >= deadline:
                        _terminate_process_group(process)
                        process.wait()
                        return JobResult(
                            ok=False,
                            error="timeout",
                            value={"failure_kind": "validation"},
                        )
                    time.sleep(_HOST_VERIFICATION_POLL_S)
                process.wait()
        stdout_tail = _tail_file(stdout_path)
        stderr_tail = _tail_file(stderr_path)
        if resource_breach:
            return JobResult(
                ok=False,
                error="host_verification_resource_limit_exceeded",
                value={"failure_kind": "runner"},
                stdout_tail=stdout_tail,
                stderr_tail=stderr_tail,
            )
        failure_kind = (
            "none"
            if process.returncode == 0
            else _host_validation_failure_kind(
                validation_argv, process.returncode, stdout_tail, stderr_tail
            )
        )
        return JobResult(
            ok=process.returncode == 0,
            value={"failure_kind": failure_kind},
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
            error=None if process.returncode == 0 else f"rc={process.returncode}",
        )
    except subprocess.TimeoutExpired:
        return JobResult(ok=False, error="timeout", value={"failure_kind": "validation"})
    except InterruptedError:
        return JobResult(
            ok=False, error="interrupted", value={"failure_kind": "runner"}, interrupted=True
        )
    except OSError as exc:
        return JobResult(
            ok=False,
            error=f"host_verification_failed: {exc!s}"[:_ERR_MAX],
            value={"failure_kind": "runner"},
        )
