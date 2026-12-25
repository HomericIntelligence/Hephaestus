"""Shared low-level cleanup operations for both pipeline worker lanes."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import stat
import time
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hephaestus.agents.workspace import SourceLane
from hephaestus.git.git_utils import (
    delete_local_branch_if_unchanged,
    delete_reserved_branch_if_unchanged,
    run,
)
from hephaestus.git.repo_intake import RepoIntakeError, checkout_intake_worker_base
from hephaestus.git.runtime import (
    current_operation_shutdown,
    operation_deadline,
    operation_file_lock,
)
from hephaestus.git.source_worktree import (
    SourceWorkspaceError,
    SourceWorkspaceManager,
    SourceWorkspacePreparationError,
)
from hephaestus.git.worktree_manager import WorktreeManager
from hephaestus.utils.helpers import get_repo_root
from hephaestus.utils.worktree_identity import (
    SOURCE_WORKTREE_LANES,
    is_expected_managed_worktree_path,
    source_worktree_name,
)

from .git_jobs import GitJob
from .job_results import JobResult

_CODEX_SESSION_IDENTITY = re.compile(r"[0-9a-f]{64}")

logger = logging.getLogger(__name__)
_CODEX_SESSION_CLEANUP_MAX_ENTRIES = 100_000
_CODEX_SESSION_CLEANUP_MAX_BYTES = 2 * 1024 * 1024 * 1024
_CODEX_QUARANTINE_MAX_BYTES = 16 * 1024
_CODEX_DELETE_STAGING = ".terminal-delete-work"
_CODEX_DELETE_NODE = re.compile(r"node-([0-9a-f]+)-([0-9a-f]+)")
_CODEX_DELETE_IDENTITY = re.compile(r"identity-([0-9a-f]{64})-([0-9a-f]+)-([0-9a-f]+)")
_CODEX_QUARANTINE_KEYS = frozenset(
    {
        "issue",
        "private_profile_path",
        "repository",
        "run_nonce",
        "session_identity_digest",
        "status",
        "worktree_path",
    }
)


class _CodexSessionCleanupError(RuntimeError):
    """Report a fail-closed Codex session-root cleanup result."""


class _CodexSessionCleanupProgressError(_CodexSessionCleanupError):
    """Report bounded cleanup that made forward progress."""


@dataclass(frozen=True)
class _CodexQuarantineBinding:
    """Bind quarantine evidence to one terminal cleanup request."""

    session_root: Path
    worktree_path: Path
    repository: str
    issue_number: int


def _codex_session_root(worktree_path: Path) -> Path:
    """Return the deterministic sibling session root for one worktree."""
    lexical_worktree = _normalized_lexical_path(worktree_path)
    return lexical_worktree.parent / f".{lexical_worktree.name}-codex-sessions"


def _normalized_lexical_path(path: Path) -> Path:
    """Return an absolute normalized path without following a link."""
    return Path(os.path.abspath(path))


def _opened_directory_matches(status: os.stat_result, descriptor: int) -> bool:
    """Return whether an opened directory still has its inspected identity."""
    opened = os.fstat(descriptor)
    return (
        stat.S_ISDIR(status.st_mode)
        and stat.S_ISDIR(opened.st_mode)
        and status.st_uid == os.geteuid()
        and opened.st_uid == os.geteuid()
        and (status.st_dev, status.st_ino) == (opened.st_dev, opened.st_ino)
    )


def _same_owned_entry(status: os.stat_result, opened: os.stat_result) -> bool:
    """Return whether two observations identify one effective-user entry."""
    return (
        status.st_uid == os.geteuid()
        and opened.st_uid == os.geteuid()
        and stat.S_IFMT(status.st_mode) == stat.S_IFMT(opened.st_mode)
        and (status.st_dev, status.st_ino) == (opened.st_dev, opened.st_ino)
    )


def _repository_matches_quarantine(receipt_repository: object, expected_repository: str) -> bool:
    """Return whether a quarantine repository matches the cleanup job."""
    if not isinstance(receipt_repository, str) or not receipt_repository:
        return False
    if "/" in expected_repository:
        return receipt_repository == expected_repository
    return receipt_repository == expected_repository or receipt_repository.endswith(
        f"/{expected_repository}"
    )


def _read_codex_quarantine(descriptor: int) -> tuple[os.stat_result, bytes]:
    """Read one bounded owner-only quarantine receipt from an open file."""
    status = os.fstat(descriptor)
    if (
        not stat.S_ISREG(status.st_mode)
        or status.st_uid != os.geteuid()
        or stat.S_IMODE(status.st_mode) != 0o400
        or status.st_nlink != 1
        or status.st_size > _CODEX_QUARANTINE_MAX_BYTES
    ):
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
    chunks: list[bytes] = []
    remaining = _CODEX_QUARANTINE_MAX_BYTES + 1
    while remaining:
        chunk = os.read(descriptor, min(4096, remaining))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    payload = b"".join(chunks)
    if len(payload) > _CODEX_QUARANTINE_MAX_BYTES:
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
    return status, payload


def _validate_codex_quarantine(
    descriptor: int,
    *,
    identity: str,
    session_root: Path,
    worktree_path: Path,
    repository: str,
    issue_number: int,
) -> os.stat_result:
    """Validate one terminal-state quarantine against its cleanup request."""
    status, raw = _read_codex_quarantine(descriptor)
    try:
        payload = json.loads(raw, parse_constant=lambda _value: None)
        canonical = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid") from None
    if not isinstance(payload, dict) or set(payload) != _CODEX_QUARANTINE_KEYS or raw != canonical:
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
    issue = payload.get("issue")
    run_nonce = payload.get("run_nonce")
    session_digest = payload.get("session_identity_digest")
    if (
        isinstance(issue, bool)
        or not isinstance(issue, int)
        or issue < 1
        or issue != issue_number
        or not isinstance(run_nonce, str)
        or _CODEX_SESSION_IDENTITY.fullmatch(run_nonce) is None
        or not isinstance(session_digest, str)
        or _CODEX_SESSION_IDENTITY.fullmatch(session_digest) is None
        or payload.get("status") != "terminal-state-invalid"
    ):
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
    worktree = _normalized_lexical_path(worktree_path)
    expected_profile = session_root / identity / ".runs" / run_nonce / "profile"
    private_profile = payload.get("private_profile_path")
    try:
        profile_is_canonical = (
            isinstance(private_profile, str)
            and private_profile == str(expected_profile)
            and Path(private_profile).is_absolute()
            and Path(private_profile).resolve(strict=False) == expected_profile
        )
    except OSError:
        profile_is_canonical = False
    if (
        payload.get("worktree_path") != str(worktree)
        or not _repository_matches_quarantine(payload.get("repository"), repository)
        or not profile_is_canonical
    ):
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
    return status


def _validate_codex_quarantine_entry(
    store_descriptor: int,
    *,
    identity: str,
    session_root: Path,
    worktree_path: Path,
    repository: str,
    issue_number: int,
) -> None:
    """Open and validate one no-follow quarantine receipt by name."""
    receipt_descriptor = -1
    try:
        lexical = os.stat(".quarantine.json", dir_fd=store_descriptor, follow_symlinks=False)
        receipt_descriptor = os.open(
            ".quarantine.json",
            os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=store_descriptor,
        )
        opened = _validate_codex_quarantine(
            receipt_descriptor,
            identity=identity,
            session_root=session_root,
            worktree_path=worktree_path,
            repository=repository,
            issue_number=issue_number,
        )
        if not _same_owned_entry(lexical, opened):
            raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
    except _CodexSessionCleanupError:
        raise
    except OSError:
        raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid") from None
    finally:
        if receipt_descriptor >= 0:
            os.close(receipt_descriptor)


def _validate_codex_session_store(
    descriptor: int,
    *,
    identity: str,
    session_root: Path,
    worktree_path: Path,
    repository: str,
    issue_number: int,
) -> bool:
    """Reject an active receipt or an invalid identity-store entry."""
    allowed = {".runs", ".quarantine.json", "sessions"}
    has_quarantine = False
    with os.scandir(descriptor) as entries:
        for count, entry in enumerate(entries, start=1):
            if count > _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                raise _CodexSessionCleanupError("Codex session root cleanup limit exceeded")
            name = entry.name
            if name == ".active.json" or name not in allowed:
                raise _CodexSessionCleanupError(
                    "Codex session root contains an active or invalid control receipt"
                )
            if name == ".quarantine.json":
                _validate_codex_quarantine_entry(
                    descriptor,
                    identity=identity,
                    session_root=session_root,
                    worktree_path=worktree_path,
                    repository=repository,
                    issue_number=issue_number,
                )
                has_quarantine = True
                continue
            status = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid():
                raise _CodexSessionCleanupError("Codex session root identity is invalid")
    return has_quarantine


def _validate_codex_session_root_children(
    descriptor: int,
    *,
    session_root: Path,
    worktree_path: Path,
    repository: str,
    issue_number: int,
) -> bool:
    """Validate identity stores and reject host-control receipt residue."""
    has_quarantine = False
    with os.scandir(descriptor) as entries:
        for count, entry in enumerate(entries, start=1):
            if count > _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                raise _CodexSessionCleanupError("Codex session root cleanup limit exceeded")
            name = entry.name
            status = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
            if name == ".transient-auth":
                if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid():
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                continue
            if _CODEX_SESSION_IDENTITY.fullmatch(name) is None or not stat.S_ISDIR(status.st_mode):
                raise _CodexSessionCleanupError(
                    "Codex session root contains an active or invalid control receipt"
                )
            child = -1
            try:
                child = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=descriptor,
                )
                if not _opened_directory_matches(status, child):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                has_quarantine = (
                    _validate_codex_session_store(
                        child,
                        identity=name,
                        session_root=session_root,
                        worktree_path=worktree_path,
                        repository=repository,
                        issue_number=issue_number,
                    )
                    or has_quarantine
                )
            except OSError:
                raise _CodexSessionCleanupError("Codex session root identity is invalid") from None
            finally:
                if child >= 0:
                    os.close(child)
    return has_quarantine


def _open_owned_codex_directory(
    parent_descriptor: int,
    name: str,
    expected: os.stat_result,
) -> tuple[int, os.stat_result]:
    """Open one no-follow directory and bind it to its inspected inode."""
    if not stat.S_ISDIR(expected.st_mode) or expected.st_uid != os.geteuid():
        raise _CodexSessionCleanupError("Codex session root identity is invalid")
    os.chmod(
        name,
        0o700,
        dir_fd=parent_descriptor,
        follow_symlinks=False,
    )
    normalized = os.stat(name, dir_fd=parent_descriptor, follow_symlinks=False)
    if not _same_owned_entry(expected, normalized) or not stat.S_ISDIR(normalized.st_mode):
        raise _CodexSessionCleanupError("Codex session root identity is invalid")
    descriptor = os.open(
        name,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        dir_fd=parent_descriptor,
    )
    opened = os.fstat(descriptor)
    if not _same_owned_entry(normalized, opened) or not stat.S_ISDIR(opened.st_mode):
        os.close(descriptor)
        raise _CodexSessionCleanupError("Codex session root identity is invalid")
    return descriptor, opened


def _codex_staged_identity(name: str) -> str | None:
    """Return the identity encoded in one staged directory name."""
    match = _CODEX_DELETE_IDENTITY.fullmatch(name)
    return match.group(1) if match is not None else None


def _codex_delete_identity_name(identity: str, status: os.stat_result) -> str:
    """Return a staging name that binds one identity-store directory."""
    return f"identity-{identity}-{status.st_dev:x}-{status.st_ino:x}"


def _codex_delete_identity_matches(name: str, status: os.stat_result) -> bool:
    """Return whether a staged identity name binds its directory inode."""
    match = _CODEX_DELETE_IDENTITY.fullmatch(name)
    return bool(
        match is not None
        and stat.S_ISDIR(status.st_mode)
        and status.st_uid == os.geteuid()
        and (int(match.group(2), 16), int(match.group(3), 16)) == (status.st_dev, status.st_ino)
    )


def _codex_delete_node_name(status: os.stat_result) -> str:
    """Return a collision-free staging name for one held directory inode."""
    return f"node-{status.st_dev:x}-{status.st_ino:x}"


def _codex_delete_node_matches(name: str, status: os.stat_result) -> bool:
    """Return whether a staged name binds its owned directory inode."""
    match = _CODEX_DELETE_NODE.fullmatch(name)
    return bool(
        match is not None
        and stat.S_ISDIR(status.st_mode)
        and status.st_uid == os.geteuid()
        and (int(match.group(1), 16), int(match.group(2), 16)) == (status.st_dev, status.st_ino)
    )


def _remove_codex_session_tree_contents(  # noqa: C901 - traversal is iterative and fail-closed
    descriptor: int,
    *,
    budget: list[int],
    quarantine_binding: _CodexQuarantineBinding | None = None,
    identity: str | None = None,
    root_level: bool = False,
) -> None:
    """Delete one tree iteratively through held, no-follow descriptors."""
    if not root_level or quarantine_binding is None or identity is not None:
        raise _CodexSessionCleanupError("Codex session root identity is invalid")
    staging_descriptor = -1
    try:
        with contextlib.suppress(FileExistsError):
            os.mkdir(_CODEX_DELETE_STAGING, mode=0o700, dir_fd=descriptor)
        staging_status = os.stat(
            _CODEX_DELETE_STAGING,
            dir_fd=descriptor,
            follow_symlinks=False,
        )
        staging_descriptor, staging_opened = _open_owned_codex_directory(
            descriptor,
            _CODEX_DELETE_STAGING,
            staging_status,
        )
        if stat.S_IMODE(staging_opened.st_mode) != 0o700:
            raise _CodexSessionCleanupError("Codex session root identity is invalid")

        pending: deque[tuple[str, os.stat_result, str | None]] = deque()
        quarantine_holders: list[tuple[str, os.stat_result, str]] = []
        staged_node_count = 0
        with os.scandir(staging_descriptor) as staged_entries:
            for entry in staged_entries:
                staged_name = entry.name
                staged_identity = _codex_staged_identity(staged_name)
                if staged_identity is None and _CODEX_DELETE_NODE.fullmatch(staged_name) is None:
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                staged_status = os.stat(
                    staged_name,
                    dir_fd=staging_descriptor,
                    follow_symlinks=False,
                )
                if not stat.S_ISDIR(staged_status.st_mode) or staged_status.st_uid != os.geteuid():
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if staged_identity is not None and not _codex_delete_identity_matches(
                    staged_name,
                    staged_status,
                ):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if staged_identity is None and not _codex_delete_node_matches(
                    staged_name,
                    staged_status,
                ):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if staged_identity is None:
                    if staged_node_count >= _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                        continue
                    staged_node_count += 1
                pending.append((staged_name, staged_status, staged_identity))

        with os.scandir(descriptor) as root_entries:
            for entry in root_entries:
                name = entry.name
                if name == _CODEX_DELETE_STAGING:
                    continue
                if name == ".active.json":
                    raise _CodexSessionCleanupError(
                        "Codex session root contains an active or invalid control receipt"
                    )
                status = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                child, opened = _open_owned_codex_directory(descriptor, name, status)
                try:
                    os.fchmod(child, 0o700)
                    staged_name = (
                        _codex_delete_identity_name(name, opened)
                        if _CODEX_SESSION_IDENTITY.fullmatch(name) is not None
                        else _codex_delete_node_name(opened)
                    )
                    os.rename(
                        name,
                        staged_name,
                        src_dir_fd=descriptor,
                        dst_dir_fd=staging_descriptor,
                    )
                    moved = os.stat(
                        staged_name,
                        dir_fd=staging_descriptor,
                        follow_symlinks=False,
                    )
                    if not _same_owned_entry(moved, opened):
                        raise _CodexSessionCleanupError("Codex session root identity is invalid")
                    pending.append((staged_name, moved, _codex_staged_identity(staged_name)))
                    budget[0] += 1
                    if budget[0] > _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                        raise _CodexSessionCleanupProgressError(
                            "Codex session root cleanup limit exceeded"
                        )
                finally:
                    os.close(child)

        while pending:
            staged_name, expected, staged_identity = pending.popleft()
            current_descriptor, current_opened = _open_owned_codex_directory(
                staging_descriptor,
                staged_name,
                expected,
            )
            try:
                os.fchmod(current_descriptor, 0o700)
                retain_quarantine = False
                with os.scandir(current_descriptor) as entries:
                    for entry in entries:
                        name = entry.name
                        if staged_identity is not None and name == ".active.json":
                            raise _CodexSessionCleanupError(
                                "Codex session root contains an active or invalid control receipt"
                            )
                        status = os.stat(name, dir_fd=current_descriptor, follow_symlinks=False)
                        if status.st_uid != os.geteuid():
                            raise _CodexSessionCleanupError(
                                "Codex session root identity is invalid"
                            )
                        if stat.S_ISDIR(status.st_mode):
                            budget[0] += 1
                            if budget[0] > _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                                raise _CodexSessionCleanupProgressError(
                                    "Codex session root cleanup limit exceeded"
                                )
                            child, opened = _open_owned_codex_directory(
                                current_descriptor,
                                name,
                                status,
                            )
                            try:
                                os.fchmod(child, 0o700)
                                child_name = _codex_delete_node_name(opened)
                                os.rename(
                                    name,
                                    child_name,
                                    src_dir_fd=current_descriptor,
                                    dst_dir_fd=staging_descriptor,
                                )
                                moved = os.stat(
                                    child_name,
                                    dir_fd=staging_descriptor,
                                    follow_symlinks=False,
                                )
                                if not _same_owned_entry(moved, opened):
                                    raise _CodexSessionCleanupError(
                                        "Codex session root identity is invalid"
                                    )
                                if len(pending) < _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                                    pending.append((child_name, moved, None))
                            finally:
                                os.close(child)
                            continue
                        if staged_identity is not None and name == ".quarantine.json":
                            file_descriptor = os.open(
                                name,
                                os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                                dir_fd=current_descriptor,
                            )
                            try:
                                opened = os.fstat(file_descriptor)
                                if not _same_owned_entry(status, opened):
                                    raise _CodexSessionCleanupError(
                                        "Codex session root identity is invalid"
                                    )
                                _validate_codex_quarantine(
                                    file_descriptor,
                                    identity=staged_identity,
                                    session_root=quarantine_binding.session_root,
                                    worktree_path=quarantine_binding.worktree_path,
                                    repository=quarantine_binding.repository,
                                    issue_number=quarantine_binding.issue_number,
                                )
                                retain_quarantine = True
                            finally:
                                os.close(file_descriptor)
                            continue
                        budget[0] += 1
                        if budget[0] > _CODEX_SESSION_CLEANUP_MAX_ENTRIES:
                            raise _CodexSessionCleanupProgressError(
                                "Codex session root cleanup limit exceeded"
                            )
                        current = os.stat(
                            name,
                            dir_fd=current_descriptor,
                            follow_symlinks=False,
                        )
                        if not _same_owned_entry(current, status):
                            raise _CodexSessionCleanupError(
                                "Codex session root identity is invalid"
                            )
                        os.unlink(name, dir_fd=current_descriptor)
                current = os.stat(
                    staged_name,
                    dir_fd=staging_descriptor,
                    follow_symlinks=False,
                )
                if not _same_owned_entry(current, current_opened):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if retain_quarantine:
                    assert staged_identity is not None  # noqa: S101 - validated above
                    quarantine_holders.append((staged_name, current, staged_identity))
                else:
                    os.rmdir(staged_name, dir_fd=staging_descriptor)
            finally:
                os.close(current_descriptor)

        retained_names = {name for name, _expected, _identity in quarantine_holders}
        with os.scandir(staging_descriptor) as remaining_entries:
            if any(entry.name not in retained_names for entry in remaining_entries):
                raise _CodexSessionCleanupProgressError("Codex session root cleanup limit exceeded")

        for staged_name, expected, staged_identity in quarantine_holders:
            holder_descriptor, holder_opened = _open_owned_codex_directory(
                staging_descriptor,
                staged_name,
                expected,
            )
            try:
                names = [entry.name for entry in os.scandir(holder_descriptor)]
                if names != [".quarantine.json"]:
                    raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
                _validate_codex_quarantine_entry(
                    holder_descriptor,
                    identity=staged_identity,
                    session_root=quarantine_binding.session_root,
                    worktree_path=quarantine_binding.worktree_path,
                    repository=quarantine_binding.repository,
                    issue_number=quarantine_binding.issue_number,
                )
                receipt_status = os.stat(
                    ".quarantine.json",
                    dir_fd=holder_descriptor,
                    follow_symlinks=False,
                )
                receipt_descriptor = os.open(
                    ".quarantine.json",
                    os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=holder_descriptor,
                )
                try:
                    receipt_opened = os.fstat(receipt_descriptor)
                    if not _same_owned_entry(receipt_status, receipt_opened):
                        raise _CodexSessionCleanupError(
                            "Codex session quarantine receipt is invalid"
                        )
                    os.unlink(".quarantine.json", dir_fd=holder_descriptor)
                finally:
                    os.close(receipt_descriptor)
                current = os.stat(
                    staged_name,
                    dir_fd=staging_descriptor,
                    follow_symlinks=False,
                )
                if not _same_owned_entry(current, holder_opened):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                os.rmdir(staged_name, dir_fd=staging_descriptor)
            finally:
                os.close(holder_descriptor)

        staging_current = os.stat(
            _CODEX_DELETE_STAGING,
            dir_fd=descriptor,
            follow_symlinks=False,
        )
        if not _same_owned_entry(staging_current, staging_opened):
            raise _CodexSessionCleanupError("Codex session root identity is invalid")
        os.rmdir(_CODEX_DELETE_STAGING, dir_fd=descriptor)
    except _CodexSessionCleanupError:
        raise
    except OSError:
        raise _CodexSessionCleanupError("Codex session root cleanup failed") from None
    finally:
        if staging_descriptor >= 0:
            os.close(staging_descriptor)


def _validate_codex_cleanup_recovery_root(  # noqa: C901 - validates staged identities
    descriptor: int,
    *,
    session_root: Path,
    worktree_path: Path,
    repository: str,
    issue_number: int,
) -> bool:
    """Validate one interrupted iterative-cleanup staging root."""
    staging_descriptor = -1
    quarantine_count = 0
    try:
        staging_status = os.stat(
            _CODEX_DELETE_STAGING,
            dir_fd=descriptor,
            follow_symlinks=False,
        )
        staging_descriptor, staging_opened = _open_owned_codex_directory(
            descriptor,
            _CODEX_DELETE_STAGING,
            staging_status,
        )
        if stat.S_IMODE(staging_opened.st_mode) != 0o700:
            raise _CodexSessionCleanupError("Codex session root identity is invalid")
        with os.scandir(staging_descriptor) as entries:
            for entry in entries:
                name = entry.name
                if (
                    _CODEX_DELETE_IDENTITY.fullmatch(name) is None
                    and _CODEX_DELETE_NODE.fullmatch(name) is None
                ):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                status = os.stat(name, dir_fd=staging_descriptor, follow_symlinks=False)
                if not stat.S_ISDIR(status.st_mode) or status.st_uid != os.geteuid():
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                staged_identity = _codex_staged_identity(name)
                if staged_identity is not None and not _codex_delete_identity_matches(name, status):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if staged_identity is None and not _codex_delete_node_matches(name, status):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if staged_identity is not None:
                    identity_descriptor, _opened = _open_owned_codex_directory(
                        staging_descriptor,
                        name,
                        status,
                    )
                    try:
                        quarantine_count += int(
                            _validate_codex_session_store(
                                identity_descriptor,
                                identity=staged_identity,
                                session_root=session_root,
                                worktree_path=worktree_path,
                                repository=repository,
                                issue_number=issue_number,
                            )
                        )
                    finally:
                        os.close(identity_descriptor)
        with os.scandir(descriptor) as entries:
            for entry in entries:
                name = entry.name
                if name == _CODEX_DELETE_STAGING:
                    continue
                status = os.stat(name, dir_fd=descriptor, follow_symlinks=False)
                if (
                    name == ".active.json"
                    or (
                        name != ".transient-auth"
                        and _CODEX_SESSION_IDENTITY.fullmatch(name) is None
                    )
                    or not stat.S_ISDIR(status.st_mode)
                    or status.st_uid != os.geteuid()
                ):
                    raise _CodexSessionCleanupError("Codex session root identity is invalid")
                if _CODEX_SESSION_IDENTITY.fullmatch(name) is not None:
                    identity_descriptor, _opened = _open_owned_codex_directory(
                        descriptor,
                        name,
                        status,
                    )
                    try:
                        quarantine_count += int(
                            _validate_codex_session_store(
                                identity_descriptor,
                                identity=name,
                                session_root=session_root,
                                worktree_path=worktree_path,
                                repository=repository,
                                issue_number=issue_number,
                            )
                        )
                    finally:
                        os.close(identity_descriptor)
        if quarantine_count > 1:
            raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
        return quarantine_count == 1
    except _CodexSessionCleanupError:
        raise
    except OSError:
        raise _CodexSessionCleanupError("Codex session root identity is invalid") from None
    finally:
        if staging_descriptor >= 0:
            os.close(staging_descriptor)


def _remove_codex_session_root(  # noqa: C901 - atomic cleanup validates each state transition
    worktree_path: Path,
    *,
    repository: str,
    issue_number: int,
    validate_only: bool = False,
    require_quarantine: bool = False,
    detach_only: bool = False,
) -> bool:
    """Remove one validated sibling session root, or accept its absence."""
    root = _codex_session_root(worktree_path)
    tombstone_name = f"{root.name}.terminal-cleanup"
    parent_descriptor = -1
    root_descriptor = -1
    try:
        parent_descriptor = os.open(
            root.parent,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            lexical = os.stat(root.name, dir_fd=parent_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            try:
                lexical = os.stat(
                    tombstone_name,
                    dir_fd=parent_descriptor,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                return False
            selected_name = tombstone_name
        else:
            selected_name = root.name
            try:
                os.stat(tombstone_name, dir_fd=parent_descriptor, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise _CodexSessionCleanupError("Codex session root identity is invalid")
        root_descriptor = os.open(
            selected_name,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0),
            dir_fd=parent_descriptor,
        )
        selected_path = root.with_name(selected_name)
        if (
            not _opened_directory_matches(lexical, root_descriptor)
            or stat.S_IMODE(lexical.st_mode) != 0o700
            or selected_path.resolve(strict=True) != selected_path.absolute()
        ):
            raise _CodexSessionCleanupError("Codex session root identity is invalid")
        cleanup_recovery = False
        if selected_name == tombstone_name:
            try:
                os.stat(
                    _CODEX_DELETE_STAGING,
                    dir_fd=root_descriptor,
                    follow_symlinks=False,
                )
            except FileNotFoundError:
                pass
            else:
                cleanup_recovery = True
        if cleanup_recovery:
            has_quarantine = _validate_codex_cleanup_recovery_root(
                root_descriptor,
                session_root=root,
                worktree_path=worktree_path,
                repository=repository,
                issue_number=issue_number,
            )
        else:
            has_quarantine = _validate_codex_session_root_children(
                root_descriptor,
                session_root=root,
                worktree_path=worktree_path,
                repository=repository,
                issue_number=issue_number,
            )
        if require_quarantine and not has_quarantine:
            raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
        if validate_only:
            return has_quarantine
        if selected_name == root.name:
            os.rename(
                root.name,
                tombstone_name,
                src_dir_fd=parent_descriptor,
                dst_dir_fd=parent_descriptor,
            )
            moved = os.stat(tombstone_name, dir_fd=parent_descriptor, follow_symlinks=False)
            if (moved.st_dev, moved.st_ino) != (lexical.st_dev, lexical.st_ino):
                raise _CodexSessionCleanupError("Codex session root identity is invalid")
            selected_name = tombstone_name
            has_quarantine = _validate_codex_session_root_children(
                root_descriptor,
                session_root=root,
                worktree_path=worktree_path,
                repository=repository,
                issue_number=issue_number,
            )
            if require_quarantine and not has_quarantine:
                raise _CodexSessionCleanupError("Codex session quarantine receipt is invalid")
        if detach_only:
            return has_quarantine
        _remove_codex_session_tree_contents(
            root_descriptor,
            budget=[0, 0],
            quarantine_binding=_CodexQuarantineBinding(
                session_root=root,
                worktree_path=worktree_path,
                repository=repository,
                issue_number=issue_number,
            ),
            root_level=True,
        )
        try:
            current = os.stat(selected_name, dir_fd=parent_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            raise _CodexSessionCleanupError("Codex session root identity is invalid") from None
        if not _same_owned_entry(current, os.fstat(root_descriptor)):
            raise _CodexSessionCleanupError("Codex session root identity is invalid")
        try:
            os.rmdir(selected_name, dir_fd=parent_descriptor)
            os.fsync(parent_descriptor)
        except OSError:
            raise _CodexSessionCleanupError("Codex session root cleanup failed") from None
        try:
            os.stat(root.name, dir_fd=parent_descriptor, follow_symlinks=False)
        except FileNotFoundError:
            return has_quarantine
        raise _CodexSessionCleanupError(
            "Codex session root contains an active or invalid control receipt"
        )
    except _CodexSessionCleanupError:
        raise
    except OSError:
        raise _CodexSessionCleanupError("Codex session root identity is invalid") from None
    finally:
        if root_descriptor >= 0:
            os.close(root_descriptor)
        if parent_descriptor >= 0:
            os.close(parent_descriptor)


def _codex_session_cleanup_failure(
    worktree_path: Path,
    *,
    repository: str,
    issue_number: int,
    require_quarantine: bool = False,
    detach_only: bool = False,
) -> JobResult | None:
    """Return a typed failure if terminal session-root cleanup is unsafe."""
    try:
        _remove_codex_session_root(
            worktree_path,
            repository=repository,
            issue_number=issue_number,
            require_quarantine=require_quarantine,
            detach_only=detach_only,
        )
    except _CodexSessionCleanupProgressError as exc:
        return JobResult(
            ok=False,
            value={"cleanup_progress": True},
            error=str(exc),
        )
    except _CodexSessionCleanupError as exc:
        return JobResult(ok=False, error=str(exc))
    return None


def _codex_session_quarantine_proof(
    worktree_path: Path,
    *,
    repository: str,
    issue_number: int,
) -> tuple[bool, JobResult | None]:
    """Inspect terminal quarantine authority without changing session state."""
    try:
        has_quarantine = _remove_codex_session_root(
            worktree_path,
            repository=repository,
            issue_number=issue_number,
            validate_only=True,
        )
    except _CodexSessionCleanupError as exc:
        return False, JobResult(ok=False, error=str(exc))
    return has_quarantine, None


def _is_full_commit_sha(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) in (40, 64)
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _is_expected_worktree_path(
    path: Path,
    *,
    repo_root: Path,
    issue_number: int,
    repository: str | None = None,
) -> bool:
    """Bind destructive cleanup to one managed issue worktree identity."""
    lexical = _normalized_lexical_path(path)
    try:
        if lexical.is_symlink() or lexical.resolve(strict=False) != lexical:
            return False
    except OSError:
        return False
    if is_expected_managed_worktree_path(
        lexical,
        repo_root=repo_root,
        issue_number=issue_number,
    ):
        return True
    return _is_intake_worktree_path(
        lexical,
        repo_root=repo_root,
        issue_number=issue_number,
        repository=repository,
    )


def _is_intake_worktree_path(
    path: Path,
    *,
    repo_root: Path,
    issue_number: int,
    repository: str | None,
) -> bool:
    """Return whether ``path`` is an intake-managed source worktree identity.

    A receipt-bound intake checkout keeps its managed source workspaces under
    ``<state_root>/build/.worktrees``, outside the intake worker root. The
    generic managed-path check cannot see that base, so this fallback reads
    the verified intake boundary. It never creates state.
    """
    if repository is None or issue_number <= 0:
        return False
    try:
        base = checkout_intake_worker_base(repo_root, repository=repository)
    except (OSError, RepoIntakeError):
        return False
    if base is None or path.parent != base:
        return False
    managed_names = {source_worktree_name(issue_number, lane) for lane in SOURCE_WORKTREE_LANES}
    return path.name in managed_names


def _worktree_record(
    worktree_path: Path,
    *,
    repo_root: Path,
    timeout: int,
    worktree_manager_type: Any,
) -> dict[str, str] | None:
    """Return the registered record for an exact worktree path."""
    target = _normalized_lexical_path(worktree_path)
    manager = worktree_manager_type(repo_root=repo_root)
    return next(
        (
            record
            for record in manager.list_worktrees(raise_on_error=True, timeout=timeout)
            if record.get("path") and _normalized_lexical_path(Path(record["path"])) == target
        ),
        None,
    )


def _record_matches_canonical_worktree(
    record: dict[str, str],
    worktree_path: Path,
) -> bool:
    """Return whether a Git record names the same canonical lexical path."""
    registered_value = record.get("path")
    if not registered_value:
        return False
    lexical = _normalized_lexical_path(worktree_path)
    registered = _normalized_lexical_path(Path(registered_value))
    try:
        return (
            registered == lexical
            and lexical.resolve(strict=False) == lexical
            and registered.resolve(strict=False) == registered
        )
    except OSError:
        return False


def _ownership_changed(
    record: dict[str, str] | None,
    *,
    expected_branch: object,
    expected_head: object,
    expected_detached: bool,
) -> bool:
    """Return whether the registered worktree differs from its cleanup proof."""
    branch_changed = expected_branch is not None and (
        not isinstance(expected_branch, str)
        or not expected_branch
        or record is None
        or record.get("branch") != f"refs/heads/{expected_branch}"
    )
    head_changed = expected_head is not None and (
        not _is_full_commit_sha(expected_head)
        or record is None
        or record.get("commit") != expected_head
    )
    detached_changed = expected_detached and (record is None or bool(record.get("branch")))
    return branch_changed or head_changed or detached_changed


def _cleanup_local_branch(
    receipt: object,
    *,
    expected_branch: object,
    repo_root: Path,
    timeout: int,
) -> JobResult | None:
    """Delete one receipt-bound local branch, or report no request."""
    if receipt is None:
        return None
    if not isinstance(receipt, dict):
        return JobResult(ok=False, error="local branch cleanup receipt is invalid")
    cleanup_branch = receipt.get("branch")
    expected_sha = str(receipt.get("base_sha") or "")
    if (
        not isinstance(cleanup_branch, str)
        or cleanup_branch != expected_branch
        or not _is_full_commit_sha(expected_sha)
    ):
        return JobResult(ok=False, error="local branch cleanup receipt is invalid")
    deleted = delete_local_branch_if_unchanged(
        cleanup_branch,
        expected_sha,
        repo_root,
        timeout=timeout,
    )
    return JobResult(ok=True, value={"local_branch_deleted": deleted})


def _run_source_lane_cleanup(
    job: GitJob,
    *,
    worktree_path: Path,
    repo_root: Path,
    issue_number: int,
    expected_head: object,
    expected_detached: bool,
    worktree_manager_type: Any,
    remote_env: dict[str, str] | None,
    remote_config: tuple[str, ...],
    revalidate_remote: Callable[[], tuple[dict[str, str], tuple[str, ...]]] | None,
    admitted_metadata_lock: Path | None,
) -> JobResult:
    """Clean one receipt-owned source lane through its state owner."""
    try:
        source_lane = SourceLane(job.kwargs["source_lane"])
    except (KeyError, TypeError, ValueError):
        return JobResult(ok=False, error="source worktree cleanup lane is invalid")
    if issue_number < 1 or not _is_full_commit_sha(expected_head) or not expected_detached:
        return JobResult(ok=False, error="source worktree cleanup proof is invalid")
    manager = SourceWorkspaceManager(repo_root, repository=job.repo)
    if worktree_path.resolve() != manager.path_for(issue_number, source_lane).resolve():
        return JobResult(ok=False, error="source worktree cleanup identity is invalid")

    def physical_cleanup() -> None:
        generic_kwargs = dict(job.kwargs)
        generic_kwargs.pop("source_lane", None)
        result = run_cleanup_job(
            GitJob(
                repo=job.repo,
                op=job.op,
                timeout_s=job.timeout_s,
                kwargs=generic_kwargs,
                descr=job.descr,
                expected_repository=job.expected_repository,
                deadline_s=job.deadline_s,
            ),
            worktree_manager_type=worktree_manager_type,
            remote_env=remote_env,
            remote_config=remote_config,
            revalidate_remote=revalidate_remote,
            admitted_metadata_lock=admitted_metadata_lock,
        )
        if not result.ok:
            raise SourceWorkspaceError(result.error or "worktree cleanup failed")

    try:
        manager.cleanup(
            issue_number,
            source_lane,
            expected_revision=str(expected_head),
            expected_detached=expected_detached,
            physical_cleanup=physical_cleanup,
        )
    except SourceWorkspacePreparationError:
        return JobResult(ok=False, error="timeout")
    except SourceWorkspaceError as exc:
        return JobResult(ok=False, error=str(exc))
    return JobResult(ok=True)


def _release_branch_reservation(
    job: GitJob,
    *,
    remote_env: dict[str, str] | None,
    remote_config: tuple[str, ...],
    revalidate_remote: Callable[[], tuple[dict[str, str], tuple[str, ...]]] | None,
) -> JobResult:
    """Release one reserved branch after validating its immutable base."""
    branch_name = str(job.kwargs.get("branch") or "")
    base_sha = str(job.kwargs.get("base_sha") or "")
    repo_root_value = job.kwargs.get("repo_root")
    repo_root = Path(str(repo_root_value)) if repo_root_value else None
    if (
        not branch_name
        or not _is_full_commit_sha(base_sha)
        or repo_root is None
        or not repo_root.is_dir()
    ):
        return JobResult(
            ok=False,
            error="release_branch_reservation requires branch, base_sha, and repo_root",
        )
    if job.kwargs.get("created_by_this_attempt") is not True:
        return JobResult(ok=True, value=True)
    released = delete_reserved_branch_if_unchanged(
        branch_name,
        base_sha,
        repo_root,
        timeout=job.timeout_s,
        env=remote_env,
        remote_config=remote_config,
        revalidate_remote=revalidate_remote,
    )
    return JobResult(ok=True, value=released)


@contextlib.contextmanager
def _cleanup_metadata_lock(path: Path, job: GitJob) -> Iterator[None]:
    """Wait for metadata within the current job's deadline and cancellation."""
    deadline_s = time.monotonic() + job.timeout_s
    if job.deadline_s is not None:
        deadline_s = min(deadline_s, job.deadline_s)
    shutdown = current_operation_shutdown()
    with (
        operation_deadline(deadline_s, shutdown=shutdown),
        operation_file_lock(path, require_exclusive=True),
    ):
        yield


