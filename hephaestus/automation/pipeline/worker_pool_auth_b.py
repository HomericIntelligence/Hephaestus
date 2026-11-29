"""Helpers extracted from worker_pool.py: auth_b."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from hephaestus.automation.pipeline.jobs import (
    GitJob,
    JobResult,
)
from hephaestus.config.child_environments import (
    build_git_signing_env,
)
from hephaestus.git.remote_git import (
    trusted_gh_executable as _shared_trusted_gh_executable,
    trusted_remote_git_config as _shared_trusted_remote_git_config,
)
from hephaestus.git.snapshot import (
    _isolated_checkout_git_env,
    _trusted_git_executable,
)

from .worker_pool_host import _TRUSTED_UV_CANDIDATES

_HOST_SIGNING_CONFIG_KEYS = (
    "user.name",
    "user.email",
    "gpg.format",
    "user.signingkey",
)


def _parse_host_git_signing_config(raw: str) -> dict[str, str] | None:
    """Parse the exact allowlisted signing keys from Git's NUL output."""
    parsed: dict[str, str] = {}
    for entry in raw.split("\0"):
        if not entry:
            continue
        key, separator, value = entry.partition("\n")
        if not separator or key not in _HOST_SIGNING_CONFIG_KEYS or key in parsed:
            return None
        parsed[key] = value
    return parsed if set(parsed) == set(_HOST_SIGNING_CONFIG_KEYS) else None


def _validated_signing_key(value: str) -> Path | None:
    """Resolve an absolute, private, regular SSH signing key path."""
    try:
        signing_key = Path(value).expanduser()
        resolved_key = signing_key.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not signing_key.is_absolute() or signing_key.is_symlink() or not resolved_key.is_file():
        return None
    return resolved_key


def _read_host_git_signing_config(cwd: Path, *, timeout: int) -> dict[str, str] | None:
    """Read and validate the minimum host identity needed for policy signing."""
    trusted_git = _trusted_git_executable()
    if trusted_git is None:
        return None
    env = build_git_signing_env()
    env.pop("GIT_CONFIG_GLOBAL", None)
    expression = "^(user\\.name|user\\.email|gpg\\.format|user\\.signingkey)$"
    try:
        result = subprocess.run(
            [trusted_git, "config", "--global", "--null", "--get-regexp", expression],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    parsed = _parse_host_git_signing_config(result.stdout)
    if parsed is None:
        return None
    if parsed["gpg.format"] != "ssh":
        return None
    if any(
        not value or len(value) > 4096 or any(ord(character) < 32 for character in value)
        for value in parsed.values()
    ):
        return None
    resolved_key = _validated_signing_key(parsed["user.signingkey"])
    if resolved_key is None:
        return None
    parsed["user.signingkey"] = str(resolved_key)
    return parsed


def _controlled_git_signing_env(
    cwd: Path,
    *,
    timeout: int,
    private_metadata: bool = False,
) -> dict[str, str] | JobResult:
    """Return the controlled Git environment with an allowlisted signing identity."""
    signing = _read_host_git_signing_config(cwd, timeout=timeout)
    if signing is None:
        return JobResult(
            ok=False,
            value={"failure_kind": "signing_configuration"},
            error="host signing configuration unavailable",
        )
    signing_program = _trusted_executable("ssh-keygen", path=os.defpath)
    if signing_program is None:
        return JobResult(
            ok=False,
            value={"failure_kind": "signing_configuration"},
            error="trusted SSH signing executable unavailable",
        )
    env = _isolated_checkout_git_env()
    if private_metadata:
        env.pop("GIT_CONFIG", None)
    injected = {
        **signing,
        "commit.gpgsign": "true",
        "gpg.ssh.program": signing_program,
    }
    env["GIT_CONFIG_COUNT"] = str(len(injected))
    for index, (key, value) in enumerate(injected.items()):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def _trusted_executable(name: str, *, path: str | None = None) -> str | None:
    """Resolve a command to an absolute path before entering a controlled env."""
    executable = shutil.which(name, path=path)
    return str(Path(executable).resolve()) if executable is not None else None


def _trusted_remote_git_config(gh_command: str) -> tuple[str, ...] | None:
    """Return isolated GitHub HTTPS and SSH transport configuration."""
    return _shared_trusted_remote_git_config(gh_command)


def _trusted_uv_executable() -> str | None:
    """Return an allowlisted, non-writable ``uv`` binary for host checks."""
    for candidate in _TRUSTED_UV_CANDIDATES:
        try:
            resolved = candidate.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            continue
        return str(resolved)
    return None


def _trusted_gh_executable(extra_path_root: Path | None = None) -> str | None:
    """Return the ``gh`` binary to run.

    ``extra_path_root`` is an explicit operator choice from the loop CLI. It
    contributes exactly ``<root>/bin/gh`` and is tested first. The fallback is
    an ordinary ``PATH`` lookup.
    """
    return _shared_trusted_gh_executable(extra_path_root)


def _git_job_checkout_candidate(job: GitJob) -> Path | None:
    """Return one operation-supplied existing checkout candidate."""
    candidates: list[object] = []
    candidates.extend(
        job.kwargs.get(name) for name in ("repo_root", "cwd", "worktree_path", "dest")
    )
    for value in candidates:
        if not isinstance(value, (str, Path)) or not str(value):
            continue
        candidate = Path(value)
        try:
            if candidate.is_symlink():
                continue
            root = candidate.resolve(strict=True)
        except (OSError, RuntimeError, UnicodeError):
            continue
        marker = root / ".git"
        if marker.is_symlink() or not (marker.is_dir() or marker.is_file()):
            continue
        return root
    return None
