"""Helpers extracted from worker_pool.py: git_exec."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

from hephaestus.config.child_environments import (
    build_git_child_env,
)
from hephaestus.git.snapshot import (
    _run_bounded_git_output,
)

from .worker_pool_auth_b import _trusted_executable
from .worker_pool_errors import _HostVerificationBoundaryError
from .worker_pool_host import (
    _HOST_VERIFICATION_GIT_EXEC_OUTPUT_MAX_BYTES,
    _HOST_VERIFICATION_SETUP_TIMEOUT_S,
)


def _sandbox_string(path: Path) -> str:
    """Canonicalize and quote a filesystem path for a sandbox profile literal."""
    # macOS presents /var as a symlink to /private/var, but sandbox rules match
    # the physical path. A lexical temporary-directory path would otherwise
    # deny the declared snapshot's current working directory.
    return str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"')


_TRUSTED_GIT_EXEC_ROOTS = (
    Path("/Library/Developer/CommandLineTools"),
    Path("/Applications/Xcode.app/Contents/Developer"),
)


_TRUSTED_GIT_EXEC_RELATIVE_PATH = Path("usr/libexec/git-core")


_TRUSTED_GIT_SYSTEM_CONFIG_RELATIVE_PATH = Path("usr/share/git-core/gitconfig")


def _validated_system_git_executable(git_executable: str | None) -> str:
    """Return one safe canonical system Git executable."""
    if git_executable is None:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unavailable")
    git_path = Path(git_executable)
    try:
        canonical_git = git_path.resolve(strict=True)
        git_mode = git_path.lstat().st_mode
    except RuntimeError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe") from exc
    except OSError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unavailable") from exc
    if (
        not git_path.is_absolute()
        or git_path.is_symlink()
        or canonical_git != git_path
        or not stat.S_ISREG(git_mode)
        or not os.access(git_path, os.X_OK)
    ):
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")
    return git_executable


def _probed_git_exec_path(git_executable: str) -> Path:
    """Run the bounded system Git probe and return its absolute result."""
    probe_environment = build_git_child_env()
    probe_environment["PATH"] = os.defpath
    probe_environment.pop("GIT_EXEC_PATH", None)
    probe_environment.pop("DEVELOPER_DIR", None)
    try:
        result = _run_bounded_git_output(
            (git_executable, "--exec-path"),
            cwd=Path(os.path.sep),
            timeout=_HOST_VERIFICATION_SETUP_TIMEOUT_S,
            max_bytes=_HOST_VERIFICATION_GIT_EXEC_OUTPUT_MAX_BYTES,
            retain_text=True,
            env=probe_environment,
        )
    except (
        OSError,
        RuntimeError,
        subprocess.SubprocessError,
    ) as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unavailable") from exc

    output = result.text
    if (
        not output.endswith("\n")
        or output.count("\n") != 1
        or not output[:-1]
        or any(ord(character) < 32 or ord(character) == 127 for character in output[:-1])
    ):
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")
    candidate = Path(output[:-1])
    if not candidate.is_absolute():
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")
    return candidate


def _absolute_directory_components(path: Path) -> tuple[Path, ...]:
    """Return each absolute directory component from the filesystem root."""
    current = Path(path.anchor)
    components = [current]
    for part in path.parts[1:]:
        current /= part
        components.append(current)
    return tuple(components)


def _validate_git_exec_components(path: Path) -> None:
    """Reject an indirect or non-directory path component.

    The host umask sets the mode of system directories. The loop does not
    read that mode.
    """
    for directory in _absolute_directory_components(path):
        mode = directory.lstat().st_mode
        if directory.is_symlink() or not stat.S_ISDIR(mode):
            raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")


def _validated_git_exec_directory(candidate: Path) -> Path:
    """Return the approved canonical directory for one Git probe result."""
    try:
        expected = next(
            (
                root / _TRUSTED_GIT_EXEC_RELATIVE_PATH
                for root in _TRUSTED_GIT_EXEC_ROOTS
                if candidate == root / _TRUSTED_GIT_EXEC_RELATIVE_PATH
            ),
            None,
        )
        if expected is None:
            raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")
        _validate_git_exec_components(expected)
        exec_path = candidate.resolve(strict=True)
        if exec_path != expected:
            raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")
    except RuntimeError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe") from exc
    except OSError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unavailable") from exc
    return exec_path


def _validated_git_system_config(toolchain_root: Path) -> Path:
    """Return the validated system configuration file for one Git toolchain."""
    candidate = toolchain_root / _TRUSTED_GIT_SYSTEM_CONFIG_RELATIVE_PATH
    try:
        _validate_git_exec_components(candidate.parent)
        canonical = candidate.resolve(strict=True)
        mode = candidate.lstat().st_mode
    except RuntimeError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe") from exc
    except OSError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unavailable") from exc
    if candidate.is_symlink() or canonical != candidate or not stat.S_ISREG(mode):
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unsafe")
    return canonical


def _validated_git_exec_path() -> tuple[str, Path, Path]:
    """Return the direct Git executable, support directory, and system config."""
    system_git = _validated_system_git_executable(_trusted_executable("git", path=os.defpath))
    candidate = _probed_git_exec_path(system_git)
    exec_path = _validated_git_exec_directory(candidate)
    toolchain_root = exec_path.parents[2]
    developer_git = toolchain_root / "usr" / "bin" / "git"
    try:
        _validate_git_exec_components(developer_git.parent)
    except OSError as exc:
        raise _HostVerificationBoundaryError("host_verification_git_exec_path_unavailable") from exc
    return (
        _validated_system_git_executable(str(developer_git)),
        exec_path,
        _validated_git_system_config(toolchain_root),
    )