def _unexpected_staged_sibling(worktree_path: Path) -> Path | None:
    """Return a matching staged name that is not a removable directory."""
    pattern = re.compile(rf"\.{re.escape(worktree_path.name)}\.removing-[0-9a-f]{{32}}")
    try:
        entries = list(os.scandir(worktree_path.parent))
    except OSError:
        return None
    for entry in sorted(entries, key=lambda item: item.name):
        if not pattern.fullmatch(entry.name):
            continue
        if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
            return Path(entry.path)
    return None


def _partial_cleanup_paths(worktree_path: Path) -> list[Path]:
    """Return the partial checkout and any staged-removal siblings."""
    paths = [worktree_path]
    pattern = re.compile(rf"\.{re.escape(worktree_path.name)}\.removing-[0-9a-f]{{32}}")
    parent = worktree_path.parent
    try:
        entries = list(os.scandir(parent))
    except OSError:
        entries = []
    for entry in sorted(entries, key=lambda item: item.name):
        if (
            pattern.fullmatch(entry.name)
            and entry.is_dir(follow_symlinks=False)
            and not entry.is_symlink()
        ):
            paths.append(Path(entry.path))
    return paths


def _remove_partial_worktree_directory(  # noqa: C901
    worktree_path: Path,
    *,
    timeout_s: int,
    deadline_s: float | None = None,
) -> JobResult | None:
    """Delete a partial checkout and its staged siblings with bounded work.

    A timed-out ``git worktree remove`` can delete ``.git`` before the
    directory tree is gone. A retry then cannot run Git inside the path, so
    remove the remainder directly when no Git worktree link is present.
    """
    candidates = _partial_cleanup_paths(worktree_path)
    deadline = time.monotonic() + max(1, int(timeout_s))
    if deadline_s is not None:
        deadline = min(deadline, deadline_s)
    shutdown = current_operation_shutdown()
    for candidate in candidates:
        if candidate == worktree_path:
            if candidate.is_symlink():
                return None
            if candidate.exists() and not candidate.is_dir():
                return JobResult(
                    ok=False,
                    error="partial worktree cleanup path is not a directory",
                )
            if candidate.exists() and (candidate / ".git").exists():
                return None
            if not candidate.exists():
                continue
        if candidate != worktree_path and (candidate.is_symlink() or not candidate.is_dir()):
            continue
        stack: list[tuple[Path, bool]] = [(candidate, False)]
        while stack:
            if shutdown is not None and shutdown.is_set():
                return JobResult(ok=False, error="interrupted", interrupted=True)
            if time.monotonic() >= deadline:
                return JobResult(
                    ok=False,
                    value={"cleanup_progress": True},
                    error="partial worktree cleanup timed out",
                )
            current, remove_dir = stack.pop()
            try:
                if remove_dir:
                    current.rmdir()
                    continue
                if current.is_symlink() or not current.is_dir():
                    current.unlink(missing_ok=True)
                    continue
                stack.append((current, True))
                with os.scandir(current) as entries:
                    for entry in entries:
                        if shutdown is not None and shutdown.is_set():
                            return JobResult(ok=False, error="interrupted", interrupted=True)
                        if time.monotonic() >= deadline:
                            return JobResult(
                                ok=False,
                                value={"cleanup_progress": True},
                                error="partial worktree cleanup timed out",
                            )
                        child = Path(entry.path)
                        if entry.is_dir(follow_symlinks=False) and not entry.is_symlink():
                            stack.append((child, False))
                        else:
                            child.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except OSError as exc:
                return JobResult(ok=False, error=f"partial worktree cleanup failed: {exc}")
    return None


