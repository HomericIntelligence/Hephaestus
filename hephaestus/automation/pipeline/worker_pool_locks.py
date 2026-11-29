"""Helpers extracted from worker_pool.py: locks."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import threading
import time
from collections.abc import Collection, Iterator
from contextlib import (
    ExitStack,
    contextmanager,
    suppress,
)
from dataclasses import dataclass
from pathlib import Path

import hephaestus.git.git_utils as git_utils
from hephaestus.automation.pipeline.diagnostics import (
    redact_diagnostic_text,
)
from hephaestus.automation.pipeline.jobs import (
    GitJob,
    JobResult,
)
from hephaestus.automation.pipeline.repository_lock import (
    _GitLockInterruptedError,
    _GitLockTimeoutError,
    repo_lock_path,
)
from hephaestus.automation.pipeline.worker_git_inspection import (
    _open_directory_at_no_follow,
    _open_directory_no_follow,
)
from hephaestus.git.repo_intake import (
    RepoIntakeError,
    RepoIntakeManager,
)
from hephaestus.git.snapshot import (
    _secure_dir_fd_supported,
)
from hephaestus.git.worktree_manager import (
    WorktreeManager,
)
from hephaestus.utils.file_lock import LockUnavailableError, file_lock

from .worker_pool_runtime_limits import (
    _CONFLICT_RESOLUTION_OUTCOMES,
    _GIT_LOCK_WAIT_POLL_S,
)


def _git_common_lock_owner_identity(path: Path) -> str:
    """Return a stable owner identity for one canonical Git common directory."""
    common_dir = path.parent.resolve(strict=True)
    digest = hashlib.sha256(os.fsencode(common_dir)).hexdigest()
    return f"git-common:{digest}"


def _git_common_parent_identity(path: Path) -> tuple[int, int]:
    """Return the device and inode for one existing common directory."""
    metadata = path.parent.stat(follow_symlinks=False)
    if not stat.S_ISDIR(metadata.st_mode) or path.parent.is_symlink():
        raise RuntimeError("Git common directory is unavailable")
    return metadata.st_dev, metadata.st_ino


def _intake_common_lock_path(manager: RepoIntakeManager) -> Path:
    """Resolve intake metadata after validation or raise one bounded failure."""
    try:
        lock_path = WorktreeManager.git_metadata_lock_path(manager.caller_root)
        common_dir = lock_path.parent.resolve(strict=True)
        expected_common_dir = manager.common_dir.resolve(strict=True)
    except (OSError, RuntimeError, UnicodeError) as exc:
        raise RepoIntakeError("repository-intake Git metadata path is unavailable") from exc
    if common_dir != expected_common_dir:
        raise RepoIntakeError("Git common directory changed before lock admission")
    return common_dir / lock_path.name


def _git_start_failure(
    job: GitJob,
    *,
    shutdown: threading.Event,
    started_s: float,
) -> JobResult | None:
    """Return a failure when one Git job cannot start admission."""
    if shutdown.is_set():
        return JobResult(ok=False, error="interrupted", interrupted=True)
    if job.deadline_s is not None and job.deadline_s <= started_s:
        return JobResult(ok=False, error="timeout")
    return None


class _GitCheckoutBindingError(RuntimeError):
    """Reject one checkout before its Git common directory can change."""


@dataclass(frozen=True)
class _PreparedCompatibilityLock:
    """Bind one compatibility-lock path to its open parent identity."""

    path: Path
    parent_identity: tuple[int, int]


@dataclass(frozen=True)
class _PreparedGitLocks:
    """Hold validated paths needed for one Git lock admission."""

    common_lock_path: Path | None
    intake_manager: RepoIntakeManager | None = None
    operational_state_paths: tuple[Path, ...] = ()
    compatibility_locks: tuple[_PreparedCompatibilityLock, ...] = ()
    validated_compatibility_paths: tuple[Path, ...] = ()
    authoritative_checkout: Path | None = None
    expected_common_lock_path: Path | None = None
    common_parent_identity: tuple[int, int] | None = None
    validated_repository: str | None = None


def _prepare_compatibility_lock_specs(
    paths: Collection[Path],
) -> tuple[_PreparedCompatibilityLock, ...]:
    """Create and bind canonical compatibility-lock parent directories."""
    if not _secure_dir_fd_supported():
        raise RuntimeError("secure compatibility-lock directory access is unavailable")
    canonical_paths = {Path(path).absolute() for path in paths}
    prepared: list[_PreparedCompatibilityLock] = []
    for path in sorted(canonical_paths, key=os.fsencode):
        parent = path.parent
        descriptor, _identity = _open_directory_no_follow(Path(parent.anchor))
        try:
            for component in parent.parts[1:]:
                try:
                    child, _identity = _open_directory_at_no_follow(descriptor, component)
                except FileNotFoundError:
                    with suppress(FileExistsError):
                        os.mkdir(component, 0o700, dir_fd=descriptor)
                    child, _identity = _open_directory_at_no_follow(descriptor, component)
                os.close(descriptor)
                descriptor = child
            metadata = os.fstat(descriptor)
            prepared.append(
                _PreparedCompatibilityLock(
                    path=path,
                    parent_identity=(metadata.st_dev, metadata.st_ino),
                )
            )
        finally:
            os.close(descriptor)
    return tuple(prepared)


def _revalidate_compatibility_lock_specs(
    specifications: Collection[_PreparedCompatibilityLock],
) -> None:
    """Require every prepared lock parent to retain its admitted identity."""
    try:
        for specification in specifications:
            descriptor, _identity = _open_directory_no_follow(specification.path.parent)
            try:
                metadata = os.fstat(descriptor)
                if (metadata.st_dev, metadata.st_ino) != specification.parent_identity:
                    raise RuntimeError("compatibility-lock directory changed")
            finally:
                os.close(descriptor)
    except (OSError, RuntimeError, UnicodeError) as exc:
        raise RepoIntakeError("repository-intake lock path is unavailable") from exc


@contextmanager
def _interruptible_file_lock(
    path: Path,
    *,
    shutdown: threading.Event,
    timeout_s: float | None = None,
    deadline_s: float | None = None,
    lock_layer: str = "unknown",
) -> Iterator[None]:
    """Acquire ``path`` without an unbounded blocking flock wait."""
    if deadline_s is None:
        deadline = time.monotonic() + max(float(timeout_s or 0.0), 0.0)
    else:
        deadline = deadline_s

    while True:
        if shutdown.is_set():
            raise _GitLockInterruptedError

        with ExitStack() as stack:
            try:
                stack.enter_context(file_lock(path, blocking=False, require_exclusive=True))
            except LockUnavailableError as exc:
                now = time.monotonic()
                if now >= deadline:
                    raise _GitLockTimeoutError(lock_path=path, lock_layer=lock_layer) from exc

                wait_s = min(_GIT_LOCK_WAIT_POLL_S, deadline - now)
                if shutdown.wait(timeout=wait_s):
                    raise _GitLockInterruptedError from exc
                continue

            if shutdown.is_set():
                raise _GitLockInterruptedError
            if time.monotonic() >= deadline:
                raise _GitLockTimeoutError(lock_path=path, lock_layer=lock_layer)
            yield
            return


def _evidence_patch_digest(cwd: Path, *revisions: str) -> str:
    """Hash the exact Git patch tested or committed by the queue."""
    result = git_utils.run(
        ["git", "diff", "--binary", "--no-ext-diff", *revisions, "--"],
        cwd=cwd,
        timeout=30,
    )
    return hashlib.sha256(result.stdout.encode()).hexdigest()


def _git_evidence_fields(job: GitJob, result: JobResult) -> dict[str, object]:
    """Return immutable Git outcome fields for a private queue receipt."""
    fields: dict[str, object] = {"job_type": "git", "operation": job.op}
    if not isinstance(result.value, dict):
        return fields
    fields.update(
        head_sha=result.value.get("head_sha"),
        pushed=result.value.get("pushed"),
    )
    head_sha = result.value.get("head_sha")
    worktree = job.kwargs.get("worktree_path")
    if (
        job.op == "commit_push"
        and result.value.get("pushed") is True
        and isinstance(head_sha, str)
        and isinstance(worktree, str)
    ):
        fields["committed_patch_sha256"] = _evidence_patch_digest(
            Path(worktree), f"{head_sha}^", head_sha
        )
    classification = result.value.get("conflict_resolution")
    if job.op == "validate_rebase_conflict" and classification in _CONFLICT_RESOLUTION_OUTCOMES:
        fields["rebase_conflict_resolution"] = classification
        if result.error:
            fields["rebase_conflict_diagnostic"] = redact_diagnostic_text(result.error)[:500]
        summary = result.value.get("agent_summary")
        if isinstance(summary, str) and summary:
            fields["rebase_conflict_agent_summary"] = redact_diagnostic_text(summary)[:500]
    return fields


def _is_direct_writer_branch(issue: int, branch: str) -> bool:
    """Accept the stable issue branch and legacy nonce branches for recovery."""
    return (
        branch == git_utils.issue_auto_impl_branch_name(issue)
        or re.fullmatch(rf"{issue}-auto-impl-direct-[0-9a-f]{{32}}", branch) is not None
    )


def _repo_lock_path(repo: str, lock_dir: Path | None = None) -> Path:
    """Return the shared primary repository-lock path."""
    return repo_lock_path(repo, lock_dir)
