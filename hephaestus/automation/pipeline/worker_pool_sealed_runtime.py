"""Helpers extracted from worker_pool.py: sealed_runtime."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
from collections.abc import Iterator
from contextlib import (
    contextmanager,
)
from pathlib import Path
from typing import cast

import hephaestus.git.git_utils as git_utils
from hephaestus.automation.host_capabilities import (
    quota_backed_volume,
)
from hephaestus.automation.pipeline.host_verification_pyxis import (
    HOST_VERIFICATION_CPU_MAX_S as _HOST_VERIFICATION_CPU_MAX_S,
    HOST_VERIFICATION_OPEN_FILES_MAX as _HOST_VERIFICATION_OPEN_FILES_MAX,
    HOST_VERIFICATION_OUTPUT_FILE_MAX_BLOCKS as _HOST_VERIFICATION_OUTPUT_FILE_MAX_BLOCKS,
    HOST_VERIFICATION_PROCESS_HEADROOM as _HOST_VERIFICATION_PROCESS_HEADROOM,
)
from hephaestus.git.runtime import (
    current_operation_shutdown,
)
from hephaestus.io.utils import write_secure
from hephaestus.utils.file_lock import LockUnavailableError

from .worker_pool_errors import _HostVerificationBoundaryError
from .worker_pool_git_exec import _sandbox_string
from .worker_pool_host import (
    _HOST_RUNTIME_CACHE_DIRNAME,
    _HOST_VERIFICATION_SCRATCH_MAX_BYTES,
    _HOST_VERIFICATION_SETUP_TIMEOUT_S,
    _LINUX_RESOURCE_LIMIT_BOOTSTRAP,
    _active_process_count,
)
from .worker_pool_locks import _interruptible_file_lock
from .worker_pool_verification import (
    _host_runtime_fingerprint,
    _is_sealed_runtime_cache,
    _remove_corrupted_sealed_runtime,
    _rewrite_runtime_launchers,
    _seal_host_runtime,
    _sealed_runtime_manifest,
    _sealed_runtime_marker,
    _sealed_runtime_marker_matches,
    _write_sealed_runtime_manifest,
)


def _verifier_owned_runtime_environment(checkout: Path) -> Path:
    """Return a read-only runtime outside the mutable review checkout.

    The worker environment can be inside or outside the checkout.  In either
    case, snapshot it once into the user-private temp area, seal it, and use
    only that external copy for immutable host validation.  This prevents the
    sandboxed command from resolving a live worker ``.venv`` path and ensures
    the verifier has one consistent read-only runtime contract.
    """
    from hephaestus.automation.runtime_diagnostics import require_virtual_environment

    runtime = Path(sys.prefix).resolve()
    try:
        require_virtual_environment(runtime)
    except RuntimeError as exc:
        raise _HostVerificationBoundaryError(str(exc)) from exc
    try:
        checkout.resolve()
    except OSError as exc:
        raise _HostVerificationBoundaryError("host_verification_runtime_unavailable") from exc

    cache_root = Path(tempfile.gettempdir()) / _HOST_RUNTIME_CACHE_DIRNAME
    if cache_root.is_symlink():
        raise _HostVerificationBoundaryError("host_verification_runtime_cache_unsafe")
    cache_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    cache_root.chmod(0o700)
    target = cache_root / _host_runtime_fingerprint(runtime)
    if _is_sealed_runtime_cache(target):
        return target
    lock_path = cache_root / f"{target.name}.lock"
    preparation_step = "lock"
    try:
        with _interruptible_file_lock(
            lock_path,
            shutdown=current_operation_shutdown() or threading.Event(),
            timeout_s=float(cast(float, git_utils.remaining_operation_timeout(45))),
        ):
            if _is_sealed_runtime_cache(target):
                return target
            if target.exists() or target.is_symlink():
                if _sealed_runtime_marker_matches(target):
                    _remove_corrupted_sealed_runtime(target)
                else:
                    raise _HostVerificationBoundaryError("host_verification_runtime_cache_unsafe")
            preparation_step = "staging"
            staging = Path(tempfile.mkdtemp(prefix="runtime-", dir=cache_root))
            copied = staging / "environment"
            try:
                # A uv environment's Python launcher is commonly an absolute
                # symlink. Preserve the environment boundary by dereferencing
                # it into the cache; otherwise UV resolves it back to the
                # mutable host interpreter rather than this sealed snapshot.
                preparation_step = "copy"
                shutil.copytree(runtime, copied, symlinks=False)
                preparation_step = "publish"
                copied.replace(target)
                try:
                    preparation_step = "launchers"
                    _rewrite_runtime_launchers(target, runtime)
                    preparation_step = "manifest"
                    _write_sealed_runtime_manifest(target)
                    preparation_step = "seal"
                    _seal_host_runtime(target)
                    write_secure(
                        _sealed_runtime_marker(target),
                        f"{target.name}\n",
                        permissions=0o400,
                    )
                    if not _is_sealed_runtime_cache(target):
                        raise OSError("sealed runtime cache failed validation")
                except OSError:
                    _sealed_runtime_manifest(target).unlink(missing_ok=True)
                    _sealed_runtime_marker(target).unlink(missing_ok=True)
                    shutil.rmtree(target, ignore_errors=True)
                    raise
            finally:
                shutil.rmtree(staging, ignore_errors=True)
    except _HostVerificationBoundaryError:
        raise
    except (OSError, RuntimeError, LockUnavailableError) as exc:
        raise _HostVerificationBoundaryError(
            "host_verification_runtime_prepare_failed: "
            f"step={preparation_step} cause={type(exc).__name__}"
        ) from exc
    return target


def _host_verification_profile(
    *,
    source: Path,
    scratch: Path,
    runtime_environment: Path,
    git_metadata: Path,
    pi_smoke_logs: Path,
    executable: Path,
    git_executable: Path,
    git_exec_path: Path,
    git_system_config: Path,
) -> str:
    """Build the macOS profile; only the declared scratch tree is writable."""
    allowed_roots = (
        Path("/bin"),
        Path("/sbin"),
        Path("/usr"),
        Path("/System"),
        Path("/opt/homebrew"),
        Path("/usr/local"),
    )
    canonical_tmp = Path(os.path.sep) / "tmp"
    return "\n".join(
        (
            "(version 1)",
            "(deny default)",
            # ``system.sb`` supplies the macOS runtime IPC, loader, and
            # device-read allowances needed even by /usr/bin/true. It does
            # not grant user-workspace writes; this profile still grants
            # writes only to the disposable scratch directory below.
            '(import "system.sb")',
            "(allow process*)",
            # Every process in this one-off sandbox instance belongs to the
            # verifier command. Permit process-group cleanup across descendants
            # without granting signals to unrelated host processes.
            "(allow signal (target same-sandbox))",
            # Python multiprocessing names its spawned semaphores ``/mp-``.
            # Limit cross-process synchronization to that private namespace.
            '(allow ipc-posix-sem (ipc-posix-name-prefix "/mp-"))',
            "(allow file-read*",
            f'  (subpath "{_sandbox_string(source)}")',
            f'  (subpath "{_sandbox_string(scratch)}")',
            f'  (subpath "{_sandbox_string(runtime_environment)}")',
            f'  (subpath "{_sandbox_string(git_metadata)}")',
            f'  (subpath "{_sandbox_string(pi_smoke_logs)}")',
            f'  (literal "{_sandbox_string(executable)}")',
            f'  (literal "{_sandbox_string(git_executable)}")',
            f'  (subpath "{_sandbox_string(git_exec_path)}")',
            f'  (literal "{_sandbox_string(git_system_config)}")',
            *(f'  (subpath "{_sandbox_string(root)}")' for root in allowed_roots),
            ")",
            # ``getcwd`` and dynamic-loader path checks need metadata on the
            # ancestors of the explicitly allowed paths, not read access to
            # their contents. Without these, macOS reports a nonexistent CWD.
            *(
                f'(allow file-read-metadata (path-ancestors "{_sandbox_string(path)}"))'
                for path in (
                    source,
                    scratch,
                    runtime_environment,
                    git_metadata,
                    pi_smoke_logs,
                    executable,
                    git_executable,
                    git_exec_path,
                    git_system_config,
                )
            ),
            # A secure descriptor walk opens each directory from the root to
            # the scratch path. Permit directory read data only on this exact
            # ancestor chain. The scratch subtree rule supplies later access.
            f'(allow file-read-data (path-ancestors "{_sandbox_string(scratch)}"))',
            # Tests and validation helpers commonly use the stable ``/tmp``
            # spelling for inert fixture paths.  macOS resolves that symlink
            # through ``/private/tmp`` before a mocked boundary can observe
            # it, so permit metadata for the directory itself without
            # granting reads of its contents.
            f'(allow file-read-metadata (literal "{_sandbox_string(canonical_tmp)}"))',
            f'(allow file-write* (subpath "{_sandbox_string(scratch)}"))',
            f'(allow file-write* (subpath "{_sandbox_string(pi_smoke_logs)}"))',
            # Permit Unix socket creation. Limit its bind path to scratch.
            "(allow system-socket (socket-domain AF_UNIX))",
            f'(allow network-bind (local unix-socket (subpath "{_sandbox_string(scratch)}")))',
            "(deny network-inbound)",
            "(deny network-outbound)",
        )
    )


def _host_verification_command(
    *,
    argv: tuple[str, ...],
    source: Path,
    scratch: Path,
    runtime_environment: Path,
    git_metadata: Path,
    pi_smoke_logs: Path,
    git_executable: Path,
    git_exec_path: Path,
    git_system_config: Path,
) -> tuple[str, ...]:
    """Return a command that denies network access and host writes to PR code.

    A disposable Git archive protects the reviewer checkout, but it is not a
    complete trust boundary by itself: test code could still access the host.
    On supported macOS hosts, ``sandbox-exec`` supplies the remaining boundary
    (no inbound or outbound network access, read-only source, write access
    only to ``scratch``). The profile permits a Unix socket bind only in
    ``scratch``. We fail closed when that primitive is unavailable rather than
    quietly widen a reviewer-stage capability.
    """
    if sys.platform != "darwin":
        raise _HostVerificationBoundaryError("unsupported_host_verification_boundary")

    sandbox_exec = Path("/usr/bin/sandbox-exec")
    if not sandbox_exec.is_file() or not os.access(sandbox_exec, os.X_OK):
        raise _HostVerificationBoundaryError("host_verification_boundary_unavailable")

    executable = Path(argv[0])
    profile = scratch / "host-verification.sb"
    write_secure(
        profile,
        _host_verification_profile(
            source=source,
            scratch=scratch,
            runtime_environment=runtime_environment,
            git_metadata=git_metadata,
            pi_smoke_logs=pi_smoke_logs,
            executable=executable,
            git_executable=git_executable,
            git_exec_path=git_exec_path,
            git_system_config=git_system_config,
        ),
    )
    # Start through a constant trusted shell so resource limits are inherited
    # by ``sandbox-exec`` and every process launched by UV/pytest. Some macOS
    # launch contexts reject unprivileged hard-limit changes, so this local
    # boundary deliberately lowers the macOS-supported soft CPU and
    # output-file limits. The process cap is the host's live baseline plus a
    # fixed small headroom, so the verifier can spawn tools without removing
    # a per-PR bound. The separately mounted scratch volume remains the
    # non-bypassable disk quota. No PR text enters the shell program; the
    # fixed argv follows the ``--`` sentinel.
    limits = (
        "set -e; "
        'limit() { hard=$(ulimit -H "$1"); target=$2; '
        'if [ "$hard" != unlimited ] && [ "$hard" -lt "$target" ]; then target=$hard; fi; '
        'ulimit -S "$1" "$target"; }; '
        f"limit -t {_HOST_VERIFICATION_CPU_MAX_S}; "
        f"limit -f {_HOST_VERIFICATION_OUTPUT_FILE_MAX_BLOCKS}; "
        'active=$(/bin/ps -u "$(/usr/bin/id -u)" -o pid= | /usr/bin/wc -l | /usr/bin/tr -d " "); '
        f'limit -u "$((active + {_HOST_VERIFICATION_PROCESS_HEADROOM}))"; '
        'exec "$@"'
    )
    return (
        "/bin/sh",
        "-c",
        limits,
        "host-verification-limits",
        str(sandbox_exec),
        "-f",
        str(profile),
        *argv,
    )


def _linux_process_limit() -> int:
    """Return the live RLIMIT_NPROC ceiling used by Linux host verification.

    RLIMIT_NPROC is an absolute per-user ceiling on Linux. Add the fixed
    headroom to the live baseline so a busy shared host still lets the fixed
    command start its threads. An unreadable baseline fails closed; a low
    fallback ceiling would recreate the abort this wrapper prevents.
    """
    try:
        baseline = _active_process_count()
    except OSError as exc:
        raise _HostVerificationBoundaryError(
            "host_verification_process_baseline_unavailable"
        ) from exc
    return baseline + _HOST_VERIFICATION_PROCESS_HEADROOM


def _linux_resource_limited_command(command: tuple[str, ...], *, timeout_s: int) -> tuple[str, ...]:
    """Apply inherited Linux limits before Slurm dispatches the fixed command."""
    if timeout_s < 1:
        raise _HostVerificationBoundaryError("host_verification_timeout_invalid")
    cpu_limit = min(timeout_s, _HOST_VERIFICATION_CPU_MAX_S)
    process_limit = _linux_process_limit()
    return (
        sys.executable,
        "-I",
        "-S",
        "-c",
        _LINUX_RESOURCE_LIMIT_BOOTSTRAP,
        str(cpu_limit),
        str(_HOST_VERIFICATION_OUTPUT_FILE_MAX_BLOCKS * 512),
        str(process_limit),
        str(_HOST_VERIFICATION_OPEN_FILES_MAX),
        *command,
    )


@contextmanager
def _quota_backed_volume(root: Path, image_name: str, mountpoint: Path) -> Iterator[Path]:
    """Use the common quota lifecycle with the existing execution limits."""
    with quota_backed_volume(
        root,
        image_name,
        mountpoint,
        maximum_bytes=_HOST_VERIFICATION_SCRATCH_MAX_BYTES,
        timeout_s=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
        error_type=_HostVerificationBoundaryError,
    ) as mounted:
        yield mounted


@contextmanager
def _quota_backed_scratch(root: Path) -> Iterator[Path]:
    """Mount the general fixed-size scratch volume before PR code runs."""
    scratch = root / "scratch"
    scratch.mkdir()
    with _quota_backed_volume(root, "scratch.dmg", scratch) as mounted:
        yield mounted


@contextmanager
def _quota_backed_pi_smoke_logs(root: Path, source: Path) -> Iterator[Path]:
    """Mount Pi smoke logs directly at their validated non-symlink path."""
    logs = source / "pi-smoke-logs"
    logs.mkdir()
    with _quota_backed_volume(root, "pi-smoke-logs.dmg", logs) as mounted:
        yield mounted