def _cleanup_partial_worktree(
    job: GitJob,
    *,
    worktree_path: Path,
    repo_root: Path,
    issue_number: int,
    expected_branch: object,
    quarantine_authorized: bool,
) -> JobResult | None:
    """Remove partial checkout state after Codex-session validation."""
    unexpected = _unexpected_staged_sibling(worktree_path)
    if unexpected is not None:
        return JobResult(
            ok=False,
            error="partial worktree cleanup found a non-directory staged path",
        )
    session_failure = _codex_session_cleanup_failure(
        worktree_path,
        repository=job.repo,
        issue_number=issue_number,
        require_quarantine=quarantine_authorized,
        detach_only=quarantine_authorized,
    )
    if session_failure is not None:
        return session_failure
    partial_failure = _remove_partial_worktree_directory(
        worktree_path,
        timeout_s=job.timeout_s,
        deadline_s=job.deadline_s,
    )
    if partial_failure is not None:
        return partial_failure
    if worktree_path.exists() or worktree_path.is_symlink():
        return JobResult(ok=False, error="partial worktree cleanup incomplete")
    if any(path.exists() for path in _partial_cleanup_paths(worktree_path)):
        return JobResult(ok=False, error="partial worktree cleanup incomplete")
    run(
        ["git", "worktree", "prune"],
        cwd=repo_root,
        check=False,
        timeout=job.timeout_s,
    )
    local_result = _cleanup_local_branch(
        job.kwargs.get("local_branch_cleanup"),
        expected_branch=expected_branch,
        repo_root=repo_root,
        timeout=job.timeout_s,
    )
    return local_result


class _SimpleDeadline:
    """Bounded deadline for cleanup operations."""

    def __init__(self, timeout_s: int | float) -> None:
        self._deadline = time.monotonic() + timeout_s

    def remaining(self) -> float:
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("The cleanup deadline expired")
        return remaining


def _is_clean_worktree(worktree_path: Path, timeout: int) -> bool:
    """Return whether the worktree holds no uncommitted changes."""
    status = run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=worktree_path,
        timeout=timeout,
    )
    return status.stdout.strip() == ""


def _expected_worktree_head_is_receipt_revision(
    worktree_path: Path, receipt_revision: str | None, timeout: int
) -> bool:
    """Confirm the worktree still sits at the lane's recorded revision."""
    if not receipt_revision:
        return False
    result = run(
        ["git", "rev-parse", "HEAD"],
        cwd=worktree_path,
        check=False,
        timeout=timeout,
    )
    return result.returncode == 0 and result.stdout.strip() == receipt_revision


def _validate_lane_cleanup_args(job: GitJob) -> tuple[Path, Path, int, str] | JobResult:
    """Parse and validate the teardown request arguments."""
    worktree_path = Path(str(job.kwargs.get("worktree_path") or ""))
    repo_root = Path(str(job.kwargs.get("repo_root") or ""))
    issue_number = job.kwargs.get("issue_number")
    branch = job.kwargs.get("expected_branch")
    if (
        not worktree_path.is_absolute()
        or not repo_root.is_dir()
        or isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number < 1
        or not isinstance(branch, str)
        or not branch
    ):
        return JobResult(ok=False, error="impl-lane cleanup identity is invalid")
    if not job.transport_repository:
        return JobResult(ok=False, error="impl-lane cleanup repository is missing")
    return worktree_path, repo_root, issue_number, branch


def _teardown_preserve(reason: str) -> JobResult:
    return JobResult(ok=True, value={"preserved": True, "reason": reason})


def _read_lane_receipt(manager: SourceWorkspaceManager, issue_number: int) -> Any:
    """Read the durable implementation lane receipt, or None when absent."""
    return manager._read_receipt(issue_number, SourceLane.IMPLEMENTATION)


def _receipt_identity_problem(
    manager: SourceWorkspaceManager,
    receipt: Any,
    expected_path: Path,
    branch: str,
    issue_number: int,
    worktree_path: Path,
) -> JobResult | None:
    """Return a failure/preserve result when the receipt is not bound to this lane."""
    try:
        receipt_path = receipt.path.resolve()
        worktree_lexical = worktree_path.resolve()
    except OSError:
        return JobResult(ok=False, error="impl-lane cleanup path changed")
    if (
        receipt.repository != manager.repository
        or receipt.item_number != issue_number
        or receipt_path != expected_path.resolve()
        or receipt_path != worktree_lexical
    ):
        return JobResult(ok=False, error="impl-lane cleanup identity is invalid")
    if receipt.branch != branch:
        return _teardown_preserve("lane branch changed")
    if receipt.obligations:
        return _teardown_preserve("receipt obligations remain")
    return None


def _remove_teardown_worktree(
    worktree_path: Path, repo_root: Path, timeout: int
) -> JobResult | None:
    """Remove a clean teardown worktree (best-effort, tolerant of absence)."""
    if not worktree_path.exists():
        return None
    removed = run(
        ["git", "worktree", "remove", str(worktree_path)],
        cwd=repo_root,
        check=False,
        timeout=timeout,
    )
    if removed.returncode != 0:
        error = removed.stderr.strip() or "unknown error"
        return JobResult(ok=False, error=f"impl-lane worktree removal failed: {error}")
    run(
        ["git", "worktree", "prune"],
        cwd=repo_root,
        check=False,
        timeout=timeout,
    )
    return None


def _cleanup_impl_lane(
    job: GitJob,
    *,
    admitted_metadata_lock: Path | None = None,
) -> JobResult:
    """Tear down a failed writer lane that holds no unique work.

    Removes the worktree, the durable lane receipt, and the stale pending-rebase
    records so the item may be retried cleanly. Nothing is removed when the lane
    carries unique work: uncommitted changes, a recorded receipt with active
    obligations, a worktree at any head other than the recorded revision, or a
    missing receipt for an existing worktree. The local branch is deliberately
    kept: it is the PR branch's birthplace and is harmless and safe to reuse.
    """
    from hephaestus.automation.rebase_recovery import PendingRebaseStore

    validated = _validate_lane_cleanup_args(job)
    if isinstance(validated, JobResult):
        return validated
    worktree_path, repo_root, issue_number, branch = validated
    manager = SourceWorkspaceManager(repo_root, repository=job.repo)
    try:
        receipt = _read_lane_receipt(manager, issue_number)
    except SourceWorkspaceError as exc:
        return _teardown_preserve(f"receipt unreadable: {type(exc).__name__}")
    if receipt is None:
        if worktree_path.exists() or worktree_path.is_symlink():
            return _teardown_preserve("worktree without a lane receipt")
        return JobResult(ok=True, value={"preserved": False, "reason": "no-receipt"})
    expected_path = manager.path_for(issue_number, SourceLane.IMPLEMENTATION)
    identity_error = _receipt_identity_problem(
        manager, receipt, expected_path, branch, issue_number, worktree_path
    )
    if identity_error is not None:
        return identity_error
    if not _is_clean_worktree(worktree_path, job.timeout_s):
        return _teardown_preserve("uncommitted changes")
    if not _expected_worktree_head_is_receipt_revision(
        worktree_path, receipt.revision, job.timeout_s
    ):
        return _teardown_preserve("worktree head moved")
    removal_error = _remove_teardown_worktree(worktree_path, repo_root, job.timeout_s)
    if removal_error is not None:
        return removal_error
    for name in (f"{issue_number}-impl.json", f"{issue_number}-impl-transition.json"):
        target = manager.state_dir / name
        if target.exists():
            target.unlink()
    try:
        store = PendingRebaseStore(manager.common_dir, deadline=_SimpleDeadline(job.timeout_s))
        store.discard_records(issue_number)
    except Exception as exc:
        logger.warning(
            "impl-lane cleanup: could not discard pending-rebase records for #%s: %s",
            issue_number,
            exc,
        )
    return JobResult(ok=True)


def run_cleanup_job(  # noqa: C901 - cleanup validates independent durable receipts
    job: GitJob,
    *,
    worktree_manager_type: Any = WorktreeManager,
    remote_env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
    revalidate_remote: Callable[[], tuple[dict[str, str], tuple[str, ...]]] | None = None,
    admitted_metadata_lock: Path | None = None,
) -> JobResult:
    """Run one validated worktree or reservation cleanup operation."""
    if job.op == "cleanup_impl_lane":
        return _cleanup_impl_lane(job, admitted_metadata_lock=admitted_metadata_lock)
    if job.op == "release_branch_reservation":
        return _release_branch_reservation(
            job,
            remote_env=remote_env,
            remote_config=remote_config,
            revalidate_remote=revalidate_remote,
        )

    if job.op != "remove_worktree":
        raise TypeError(f"unsupported cleanup Git operation: {job.op}")
    if job.kwargs.get("worktree_path"):
        worktree_path = Path(str(job.kwargs["worktree_path"]))
        repo_root = Path(str(job.kwargs.get("repo_root") or get_repo_root()))
        issue_number = job.kwargs.get("issue_number")
        expected_branch = job.kwargs.get("expected_branch")
        expected_head = job.kwargs.get("expected_head")
        expected_detached = job.kwargs.get("expected_detached", False)
        if (
            isinstance(issue_number, bool)
            or not isinstance(issue_number, int)
            or not _is_expected_worktree_path(
                worktree_path,
                repo_root=repo_root,
                issue_number=issue_number,
                repository=job.transport_repository,
            )
            or (expected_branch is None and expected_head is None)
            or not isinstance(expected_detached, bool)
        ):
            return JobResult(ok=False, error="worktree cleanup identity is invalid")
        if job.kwargs.get("source_lane") is not None:
            return _run_source_lane_cleanup(
                job,
                worktree_path=worktree_path,
                repo_root=repo_root,
                issue_number=issue_number,
                expected_head=expected_head,
                expected_detached=expected_detached,
                worktree_manager_type=worktree_manager_type,
                remote_env=remote_env,
                remote_config=remote_config,
                revalidate_remote=revalidate_remote,
                admitted_metadata_lock=admitted_metadata_lock,
            )
        metadata_lock = admitted_metadata_lock or worktree_manager_type.git_metadata_lock_path(
            repo_root
        )
        with _cleanup_metadata_lock(metadata_lock, job):
            record = _worktree_record(
                worktree_path,
                repo_root=repo_root,
                timeout=job.timeout_s,
                worktree_manager_type=worktree_manager_type,
            )
            if record is None and not worktree_path.exists():
                if _unexpected_staged_sibling(worktree_path) is not None:
                    return JobResult(
                        ok=False,
                        error="partial worktree cleanup found a non-directory staged path",
                    )
                if len(_partial_cleanup_paths(worktree_path)) > 1:
                    quarantine_authorized, quarantine_failure = _codex_session_quarantine_proof(
                        worktree_path,
                        repository=job.repo,
                        issue_number=issue_number,
                    )
                    if quarantine_failure is not None:
                        return quarantine_failure
                    partial_result = _cleanup_partial_worktree(
                        job,
                        worktree_path=worktree_path,
                        repo_root=repo_root,
                        issue_number=issue_number,
                        expected_branch=expected_branch,
                        quarantine_authorized=quarantine_authorized,
                    )
                    return partial_result or JobResult(ok=True)
                session_failure = _codex_session_cleanup_failure(
                    worktree_path,
                    repository=job.repo,
                    issue_number=issue_number,
                )
                if session_failure is not None:
                    return session_failure
                local_result = _cleanup_local_branch(
                    job.kwargs.get("local_branch_cleanup"),
                    expected_branch=expected_branch,
                    repo_root=repo_root,
                    timeout=job.timeout_s,
                )
                return local_result or JobResult(ok=True)
            if record is not None and not _record_matches_canonical_worktree(
                record,
                worktree_path,
            ):
                return JobResult(ok=False, error="worktree cleanup identity is invalid")
            if record is None and worktree_path.exists() and not (worktree_path / ".git").exists():
                quarantine_authorized, quarantine_failure = _codex_session_quarantine_proof(
                    worktree_path,
                    repository=job.repo,
                    issue_number=issue_number,
                )
                if quarantine_failure is not None:
                    return quarantine_failure
                partial_result = _cleanup_partial_worktree(
                    job,
                    worktree_path=worktree_path,
                    repo_root=repo_root,
                    issue_number=issue_number,
                    expected_branch=expected_branch,
                    quarantine_authorized=quarantine_authorized,
                )
                return partial_result or JobResult(ok=True)
            if _ownership_changed(
                record,
                expected_branch=expected_branch,
                expected_head=expected_head,
                expected_detached=expected_detached,
            ):
                return JobResult(ok=False, error="worktree cleanup ownership changed")
            quarantine_authorized, quarantine_failure = _codex_session_quarantine_proof(
                worktree_path,
                repository=job.repo,
                issue_number=issue_number,
            )
            if quarantine_failure is not None:
                return quarantine_failure
            try:
                status = run(
                    ["git", "status", "--porcelain", "--untracked-files=all"],
                    cwd=worktree_path,
                    timeout=job.timeout_s,
                )
            except Exception as exc:
                if isinstance(exc, InterruptedError) or type(exc).__name__ == "TimeoutExpired":
                    raise
                if (
                    worktree_path.is_symlink()
                    or not worktree_path.is_dir()
                    or (worktree_path / ".git").exists()
                ):
                    raise
                partial_result = _cleanup_partial_worktree(
                    job,
                    worktree_path=worktree_path,
                    repo_root=repo_root,
                    issue_number=issue_number,
                    expected_branch=expected_branch,
                    quarantine_authorized=quarantine_authorized,
                )
                return partial_result or JobResult(ok=True)
            if status.stdout.strip() and not quarantine_authorized:
                # Preserve the worktree. Git will not remove a checkout that
                # holds uncommitted work, and discarding it would destroy the
                # agent's edits.
                logger.warning(
                    "worktree %s has uncommitted changes; preserving it. "
                    "Recovery: commit or remove the changes by hand, then run cleanup again.",
                    worktree_path,
                )
                return JobResult(
                    ok=True,
                    error=None,
                )
            session_failure = _codex_session_cleanup_failure(
                worktree_path,
                repository=job.repo,
                issue_number=issue_number,
                require_quarantine=quarantine_authorized,
                detach_only=quarantine_authorized,
            )
            if session_failure is not None:
                return session_failure
            command = ["git", "worktree", "remove"]
            if quarantine_authorized:
                command.append("--force")
            command.append(str(worktree_path))
            run(command, cwd=repo_root, timeout=job.timeout_s)
            if quarantine_authorized:
                session_failure = _codex_session_cleanup_failure(
                    worktree_path,
                    repository=job.repo,
                    issue_number=issue_number,
                    require_quarantine=True,
                )
                if session_failure is not None:
                    return session_failure
            run(
                ["git", "worktree", "prune"],
                cwd=repo_root,
                check=False,
                timeout=job.timeout_s,
            )
            local_result = _cleanup_local_branch(
                job.kwargs.get("local_branch_cleanup"),
                expected_branch=expected_branch,
                repo_root=repo_root,
                timeout=job.timeout_s,
            )
            if local_result is not None:
                return local_result
        return JobResult(ok=True)
    return JobResult(ok=False, error="cleanup requires an exact worktree path")
