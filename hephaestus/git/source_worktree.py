"""Deterministic, revision-bound worktrees for source-reading agents."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import stat
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Self, cast

from hephaestus.agents.workspace import (
    DirtyDirectClaim,
    DirtyPlanIdentity,
    DirtySourceOperation,
    SourceLane,
    WorkspaceBinding,
    WorkspaceBindingError,
    validate_workspace_binding,
)
from hephaestus.config.child_environments import build_git_signing_env
from hephaestus.git.commit_paths import parse_porcelain_status
from hephaestus.git.runtime import (
    current_operation_shutdown,
    operation_deadline,
    operation_file_lock,
    remaining_operation_timeout,
)
from hephaestus.git.snapshot import (
    _dirty_worktree_content_snapshot,
    _dirty_worktree_snapshot_evidence,
)
from hephaestus.git.worktree_manager import (
    ImplementationWriterAuthority,
    WorktreeManager,
    consume_implementation_writer_authority,
)
from hephaestus.git.worktree_receipt import (
    WorktreeCreationReceiptError,
    WorktreeReceiptDiagnostic,
    WorktreeReceiptDisposition,
    normalize_worktree_receipt_metadata,
)
from hephaestus.git.writer import (
    ImplementationWriterHandoff,
    implementation_writer_handoff,
)
from hephaestus.io.utils import write_secure
from hephaestus.utils.directory_mode import (
    create_private_directory,
    normalize_private_directory,
)
from hephaestus.utils.file_lock import LockUnavailableError, file_lock
from hephaestus.utils.helpers import run_subprocess
from hephaestus.utils.worktree_identity import source_worktree_name

#: Bound on the named uncommitted paths in one recovery action. The action
#: field accepts 8192 characters, and ten paths stay readable for an operator.
_DIRTY_SUMMARY_LIMIT = 10
_DIRTY_PATH_MAX = 160
#: Retry interval for a bounded Git metadata lock wait. It matches the lane
#: lock wait and avoids a busy spin.
_GIT_LOCK_RETRY_INTERVAL_S = 0.1
#: Terminal causes whose recovery action names the uncommitted work. The
#: transition-incomplete action must stay byte-identical, because the terminal
#: reader compares it to the action the transition journal derives.
_NAMED_WORK_CAUSES = frozenset(
    {"source_workspace_recovery_receipt_invalid", "source_workspace_legacy_unproven"}
)

logger = logging.getLogger(__name__)

#: Upper bound for one /proc/locks read or one process-name read. These
#: reads are best-effort and must never fail the wait.
_PROC_LIMIT_BYTES = 64 * 1024


def _read_proc_locks() -> str:
    """Read the kernel lock table; a missing or unreadable table is empty."""
    try:
        return Path("/proc/locks").read_text(encoding="utf-8", errors="replace")[:_PROC_LIMIT_BYTES]
    except OSError:
        return ""


def _metadata_lock_holder_identity(lock_path: Path) -> str:
    """Return the best-effort identity of the process holding a locked file.

    An exclusive ``flock`` carries no holder identity, so identity is read
    from ``/proc/locks`` when the platform exposes it. A missing entry or a
    read failure returns ``"unknown"``; the lookup never fails the wait.

    This must be sampled while the waiter does not hold the file. After the
    waiter acquires the lock, ``/proc/locks`` would show the waiter itself;
    callers must sample during a failed acquisition.
    """
    try:
        stat = lock_path.stat()
        entries = _read_proc_locks()
    except OSError:
        return "unknown"
    for line in entries.splitlines():
        tokens = line.split()
        # The dev:inode composite carries at least two colons; it is the
        # field whose last segment is the lock file's inode.
        dev_inode_idx = next(
            (index for index, token in enumerate(tokens) if token.count(":") >= 2), None
        )
        if dev_inode_idx is None:
            continue
        if tokens[dev_inode_idx].split(":")[-1] != str(stat.st_ino):
            continue
        pid = tokens[dev_inode_idx - 1] if dev_inode_idx >= 1 else ""
        if not pid.isdigit():
            continue
        try:
            name = Path(f"/proc/{pid}/comm").read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            name = ""
        name = name[:_PROC_LIMIT_BYTES].strip()
        return f"pid {pid} ({name})" if name else f"pid {pid}"
    return "unknown"


class SourceWorkspaceRecoveryKind(StrEnum):
    """Classify a source-workspace condition that needs operator recovery."""

    DIRTY_WORKTREE = "dirty_worktree"
    REVISION_DRIFT = "revision_drift"
    BRANCH_MISMATCH = "branch_mismatch"
    FOREIGN_OWNER = "foreign_owner"
    RECEIPT_PATH_MISSING = "receipt_path_missing"
    UNPROVEN_PREDECESSOR = "unproven_predecessor"
    DURABLE_OBLIGATIONS = "durable_obligations"


@dataclass(frozen=True, slots=True)
class SourceWorkspaceRecovery:
    """Describe one safe manual action for a rejected source workspace."""

    kind: SourceWorkspaceRecoveryKind
    item_number: int
    path: Path
    receipt_path: Path
    manual_action: str

    def to_dict(self) -> dict[str, object]:
        """Return the bounded recovery record for a worker result."""
        return {
            "kind": self.kind.value,
            "item_number": self.item_number,
            "path": str(self.path),
            "receipt_path": str(self.receipt_path),
            "manual_action": self.manual_action,
        }


class SourceWorkspaceError(RuntimeError):
    """Raised when a source lane cannot be prepared safely."""

    def __init__(
        self,
        message: str,
        *,
        recovery: SourceWorkspaceRecovery | None = None,
        legacy_migration: bool = False,
        disposition: WorktreeReceiptDisposition = WorktreeReceiptDisposition.OPERATIONAL,
        diagnostic: WorktreeReceiptDiagnostic | None = None,
    ) -> None:
        """Initialize the error and its optional operator recovery record."""
        super().__init__(message)
        self.recovery = recovery
        self.legacy_migration = legacy_migration
        self.worktree_materialized = False
        self.disposition, self.diagnostic = normalize_worktree_receipt_metadata(
            disposition, diagnostic
        )


def _deterministic_source_error(
    message: str,
    field: str,
    expected: str,
    actual: str,
    *,
    recovery: SourceWorkspaceRecovery | None = None,
) -> SourceWorkspaceError:
    """Build a terminal source-evidence failure with safe field diagnostics."""
    return SourceWorkspaceError(
        message,
        recovery=recovery,
        disposition=WorktreeReceiptDisposition.DETERMINISTIC,
        diagnostic=WorktreeReceiptDiagnostic(field, expected, actual),
    )


class FleetAttemptFence:
    """Change one durable attempt obligation only within its source lease."""

    def __init__(self, digest: str) -> None:
        """Bind correlation to one bounded digest without granting admission."""
        if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise SourceWorkspaceError("Fleet attempt digest is invalid")
        self._name = f"fleet-attempt:{digest}"
        self._change: Callable[[bool], None] | None = None
        self._attempted = False
        self._armed = False

    @property
    def name(self) -> str:
        """Return the immutable obligation name for this attempt."""
        return self._name

    def _attach(self, change: Callable[[bool], None]) -> None:
        if self._change is not None or self._attempted:
            raise SourceWorkspaceError("Fleet attempt fence already has a lease")
        self._change = change

    def _detach(self) -> None:
        self._change = None

    def arm(self) -> None:
        """Persist exclusion before the caller can dispatch its input."""
        if self._change is None:
            raise SourceWorkspaceError("Fleet source lease is not active")
        if self._attempted:
            raise SourceWorkspaceError("Fleet attempt fence was already used")
        self._attempted = True
        self._change(True)
        self._armed = True

    def complete(self) -> None:
        """Clear this obligation after the caller confirms terminal disposal."""
        if self._change is None:
            raise SourceWorkspaceError("Fleet source lease is not active")
        if not self._armed:
            raise SourceWorkspaceError("Fleet attempt fence is not armed")
        self._change(False)
        self._armed = False


def _reject_fleet_fence(receipt: SourceWorkspaceReceipt | None) -> None:
    """Refuse a new writer while an earlier attempt has an uncertain result."""
    if receipt is not None and any(
        name.startswith("fleet-attempt:") for name in receipt.obligations
    ):
        raise SourceWorkspaceError("Fleet attempt requires reconciliation")


@dataclass(frozen=True, slots=True)
class SourceWorkspaceTerminalReference:
    """Identify a failure snapshot without granting writer authority."""

    identity: str
    content_sha256: str

    def to_dict(self) -> dict[str, str]:
        """Return the bounded transport fields."""
        return {"identity": self.identity, "content_sha256": self.content_sha256}

    @classmethod
    def from_dict(cls, value: object) -> Self:
        """Reject malformed terminal references."""
        if (
            not isinstance(value, dict)
            or set(value) != {"identity", "content_sha256"}
            or not isinstance(value["identity"], str)
            or re.fullmatch(r"[1-9][0-9]*-impl-terminal\.json", value["identity"]) is None
            or not _terminal_digest_valid(value["content_sha256"])
        ):
            raise SourceWorkspaceError("source workspace terminal reference is invalid")
        return cls(value["identity"], value["content_sha256"])


class SourceWorkspaceCreationFailure(StrEnum):
    """Identify a creation-failure boundary without private exception text."""

    UNKNOWN = "unknown"
    REMOTE_REFRESH = "remote_refresh"
    WRITER_TRANSITION = "writer_transition"
    WORKTREE_CREATE = "worktree_create"
    WRITER_OWNERSHIP = "writer_ownership"
    WRITER_RECEIPT = "writer_receipt"
    POST_CREATE_PREPARATION = "post_create_preparation"


@dataclass(frozen=True, slots=True)
class SourceWorkspaceTerminalView:
    """Return the verified terminal result and preservation action."""

    phase: str
    outcome: str
    cause: str
    action: str
    path: Path
    requested_branch: str | None
    requested_base_sha: str | None
    reservation_disposition: str = "preserve"
    creation_failure: SourceWorkspaceCreationFailure = SourceWorkspaceCreationFailure.UNKNOWN


def normalize_source_workspace_creation_failure(value: object) -> SourceWorkspaceCreationFailure:
    """Return a known category or the safe default."""
    if isinstance(value, SourceWorkspaceCreationFailure):
        return value
    if type(value) is str:
        try:
            return SourceWorkspaceCreationFailure(value)
        except ValueError:
            pass
    return SourceWorkspaceCreationFailure.UNKNOWN


class SourceWorkspaceCreationError(SourceWorkspaceError):
    """Carry a recoverable writer-creation failure and its safe category."""

    def __init__(
        self,
        message: str,
        *,
        requested_branch: str | None = None,
        requested_base_sha: str | None = None,
        recovery: SourceWorkspaceRecovery | None = None,
        creation_failure: SourceWorkspaceCreationFailure = SourceWorkspaceCreationFailure.UNKNOWN,
        requested_reservation_created: bool = False,
        legacy_migration: bool = False,
        disposition: WorktreeReceiptDisposition = WorktreeReceiptDisposition.OPERATIONAL,
        diagnostic: WorktreeReceiptDiagnostic | None = None,
        log_detail: str | None = None,
    ) -> None:
        """Keep request details for a later lane-locked recovery attempt."""
        super().__init__(
            message,
            recovery=recovery,
            legacy_migration=legacy_migration,
            disposition=disposition,
            diagnostic=diagnostic,
        )
        self.requested_branch = requested_branch
        self.requested_base_sha = requested_base_sha
        self.requested_reservation_created = requested_reservation_created
        self.creation_failure = normalize_source_workspace_creation_failure(creation_failure)
        self.log_detail = log_detail
        self.path: Path | None = None
        self.preserve = True


class SourceWorkspaceTerminalError(SourceWorkspaceCreationError):
    """Read and write legacy terminal evidence for existing callers."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialize legacy evidence state without making creation terminal."""
        super().__init__(*args, **kwargs)
        self.terminal_reference: SourceWorkspaceTerminalReference | None = None


def _terminal_digest_valid(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _terminal_json_digest(value: dict[str, object]) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _action_token(value: str, *, limit: int | None = None) -> str:
    """Return one action-safe token for a porcelain status or path.

    A porcelain path can hold a newline or another control character. The
    ledger writes one line per item, so each control character becomes a
    space and a long path is truncated.

    Args:
        value: The status code or repository path.
        limit: Maximum characters to keep, including the extension mark.

    Returns:
        The cleaned and bounded token, or ``"?"`` when nothing remains.

    """
    cleaned = "".join(
        " " if character < " " or character == "\x7f" else character for character in value
    )
    if limit is not None and len(cleaned) > limit:
        cleaned = f"{cleaned[: limit - 1]}…"
    return cleaned or "?"


def _terminal_json_object(data: bytes) -> dict[str, Any]:
    def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate terminal evidence key")
            result[key] = value
        return result

    result = json.loads(data.decode("utf-8"), object_pairs_hook=unique_pairs)
    if not isinstance(result, dict):
        raise ValueError("terminal evidence must be an object")
    return result


_SOURCE_EVIDENCE_MAX_BYTES = 64 * 1024


def _terminal_read_bytes(path: Path) -> bytes:
    """Read bounded evidence and classify operating-system failures as operational."""
    try:
        return _terminal_read_bytes_unchecked(path)
    except (SourceWorkspaceError, FileNotFoundError):
        raise
    except OSError as exc:
        raise SourceWorkspaceError(
            f"cannot securely read source workspace evidence: {path}"
        ) from exc


def _terminal_read_bytes_unchecked(path: Path) -> bytes:
    """Read one bounded regular file without following links."""
    nofollow = getattr(os, "O_NOFOLLOW", None)
    nonblock = getattr(os, "O_NONBLOCK", None)
    if (
        not isinstance(nofollow, int)
        or not nofollow
        or not isinstance(nonblock, int)
        or not nonblock
    ):
        raise SourceWorkspaceError("secure source workspace evidence reads are unavailable")
    if path.parent.is_symlink():
        raise _deterministic_source_error(
            "source workspace evidence directory is invalid",
            "evidence.parent_type",
            "directory",
            "symlink",
        )
    if path.parent.resolve() != path.parent:
        raise _deterministic_source_error(
            "source workspace evidence directory is invalid",
            "evidence.parent_path",
            "canonical",
            "mismatch",
        )
    descriptor = os.open(path, os.O_RDONLY | nofollow | nonblock)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise _deterministic_source_error(
                "source workspace evidence file is invalid",
                "evidence.file_type",
                "regular_file",
                "non_regular",
            )
        if before.st_size > _SOURCE_EVIDENCE_MAX_BYTES:
            raise _deterministic_source_error(
                "source workspace evidence is too large",
                "evidence.size",
                "within_limit",
                "exceeds_limit",
            )
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = os.read(descriptor, _SOURCE_EVIDENCE_MAX_BYTES + 1 - size)
            if not chunk:
                break
            size += len(chunk)
            if size > _SOURCE_EVIDENCE_MAX_BYTES:
                raise _deterministic_source_error(
                    "source workspace evidence is too large",
                    "evidence.size",
                    "within_limit",
                    "exceeds_limit",
                )
            chunks.append(chunk)
        after = os.fstat(descriptor)
        current = path.lstat()

        def identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

        if identity(before) != identity(after) or identity(after) != identity(current):
            raise SourceWorkspaceError("source workspace evidence changed during read")
        return b"".join(chunks)
    finally:
        os.close(descriptor)


class SourceWorkspacePreparationCause(StrEnum):
    """Stable causes for source-workspace failures."""

    LANE_LOCK_UNAVAILABLE = "lane_lock_unavailable"
    GIT_METADATA_LOCK_UNAVAILABLE = "git_metadata_lock_unavailable"
    GIT_TIMEOUT = "git_timeout"
    DIRTY_CLAIM_STALE = "dirty_claim_stale"


class SourceWorkspacePreparationError(SourceWorkspaceError):
    """Raised for one typed source-workspace failure."""

    def __init__(self, cause: SourceWorkspacePreparationCause, detail: str = "") -> None:
        """Initialize a classified preparation failure."""
        self.cause = cause
        message = cause.value if not detail else f"{cause.value}: {detail}"
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class _PreparationDeadline:
    """Absolute deadline and monotonic clock for one bounded preparation."""

    expires_at: float
    monotonic: Callable[[], float]
    shutdown: threading.Event | None = None
    #: When set, a wait for a shared Git metadata lock is bounded by this
    #: absolute time. It can extend past ``expires_at`` so that lock contention
    #: uses the configured lock budget, not the short subprocess budget.
    lock_deadline: float | None = None

    def remaining(self) -> float:
        """Return the remaining subprocess time or raise a stable timeout."""
        if self.shutdown is not None and self.shutdown.is_set():
            raise InterruptedError("source workspace operation cancelled")
        remaining = self.expires_at - self.monotonic()
        if remaining <= 0:
            raise SourceWorkspacePreparationError(
                SourceWorkspacePreparationCause.GIT_TIMEOUT,
                "source workspace preparation deadline expired",
            )
        return remaining

    def with_git_lock_timeout(self, git_lock_timeout_s: float | None) -> _PreparationDeadline:
        """Return this deadline with a separate budget for a metadata lock wait."""
        if git_lock_timeout_s is None:
            return self
        if (
            isinstance(git_lock_timeout_s, bool)
            or not isinstance(git_lock_timeout_s, (int, float))
            or not math.isfinite(git_lock_timeout_s)
            or git_lock_timeout_s <= 0
        ):
            raise ValueError("git_lock_timeout_s must be a finite positive value")
        return replace(self, lock_deadline=self.monotonic() + float(git_lock_timeout_s))

    def lock_remaining(self) -> float:
        """Return the remaining Git metadata lock time or raise a stable timeout."""
        if self.shutdown is not None and self.shutdown.is_set():
            raise InterruptedError("source workspace operation cancelled")
        limit = self.expires_at if self.lock_deadline is None else self.lock_deadline
        remaining = limit - self.monotonic()
        if remaining <= 0:
            raise SourceWorkspacePreparationError(
                SourceWorkspacePreparationCause.GIT_TIMEOUT,
                "source workspace Git metadata lock wait exceeded its budget",
            )
        return remaining


@dataclass(frozen=True, slots=True)
class SourceWorkspaceReceipt:
    """Durable ownership and revision record for one source lane."""

    repository: str
    repository_identity: str
    ownership_key: str
    item_number: int
    lane: SourceLane
    path: Path
    revision: str
    generation: int
    detached: bool
    branch: str | None
    obligations: tuple[str, ...] = ()
    schema_version: int = 1
    dirty_claim: DirtyDirectClaim | None = None

    def to_binding(self, repo_root: Path) -> WorkspaceBinding:
        """Return the source binding described by these immutable facts."""
        return replace(
            WorkspaceBinding.source(
                cwd=self.path,
                reusable_root=repo_root,
                repository=self.repository,
                ownership_key=self.ownership_key,
                item_number=self.item_number,
                lane=self.lane,
                revision=self.revision,
                generation=self.generation,
                detached=self.detached,
            ),
            schema_version=self.schema_version,
            dirty_claim=self.dirty_claim,
        )

    def to_dict(self) -> dict[str, object]:
        """Return a JSON-compatible receipt."""
        payload: dict[str, object] = {
            "schema_version": self.schema_version,
            "repository": self.repository,
            "repository_identity": self.repository_identity,
            "ownership_key": self.ownership_key,
            "item_number": self.item_number,
            "lane": self.lane.value,
            "path": str(self.path),
            "revision": self.revision,
            "generation": self.generation,
            "detached": self.detached,
            "branch": self.branch,
            "obligations": list(self.obligations),
        }
        if self.schema_version == 2:
            payload["dirty_claim"] = self.dirty_claim.to_dict() if self.dirty_claim else None
        return payload

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Self:
        """Parse a durable receipt with a closed schema."""
        fields = {
            "schema_version",
            "repository",
            "repository_identity",
            "ownership_key",
            "item_number",
            "lane",
            "path",
            "revision",
            "generation",
            "detached",
            "branch",
            "obligations",
        }
        if payload.get("schema_version") == 2:
            fields.add("dirty_claim")
        if set(payload) != fields:
            raise _deterministic_source_error(
                "source workspace receipt schema mismatch",
                "receipt.schema",
                "closed_schema",
                "mismatch",
            )
        dirty_claim = None
        if payload["schema_version"] == 2:
            try:
                dirty_claim = DirtyDirectClaim.from_dict(payload["dirty_claim"])
            except SourceWorkspaceError as exc:
                if exc.diagnostic is not None:
                    raise
                raise _deterministic_source_error(
                    "invalid source workspace receipt",
                    "receipt.dirty_claim",
                    "valid_record",
                    "invalid",
                ) from exc
            except (WorkspaceBindingError, TypeError, ValueError) as exc:
                raise _deterministic_source_error(
                    "invalid source workspace receipt",
                    "receipt.dirty_claim",
                    "valid_record",
                    "invalid",
                ) from exc

        def convert(field: str, expected: str, converter: Callable[[], Any]) -> Any:
            try:
                return converter()
            except (TypeError, ValueError) as exc:
                raise _deterministic_source_error(
                    "invalid source workspace receipt",
                    field,
                    expected,
                    "invalid",
                ) from exc

        branch = payload["branch"]
        receipt = cls(
            schema_version=convert(
                "receipt.schema_version", "integer", lambda: int(payload["schema_version"])
            ),
            repository=convert("receipt.repository", "string", lambda: str(payload["repository"])),
            repository_identity=convert(
                "receipt.repository_identity",
                "string",
                lambda: str(payload["repository_identity"]),
            ),
            ownership_key=convert(
                "receipt.ownership_key", "string", lambda: str(payload["ownership_key"])
            ),
            item_number=convert(
                "receipt.item_number", "integer", lambda: int(payload["item_number"])
            ),
            lane=convert("receipt.lane", "source_lane", lambda: SourceLane(payload["lane"])),
            path=convert("receipt.path", "path", lambda: Path(str(payload["path"]))),
            revision=convert("receipt.revision", "string", lambda: str(payload["revision"])),
            generation=convert(
                "receipt.generation", "positive_integer", lambda: int(payload["generation"])
            ),
            detached=convert("receipt.detached", "boolean", lambda: bool(payload["detached"])),
            branch=convert(
                "receipt.branch",
                "optional_branch",
                lambda: str(branch) if branch is not None else None,
            ),
            obligations=convert(
                "receipt.obligations",
                "string_sequence",
                lambda: tuple(str(value) for value in payload["obligations"]),
            ),
            dirty_claim=dirty_claim,
        )
        if receipt.schema_version not in (1, 2):
            raise _deterministic_source_error(
                "unsupported source workspace receipt",
                "receipt.schema",
                "closed_schema",
                "mismatch",
            )
        if receipt.generation < 1:
            raise _deterministic_source_error(
                "unsupported source workspace receipt",
                "receipt.generation",
                "positive_integer",
                "invalid",
            )
        return receipt


def _git(
    cwd: Path,
    *args: str,
    check: bool = True,
    deadline: _PreparationDeadline | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Git, applying the shared preparation deadline when supplied."""
    try:
        timeout = remaining_operation_timeout(
            deadline.remaining() if deadline is not None else None
        )
        if timeout is not None:
            shutdown = deadline.shutdown if deadline is not None else current_operation_shutdown()
            cancellation: dict[str, Any] = {"shutdown": shutdown} if shutdown is not None else {}
            return run_subprocess(
                ["git", *args],
                cwd=cwd,
                check=check,
                timeout=timeout,
                env=build_git_signing_env(),
                log_on_error=False,
                track_process_group=True,
                **cancellation,
            )
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=check,
            capture_output=True,
            text=True,
            env=build_git_signing_env(),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        if deadline is None:  # pragma: no cover - subprocess timeout is caller-owned here
            raise
        raise SourceWorkspacePreparationError(
            SourceWorkspacePreparationCause.GIT_TIMEOUT,
            "Git operation exceeded the source workspace preparation deadline",
        ) from exc


_TRANSITION_PHASES = frozenset(
    {
        "prepared",
        "predecessor_removing",
        "successor_creating",
        "successor_created",
        "authority_minted",
        "receipt_pending",
    }
)


@dataclass(frozen=True, slots=True)
class _ImplementationWriterTransitionJournal:
    """Closed-schema durable record for one writer handoff."""

    repository: str
    repository_identity: str
    ownership_key: str
    item_number: int
    lane: SourceLane
    transition: str
    phase: str
    predecessor: SourceWorkspaceReceipt
    successor: SourceWorkspaceReceipt
    target_ref_revision: str | None
    journal_digest: str
    schema_version: int = 1

    def _digest_payload(self) -> dict[str, object]:
        """Return the immutable journal fields used for its digest."""
        return {
            "schema_version": self.schema_version,
            "repository": self.repository,
            "repository_identity": self.repository_identity,
            "ownership_key": self.ownership_key,
            "item_number": self.item_number,
            "lane": self.lane.value,
            "transition": self.transition,
            "predecessor": self.predecessor.to_dict(),
            "successor": self.successor.to_dict(),
            "target_ref_revision": self.target_ref_revision,
        }

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible journal representation."""
        return {
            **self._digest_payload(),
            "phase": self.phase,
            "journal_digest": self.journal_digest,
        }

    @classmethod
    def create(
        cls,
        *,
        repository: str,
        repository_identity: str,
        ownership_key: str,
        item_number: int,
        predecessor: SourceWorkspaceReceipt,
        successor: SourceWorkspaceReceipt,
        transition: str,
        target_ref_revision: str | None,
    ) -> Self:
        """Create a prepared journal with a stable identity digest."""
        journal = cls(
            repository=repository,
            repository_identity=repository_identity,
            ownership_key=ownership_key,
            item_number=item_number,
            lane=SourceLane.IMPLEMENTATION,
            transition=transition,
            phase="prepared",
            predecessor=predecessor,
            successor=successor,
            target_ref_revision=target_ref_revision,
            journal_digest="",
        )
        digest = hashlib.sha256(
            json.dumps(journal._digest_payload(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return replace(journal, journal_digest=digest)

    @staticmethod
    def _validate_declared_fields(journal: _ImplementationWriterTransitionJournal) -> None:
        """Validate the closed values that do not depend on the content digest."""
        if journal.schema_version != 1:
            raise _deterministic_source_error(
                "unsupported source workspace transition",
                "transition.schema",
                "closed_schema",
                "mismatch",
            )
        if journal.lane is not SourceLane.IMPLEMENTATION:
            raise _deterministic_source_error(
                "unsupported source workspace transition",
                "transition.lane",
                "implementation",
                "mismatch",
            )
        if journal.transition not in {"direct", "adopted"}:
            raise _deterministic_source_error(
                "unsupported source workspace transition",
                "transition.transition",
                "direct_or_adopted",
                "invalid",
            )
        if journal.phase not in _TRANSITION_PHASES:
            raise _deterministic_source_error(
                "unsupported source workspace transition",
                "transition.phase",
                "known_phase",
                "invalid",
            )
        if not re.fullmatch(r"[0-9a-f]{64}", journal.journal_digest):
            raise _deterministic_source_error(
                "unsupported source workspace transition",
                "transition.journal_digest",
                "sha256",
                "invalid",
            )
        if (
            journal.target_ref_revision is not None
            and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", journal.target_ref_revision) is None
        ):
            raise _deterministic_source_error(
                "unsupported source workspace transition",
                "transition.target_ref_revision",
                "commit_sha",
                "invalid",
            )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Self:
        """Parse and validate the closed transition-journal schema."""
        fields = {
            "schema_version",
            "repository",
            "repository_identity",
            "ownership_key",
            "item_number",
            "lane",
            "transition",
            "phase",
            "predecessor",
            "successor",
            "target_ref_revision",
            "journal_digest",
        }
        if set(payload) != fields:
            raise _deterministic_source_error(
                "source workspace transition schema mismatch",
                "transition.schema",
                "closed_schema",
                "mismatch",
            )
        receipt_fields = {
            "schema_version",
            "repository",
            "repository_identity",
            "ownership_key",
            "item_number",
            "lane",
            "path",
            "revision",
            "generation",
            "detached",
            "branch",
            "obligations",
        }

        def valid_receipt_payload(value: object) -> bool:
            return (
                isinstance(value, dict)
                and set(value) == receipt_fields
                and type(value["schema_version"]) is int
                and type(value["item_number"]) is int
                and type(value["generation"]) is int
                and type(value["detached"]) is bool
                and all(
                    isinstance(value[name], str)
                    for name in (
                        "repository",
                        "repository_identity",
                        "ownership_key",
                        "lane",
                        "path",
                        "revision",
                    )
                )
                and (value["branch"] is None or isinstance(value["branch"], str))
                and isinstance(value["obligations"], list)
                and all(isinstance(item, str) for item in value["obligations"])
            )

        for name in ("predecessor", "successor"):
            if not valid_receipt_payload(payload[name]):
                raise _deterministic_source_error(
                    "invalid source workspace transition",
                    f"transition.{name}",
                    "valid_receipt",
                    "invalid",
                )
        if (
            type(payload["schema_version"]) is not int
            or type(payload["item_number"]) is not int
            or not all(
                isinstance(payload[name], str)
                for name in (
                    "repository",
                    "repository_identity",
                    "ownership_key",
                    "lane",
                    "transition",
                    "phase",
                    "journal_digest",
                )
            )
            or (
                payload["target_ref_revision"] is not None
                and not isinstance(payload["target_ref_revision"], str)
            )
        ):
            raise _deterministic_source_error(
                "invalid source workspace transition",
                "transition.content",
                "valid_record",
                "invalid",
            )
        try:
            journal = cls(
                schema_version=payload["schema_version"],
                repository=str(payload["repository"]),
                repository_identity=str(payload["repository_identity"]),
                ownership_key=str(payload["ownership_key"]),
                item_number=payload["item_number"],
                lane=SourceLane(payload["lane"]),
                transition=str(payload["transition"]),
                phase=str(payload["phase"]),
                predecessor=SourceWorkspaceReceipt.from_dict(payload["predecessor"]),
                successor=SourceWorkspaceReceipt.from_dict(payload["successor"]),
                target_ref_revision=payload["target_ref_revision"],
                journal_digest=str(payload["journal_digest"]),
            )
        except SourceWorkspaceError:
            raise
        except (TypeError, ValueError) as exc:
            raise _deterministic_source_error(
                "invalid source workspace transition",
                "transition.content",
                "valid_record",
                "invalid",
            ) from exc
        cls._validate_declared_fields(journal)
        expected_digest = hashlib.sha256(
            json.dumps(journal._digest_payload(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if journal.journal_digest != expected_digest:
            raise _deterministic_source_error(
                "source workspace transition digest mismatch",
                "transition.journal_digest",
                "content_digest",
                "mismatch",
            )
        return journal


@dataclass(frozen=True, slots=True)
class _LegacyReceiptReconciliation:
    """Closed-schema durable record for one pre-intake receipt migration."""

    repository: str
    repository_identity: str
    ownership_key: str
    item_number: int
    lane: SourceLane
    predecessor_path: str
    predecessor_revision: str
    predecessor_branch: str | None
    successor_path: str
    successor_generation: int
    phase: str
    record_digest: str
    schema_version: int = 1

    def _digest_payload(self) -> dict[str, object]:
        """Return the immutable migration fields used for its digest."""
        return {
            "schema_version": self.schema_version,
            "repository": self.repository,
            "repository_identity": self.repository_identity,
            "ownership_key": self.ownership_key,
            "item_number": self.item_number,
            "lane": self.lane.value,
            "predecessor_path": self.predecessor_path,
            "predecessor_revision": self.predecessor_revision,
            "predecessor_branch": self.predecessor_branch,
            "successor_path": self.successor_path,
            "successor_generation": self.successor_generation,
        }

    def to_dict(self) -> dict[str, object]:
        """Return the JSON-compatible migration record."""
        return {
            **self._digest_payload(),
            "phase": self.phase,
            "record_digest": self.record_digest,
        }

    @classmethod
    def create(
        cls,
        *,
        repository: str,
        repository_identity: str,
        ownership_key: str,
        item_number: int,
        predecessor: SourceWorkspaceReceipt,
        successor_path: Path,
        phase: str,
    ) -> Self:
        """Create one migration record with a stable identity digest."""
        record = cls(
            repository=repository,
            repository_identity=repository_identity,
            ownership_key=ownership_key,
            item_number=item_number,
            lane=SourceLane.IMPLEMENTATION,
            predecessor_path=str(predecessor.path),
            predecessor_revision=predecessor.revision,
            predecessor_branch=predecessor.branch,
            successor_path=str(successor_path),
            successor_generation=predecessor.generation + 1,
            phase=phase,
            record_digest="",
        )
        digest = hashlib.sha256(
            json.dumps(record._digest_payload(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return replace(record, record_digest=digest)

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Self:
        """Parse and validate the closed migration-record schema."""
        fields = {
            "schema_version",
            "repository",
            "repository_identity",
            "ownership_key",
            "item_number",
            "lane",
            "predecessor_path",
            "predecessor_revision",
            "predecessor_branch",
            "successor_path",
            "successor_generation",
            "phase",
            "record_digest",
        }
        if set(payload) != fields:
            raise SourceWorkspaceError("source workspace legacy migration schema mismatch")
        if (
            type(payload["schema_version"]) is not int
            or type(payload["item_number"]) is not int
            or type(payload["successor_generation"]) is not int
            or not all(
                isinstance(payload[name], str)
                for name in (
                    "repository",
                    "repository_identity",
                    "ownership_key",
                    "lane",
                    "predecessor_path",
                    "predecessor_revision",
                    "successor_path",
                    "phase",
                    "record_digest",
                )
            )
            or (
                payload["predecessor_branch"] is not None
                and not isinstance(payload["predecessor_branch"], str)
            )
        ):
            raise SourceWorkspaceError("invalid source workspace legacy migration")
        try:
            record = cls(
                schema_version=payload["schema_version"],
                repository=str(payload["repository"]),
                repository_identity=str(payload["repository_identity"]),
                ownership_key=str(payload["ownership_key"]),
                item_number=payload["item_number"],
                lane=SourceLane(payload["lane"]),
                predecessor_path=str(payload["predecessor_path"]),
                predecessor_revision=str(payload["predecessor_revision"]),
                predecessor_branch=payload["predecessor_branch"],
                successor_path=str(payload["successor_path"]),
                successor_generation=payload["successor_generation"],
                phase=str(payload["phase"]),
                record_digest=str(payload["record_digest"]),
            )
        except (TypeError, ValueError) as exc:
            raise SourceWorkspaceError(f"invalid source workspace legacy migration: {exc}") from exc
        if (
            record.schema_version != 1
            or record.lane is not SourceLane.IMPLEMENTATION
            or record.phase not in {"prepared", "completed"}
            or re.fullmatch(r"[0-9a-f]{64}", record.record_digest) is None
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", record.predecessor_revision) is None
            or record.successor_generation < 2
        ):
            raise SourceWorkspaceError("unsupported source workspace legacy migration")
        expected_digest = hashlib.sha256(
            json.dumps(record._digest_payload(), sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if record.record_digest != expected_digest:
            raise SourceWorkspaceError("source workspace legacy migration digest mismatch")
        return record


class SourceWorkspaceManager:
    """Create, rebind, validate, and clean the two item source lanes."""

    def __init__(
        self,
        repo_root: Path,
        *,
        repository: str,
        base_dir: Path | None = None,
        git_lock_timeout_s: float | None = None,
    ) -> None:
        """Initialize ownership state for one reusable repository checkout.

        ``git_lock_timeout_s`` bounds a wait for the shared Git metadata lock.
        A caller without a configured budget uses the subprocess budget.
        """
        self.repo_root = repo_root.resolve(strict=True)
        self.repository = repository
        self.git_lock_timeout_s = git_lock_timeout_s
        self.common_dir = WorktreeManager.git_metadata_lock_path(self.repo_root).parent.resolve(
            strict=True
        )
        digest = hashlib.sha256(str(self.common_dir).encode()).hexdigest()[:16]
        self.repository_identity = f"{repository}:{digest}"
        default_base = WorktreeManager.default_base_dir(self.repo_root, repository=repository)
        self.base_dir = (base_dir or default_base).resolve()
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.common_dir / "hephaestus-source-workspaces"

    @staticmethod
    def _new_preparation_deadline() -> _PreparationDeadline:
        """Return a bounded preparation deadline without a configured lock budget."""
        return _PreparationDeadline(
            time.monotonic() + cast(float, remaining_operation_timeout(45.0)),
            time.monotonic,
            current_operation_shutdown(),
        )

    def _bound_lock_budget(self, deadline: _PreparationDeadline) -> _PreparationDeadline:
        """Attach the manager lock budget to a deadline that has no lock budget."""
        if deadline.lock_deadline is not None or self.git_lock_timeout_s is None:
            return deadline
        return deadline.with_git_lock_timeout(self.git_lock_timeout_s)

    def _adopt_fallback_lock_deadline(
        self, deadline: _PreparationDeadline, git_lock_timeout_s: float | None
    ) -> _PreparationDeadline:
        """Return the deadline with its lock budget and the manager fallback.

        The fallback is built from the caller's current clock on every call,
        so a reused manager never borrows a stale budget that has already
        expired on the caller's clock.
        """
        if deadline.lock_deadline is not None:
            return deadline
        if git_lock_timeout_s is not None:
            return deadline.with_git_lock_timeout(git_lock_timeout_s)
        fallback = self._new_preparation_deadline()
        lock_timeout_s = fallback.expires_at - fallback.monotonic()
        return replace(deadline, lock_deadline=deadline.monotonic() + lock_timeout_s)

    def path_for(self, item_number: int, lane: SourceLane) -> Path:
        """Return the deterministic physical path for a lane."""
        return self.base_dir / source_worktree_name(item_number, lane.value)

    def _implementation_path(self, item_number: int) -> Path:
        """Return the lexical implementation path, or reject a symlink."""
        path = self.path_for(item_number, SourceLane.IMPLEMENTATION)
        if (
            self.base_dir.is_symlink()
            or self.base_dir.resolve() != self.base_dir
            or path.is_symlink()
        ):
            raise SourceWorkspaceError("implementation writer transition path is invalid")
        return path

    def ownership_key(self, item_number: int, lane: SourceLane) -> str:
        """Return the repository-qualified internal ownership key."""
        return f"{self.repository_identity}:{item_number}:{lane.value}"

    @contextmanager
    def implementation_writer_handoff(
        self, item_number: int, *, deadline: _PreparationDeadline | None = None
    ) -> Iterator[ImplementationWriterHandoff]:
        """Hold the implementation lane for one complete writer handoff."""
        if isinstance(item_number, bool) or not isinstance(item_number, int):
            raise SourceWorkspaceError("implementation writer handoff item number is invalid")
        if deadline is None:
            deadline = _PreparationDeadline(time.monotonic() + 45.0, time.monotonic)
        with (
            operation_deadline(deadline.expires_at, shutdown=deadline.shutdown),
            implementation_writer_handoff(
                self.repo_root,
                item_number,
                self._lane_lock_path(item_number, SourceLane.IMPLEMENTATION),
                remaining_timeout=deadline.remaining,
                shutdown=deadline.shutdown,
            ) as handoff,
        ):
            try:
                self._reconcile_writer_transition(item_number, finalize_exact_successor=True)
                yield handoff
            except BaseException as exc:
                terminal = exc if isinstance(exc, SourceWorkspaceTerminalError) else None
                if terminal is not None:
                    terminal.path = self.path_for(item_number, SourceLane.IMPLEMENTATION)
                    try:
                        terminal.terminal_reference = self._capture_terminal_failure(
                            item_number, terminal
                        )
                    except (OSError, ValueError, SourceWorkspaceError):
                        terminal.terminal_reference = None
                raise
            else:
                self._reconcile_writer_transition(item_number, finalize_exact_successor=False)

    @staticmethod
    def guard_branch(item_number: int) -> str:
        """Return the stable control-plane branch name; it owns no worktree."""
        return f"auto-{item_number}-guard"

    def prepare(
        self,
        item_number: int,
        lane: SourceLane,
        revision: str,
        *,
        branch: str | None = None,
    ) -> WorkspaceBinding:
        """Prepare a clean lane at exactly ``revision``, reusing its path."""
        return self._prepare(
            item_number,
            lane,
            revision,
            branch=branch,
            deadline=None,
        )

    def prepare_bounded(
        self,
        item_number: int,
        lane: SourceLane,
        revision: str,
        *,
        branch: str | None = None,
        deadline: _PreparationDeadline | None = None,
        git_lock_timeout_s: float | None = None,
    ) -> WorkspaceBinding:
        """Prepare a source lane with nonblocking locks and a hard deadline.

        ``git_lock_timeout_s`` bounds a wait for the shared Git metadata lock.
        Omit it to use the manager lock budget.
        """
        if deadline is None:
            monotonic = time.monotonic
            deadline = _PreparationDeadline(monotonic() + 45.0, monotonic)
        deadline = self._adopt_fallback_lock_deadline(deadline, git_lock_timeout_s)
        return self._prepare(
            item_number,
            lane,
            revision,
            branch=branch,
            deadline=deadline,
        )

    def _prepare(
        self,
        item_number: int,
        lane: SourceLane,
        revision: str,
        *,
        branch: str | None,
        deadline: _PreparationDeadline | None,
    ) -> WorkspaceBinding:
        """Share preparation logic between blocking and bounded callers."""
        if deadline is not None:
            deadline = self._bound_lock_budget(deadline)
        target = _git(
            self.repo_root,
            "rev-parse",
            f"{revision}^{{commit}}",
            deadline=deadline,
        ).stdout.strip()
        path = self.path_for(item_number, lane)
        lock_path = self._lane_lock_path(item_number, lane)
        lock_options: dict[str, Any] = {"require_exclusive": True}
        if deadline is not None:
            lock_options["blocking"] = False
        try:
            lane_lock = file_lock(lock_path, **lock_options)
            with lane_lock:
                return self._prepare_locked(
                    item_number,
                    lane,
                    target,
                    path,
                    branch=branch,
                    deadline=deadline,
                )
        except LockUnavailableError as exc:
            if deadline is None:  # pragma: no cover - blocking acquisition does not use this path
                raise
            raise SourceWorkspacePreparationError(
                SourceWorkspacePreparationCause.LANE_LOCK_UNAVAILABLE,
                f"source lane lock is unavailable: {lock_path}",
            ) from exc

    def _prepare_locked(
        self,
        item_number: int,
        lane: SourceLane,
        target: str,
        path: Path,
        *,
        branch: str | None,
        deadline: _PreparationDeadline | None,
    ) -> WorkspaceBinding:
        """Prepare one lane while its source lock is held."""
        old = self._read_receipt(item_number, lane)
        self._reject_foreign_owner(old, item_number, lane)
        _reject_fleet_fence(old)
        if path.exists() and self._is_dirty(path, deadline=deadline):
            logger.warning(
                "source workspace %s has uncommitted changes; continuing and leaving them intact. "
                "Recovery: the agent classifies the changes and stages only its own files.",
                path,
            )
        desired_detached = lane is SourceLane.REVIEW or branch is None
        physical_revision = self._head_revision(path, deadline=deadline) if path.exists() else None
        physical_branch = self._head_branch(path, deadline=deadline) if path.exists() else None
        physical_checkout_matches = (
            physical_branch is None
            if desired_detached
            else physical_branch == f"refs/heads/{branch}"
        )
        can_reuse = (
            old is not None
            and path.exists()
            and old.path.resolve() == path.resolve()
            and old.revision == target
            and physical_revision == target
            and old.detached == desired_detached
            and old.branch == branch
            and physical_checkout_matches
        )
        generation = (
            old.generation if can_reuse and old is not None else old.generation + 1 if old else 1
        )
        path_already_at_target = (
            path.exists()
            and physical_revision == target
            and old is not None
            and old.path.resolve() == path.resolve()
            and old.detached == desired_detached
            and old.branch == branch
            and physical_checkout_matches
        )
        if not can_reuse and not path_already_at_target:
            owns_branch = (
                old is not None
                and old.path.resolve() == path.resolve()
                and not old.detached
                and old.branch == branch
            )
            # The lock wait can consume most of the operation budget. Restart
            # the budget for the phase after the lock is released, so the
            # post-lock checks do not inherit an expired window.
            window = self._replace_worktree(
                path,
                target,
                branch=None if desired_detached else branch,
                owns_branch=owns_branch,
                deadline=deadline,
            )
            return self._finalize_prepare_locked(
                item_number,
                lane,
                path,
                target,
                branch,
                desired_detached,
                old,
                generation,
                window,
            )
        return self._finalize_prepare_locked(
            item_number,
            lane,
            path,
            target,
            branch,
            desired_detached,
            old,
            generation,
            deadline,
        )

    def _finalize_prepare_locked(
        self,
        item_number: int,
        lane: SourceLane,
        path: Path,
        target: str,
        branch: str | None,
        desired_detached: bool,
        old: SourceWorkspaceReceipt | None,
        generation: int,
        deadline: _PreparationDeadline | None,
    ) -> WorkspaceBinding:
        """Verify the checkout, record the receipt, and return its binding."""
        verified_revision = self._head_revision(path, deadline=deadline)
        verified_branch = self._head_branch(path, deadline=deadline)
        verified_checkout_matches = (
            verified_branch is None
            if desired_detached
            else verified_branch == f"refs/heads/{branch}"
        )
        if verified_revision != target:
            raise SourceWorkspaceError("source workspace could not reach the requested revision")
        if not verified_checkout_matches:
            raise SourceWorkspaceError(
                "source workspace checkout does not match the requested lane"
            )
        receipt = SourceWorkspaceReceipt(
            repository=self.repository,
            repository_identity=self.repository_identity,
            ownership_key=self.ownership_key(item_number, lane),
            item_number=item_number,
            lane=lane,
            path=path.resolve(),
            revision=verified_revision,
            generation=generation,
            detached=desired_detached,
            branch=None if desired_detached else branch,
            obligations=old.obligations if old is not None else (),
        )
        binding = self._binding(receipt)
        try:
            validate_workspace_binding(
                binding,
                remaining_timeout=deadline.remaining if deadline is not None else None,
                shutdown=deadline.shutdown if deadline is not None else None,
            )
        except WorkspaceBindingError as exc:
            raise SourceWorkspaceError(str(exc)) from exc
        self._write_receipt(receipt)
        return binding

    def claim_implementation_writer(  # noqa: C901
        self,
        item_number: int,
        *,
        branch: str,
        path: Path,
        authority: ImplementationWriterAuthority | None = None,
        handoff: ImplementationWriterHandoff | None = None,
    ) -> WorkspaceBinding:
        """Record ownership of one verified implementation writer checkout.

        Only the worker that created the deterministic implementation checkout
        calls this method. Generic preparation continues to reject an
        unrecorded branch, so a caller cannot adopt an arbitrary branch.
        """
        lane = SourceLane.IMPLEMENTATION
        expected_path = self._implementation_path(item_number)
        if handoff is None:
            raise _deterministic_source_error(
                "implementation writer handoff is missing",
                "writer.handoff",
                "present",
                "missing",
            )
        try:
            handoff._validate(
                self.repo_root,
                item_number,
                self._lane_lock_path(item_number, SourceLane.IMPLEMENTATION),
            )
        except (SourceWorkspaceError, WorktreeCreationReceiptError):
            raise
        except RuntimeError as exc:
            raise SourceWorkspaceError(str(exc)) from exc
        if path != expected_path:
            raise SourceWorkspaceError(
                "implementation writer path does not match the deterministic lane"
            )
        old = self._read_receipt(item_number, lane)
        self._reject_foreign_owner(old, item_number, lane)
        _reject_fleet_fence(old)
        if old is not None and old.path != expected_path:
            raise SourceWorkspaceError("incompatible source workspace receipt")
        transition = self._read_writer_transition(item_number)
        if (
            old is not None
            and not old.detached
            and old.branch != branch
            and transition is None
            and authority is None
        ):
            raise SourceWorkspaceError("incompatible source workspace receipt")
        if not expected_path.exists():
            raise SourceWorkspaceError("implementation writer worktree does not exist")
        if self._is_dirty(expected_path):
            logger.warning(
                "implementation writer worktree %s has uncommitted changes; continuing. "
                "Recovery: the agent classifies the changes and stages only its own files.",
                expected_path,
            )
        revision = self._head_revision(expected_path)
        if self._head_branch(expected_path) != f"refs/heads/{branch}":
            raise SourceWorkspaceError(
                "implementation writer checkout does not match the requested branch"
            )
        receipt = SourceWorkspaceReceipt(
            repository=self.repository,
            repository_identity=self.repository_identity,
            ownership_key=self.ownership_key(item_number, lane),
            item_number=item_number,
            lane=lane,
            path=expected_path,
            revision=revision,
            generation=old.generation + 1 if old is not None else 1,
            detached=False,
            branch=branch,
            obligations=old.obligations if old is not None else (),
        )
        binding = self._binding(receipt)
        try:
            validate_workspace_binding(binding)
        except WorkspaceBindingError as exc:
            raise SourceWorkspaceError(str(exc)) from exc
        try:
            predecessor_evidence = consume_implementation_writer_authority(
                authority,
                issue_number=item_number,
                branch=branch,
                path=expected_path,
                revision=revision,
            )
        except (SourceWorkspaceError, WorktreeCreationReceiptError):
            raise
        except RuntimeError as exc:
            raise SourceWorkspaceError(
                f"implementation writer authority is invalid: {exc}"
            ) from exc
        if transition is not None:
            if old != transition.predecessor:
                raise SourceWorkspaceError("implementation writer predecessor receipt changed")
            try:
                handoff._validate_consumed_writer_transition(
                    predecessor_evidence,
                    path=expected_path,
                    predecessor_generation=old.generation,
                    predecessor_revision=old.revision,
                    predecessor_detached=old.detached,
                    predecessor_branch=old.branch,
                    branch=branch,
                    successor_revision=revision,
                    transition=transition.transition,
                    journal_digest=transition.journal_digest,
                )
                handoff._mark_transition_phase("receipt_pending")
            except (SourceWorkspaceError, WorktreeCreationReceiptError):
                raise
            except RuntimeError as exc:
                raise SourceWorkspaceError(str(exc)) from exc
        elif old is not None and old.branch != branch:
            try:
                handoff._validate_consumed_direct_transition(
                    predecessor_evidence,
                    path=expected_path,
                    predecessor_generation=old.generation,
                    predecessor_revision=old.revision,
                    predecessor_branch=(None if old.detached else f"refs/heads/{old.branch}"),
                    branch=branch,
                )
            except (SourceWorkspaceError, WorktreeCreationReceiptError):
                raise
            except RuntimeError as exc:
                raise SourceWorkspaceError("incompatible source workspace receipt") from exc
        elif predecessor_evidence is not None:
            raise SourceWorkspaceError("unexpected implementation writer transition evidence")
        try:
            self._write_receipt(receipt)
        except OSError as exc:
            raise SourceWorkspaceError("cannot record implementation writer receipt") from exc
        if transition is not None:
            try:
                handoff._complete_writer_transition()
            except (SourceWorkspaceError, WorktreeCreationReceiptError):
                raise
            except RuntimeError as exc:
                raise SourceWorkspaceError(str(exc)) from exc
        return binding

    @contextmanager
    def implementation_publication(
        self, item_number: int, *, branch: str, path: Path
    ) -> Iterator[Callable[[str, str], WorkspaceBinding]]:
        """Record a controlled commit only after exact remote publication."""
        with self.implementation_local_commit(item_number, branch=branch, path=path) as record:
            active = True
            consumed = False

            def advance(head: str, remote_head: str) -> WorkspaceBinding:
                nonlocal consumed
                if not active or consumed:
                    raise SourceWorkspaceError("implementation publication authority expired")
                consumed = True
                if remote_head != head:
                    raise SourceWorkspaceError("implementation publication head changed")
                return record(head)

            try:
                yield advance
            finally:
                active = False

    @contextmanager
    def implementation_local_commit(
        self,
        item_number: int,
        *,
        branch: str,
        path: Path,
        expected_binding: WorkspaceBinding | None = None,
        paused_head_sha: str | None = None,
        deadline: _PreparationDeadline | None = None,
    ) -> Iterator[Callable[[str], WorkspaceBinding]]:
        """Hold one writer lease and optionally record its new clean head.

        The expected binding fixes the source receipt for a queued host job.
        A paused rebase also requires its exact head and active branch. Outside
        that exact-head case, the physical HEAD may legitimately descend from
        the recorded receipt revision: the agent commits its work in this
        worktree. Descendent heads are accepted when Git proves the receipt is
        the recorded ancestor; unrelated heads are not. The returned callback
        records local state and does not prove publication.
        """
        lane = SourceLane.IMPLEMENTATION
        if deadline is None:
            deadline = _PreparationDeadline(time.monotonic() + 45.0, time.monotonic)
        with (
            self._acquire_lane(item_number, lane, deadline),
            operation_deadline(deadline.expires_at, shutdown=deadline.shutdown),
        ):
            original = self._require_receipt(item_number, lane)
            self._reject_foreign_owner(original, item_number, lane)
            expected_head = original.revision
            expected_branch: str | None = f"refs/heads/{branch}"
            if paused_head_sha is not None:
                if (
                    re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", paused_head_sha) is None
                    or WorktreeManager(
                        repo_root=self.repo_root, base_dir=self.base_dir
                    )._detached_rebase_head_ref(
                        path,
                        common_git_dir=self.common_dir,
                        timeout=max(1, int(deadline.remaining())),
                        shutdown=deadline.shutdown,
                    )
                    != expected_branch
                ):
                    raise SourceWorkspaceError("implementation paused rebase binding changed")
                expected_head = paused_head_sha
                expected_branch = None
            physical_head = self._head_revision(path, deadline=deadline)
            if paused_head_sha is not None:
                head_matches = physical_head == expected_head
            else:
                head_matches = physical_head == expected_head or self._has_legitimate_descent(
                    path, expected_head, physical_head, deadline=deadline
                )
            if (
                original.detached
                or (expected_binding is not None and self._binding(original) != expected_binding)
                or original.branch != branch
                or original.path != self._implementation_path(item_number)
                or path != original.path
                or path.is_symlink()
                or not self._path_is_registered_to_repository(path, deadline=deadline)
                or self._head_branch(path, deadline=deadline) != expected_branch
                or not head_matches
            ):
                raise SourceWorkspaceError("implementation publication binding changed")
            active = True
            consumed = False

            def advance(head: str) -> WorkspaceBinding:
                nonlocal consumed
                if not active or consumed:
                    raise SourceWorkspaceError("implementation publication authority expired")
                consumed = True
                successor = replace(
                    original,
                    revision=head,
                    generation=original.generation + (head != original.revision),
                )
                if (
                    re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head) is None
                    or self._read_receipt(item_number, lane) != original
                    or not self._physical_matches_receipt(successor, deadline=deadline)
                ):
                    raise SourceWorkspaceError("implementation publication head changed")
                if successor != original:
                    self._write_receipt(successor)
                if self._read_receipt(
                    item_number, lane
                ) != successor or not self._physical_matches_receipt(successor, deadline=deadline):
                    raise SourceWorkspaceError("implementation publication receipt changed")
                return self._binding(successor)

            try:
                yield advance
            finally:
                active = False

    def authorize_direct_implementation_writer_transition(
        self,
        item_number: int,
        *,
        branch: str,
        base_sha: str,
        handoff: ImplementationWriterHandoff | None,
    ) -> bool:
        """Arm one exact controlled predecessor transition for a direct writer."""
        target = _git(self.repo_root, "rev-parse", f"{base_sha}^{{commit}}").stdout.strip()
        if target != base_sha:
            raise SourceWorkspaceError("direct implementation writer base is invalid")
        return self._authorize_writer_transition(
            item_number,
            branch=branch,
            target_revision=target,
            transition="direct",
            handoff=handoff,
        )

    def authorize_adopted_implementation_writer_transition(
        self,
        item_number: int,
        *,
        branch: str,
        expected_head: str,
        handoff: ImplementationWriterHandoff | None,
    ) -> bool:
        """Arm one exact controlled predecessor transition for an adopted writer."""
        target = _git(self.repo_root, "rev-parse", f"{expected_head}^{{commit}}").stdout.strip()
        if target != expected_head:
            raise SourceWorkspaceError("adopted implementation writer head is invalid")
        return self._authorize_writer_transition(
            item_number,
            branch=branch,
            target_revision=target,
            transition="adopted",
            handoff=handoff,
        )

    def _authorize_writer_transition(  # noqa: C901
        self,
        item_number: int,
        *,
        branch: str,
        target_revision: str,
        transition: str,
        handoff: ImplementationWriterHandoff | None,
    ) -> bool:
        """Validate and durably arm one direct or adopted writer transition."""
        lane = SourceLane.IMPLEMENTATION
        expected_path = self._implementation_path(item_number)
        if handoff is None:
            raise SourceWorkspaceError("implementation writer handoff is missing")
        try:
            handoff._validate(
                self.repo_root,
                item_number,
                self._lane_lock_path(item_number, lane),
            )
        except WorktreeCreationReceiptError:
            raise
        except RuntimeError as exc:
            raise SourceWorkspaceError(str(exc)) from exc
        receipt_path = self._receipt_path(item_number, lane)
        try:
            old = self._read_receipt(item_number, lane)
        except (OSError, UnicodeError, subprocess.SubprocessError, SourceWorkspaceError) as exc:
            if (
                isinstance(exc, SourceWorkspaceError)
                and exc.disposition is WorktreeReceiptDisposition.DETERMINISTIC
            ):
                if exc.recovery is None:
                    exc.recovery = self._unproven_recovery(
                        item_number=item_number,
                        path=expected_path,
                        receipt_path=receipt_path,
                    )
                raise
            raise SourceWorkspaceError(
                "implementation writer predecessor is unproven",
                recovery=self._unproven_recovery(
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                ),
                legacy_migration=True,
            ) from exc
        self._reject_foreign_owner(old, item_number, lane)
        if old is None:
            try:
                predecessor_is_registered = self._has_worktree_registration(expected_path)
            except (OSError, UnicodeError, subprocess.SubprocessError, RuntimeError) as exc:
                raise SourceWorkspaceError(
                    "implementation writer predecessor is unproven",
                    recovery=self._unproven_recovery(
                        item_number=item_number,
                        path=expected_path,
                        receipt_path=receipt_path,
                    ),
                ) from exc
            if expected_path.exists() or predecessor_is_registered:
                raise SourceWorkspaceError(
                    "implementation writer predecessor is unproven",
                    recovery=self._recovery(
                        SourceWorkspaceRecoveryKind.UNPROVEN_PREDECESSOR,
                        item_number=item_number,
                        path=expected_path,
                        receipt_path=receipt_path,
                        manual_action=(
                            f"Inspect and preserve {expected_path}. Use the approved "
                            "source-workspace cleanup only after you preserve the work. "
                            f"Then rerun issue #{item_number}."
                        ),
                    ),
                )
            return False
        if old.path.resolve() != expected_path:
            try:
                old = self._reconcile_legacy_receipt_path(
                    old,
                    item_number=item_number,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                )
            except SourceWorkspaceError as exc:
                exc.legacy_migration = True
                if exc.recovery is None:
                    exc.recovery = self._legacy_ambiguous_recovery(
                        item_number=item_number,
                        receipt=old,
                        expected_path=expected_path,
                        receipt_path=receipt_path,
                    )
                raise
        if (old.detached and old.branch is not None) or (not old.detached and not old.branch):
            raise SourceWorkspaceError(
                "implementation writer predecessor receipt is unproven",
                recovery=self._unproven_recovery(
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                ),
            )
        if old.obligations:
            raise SourceWorkspaceError(
                "implementation writer predecessor has durable obligations",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.DURABLE_OBLIGATIONS,
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                    manual_action=(
                        f"Complete or explicitly clear the durable obligations for {expected_path} "
                        "through the owning pipeline. Then rerun "
                        f"issue #{item_number}."
                    ),
                ),
            )
        if not expected_path.exists():
            try:
                predecessor_is_registered = self._has_worktree_registration(expected_path)
            except (OSError, UnicodeError, subprocess.SubprocessError, RuntimeError) as exc:
                raise SourceWorkspaceError(
                    "implementation writer predecessor is unproven",
                    recovery=self._unproven_recovery(
                        item_number=item_number,
                        path=expected_path,
                        receipt_path=receipt_path,
                    ),
                ) from exc
            if not predecessor_is_registered:
                # The worktree was removed and its registration pruned. The
                # receipt is stale state from an earlier run, so the lane has
                # no predecessor and a new transition may start.
                if self._discard_absent_impl_lane_locked(item_number):
                    logger.warning(
                        "source workspace receipt %s names a removed worktree; "
                        "discarded the stale lane",
                        expected_path,
                    )
                else:
                    logger.warning(
                        "source workspace receipt %s names a removed worktree that "
                        "the host could not discard; preparing a fresh writer anyway",
                        expected_path,
                    )
                return False
            raise SourceWorkspaceError(
                f"source workspace receipt path is missing: {expected_path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.RECEIPT_PATH_MISSING,
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                    manual_action=(
                        f"Inspect the worktree registration for {expected_path}. Repair the "
                        "registration if the worktree moved. If it was deleted, preserve "
                        "reachable refs, prune only that stale registration, remove "
                        f"{receipt_path}, and rerun issue #{item_number}."
                    ),
                ),
            )
        try:
            is_dirty = self._is_dirty(expected_path)
            physical_revision = self._head_revision(expected_path)
            physical_branch = self._head_branch(expected_path)
        except (OSError, UnicodeError, subprocess.SubprocessError, SourceWorkspaceError) as exc:
            if (
                isinstance(exc, SourceWorkspaceError)
                and exc.disposition is WorktreeReceiptDisposition.DETERMINISTIC
            ):
                if exc.recovery is None:
                    exc.recovery = self._unproven_recovery(
                        item_number=item_number,
                        path=expected_path,
                        receipt_path=receipt_path,
                    )
                raise
            raise SourceWorkspaceError(
                "implementation writer predecessor is unproven",
                recovery=self._unproven_recovery(
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                ),
            ) from exc
        if is_dirty:
            # A transition reuses this path. Git cannot remove a worktree that
            # holds uncommitted work, so the transition cannot complete without
            # discarding the agent's edits. Refuse here, at the boundary, and say
            # how to proceed.
            raise SourceWorkspaceError(
                "implementation writer predecessor has uncommitted changes that the "
                f"transition would discard: {expected_path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.DIRTY_WORKTREE,
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                    manual_action=(
                        f"Commit the changes in {expected_path}, then rerun issue #{item_number}."
                    ),
                ),
            )
        if not self._has_legitimate_descent(
            expected_path,
            old.revision,
            physical_revision,
        ):
            raise SourceWorkspaceError(
                "implementation writer predecessor is invalid because source workspace "
                f"revision drifted and is preserved: {expected_path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.REVISION_DRIFT,
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                    manual_action=self._revision_recovery_action(
                        item_number=item_number,
                        path=expected_path,
                        receipt=old,
                    ),
                ),
            )
        expected_predecessor_branch = (
            None if old.detached else f"refs/heads/{old.branch}" if old.branch else "invalid"
        )
        if physical_branch != expected_predecessor_branch:
            raise SourceWorkspaceError(
                "implementation writer predecessor is invalid because source workspace "
                f"branch does not match its receipt: {expected_path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.BRANCH_MISMATCH,
                    item_number=item_number,
                    path=expected_path,
                    receipt_path=receipt_path,
                    manual_action=self._revision_recovery_action(
                        item_number=item_number,
                        path=expected_path,
                        receipt=old,
                    ),
                ),
            )
        if old.revision != physical_revision:
            logger.warning(
                "source workspace %s advanced from receipt revision %s to %s; "
                "recording the lane head before reuse",
                expected_path,
                old.revision,
                physical_revision,
            )
            old = replace(old, revision=physical_revision)
            self._write_receipt(old)
        target_ref_revision = self._validate_transition_target_ref(
            old,
            branch=branch,
            target_revision=target_revision,
            transition=transition,
        )
        successor = SourceWorkspaceReceipt(
            repository=self.repository,
            repository_identity=self.repository_identity,
            ownership_key=self.ownership_key(item_number, lane),
            item_number=item_number,
            lane=lane,
            path=expected_path,
            revision=target_revision,
            generation=old.generation + 1,
            detached=False,
            branch=branch,
            obligations=old.obligations,
        )
        journal = _ImplementationWriterTransitionJournal.create(
            repository=self.repository,
            repository_identity=self.repository_identity,
            ownership_key=self.ownership_key(item_number, lane),
            item_number=item_number,
            predecessor=old,
            successor=successor,
            transition=transition,
            target_ref_revision=target_ref_revision,
        )
        self._write_writer_transition(journal)
        if not expected_path.exists():
            self._restore_transition_predecessor(journal)
        try:
            handoff._arm_writer_transition(
                path=expected_path,
                predecessor_generation=old.generation,
                predecessor_revision=old.revision,
                predecessor_detached=old.detached,
                predecessor_branch=old.branch,
                successor_branch=branch,
                successor_revision=target_revision,
                transition=transition,
                journal_digest=journal.journal_digest,
                target_ref_revision=target_ref_revision,
                journal_validator=lambda digest: self._validate_writer_transition_digest(
                    item_number, digest
                ),
                phase_writer=lambda digest, phase: self._update_writer_transition_phase(
                    item_number, digest, phase
                ),
                commit_writer=lambda digest: self._remove_writer_transition(item_number, digest),
            )
        except WorktreeCreationReceiptError:
            self._remove_writer_transition(item_number, journal.journal_digest)
            raise
        except RuntimeError as exc:
            self._remove_writer_transition(item_number, journal.journal_digest)
            raise SourceWorkspaceError(str(exc)) from exc
        return True

    def _validate_transition_target_ref(
        self,
        predecessor: SourceWorkspaceReceipt,
        *,
        branch: str,
        target_revision: str,
        transition: str,
    ) -> str | None:
        """Return the exact permitted pre-transition local target revision."""
        target_ref_revision = self._local_branch_revision(branch)
        if transition == "direct":
            allowed_target_revisions = (
                {predecessor.revision, target_revision} if predecessor.branch == branch else {None}
            )
            if target_ref_revision not in allowed_target_revisions:
                raise SourceWorkspaceError("direct implementation writer target branch is invalid")
        elif target_ref_revision not in {None, predecessor.revision, target_revision}:
            raise SourceWorkspaceError("adopted implementation writer target branch is invalid")
        return target_ref_revision

    def _has_worktree_registration(self, path: Path) -> bool:
        """Return whether Git still registers the exact source path."""
        manager = WorktreeManager(repo_root=self.repo_root, base_dir=self.base_dir)
        return manager._registered_worktree_at_path(path) is not None

    def _recovery(
        self,
        kind: SourceWorkspaceRecoveryKind,
        *,
        item_number: int,
        path: Path,
        receipt_path: Path,
        manual_action: str,
    ) -> SourceWorkspaceRecovery:
        """Build one recovery record with normalized paths."""
        return SourceWorkspaceRecovery(
            kind=kind,
            item_number=item_number,
            path=path.resolve(),
            receipt_path=receipt_path.absolute(),
            manual_action=manual_action,
        )

    def _unproven_recovery(
        self, *, item_number: int, path: Path, receipt_path: Path
    ) -> SourceWorkspaceRecovery:
        """Build the recovery record for an unproven predecessor."""
        return self._recovery(
            SourceWorkspaceRecoveryKind.UNPROVEN_PREDECESSOR,
            item_number=item_number,
            path=path,
            receipt_path=receipt_path,
            manual_action=(
                f"Inspect and preserve {path}. Use the approved source-workspace cleanup "
                "only after you preserve the work. "
                f"Then rerun issue #{item_number}."
            ),
        )

    @staticmethod
    def _revision_recovery_action(
        *, item_number: int, path: Path, receipt: SourceWorkspaceReceipt
    ) -> str:
        """Return the recovery action for attached or detached checkout drift."""
        receipt_branch = receipt.branch or "detached"
        return (
            f"Preserve the current checkout at {path}. Restore its branch and HEAD to "
            f"{receipt_branch}@{receipt.revision}, or use the approved source-workspace "
            "cleanup after you preserve the work. "
            f"Then rerun issue #{item_number}."
        )

    def claim_dirty_direct_continuation(
        self, item_number: int, *, claim: DirtyDirectClaim, expected_generation: int
    ) -> WorkspaceBinding:
        """Arm one owned writer after the worker proves plan and PR absence."""
        with file_lock(
            self._lane_lock_path(item_number, SourceLane.IMPLEMENTATION), require_exclusive=True
        ):
            return self._arm_dirty_direct_claim_locked(
                item_number, claim=claim, expected_generation=expected_generation
            )

    def _arm_dirty_direct_claim_locked(
        self, item_number: int, *, claim: DirtyDirectClaim, expected_generation: int
    ) -> WorkspaceBinding:
        """Write a claim while the caller holds the exact source lane lock."""
        lane = SourceLane.IMPLEMENTATION
        DirtyDirectClaim.from_dict(claim.to_dict())
        receipt = self._require_receipt(item_number, lane)
        self._reject_foreign_owner(receipt, item_number, lane)
        if (
            receipt.schema_version != 1
            or receipt.generation != expected_generation
            or claim.state != "armed"
            or not self._is_dirty(receipt.path)
        ):
            raise SourceWorkspaceError("dirty direct claim does not match its predecessor")
        # The lane is the source of truth for the head branch and revision.
        # A retained receipt from an older run, or a lane whose head advanced,
        # must not block the continuation: repair the receipt to the physical
        # state and require the claim to describe that same state.
        physical_branch = self._head_branch(receipt.path)
        physical_head = self._head_revision(receipt.path)
        if physical_branch is None or not physical_branch.startswith("refs/heads/"):
            raise SourceWorkspaceError("dirty direct predecessor has no head branch")
        physical_branch_name = physical_branch.removeprefix("refs/heads/")
        if physical_branch_name != claim.branch or physical_head != claim.reservation_base_sha:
            raise SourceWorkspaceError("dirty direct claim does not match its predecessor")
        if receipt.branch != physical_branch_name or receipt.revision != physical_head:
            logger.warning(
                "dirty direct receipt %s/%s does not match the lane %s/%s; repairing the receipt",
                receipt.branch,
                receipt.revision,
                physical_branch_name,
                physical_head,
            )
            receipt = replace(receipt, branch=physical_branch_name, revision=physical_head)
        self._validate_dirty_claim_physical(receipt, claim)
        successor = replace(
            receipt,
            schema_version=2,
            generation=receipt.generation + 1,
            dirty_claim=claim,
            obligations=tuple(dict.fromkeys((*receipt.obligations, "dirty-direct-continuation"))),
        )
        self._write_receipt(successor)
        if self._read_receipt(item_number, lane) != successor:
            raise SourceWorkspaceError("dirty direct claim write is unconfirmed")
        return self._binding(successor)

    def _discard_absent_impl_lane_locked(self, item_number: int) -> bool:
        """Remove a lane whose recorded checkout is gone, keeping its branch.

        A lane can outlive its worktree: the checkout is removed but the receipt
        remains, so the lane describes nothing. The recorded branch is copied to
        a ``preserved/`` ref when it holds commits, and the receipt and its
        transition record are removed so the item may prepare a fresh writer.
        The terminal record stays: the finished stage reads it as the recovered
        cause and action for the item.

        Args:
            item_number: The item whose implementation lane is held by the caller.

        Returns:
            True when a stale receipt was removed.

        """
        lane = SourceLane.IMPLEMENTATION
        receipt = self._read_receipt(item_number, lane)
        if receipt is None:
            return False
        self._reject_foreign_owner(receipt, item_number, lane)
        if (
            receipt.path.exists()
            or receipt.path.is_symlink()
            or self._path_is_registered_to_repository(receipt.path)
        ):
            return False
        if receipt.branch is not None:
            branch_ref = f"refs/heads/{receipt.branch}"
            exists = (
                _git(
                    self.repo_root,
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    branch_ref,
                    check=False,
                ).returncode
                == 0
            )
            if exists:
                ahead = _git(
                    self.repo_root,
                    "rev-list",
                    "--count",
                    f"{receipt.revision}..{branch_ref}",
                    check=False,
                )
                if ahead.returncode != 0 or ahead.stdout.strip() not in {"", "0"}:
                    self._preserve_unmerged_branch(item_number, receipt.branch)
        for name in (f"{item_number}-impl.json", f"{item_number}-impl-transition.json"):
            target = self.state_dir / name
            if target.exists():
                target.unlink()
        self._fsync_state_dir()
        return self._read_receipt(item_number, lane) is None

    def _preserve_unmerged_branch(self, item_number: int, branch: str) -> str:
        """Keep the work of a lane that can no longer own its worktree."""
        name = f"preserved/{item_number}-unmerged-impl"
        if (
            _git(
                self.repo_root,
                "rev-parse",
                "--verify",
                "--quiet",
                f"refs/heads/{name}",
                check=False,
            ).returncode
            == 0
        ):
            name = f"{name}-{uuid.uuid4().hex[:8]}"
        created = _git(self.repo_root, "branch", name, branch, check=False)
        if created.returncode != 0:
            raise SourceWorkspaceError(f"cannot preserve unmerged lane branch: {branch}")
        return name

    def _archive_stale_dirty_claim_locked(self, item_number: int) -> Path | None:
        """Archive one stale schema-2 dirty-claim record and reset it to v1.

        Called only with the lane lock held by the caller. The live record is
        re-read with bounded terminal reads. A valid replacement claim returns
        None and leaves the live record untouched. Otherwise the exact stale
        bytes are archived to a unique sibling, the stale claim is dropped, the
        record is rewritten as a plain v1 receipt with generation + 1, and the
        archive path is returned. The exact stale contents are never logged.

        Args:
            item_number: The item whose implementation lane is held by the caller.

        Returns:
            The archive path, or None when the live record is not stale.

        Raises:
            SourceWorkspaceError: When the record or the rewrite is unconfirmed.

        """
        lane = SourceLane.IMPLEMENTATION
        path = self._receipt_path(item_number, lane)
        raw = _terminal_read_bytes(path)
        payload = _terminal_json_object(raw)
        if payload.get("schema_version") != 2:
            return None
        dirty_claim = payload.get("dirty_claim")
        if not isinstance(dirty_claim, dict):
            return None
        try:
            DirtyDirectClaim.from_dict(dirty_claim)
        except WorkspaceBindingError:
            pass
        else:
            return None
        successor_fields = {key: value for key, value in payload.items() if key != "dirty_claim"}
        successor_fields["schema_version"] = 1
        obligations = successor_fields.get("obligations", [])
        if not isinstance(obligations, list):
            return None
        successor_fields["obligations"] = [
            value for value in obligations if value != "dirty-direct-continuation"
        ]
        generation = successor_fields.get("generation")
        if not isinstance(generation, int) or isinstance(generation, bool) or generation < 1:
            return None
        successor_fields["generation"] = generation + 1
        successor = SourceWorkspaceReceipt.from_dict(successor_fields)
        self._reject_foreign_owner(successor, item_number, lane)
        archive_path = self.state_dir / f"{item_number}-impl-stale-claim-{uuid.uuid4().hex}.json"
        write_secure(archive_path, raw.decode("utf-8"))
        self._fsync_state_dir()
        self._write_receipt(successor)
        if self._read_receipt(item_number, lane) != successor:
            raise SourceWorkspaceError("stale dirty-claim recovery is unconfirmed")
        return archive_path

    def _release_unadvanced_dirty_claim_locked(self, item_number: int) -> bool:
        """Restore a plain receipt when a consumed claim published nothing.

        A continuation that ends without advancing the branch leaves a consumed
        claim whose head still equals its reservation base. Nothing reached the
        remote, so the item may prepare a writer lane again. The dirty files in
        the checkout stay untouched.

        Args:
            item_number: The item whose implementation lane is held by the caller.

        Returns:
            True when the receipt was rewritten as a plain v1 receipt.

        """
        lane = SourceLane.IMPLEMENTATION
        receipt = self._require_receipt(item_number, lane)
        self._reject_foreign_owner(receipt, item_number, lane)
        claim = receipt.dirty_claim
        if (
            receipt.schema_version != 2
            or claim is None
            or claim.state != "consumed"
            or receipt.revision != claim.reservation_base_sha
            or receipt.branch is None
            or receipt.path.is_symlink()
            or not receipt.path.exists()
            or not self._path_is_registered_to_repository(receipt.path)
            or self._head_branch(receipt.path) != f"refs/heads/{receipt.branch}"
            or self._head_revision(receipt.path) != receipt.revision
        ):
            return False
        successor = replace(
            receipt,
            schema_version=1,
            dirty_claim=None,
            generation=receipt.generation + 1,
            obligations=tuple(
                value for value in receipt.obligations if value != "dirty-direct-continuation"
            ),
        )
        self._write_receipt(successor)
        return self._read_receipt(item_number, lane) == successor

    @contextmanager
    def dirty_direct_publication(
        self, binding: WorkspaceBinding, *, deadline: _PreparationDeadline | None = None
    ) -> Iterator[Callable[[str], None]]:
        """Hold a consumed writer claim through controlled commit and publication."""
        claim = binding.dirty_claim
        item = binding.item_number
        if binding.schema_version != 2 or claim is None or item is None or claim.state != "armed":
            raise SourceWorkspaceError("dirty direct publication binding is invalid")
        lane = SourceLane.IMPLEMENTATION
        if deadline is None:
            deadline = _PreparationDeadline(time.monotonic() + 45.0, time.monotonic)
        with (
            self._acquire_lane(item, lane, deadline),
            operation_deadline(deadline.expires_at, shutdown=deadline.shutdown),
        ):
            original = self._require_receipt(item, lane)
            self._reject_foreign_owner(original, item, lane)
            if (
                self._binding(original)
                != replace(binding, dirty_claim=replace(claim, state="consumed"))
                or original.path != self._implementation_path(item)
                or not self._path_is_registered_to_repository(original.path)
                or self._head_revision(original.path) != original.revision
                or self._head_branch(original.path) != f"refs/heads/{claim.branch}"
            ):
                raise SourceWorkspaceError("dirty direct publication ownership changed")
            active = True
            advanced = False

            def advance(head: str) -> None:
                nonlocal advanced
                if (
                    not active
                    or advanced
                    or re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head) is None
                ):
                    raise SourceWorkspaceError("dirty direct publication advancement is invalid")
                if self._read_receipt(item, lane) != original:
                    raise SourceWorkspaceError("dirty direct publication receipt changed")
                parents = _git(
                    original.path, "rev-list", "--parents", "-n", "1", head
                ).stdout.split()
                successor = replace(original, revision=head, generation=original.generation + 1)
                if parents != [head, original.revision] or not self._physical_matches_receipt(
                    successor
                ):
                    raise SourceWorkspaceError("dirty direct controlled commit is unconfirmed")
                self._write_receipt(successor)
                if self._read_receipt(item, lane) != successor:
                    raise SourceWorkspaceError("dirty direct commit receipt write is unconfirmed")
                advanced = True

            try:
                yield advance
            finally:
                active = False

    def finish_dirty_direct_publication(
        self,
        item_number: int,
        *,
        expected_head: str,
        pr_number: int,
        expected_binding: WorkspaceBinding | None = None,
        deadline: _PreparationDeadline | None = None,
    ) -> SourceWorkspaceReceipt:
        """Restore a clean v1 receipt after the host verifies strict PR creation."""
        if type(pr_number) is not int or pr_number < 1:
            raise SourceWorkspaceError("dirty direct PR identity is invalid")
        lane = SourceLane.IMPLEMENTATION
        if deadline is None:
            deadline = _PreparationDeadline(time.monotonic() + 45.0, time.monotonic)
        with (
            self._acquire_lane(item_number, lane, deadline),
            operation_deadline(deadline.expires_at, shutdown=deadline.shutdown),
        ):
            original = self._require_receipt(item_number, lane)
            self._reject_foreign_owner(original, item_number, lane)
            if (
                original.schema_version != 2
                or original.dirty_claim is None
                or original.dirty_claim.state != "consumed"
                or original.revision != expected_head
                or original.revision == original.dirty_claim.reservation_base_sha
                or (
                    expected_binding is not None
                    and self._binding(original)
                    != self._published_dirty_binding(expected_binding, expected_head)
                )
                or not self._physical_matches_receipt(original)
            ):
                raise SourceWorkspaceError("dirty direct completed publication changed")
            successor = replace(
                original,
                schema_version=1,
                dirty_claim=None,
                generation=original.generation + 1,
                obligations=tuple(
                    value for value in original.obligations if value != "dirty-direct-continuation"
                ),
            )
            self._write_receipt(successor)
            if self._read_receipt(item_number, lane) != successor:
                raise SourceWorkspaceError("dirty direct completion write is unconfirmed")
            return successor

    @staticmethod
    def _published_dirty_binding(binding: WorkspaceBinding, head: str) -> WorkspaceBinding:
        """Describe the one controlled child of an armed writer binding."""
        claim = binding.dirty_claim
        if binding.schema_version != 2 or claim is None or claim.state != "armed":
            raise SourceWorkspaceError("dirty direct completed binding is invalid")
        return replace(
            binding,
            revision=head,
            generation=binding.generation + 1,
            dirty_claim=replace(claim, state="consumed"),
        )

    def _validate_dirty_claim_physical(
        self,
        receipt: SourceWorkspaceReceipt,
        claim: DirtyDirectClaim,
        *,
        deadline: _PreparationDeadline | None = None,
    ) -> None:
        """Check exact owner, branch, revision, and pending content under the lease."""
        if (
            receipt.detached
            or receipt.branch != claim.branch
            or receipt.revision != claim.reservation_base_sha
            or receipt.path != self._implementation_path(receipt.item_number)
            or receipt.path.resolve(strict=True) != receipt.path
            or not self._path_is_registered_to_repository(receipt.path, deadline=deadline)
            or self._head_revision(receipt.path, deadline=deadline) != receipt.revision
            or self._head_branch(receipt.path, deadline=deadline) != f"refs/heads/{claim.branch}"
            or _dirty_worktree_content_snapshot(
                receipt.path,
                timeout=30,
                shutdown=deadline.shutdown if deadline is not None else None,
            )
            != claim.content_snapshot()
        ):
            raise SourceWorkspaceError("dirty direct claim physical identity changed")

    @contextmanager
    def acquire(
        self,
        binding: WorkspaceBinding,
        *,
        allowed_tools: str = "",
        dirty_plan_identity: DirtyPlanIdentity | None = None,
        deadline: _PreparationDeadline | None = None,
        source_operation: DirtySourceOperation | None = None,
        fleet_fence: FleetAttemptFence | None = None,
    ) -> Iterator[Path]:
        """Hold the lane lease and consume a dirty claim before provider execution."""
        if binding.item_number is None or binding.lane is None:
            raise SourceWorkspaceError("source workspace binding is incomplete")
        if deadline is None:
            deadline = _PreparationDeadline(time.monotonic() + 45.0, time.monotonic)
        with (
            self._acquire_lane(binding.item_number, binding.lane, deadline),
            operation_deadline(deadline.expires_at, shutdown=deadline.shutdown),
        ):
            receipt = self._read_receipt(binding.item_number, binding.lane)
            if receipt is None or self._binding(receipt) != binding:
                raise SourceWorkspaceError("source workspace receipt no longer matches binding")
            self._reject_foreign_owner(receipt, binding.item_number, binding.lane)
            _reject_fleet_fence(receipt)
            if fleet_fence is not None:
                fence_name = fleet_fence.name
                fleet_fence._attach(lambda arm: self._change_fleet_fence(binding, fence_name, arm))
            try:
                if binding.schema_version == 1 and not self._path_is_registered_to_repository(
                    receipt.path, deadline=deadline
                ):
                    self._repair_worktree_registration(receipt.path, deadline=deadline)
                if source_operation is not None:
                    validated = self._validate_dirty_operation(
                        receipt, binding, source_operation, deadline
                    )
                    yield validate_workspace_binding(
                        validated,
                        allowed_tools=allowed_tools,
                        remaining_timeout=deadline.remaining,
                        shutdown=deadline.shutdown,
                        expected_branch=receipt.branch if not validated.detached else None,
                    )
                    return
                if binding.schema_version == 1:
                    yield validate_workspace_binding(
                        binding,
                        allowed_tools=allowed_tools,
                        remaining_timeout=deadline.remaining,
                        shutdown=deadline.shutdown,
                        expected_branch=receipt.branch,
                    )
                    return
                claim = receipt.dirty_claim
                if (
                    claim is None
                    or claim.state != "armed"
                    or dirty_plan_identity is None
                    or (
                        claim.plan_revision,
                        claim.plan_fingerprint,
                        claim.review_fingerprint,
                    )
                    != (
                        dirty_plan_identity.revision,
                        dirty_plan_identity.plan_fingerprint,
                        dirty_plan_identity.review_fingerprint,
                    )
                ):
                    raise SourceWorkspaceError("dirty direct plan identity changed")
                self._reject_foreign_owner(receipt, binding.item_number, binding.lane)
                self._validate_dirty_claim_physical(receipt, claim, deadline=deadline)
                consumed = replace(receipt, dirty_claim=replace(claim, state="consumed"))
                self._write_receipt(consumed)
                if self._read_receipt(binding.item_number, binding.lane) != consumed:
                    raise SourceWorkspaceError("dirty direct consumption is unconfirmed")
                yield validate_workspace_binding(
                    binding,
                    allowed_tools=allowed_tools,
                    remaining_timeout=deadline.remaining,
                    shutdown=deadline.shutdown,
                )
            except WorkspaceBindingError as exc:
                raise SourceWorkspaceError(str(exc)) from exc
            finally:
                if fleet_fence is not None:
                    fleet_fence._detach()

    def _change_fleet_fence(self, binding: WorkspaceBinding, name: str, arm: bool) -> None:
        """Update only the matching obligation while acquire holds the lane."""
        if binding.item_number is None or binding.lane is None:
            raise SourceWorkspaceError("source workspace binding is incomplete")
        receipt = self._require_receipt(binding.item_number, binding.lane)
        self._reject_foreign_owner(receipt, binding.item_number, binding.lane)
        if self._binding(receipt) != binding:
            raise SourceWorkspaceError("Fleet attempt source binding changed")
        active = tuple(value for value in receipt.obligations if value.startswith("fleet-attempt:"))
        if arm:
            _reject_fleet_fence(receipt)
            obligations = (*receipt.obligations, name)
        else:
            if active != (name,):
                raise SourceWorkspaceError("Fleet attempt fence changed")
            obligations = tuple(value for value in receipt.obligations if value != name)
        updated = replace(receipt, obligations=obligations)
        self._write_receipt(updated)
        if self._read_receipt(binding.item_number, binding.lane) != updated:
            raise SourceWorkspaceError("Fleet attempt fence write is unconfirmed")

    def _validate_dirty_operation(
        self,
        receipt: SourceWorkspaceReceipt,
        binding: WorkspaceBinding,
        operation: DirtySourceOperation,
        deadline: _PreparationDeadline,
    ) -> WorkspaceBinding:
        """Check one dirty operation under the current source-lane lease."""
        if (
            not isinstance(operation, DirtySourceOperation)
            or binding.schema_version != 1
            or binding.lane is not SourceLane.IMPLEMENTATION
            or binding.detached
            or not receipt.branch
            or receipt.path != self._implementation_path(receipt.item_number)
        ):
            raise SourceWorkspaceError("dirty source operation does not match its receipt")
        snapshot = _dirty_worktree_snapshot_evidence(
            receipt.path, timeout=max(1, int(deadline.remaining())), shutdown=deadline.shutdown
        )
        if operation.content_snapshot and snapshot.snapshot != dict(operation.content_snapshot):
            raise SourceWorkspaceError("dirty source content changed")
        if operation.kind != "rebase-conflict":
            return binding
        manager = WorktreeManager(repo_root=self.repo_root, base_dir=self.base_dir)
        if (
            manager._detached_rebase_head_ref(
                receipt.path,
                common_git_dir=self.common_dir,
                timeout=max(1, int(deadline.remaining())),
                shutdown=deadline.shutdown,
            )
            != f"refs/heads/{receipt.branch}"
        ):
            raise SourceWorkspaceError("paused rebase identity changed")
        return replace(binding, revision=operation.paused_head_sha, detached=True)

    @contextmanager
    def _acquire_lane(
        self, item_number: int, lane: SourceLane, deadline: _PreparationDeadline
    ) -> Iterator[None]:
        """Wait for one lane within its deadline and cancellation request."""
        while True:
            deadline.remaining()
            with ExitStack() as stack:
                try:
                    stack.enter_context(
                        file_lock(
                            self._lane_lock_path(item_number, lane),
                            require_exclusive=True,
                            blocking=False,
                        )
                    )
                except LockUnavailableError:
                    wait_s = min(0.1, deadline.remaining())
                    if deadline.shutdown is None:
                        time.sleep(wait_s)
                    else:
                        deadline.shutdown.wait(wait_s)
                    continue
                deadline.remaining()
                yield
                return

    @contextmanager
    def _bounded_metadata_lock(
        self, deadline: _PreparationDeadline
    ) -> Iterator[_PreparationDeadline]:
        """Wait for the shared Git metadata lock within the lock budget.

        Contention is transient: another worker holds the lock for a short
        time. The wait stops at ``deadline.lock_remaining``, which raises a
        stable timeout, and at a shutdown request, which raises
        ``InterruptedError``.

        The yielded deadline is the caller's deadline unless the wait lasted
        at least one retry interval. In the contended case the yield is a
        fresh 45-second operation budget anchored at the caller's clock,
        re-anchored through ``operation_deadline``, so the locked-section
        Git calls are not bounded by a window the wait already consumed.
        """
        lock_path = WorktreeManager.git_metadata_lock_path(self.repo_root)
        started = deadline.monotonic()
        holder_identity: str | None = None
        with ExitStack() as stack:
            while True:
                deadline.lock_remaining()
                try:
                    stack.enter_context(
                        file_lock(lock_path, blocking=False, require_exclusive=True)
                    )
                except LockUnavailableError:
                    # Sample the contender while the lock is still held by
                    # another process. After acquisition the sample would
                    # report the waiter itself.
                    candidate = _metadata_lock_holder_identity(lock_path)
                    if candidate != "unknown":
                        holder_identity = candidate
                    wait_s = min(_GIT_LOCK_RETRY_INTERVAL_S, deadline.lock_remaining())
                    if deadline.shutdown is None:
                        time.sleep(wait_s)
                    else:
                        deadline.shutdown.wait(wait_s)
                    continue
                break
            waited_s = deadline.monotonic() - started
            if waited_s < _GIT_LOCK_RETRY_INTERVAL_S:
                yield deadline
                return
            logger.info(
                "waited %.1fs for the Git metadata lock at %s (holder %s)",
                waited_s,
                lock_path,
                holder_identity or "unknown",
            )
            deadline.lock_remaining()
            fresh_now = deadline.monotonic()
            fresh = _PreparationDeadline(
                fresh_now + 45.0,
                deadline.monotonic,
                deadline.shutdown,
            )
            with operation_deadline(fresh.expires_at, shutdown=deadline.shutdown):
                yield fresh

    def add_obligation(self, item_number: int, lane: SourceLane, name: str) -> None:
        """Record a durable source-reading obligation that blocks cleanup."""
        with file_lock(self._lane_lock_path(item_number, lane), require_exclusive=True):
            receipt = self._require_receipt(item_number, lane)
            if name not in receipt.obligations:
                self._write_receipt(replace(receipt, obligations=(*receipt.obligations, name)))

    def finish_obligation(self, item_number: int, lane: SourceLane, name: str) -> None:
        """Mark a durable source-reading obligation terminal."""
        with file_lock(self._lane_lock_path(item_number, lane), require_exclusive=True):
            receipt = self._require_receipt(item_number, lane)
            self._write_receipt(
                replace(
                    receipt,
                    obligations=tuple(value for value in receipt.obligations if value != name),
                )
            )

    def _cleanup_missing_receipt(
        self,
        item_number: int,
        lane: SourceLane,
        *,
        missing_ok: bool,
        physical_cleanup: Callable[[], None] | None,
    ) -> None:
        """Handle an absent cleanup receipt without weakening path checks."""
        path = self.path_for(item_number, lane)
        if missing_ok and not path.exists() and not path.is_symlink():
            return
        if physical_cleanup is None:
            raise SourceWorkspaceError("source workspace receipt does not exist")
        physical_cleanup()

    def cleanup(
        self,
        item_number: int,
        lane: SourceLane,
        *,
        expected_revision: str | None = None,
        expected_detached: bool | None = None,
        expected_generation: int | None = None,
        missing_ok: bool = False,
        physical_cleanup: Callable[[], None] | None = None,
        deadline: _PreparationDeadline | None = None,
        git_lock_timeout_s: float | None = None,
    ) -> None:
        """Remove one clean terminal lane and its receipt under the lane lock."""
        if deadline is None:
            deadline = self._new_preparation_deadline()
        deadline = self._adopt_fallback_lock_deadline(deadline, git_lock_timeout_s)
        with (
            self._acquire_lane(item_number, lane, deadline),
            operation_deadline(deadline.expires_at, shutdown=deadline.shutdown),
        ):
            receipt = self._read_receipt(item_number, lane)
            if receipt is None:
                self._cleanup_missing_receipt(
                    item_number,
                    lane,
                    missing_ok=missing_ok,
                    physical_cleanup=physical_cleanup,
                )
                return
            self._reject_foreign_owner(receipt, item_number, lane)
            expected_path = self.path_for(item_number, lane).resolve()
            if (
                receipt.repository != self.repository
                or receipt.repository_identity != self.repository_identity
                or receipt.item_number != item_number
                or receipt.lane is not lane
                or receipt.path.resolve() != expected_path
            ):
                raise SourceWorkspaceError("source workspace receipt cleanup identity is invalid")
            if expected_revision is not None and receipt.revision != expected_revision:
                raise SourceWorkspaceError("source workspace receipt revision changed")
            if expected_detached is not None and receipt.detached is not expected_detached:
                raise SourceWorkspaceError("source workspace receipt checkout changed")
            if expected_generation is not None and receipt.generation != expected_generation:
                raise SourceWorkspaceError("source workspace receipt generation changed")
            if receipt.obligations:
                raise SourceWorkspaceError("source workspace still has active obligations")
            if receipt.path.exists() and self._is_dirty(receipt.path, deadline=deadline):
                logger.warning(
                    "source workspace %s has uncommitted changes at cleanup; preserving it. "
                    "Recovery: commit or remove the changes by hand, then run cleanup again.",
                    receipt.path,
                )
                return
            if physical_cleanup is not None:
                physical_cleanup()
            else:
                with self._bounded_metadata_lock(deadline) as window:
                    window.remaining()
                    result = _git(
                        self.repo_root,
                        "worktree",
                        "remove",
                        str(receipt.path),
                        check=False,
                        deadline=window,
                    )
                    if result.returncode and receipt.path.exists():
                        raise SourceWorkspaceError(
                            result.stderr.strip() or "worktree cleanup failed"
                        )
            receipt_path = self._receipt_path(item_number, lane)
            try:
                receipt_path.unlink(missing_ok=True)
            except OSError as exc:
                raise SourceWorkspaceError(
                    f"source workspace receipt removal failed at {receipt_path}: {exc}"
                ) from exc

    def compare_and_swap_guard(
        self, item_number: int, *, expected: str | None, revision: str
    ) -> str:
        """CAS-update the stable guard ref without creating another worktree."""
        new = _git(self.repo_root, "rev-parse", f"{revision}^{{commit}}").stdout.strip()
        ref = f"refs/heads/{self.guard_branch(item_number)}"
        old = expected or ("0" * 40)
        with operation_file_lock(WorktreeManager.git_metadata_lock_path(self.repo_root)):
            result = _git(self.repo_root, "update-ref", ref, new, old, check=False)
        if result.returncode:
            raise SourceWorkspaceError("guard branch compare-and-swap failed")
        return new

    def _replace_worktree(
        self,
        path: Path,
        revision: str,
        branch: str | None,
        *,
        owns_branch: bool,
        deadline: _PreparationDeadline | None = None,
    ) -> _PreparationDeadline | None:
        """Replace one worktree under the Git metadata lock.

        Returns the deadline that the locked section ran with: the caller's
        deadline, or the fresh 45-second window when the lock was contended.
        """
        metadata_lock = (
            self._bounded_metadata_lock(self._bound_lock_budget(deadline))
            if deadline is not None
            else operation_file_lock(WorktreeManager.git_metadata_lock_path(self.repo_root))
        )

        with metadata_lock as window:
            self._replace_worktree_locked(
                path,
                revision,
                branch,
                owns_branch=owns_branch,
                deadline=window if deadline is not None else None,
            )
            return window

    def _replace_worktree_locked(
        self,
        path: Path,
        revision: str,
        branch: str | None,
        *,
        owns_branch: bool,
        deadline: _PreparationDeadline | None,
    ) -> None:
        """Replace a worktree while the shared Git metadata lock is held."""
        exists = branch is not None and (
            _git(
                self.repo_root,
                "show-ref",
                "--verify",
                "--quiet",
                f"refs/heads/{branch}",
                check=False,
                deadline=deadline,
            ).returncode
            == 0
        )
        if exists and not owns_branch:
            raise SourceWorkspaceError("source workspace branch is not owned by this lane")
        if path.exists():
            removed = _git(
                self.repo_root,
                "worktree",
                "remove",
                str(path),
                check=False,
                deadline=deadline,
            )
            if removed.returncode:
                raise SourceWorkspaceError(removed.stderr.strip() or "worktree removal failed")
        args = ["worktree", "add"]
        if branch is None:
            args.extend(["--detach", str(path), revision])
        else:
            if exists:
                args.extend(["-B", branch, str(path), revision])
            else:
                args.extend(["-b", branch, str(path), revision])
        added = _git(self.repo_root, *args, check=False, deadline=deadline)
        if added.returncode:
            if branch is not None and exists:
                raise SourceWorkspaceError(
                    "source workspace branch could not be synchronized safely"
                )
            raise SourceWorkspaceError(added.stderr.strip() or "worktree creation failed")

    @staticmethod
    def _is_dirty(path: Path, *, deadline: _PreparationDeadline | None = None) -> bool:
        from hephaestus.git.constants import DEFAULT_STATE_DIR

        result = _git(
            path,
            "status",
            "--porcelain",
            "--untracked-files=all",
            check=False,
            deadline=deadline,
        )
        if result.returncode:
            raise SourceWorkspaceError(f"cannot inspect source workspace: {path}")
        # The automation's own state directory is automation-owned by
        # construction; ignore it so a target repo that does not ignore
        # ``build/`` is not falsely reported dirty (issue #3364).
        state_prefix = f"{DEFAULT_STATE_DIR}/"
        for line in result.stdout.splitlines():
            # Porcelain v1: "XY path" or "?? path".
            path_part = line[3:] if len(line) > 3 else ""
            if path_part == DEFAULT_STATE_DIR or path_part.startswith(state_prefix):
                continue
            return True
        return False

    @staticmethod
    def _head_revision(path: Path, *, deadline: _PreparationDeadline | None = None) -> str:
        """Return the physical worktree HEAD or fail before any replacement."""
        result = _git(path, "rev-parse", "HEAD", check=False, deadline=deadline)
        if result.returncode:
            raise SourceWorkspaceError(f"cannot inspect source workspace revision: {path}")
        return result.stdout.strip()

    @staticmethod
    def _head_branch(path: Path, *, deadline: _PreparationDeadline | None = None) -> str | None:
        """Return the physical local branch ref, or ``None`` for detached HEAD."""
        result = _git(path, "symbolic-ref", "-q", "HEAD", check=False, deadline=deadline)
        if result.returncode == 1:
            return None
        branch = result.stdout.strip()
        if result.returncode or not branch.startswith("refs/heads/"):
            raise SourceWorkspaceError(f"cannot inspect source workspace branch: {path}")
        return branch

    @staticmethod
    def _has_legitimate_descent(
        path: Path,
        recorded_revision: str,
        physical_revision: str,
        *,
        deadline: _PreparationDeadline | None = None,
    ) -> bool:
        """Return whether the physical HEAD legitimately descends from the receipt.

        An implementation writer commits its work in this worktree, so the
        physical HEAD advances past the revision a receipt recorded when the
        lane was prepared. Git already proves that the work belongs to the lane:
        the recorded revision is an ancestor of the physical HEAD. Ask Git, and
        do not require the two revisions to be equal.
        """
        if physical_revision == recorded_revision:
            return True
        result = _git(
            path,
            "merge-base",
            "--is-ancestor",
            recorded_revision,
            physical_revision,
            check=False,
            deadline=deadline,
        )
        # ``git merge-base --is-ancestor`` exits 0 for an ancestor, 1 for
        # not-an-ancestor, and above 1 only when the question cannot be
        # answered. Only exit 0 proves descent.
        return result.returncode == 0

    def _binding(self, receipt: SourceWorkspaceReceipt) -> WorkspaceBinding:
        return receipt.to_binding(self.repo_root)

    def _terminal_path(self, item_number: int) -> Path:
        return self.state_dir / f"{item_number}-impl-terminal.json"

    def _dirty_work_summary(self, path: Path) -> str:
        """Name the uncommitted work a preserved lane holds.

        An operator who receives a terminal strand must see the work, not only
        the lane path. The summary names the first ten changed paths with their
        porcelain status and the total count, so the operator can decide what
        to keep.

        Args:
            path: The lane worktree path.

        Returns:
            One sentence, or an empty string when the tree is clean or the Git
            read or parse fails. A failed read makes no claim.

        """
        if not path.exists():
            return ""
        try:
            result = _git(
                path,
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning(
                "source workspace: could not read the uncommitted work in %s: %s",
                path,
                type(exc).__name__,
            )
            return ""
        if result.returncode != 0:
            logger.warning(
                "source workspace: could not read the uncommitted work in %s: rc=%s",
                path,
                result.returncode,
            )
            return ""
        try:
            entries = parse_porcelain_status(result.stdout)
        except RuntimeError as exc:
            logger.warning(
                "source workspace: could not parse the uncommitted work in %s: %s",
                path,
                exc,
            )
            return ""
        if not entries:
            return ""
        shown = entries[:_DIRTY_SUMMARY_LIMIT]
        listed = ", ".join(
            f"{_action_token(status.replace(' ', ''))} "
            f"{_action_token(target, limit=_DIRTY_PATH_MAX)}"
            for status, target in shown
        )
        total = len(entries)
        more = total - len(shown)
        remainder = f", and {more} more" if more else ""
        noun = "change" if total == 1 else "changes"
        return f" It holds {total} uncommitted {noun}: {listed}{remainder}."

    def _capture_terminal_failure(
        self, item_number: int, failure: SourceWorkspaceTerminalError
    ) -> SourceWorkspaceTerminalReference:
        """Capture the final failure while the handoff holds the lane lock."""
        lane = SourceLane.IMPLEMENTATION
        path = self.path_for(item_number, lane)
        branch, base = failure.requested_branch, failure.requested_base_sha
        pair_valid = self._terminal_request_valid(branch, base)
        if not pair_valid:
            branch, base = None, None
        payload: dict[str, object] = {
            "schema_version": 2,
            "repository": self.repository,
            "repository_identity": self.repository_identity,
            "ownership_key": self.ownership_key(item_number, lane),
            "item_number": item_number,
            "lane": lane.value,
            "path": str(path),
            "transition_identity": None,
            "transition_journal_digest": None,
            "transition_content_sha256": None,
            "phase": "unproven_legacy",
            "source_receipt_sha256": None,
            "requested_branch": branch,
            "requested_base_sha": base,
            "reservation_disposition": "preserve",
            "creation_failure": failure.creation_failure.value,
            "outcome": "manual_recovery_required",
            "cause": "source_workspace_recovery_receipt_invalid",
            "action": f"Preserve {path} and its records. Obtain valid ownership evidence.",
        }
        source_receipt: SourceWorkspaceReceipt | None = None
        try:
            source_bytes = _terminal_read_bytes(self._receipt_path(item_number, lane))
            payload["source_receipt_sha256"] = hashlib.sha256(source_bytes).hexdigest()
            source_payload = _terminal_json_object(source_bytes)
            source_receipt = SourceWorkspaceReceipt.from_dict(source_payload)
            if _terminal_json_digest(source_payload) != _terminal_json_digest(
                source_receipt.to_dict()
            ):
                raise SourceWorkspaceError("source workspace receipt field types are invalid")
            self._reject_foreign_owner(source_receipt, item_number, lane)
        except (OSError, ValueError, SourceWorkspaceError):
            source_receipt = None
        try:
            journal = self._read_writer_transition(item_number)
            if journal is not None:
                payload.update(
                    transition_identity=self._transition_path(item_number).name,
                    transition_journal_digest=journal.journal_digest,
                    transition_content_sha256=_terminal_json_digest(journal.to_dict()),
                    phase=journal.phase,
                )
                if (
                    pair_valid
                    and source_receipt in (journal.predecessor, journal.successor)
                    and journal.successor.branch is not None
                    and branch == journal.successor.branch
                    and base == journal.successor.revision
                ):
                    payload.update(
                        outcome="incomplete",
                        cause="source_workspace_transition_incomplete",
                        action=self._terminal_phase_action(
                            journal.successor.branch, journal.successor.revision, journal.phase
                        ),
                    )
            elif pair_valid:
                receipt = source_receipt
                if receipt is not None and path.exists():
                    observed_branch = self._head_branch(path)
                    observed_revision = self._head_revision(path)
                    expected_branch = None if receipt.detached else f"refs/heads/{receipt.branch}"
                    # An implementation writer commits in this worktree, so the
                    # observed revision advances past the recorded one. Git
                    # proves that work belongs to the lane when the recorded
                    # revision is an ancestor. Only a branch change or a
                    # revision that is not a descendant is unproven.
                    branch_mismatch = observed_branch != expected_branch
                    descent_unproven = not self._has_legitimate_descent(
                        path, receipt.revision, observed_revision
                    )
                    if branch_mismatch or descent_unproven:
                        payload.update(
                            cause="source_workspace_legacy_unproven",
                            action=(
                                f"Preserve {path} and {self._receipt_path(item_number, lane)}. "
                                f"The recorded branch/revision is "
                                f"{expected_branch!r}/{receipt.revision}; "
                                f"the observed branch/revision is "
                                f"{observed_branch!r}/{observed_revision}. "
                                "The observed work is not a descendant of the recorded "
                                "revision, or the branch changed. Obtain the ownership "
                                "record or separately reviewed operator recovery."
                            ),
                        )
        except (OSError, ValueError, SourceWorkspaceError, subprocess.SubprocessError):
            pass
        if payload["cause"] in _NAMED_WORK_CAUSES:
            payload["action"] = f"{payload['action']}{self._dirty_work_summary(path)}"
        payload["terminal_content_sha256"] = _terminal_json_digest(payload)
        target = self._terminal_path(item_number)
        if (
            self.state_dir.is_symlink()
            or self.state_dir.resolve() != self.state_dir
            or target.is_symlink()
        ):
            raise SourceWorkspaceError("source workspace terminal path is invalid")
        write_secure(target, json.dumps(payload, sort_keys=True, separators=(",", ":")))
        self._fsync_state_dir()
        reference = SourceWorkspaceTerminalReference(
            target.name, str(payload["terminal_content_sha256"])
        )
        self._read_terminal_failure(item_number, reference)
        return reference

    @staticmethod
    def _terminal_request_valid(branch: object, base: object) -> bool:
        if not isinstance(branch, str) or not branch or len(branch) > 255:
            return False
        if (
            branch.startswith(("-", "/", "."))
            or branch.endswith(("/", "."))
            or any(
                part.startswith(".") or part.endswith(".lock") or not part
                for part in branch.split("/")
            )
            or any(token in branch for token in ("..", "@{", "//"))
            or branch == "@"
            or re.search(r"[\x00-\x20\x7f~^:?*\[\\]", branch)
        ):
            return False
        return (
            isinstance(base, str)
            and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", base) is not None
        )

    @staticmethod
    def _terminal_phase_action(branch: str, base: str, phase: str) -> str:
        meanings = {
            "prepared": "authorization is durable",
            "predecessor_removing": "predecessor removal is pending",
            "successor_creating": "writer creation is pending",
            "successor_created": "authority creation is pending",
            "authority_minted": "writer claim is pending",
            "receipt_pending": "source receipt write/readback is pending",
        }
        return (
            f"Preserve all state. Retry the same request {branch} at {base} through the source "
            f"manager only. Durable phase {phase}: {meanings[phase]}."
        )

    def _verify_terminal_source_receipt(self, item_number: int, source_digest: object) -> None:
        """Require the recorded source receipt state to match the filesystem."""
        receipt_path = self._receipt_path(item_number, SourceLane.IMPLEMENTATION)
        if source_digest is None:
            try:
                _terminal_read_bytes(receipt_path)
            except FileNotFoundError:
                return
            except (OSError, SourceWorkspaceError) as exc:
                raise SourceWorkspaceError(
                    "source workspace terminal source receipt changed"
                ) from exc
            raise SourceWorkspaceError("source workspace terminal source receipt changed")
        if not _terminal_digest_valid(source_digest):
            raise SourceWorkspaceError("source workspace terminal source receipt changed")
        try:
            observed = hashlib.sha256(_terminal_read_bytes(receipt_path)).hexdigest()
        except (OSError, SourceWorkspaceError) as exc:
            raise SourceWorkspaceError("source workspace terminal source receipt changed") from exc
        if observed != source_digest:
            raise SourceWorkspaceError("source workspace terminal source receipt changed")

    def read_terminal_failure(
        self, item_number: int, reference: SourceWorkspaceTerminalReference
    ) -> SourceWorkspaceTerminalView:
        """Verify the terminal snapshot and its exact source and journal content."""
        try:
            with file_lock(self._lane_lock_path(item_number, SourceLane.IMPLEMENTATION)):
                return self._read_terminal_failure(item_number, reference)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise SourceWorkspaceError("source workspace terminal evidence is invalid") from exc

    def _read_terminal_failure(  # noqa: C901
        self, item_number: int, reference: SourceWorkspaceTerminalReference
    ) -> SourceWorkspaceTerminalView:
        if not isinstance(reference, SourceWorkspaceTerminalReference):
            raise SourceWorkspaceError("source workspace terminal reference is invalid")
        SourceWorkspaceTerminalReference.from_dict(reference.to_dict())
        if reference.identity != self._terminal_path(item_number).name:
            raise SourceWorkspaceError("source workspace terminal identity changed")
        payload = _terminal_json_object(_terminal_read_bytes(self._terminal_path(item_number)))
        common_fields = {
            "schema_version",
            "repository",
            "repository_identity",
            "ownership_key",
            "item_number",
            "lane",
            "path",
            "transition_identity",
            "transition_journal_digest",
            "transition_content_sha256",
            "phase",
            "source_receipt_sha256",
            "requested_branch",
            "requested_base_sha",
            "reservation_disposition",
            "outcome",
            "cause",
            "action",
            "terminal_content_sha256",
        }
        schema_version = payload.get("schema_version")
        if type(schema_version) is not int or schema_version not in {1, 2}:
            raise SourceWorkspaceError("source workspace terminal schema is invalid")
        fields = common_fields | ({"creation_failure"} if schema_version == 2 else set())
        if set(payload) != fields:
            raise SourceWorkspaceError("source workspace terminal schema is invalid")
        digest = payload.pop("terminal_content_sha256")
        if (
            not _terminal_digest_valid(digest)
            or digest != reference.content_sha256
            or digest != _terminal_json_digest(payload)
        ):
            raise SourceWorkspaceError("source workspace terminal content changed")
        lane = SourceLane.IMPLEMENTATION
        if (
            payload["schema_version"] != schema_version
            or type(payload["item_number"]) is not int
            or payload["item_number"] != item_number
            or payload["repository"] != self.repository
            or payload["repository_identity"] != self.repository_identity
            or payload["ownership_key"] != self.ownership_key(item_number, lane)
            or payload["lane"] != lane.value
            or payload["path"] != str(self.path_for(item_number, lane))
            or Path(payload["path"]).resolve() != Path(payload["path"])
            or payload["reservation_disposition"] != "preserve"
        ):
            raise SourceWorkspaceError("source workspace terminal ownership is invalid")
        branch, base = payload["requested_branch"], payload["requested_base_sha"]
        if (branch is not None or base is not None) and not self._terminal_request_valid(
            branch, base
        ):
            raise SourceWorkspaceError("source workspace terminal request is invalid")
        creation_failure = SourceWorkspaceCreationFailure.UNKNOWN
        if schema_version == 2:
            raw_creation_failure = payload["creation_failure"]
            creation_failure = normalize_source_workspace_creation_failure(raw_creation_failure)
            if (
                type(raw_creation_failure) is not str
                or raw_creation_failure != creation_failure.value
            ):
                raise SourceWorkspaceError("source workspace terminal creation failure is invalid")
        phase, cause, outcome, action = (
            payload[key] for key in ("phase", "cause", "outcome", "action")
        )
        if (
            not isinstance(phase, str)
            or phase not in _TRANSITION_PHASES | {"unproven_legacy"}
            or not isinstance(cause, str)
            or cause
            not in {
                "source_workspace_transition_incomplete",
                "source_workspace_legacy_unproven",
                "source_workspace_recovery_receipt_invalid",
            }
            or not isinstance(action, str)
            or not action
            or len(action) > 8192
            or not isinstance(outcome, str)
            or outcome not in {"incomplete", "manual_recovery_required"}
            or (outcome == "incomplete") != (cause == "source_workspace_transition_incomplete")
            or (cause == "source_workspace_legacy_unproven" and phase != "unproven_legacy")
        ):
            raise SourceWorkspaceError("source workspace terminal result is invalid")
        identity = payload["transition_identity"]
        if identity is not None:
            if identity != self._transition_path(item_number).name:
                raise SourceWorkspaceError("source workspace terminal journal identity changed")
            journal = self._read_writer_transition(item_number)
            if (
                journal is None
                or phase != journal.phase
                or payload["transition_journal_digest"] != journal.journal_digest
                or payload["transition_content_sha256"] != _terminal_json_digest(journal.to_dict())
                or not _terminal_digest_valid(payload["transition_content_sha256"])
                or not _terminal_digest_valid(payload["transition_journal_digest"])
            ):
                raise SourceWorkspaceError("source workspace terminal journal changed")
            if cause == "source_workspace_transition_incomplete" and (
                branch != journal.successor.branch
                or base != journal.successor.revision
                or action != self._terminal_phase_action(branch, base, phase)
            ):
                raise SourceWorkspaceError("source workspace terminal request changed")
        elif (
            payload["transition_journal_digest"] is not None
            or payload["transition_content_sha256"] is not None
            or phase != "unproven_legacy"
            or cause == "source_workspace_transition_incomplete"
        ):
            raise SourceWorkspaceError("source workspace terminal journal proof is missing")
        self._verify_terminal_source_receipt(item_number, payload["source_receipt_sha256"])
        return SourceWorkspaceTerminalView(
            phase=phase,
            outcome=outcome,
            cause=cause,
            action=action,
            path=Path(payload["path"]),
            requested_branch=branch,
            requested_base_sha=base,
            creation_failure=creation_failure,
        )

    def _transition_path(self, item_number: int) -> Path:
        """Return the private implementation transition journal path."""
        return self.state_dir / f"{item_number}-impl-transition.json"

    def _read_writer_transition(
        self, item_number: int
    ) -> _ImplementationWriterTransitionJournal | None:
        """Read and validate one pending implementation transition."""
        path = self._transition_path(item_number)
        if path.is_symlink():
            raise _deterministic_source_error(
                f"refusing invalid source workspace transition: {path}",
                "transition.file_type",
                "regular_file",
                "symlink",
            )
        if not path.exists():
            return None
        if not path.is_file():
            raise _deterministic_source_error(
                f"refusing invalid source workspace transition: {path}",
                "transition.file_type",
                "regular_file",
                "non_regular",
            )
        try:
            data = _terminal_read_bytes(path)
        except SourceWorkspaceError:
            raise
        except OSError as exc:
            raise SourceWorkspaceError(f"cannot read source workspace transition: {path}") from exc
        try:
            payload = _terminal_json_object(data)
        except (OSError, UnicodeError, ValueError) as exc:
            raise _deterministic_source_error(
                f"cannot read source workspace transition: {path}",
                "transition.content",
                "utf8_json_object",
                "invalid",
            ) from exc
        journal = _ImplementationWriterTransitionJournal.from_dict(payload)
        expected_path = self._implementation_path(item_number)
        identity_checks = (
            (journal.repository == self.repository, "transition.repository", "match"),
            (
                journal.repository_identity == self.repository_identity,
                "transition.repository_identity",
                "match",
            ),
            (
                journal.ownership_key == self.ownership_key(item_number, SourceLane.IMPLEMENTATION),
                "transition.ownership_key",
                "match",
            ),
            (journal.item_number == item_number, "transition.item_number", "match"),
            (journal.predecessor.path == expected_path, "transition.predecessor_path", "match"),
            (journal.successor.path == expected_path, "transition.successor_path", "match"),
            (
                journal.predecessor.item_number == item_number,
                "transition.predecessor_item",
                "match",
            ),
            (
                journal.successor.item_number == item_number,
                "transition.successor_item",
                "match",
            ),
            (
                journal.predecessor.lane is SourceLane.IMPLEMENTATION,
                "transition.predecessor_lane",
                "implementation",
            ),
            (
                journal.successor.lane is SourceLane.IMPLEMENTATION,
                "transition.successor_lane",
                "implementation",
            ),
            (
                journal.predecessor.repository == journal.repository,
                "transition.predecessor_repository",
                "match",
            ),
            (
                journal.successor.repository == journal.repository,
                "transition.successor_repository",
                "match",
            ),
            (
                journal.predecessor.repository_identity == journal.repository_identity,
                "transition.predecessor_repository_identity",
                "match",
            ),
            (
                journal.successor.repository_identity == journal.repository_identity,
                "transition.successor_repository_identity",
                "match",
            ),
            (
                journal.predecessor.ownership_key == journal.ownership_key,
                "transition.predecessor_ownership_key",
                "match",
            ),
            (
                journal.successor.ownership_key == journal.ownership_key,
                "transition.successor_ownership_key",
                "match",
            ),
            (
                journal.predecessor.generation >= 1,
                "transition.predecessor_generation",
                "positive_integer",
            ),
            (
                journal.successor.generation == journal.predecessor.generation + 1,
                "transition.successor_generation",
                "successor",
            ),
            (
                journal.predecessor.obligations == journal.successor.obligations,
                "transition.obligations",
                "match",
            ),
            (not journal.successor.detached, "transition.successor_detached", "false"),
            (journal.successor.branch is not None, "transition.successor_branch", "present"),
            (
                not journal.predecessor.detached or journal.predecessor.branch is None,
                "transition.predecessor_branch",
                "matches_detached",
            ),
            (
                journal.predecessor.detached or journal.predecessor.branch is not None,
                "transition.predecessor_branch",
                "matches_detached",
            ),
            (
                re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", journal.predecessor.revision)
                is not None,
                "transition.predecessor_revision",
                "commit_sha",
            ),
            (
                re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", journal.successor.revision)
                is not None,
                "transition.successor_revision",
                "commit_sha",
            ),
            (
                journal.predecessor.branch != journal.successor.branch
                or journal.predecessor.detached
                or journal.target_ref_revision
                in {journal.predecessor.revision, journal.successor.revision},
                "transition.target_ref_revision",
                "matches_transition",
            ),
            (
                journal.transition != "direct"
                or journal.predecessor.branch == journal.successor.branch
                or journal.target_ref_revision is None,
                "transition.target_ref_revision",
                "matches_transition",
            ),
            (
                journal.transition != "adopted"
                or journal.target_ref_revision
                in {None, journal.predecessor.revision, journal.successor.revision},
                "transition.target_ref_revision",
                "matches_transition",
            ),
        )
        for valid, field, expected in identity_checks:
            if not valid:
                raise _deterministic_source_error(
                    "source workspace transition identity is invalid",
                    field,
                    expected,
                    "mismatch" if expected != "commit_sha" else "invalid",
                )
        return journal

    def _write_writer_transition(self, journal: _ImplementationWriterTransitionJournal) -> None:
        """Write and flush a transition journal before Git replacement."""
        if self.state_dir.is_symlink() or (self.state_dir.exists() and not self.state_dir.is_dir()):
            raise SourceWorkspaceError("source workspace transition state directory is invalid")
        path = self._transition_path(journal.item_number)
        write_secure(path, json.dumps(journal.to_dict(), sort_keys=True, indent=2) + "\n")
        self._fsync_state_dir()

    def _legacy_reconciliation_path(self, item_number: int, predecessor_path: Path) -> Path:
        """Return the private durable record path for one legacy receipt migration."""
        digest = hashlib.sha256(str(predecessor_path).encode()).hexdigest()[:16]
        return self.state_dir / f"{item_number}-impl-legacy-reconciliation-{digest}.json"

    def _read_legacy_reconciliation(
        self, item_number: int, predecessor_path: Path
    ) -> _LegacyReceiptReconciliation | None:
        """Read and validate one legacy receipt migration record."""
        path = self._legacy_reconciliation_path(item_number, predecessor_path)
        if path.is_symlink():
            raise SourceWorkspaceError(f"refusing invalid source workspace migration: {path}")
        if not path.exists():
            return None
        if not path.is_file():
            raise SourceWorkspaceError(f"refusing invalid source workspace migration: {path}")
        try:
            payload = _terminal_json_object(_terminal_read_bytes(path))
        except (OSError, ValueError) as exc:
            raise SourceWorkspaceError(f"cannot read source workspace migration: {path}") from exc
        if not isinstance(payload, dict):
            raise SourceWorkspaceError("source workspace migration must be an object")
        record = _LegacyReceiptReconciliation.from_dict(payload)
        if (
            record.repository != self.repository
            or record.repository_identity != self.repository_identity
            or record.ownership_key != self.ownership_key(item_number, SourceLane.IMPLEMENTATION)
            or record.item_number != item_number
            or record.successor_path != str(self._implementation_path(item_number))
        ):
            raise SourceWorkspaceError("source workspace migration identity is invalid")
        return record

    def _write_legacy_reconciliation(self, record: _LegacyReceiptReconciliation) -> None:
        """Write and flush one legacy receipt migration record."""
        if self.state_dir.is_symlink() or (self.state_dir.exists() and not self.state_dir.is_dir()):
            raise SourceWorkspaceError("source workspace migration state directory is invalid")
        path = self._legacy_reconciliation_path(record.item_number, Path(record.predecessor_path))
        write_secure(path, json.dumps(record.to_dict(), sort_keys=True, indent=2) + "\n")
        self._fsync_state_dir()

    def _legacy_ambiguous_recovery(
        self,
        *,
        item_number: int,
        receipt: SourceWorkspaceReceipt,
        expected_path: Path,
        receipt_path: Path,
    ) -> SourceWorkspaceRecovery:
        """Build the recovery record for an unprovable legacy migration."""
        return self._recovery(
            SourceWorkspaceRecoveryKind.UNPROVEN_PREDECESSOR,
            item_number=item_number,
            path=expected_path,
            receipt_path=receipt_path,
            manual_action=(
                f"Preserve both {receipt.path} and {expected_path}. Inspect the branch "
                "registration and remove only the checkout you can prove is not the "
                f"legacy lane. Then rerun issue #{item_number}."
            ),
        )

    def _validate_legacy_checkout(
        self,
        *,
        path: Path,
        receipt: SourceWorkspaceReceipt,
        item_number: int,
        expected_path: Path,
        receipt_path: Path,
    ) -> str:
        """Validate one clean legacy or migrated checkout and return its HEAD."""
        if not path.is_absolute() or path.is_symlink() or path.resolve(strict=False) != path:
            raise SourceWorkspaceError(
                "source workspace legacy checkout path is invalid",
                recovery=self._legacy_ambiguous_recovery(
                    item_number=item_number,
                    receipt=receipt,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                ),
            )
        if not path.exists():
            raise SourceWorkspaceError(
                f"source workspace receipt path is missing: {path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.RECEIPT_PATH_MISSING,
                    item_number=item_number,
                    path=path,
                    receipt_path=receipt_path,
                    manual_action=(
                        f"Inspect the worktree registration for {path}. Repair the "
                        "registration if the worktree moved. If it was deleted, preserve "
                        "reachable refs, prune only that stale registration, remove "
                        f"{receipt_path}, and rerun issue #{item_number}."
                    ),
                ),
            )
        if not self._path_is_registered_to_repository(path):
            raise SourceWorkspaceError(
                "source workspace legacy checkout is not registered to this repository",
                recovery=self._legacy_ambiguous_recovery(
                    item_number=item_number,
                    receipt=receipt,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                ),
            )
        if self._is_dirty(path):
            raise SourceWorkspaceError(
                "implementation writer predecessor has uncommitted changes that the "
                f"legacy migration would move: {path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.DIRTY_WORKTREE,
                    item_number=item_number,
                    path=path,
                    receipt_path=receipt_path,
                    manual_action=(
                        f"Commit the changes in {path}, then rerun issue #{item_number}."
                    ),
                ),
            )
        physical_revision = self._head_revision(path)
        if not self._has_legitimate_descent(path, receipt.revision, physical_revision):
            raise SourceWorkspaceError(
                f"source workspace legacy revision drifted and is preserved: {path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.REVISION_DRIFT,
                    item_number=item_number,
                    path=path,
                    receipt_path=receipt_path,
                    manual_action=self._revision_recovery_action(
                        item_number=item_number,
                        path=path,
                        receipt=receipt,
                    ),
                ),
            )
        expected_branch = (
            None
            if receipt.detached
            else f"refs/heads/{receipt.branch}"
            if receipt.branch
            else "invalid"
        )
        if self._head_branch(path) != expected_branch:
            raise SourceWorkspaceError(
                f"source workspace legacy branch does not match its receipt: {path}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.BRANCH_MISMATCH,
                    item_number=item_number,
                    path=path,
                    receipt_path=receipt_path,
                    manual_action=self._revision_recovery_action(
                        item_number=item_number,
                        path=path,
                        receipt=receipt,
                    ),
                ),
            )
        if receipt.branch is not None:
            holder = self._branch_holder(receipt.branch)
            if holder is None or holder.resolve() != path:
                raise SourceWorkspaceError(
                    "source workspace legacy branch is not held by its receipt checkout",
                    recovery=self._legacy_ambiguous_recovery(
                        item_number=item_number,
                        receipt=receipt,
                        expected_path=expected_path,
                        receipt_path=receipt_path,
                    ),
                )
        return physical_revision

    def _move_legacy_checkout(
        self,
        *,
        receipt: SourceWorkspaceReceipt,
        expected_path: Path,
        item_number: int,
        receipt_path: Path,
    ) -> None:
        """Move one clean legacy checkout to the deterministic intake path."""
        moved = _git(
            self.repo_root,
            "worktree",
            "move",
            str(receipt.path),
            str(expected_path),
            check=False,
        )
        if moved.returncode:
            detail = moved.stderr.strip() or moved.stdout.strip() or "git worktree move failed"
            raise SourceWorkspaceError(
                f"source workspace legacy migration failed: {detail}",
                recovery=self._legacy_ambiguous_recovery(
                    item_number=item_number,
                    receipt=receipt,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                ),
            )
        if (
            receipt.path.exists()
            or receipt.path.is_symlink()
            or not expected_path.exists()
            or expected_path.is_symlink()
            or not self._path_is_registered_to_repository(expected_path)
        ):
            raise SourceWorkspaceError(
                "source workspace legacy migration is unconfirmed",
                recovery=self._legacy_ambiguous_recovery(
                    item_number=item_number,
                    receipt=receipt,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                ),
            )

    def _require_legacy_migration_eligible(
        self,
        receipt: SourceWorkspaceReceipt,
        *,
        item_number: int,
        receipt_path: Path,
    ) -> None:
        """Refuse migration when the receipt carries work that must follow it."""
        if receipt.obligations:
            raise SourceWorkspaceError(
                "implementation writer predecessor has durable obligations",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.DURABLE_OBLIGATIONS,
                    item_number=item_number,
                    path=receipt.path,
                    receipt_path=receipt_path,
                    manual_action=(
                        "Complete or explicitly clear the durable obligations for "
                        f"{receipt.path} through the owning pipeline. Then rerun "
                        f"issue #{item_number}."
                    ),
                ),
            )
        if receipt.schema_version != 1 or receipt.dirty_claim is not None:
            raise SourceWorkspaceError(
                "source workspace legacy receipt is ambiguous",
                recovery=self._legacy_ambiguous_recovery(
                    item_number=item_number,
                    receipt=receipt,
                    expected_path=self._implementation_path(item_number),
                    receipt_path=receipt_path,
                ),
            )

    def _reconcile_legacy_receipt_path(
        self,
        receipt: SourceWorkspaceReceipt,
        *,
        item_number: int,
        expected_path: Path,
        receipt_path: Path,
    ) -> SourceWorkspaceReceipt:
        """Migrate one valid pre-intake receipt to the deterministic path."""
        metadata_lock = WorktreeManager.git_metadata_lock_path(self.repo_root)
        with operation_file_lock(metadata_lock):
            record = self._read_legacy_reconciliation(item_number, receipt.path)
            if record is not None:
                if (
                    record.phase != "prepared"
                    or record.predecessor_path != str(receipt.path)
                    or record.predecessor_revision != receipt.revision
                    or record.predecessor_branch != receipt.branch
                    or record.successor_generation != receipt.generation + 1
                ):
                    raise SourceWorkspaceError(
                        "source workspace legacy migration is stale",
                        recovery=self._legacy_ambiguous_recovery(
                            item_number=item_number,
                            receipt=receipt,
                            expected_path=expected_path,
                            receipt_path=receipt_path,
                        ),
                    )
                self._require_legacy_migration_eligible(
                    receipt,
                    item_number=item_number,
                    receipt_path=receipt_path,
                )
                if receipt.path.exists() or receipt.path.is_symlink():
                    if expected_path.exists() or expected_path.is_symlink():
                        raise SourceWorkspaceError(
                            "source workspace legacy migration is ambiguous",
                            recovery=self._legacy_ambiguous_recovery(
                                item_number=item_number,
                                receipt=receipt,
                                expected_path=expected_path,
                                receipt_path=receipt_path,
                            ),
                        )
                    self._validate_legacy_checkout(
                        path=receipt.path,
                        receipt=receipt,
                        item_number=item_number,
                        expected_path=expected_path,
                        receipt_path=receipt_path,
                    )
                    self._move_legacy_checkout(
                        receipt=receipt,
                        expected_path=expected_path,
                        item_number=item_number,
                        receipt_path=receipt_path,
                    )
                    revision = self._validate_legacy_checkout(
                        path=expected_path,
                        receipt=receipt,
                        item_number=item_number,
                        expected_path=expected_path,
                        receipt_path=receipt_path,
                    )
                else:
                    if not expected_path.exists() or expected_path.is_symlink():
                        raise SourceWorkspaceError(
                            "source workspace legacy migration checkout is missing",
                            recovery=self._legacy_ambiguous_recovery(
                                item_number=item_number,
                                receipt=receipt,
                                expected_path=expected_path,
                                receipt_path=receipt_path,
                            ),
                        )
                    revision = self._validate_legacy_checkout(
                        path=expected_path,
                        receipt=receipt,
                        item_number=item_number,
                        expected_path=expected_path,
                        receipt_path=receipt_path,
                    )
            else:
                if expected_path.exists() or expected_path.is_symlink():
                    raise SourceWorkspaceError(
                        "source workspace legacy target already exists",
                        recovery=self._legacy_ambiguous_recovery(
                            item_number=item_number,
                            receipt=receipt,
                            expected_path=expected_path,
                            receipt_path=receipt_path,
                        ),
                    )
                self._require_legacy_migration_eligible(
                    receipt,
                    item_number=item_number,
                    receipt_path=receipt_path,
                )
                self._validate_legacy_checkout(
                    path=receipt.path,
                    receipt=receipt,
                    item_number=item_number,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                )
                record = _LegacyReceiptReconciliation.create(
                    repository=self.repository,
                    repository_identity=self.repository_identity,
                    ownership_key=self.ownership_key(item_number, SourceLane.IMPLEMENTATION),
                    item_number=item_number,
                    predecessor=receipt,
                    successor_path=expected_path,
                    phase="prepared",
                )
                self._write_legacy_reconciliation(record)
                self._move_legacy_checkout(
                    receipt=receipt,
                    expected_path=expected_path,
                    item_number=item_number,
                    receipt_path=receipt_path,
                )
                revision = self._validate_legacy_checkout(
                    path=expected_path,
                    receipt=receipt,
                    item_number=item_number,
                    expected_path=expected_path,
                    receipt_path=receipt_path,
                )
            migrated = replace(
                receipt,
                path=expected_path,
                revision=revision,
                generation=record.successor_generation,
            )
            self._write_receipt(migrated)
            self._write_legacy_reconciliation(replace(record, phase="completed"))
            logger.warning(
                "source workspace migrated legacy receipt %s to %s",
                receipt.path,
                expected_path,
            )
            return migrated

    def _validate_writer_transition_digest(self, item_number: int, expected_digest: str) -> None:
        """Require the pending journal to match one armed capability."""
        journal = self._read_writer_transition(item_number)
        if journal is None:
            raise _deterministic_source_error(
                "source workspace transition journal is missing",
                "transition.journal",
                "present",
                "missing",
            )
        if journal.journal_digest != expected_digest:
            raise _deterministic_source_error(
                "source workspace transition journal digest changed",
                "transition.journal_digest",
                "match",
                "mismatch",
            )

    def _update_writer_transition_phase(
        self, item_number: int, expected_digest: str, phase: str
    ) -> None:
        """Durably advance a pending transition phase."""
        if phase not in _TRANSITION_PHASES:
            raise _deterministic_source_error(
                "source workspace transition phase is invalid",
                "transition.phase",
                "known_phase",
                "invalid",
            )
        journal = self._read_writer_transition(item_number)
        if journal is None:
            raise _deterministic_source_error(
                "source workspace transition journal is missing",
                "transition.journal",
                "present",
                "missing",
            )
        if journal.journal_digest != expected_digest:
            raise _deterministic_source_error(
                "source workspace transition journal digest changed",
                "transition.journal_digest",
                "match",
                "mismatch",
            )
        self._write_writer_transition(replace(journal, phase=phase))

    def _remove_writer_transition(
        self, item_number: int, expected_digest: str | None = None
    ) -> None:
        """Remove a committed transition journal and flush the directory."""
        path = self._transition_path(item_number)
        if path.is_symlink():
            raise _deterministic_source_error(
                "source workspace transition journal is invalid",
                "transition.file_type",
                "regular_file",
                "symlink",
            )
        if path.exists() and not path.is_file():
            raise _deterministic_source_error(
                "source workspace transition journal is invalid",
                "transition.file_type",
                "regular_file",
                "non_regular",
            )
        if expected_digest is not None:
            journal = self._read_writer_transition(item_number)
            if journal is None:
                raise _deterministic_source_error(
                    "source workspace transition journal is missing",
                    "transition.journal",
                    "present",
                    "missing",
                )
            if journal.journal_digest != expected_digest:
                raise _deterministic_source_error(
                    "source workspace transition journal digest changed",
                    "transition.journal_digest",
                    "match",
                    "mismatch",
                )
        try:
            path.unlink(missing_ok=True)
            self._fsync_state_dir()
        except OSError as exc:
            raise SourceWorkspaceError(
                "source workspace transition journal removal failed"
            ) from exc

    def _fsync_state_dir(self) -> None:
        """Flush the state directory after a journal rename or removal."""
        created = create_private_directory(self.state_dir, parents=True)
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        descriptor = os.open(self.state_dir, flags)
        try:
            if created:
                # The call created the directory, so it owns it. A filesystem
                # that ignores the requested mode still ends at 0700.
                normalize_private_directory(descriptor)
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _reconcile_writer_transition(
        self, item_number: int, *, finalize_exact_successor: bool
    ) -> None:
        """Recover one pending transition before or after a writer handoff."""
        with operation_file_lock(WorktreeManager.git_metadata_lock_path(self.repo_root)):
            self._reconcile_writer_transition_locked(
                item_number,
                finalize_exact_successor=finalize_exact_successor,
            )

    def _reconcile_writer_transition_locked(
        self, item_number: int, *, finalize_exact_successor: bool
    ) -> None:
        """Recover one transition while the repository metadata lock is held."""
        journal = self._read_writer_transition(item_number)
        if journal is None:
            return
        current = self._read_receipt(item_number, SourceLane.IMPLEMENTATION)
        if current is None:
            raise SourceWorkspaceError("source workspace transition predecessor receipt is missing")
        if current == journal.successor:
            if not self._physical_matches_receipt(current):
                raise SourceWorkspaceError("source workspace transition successor is invalid")
            self._remove_writer_transition(item_number, journal.journal_digest)
            return
        if current != journal.predecessor:
            raise SourceWorkspaceError("source workspace transition receipt is stale")
        if (
            finalize_exact_successor
            and journal.phase
            in {
                "successor_created",
                "authority_minted",
                "receipt_pending",
            }
            and self._physical_matches_receipt(journal.successor)
        ):
            self._write_receipt(journal.successor)
            self._remove_writer_transition(item_number, journal.journal_digest)
            return
        try:
            self._restore_transition_predecessor_locked(journal)
        except SourceWorkspaceError:
            if not finalize_exact_successor:
                return
            raise
        self._remove_writer_transition(item_number, journal.journal_digest)

    def _physical_matches_receipt(
        self, receipt: SourceWorkspaceReceipt, *, deadline: _PreparationDeadline | None = None
    ) -> bool:
        """Return whether a checkout exactly matches a durable receipt."""
        if (
            receipt.path.is_symlink()
            or not receipt.path.exists()
            or not self._path_is_registered_to_repository(receipt.path, deadline=deadline)
            or self._is_dirty(receipt.path, deadline=deadline)
        ):
            return False
        branch = self._head_branch(receipt.path, deadline=deadline)
        expected_branch = None if receipt.detached else f"refs/heads/{receipt.branch}"
        return (
            self._head_revision(receipt.path, deadline=deadline) == receipt.revision
            and branch == expected_branch
        )

    def _path_is_registered_to_repository(
        self, path: Path, *, deadline: _PreparationDeadline | None = None
    ) -> bool:
        """Return whether Git binds the exact path to this repository metadata."""
        manager = WorktreeManager(repo_root=self.repo_root, base_dir=self.base_dir)
        execution_options: dict[str, Any] = {}
        if deadline is not None:
            execution_options = {
                "timeout": max(1, int(deadline.remaining())),
                "shutdown": deadline.shutdown,
            }
        try:
            if manager._registered_worktree_at_path(path, **execution_options) is None:
                return False
            common = _git(path, "rev-parse", "--git-common-dir", check=False, deadline=deadline)
            if common.returncode != 0 or not common.stdout.strip():
                return False
            common_path = Path(common.stdout.strip())
            if not common_path.is_absolute():
                common_path = path / common_path
            return common_path.resolve(strict=True) == self.common_dir
        except (InterruptedError, SourceWorkspacePreparationError):
            raise

        except RuntimeError:
            # A failed worktree inventory is evidence about Git, not about the
            # path: surface the real cause instead of reporting "not registered".
            raise
        except OSError:
            # A missing or broken path is genuinely not bound to the repository.
            return False

    def _repair_worktree_registration(
        self, path: Path, *, deadline: _PreparationDeadline | None = None
    ) -> None:
        """Repair a valid lane registration without changing its checkout."""
        if path.is_symlink() or path.resolve(strict=True) != path:
            raise SourceWorkspaceError("source workspace registration path is invalid")
        common = _git(path, "rev-parse", "--git-common-dir", deadline=deadline)
        common_path = Path(common.stdout.strip())
        if not common_path.is_absolute():
            common_path = path / common_path
        if common_path.resolve(strict=True) != self.common_dir:
            raise SourceWorkspaceError("source workspace belongs to a different repository")
        try:
            _git(self.repo_root, "worktree", "repair", str(path), deadline=deadline)
        except (OSError, subprocess.SubprocessError) as exc:
            raise SourceWorkspaceError("source workspace registration repair failed") from exc
        if not self._path_is_registered_to_repository(path, deadline=deadline):
            raise SourceWorkspaceError("source workspace registration repair is unconfirmed")

    def _require_registered_transition_path(self, path: Path) -> None:
        """Require one recovery path to use this repository metadata."""
        if not self._path_is_registered_to_repository(path):
            raise SourceWorkspaceError(
                "source workspace transition checkout is not registered to this repository"
            )

    def _restore_transition_predecessor(
        self, journal: _ImplementationWriterTransitionJournal
    ) -> None:
        """Restore the exact predecessor after an incomplete replacement."""
        with operation_file_lock(WorktreeManager.git_metadata_lock_path(self.repo_root)):
            self._restore_transition_predecessor_locked(journal)

    def _restore_transition_predecessor_locked(
        self, journal: _ImplementationWriterTransitionJournal
    ) -> None:
        """Restore an exact predecessor while the Git metadata lock is held."""
        predecessor = journal.predecessor
        path = predecessor.path
        if path.is_symlink():
            raise SourceWorkspaceError("source workspace transition path is invalid")
        if path.exists():
            self._require_registered_transition_path(path)
            if self._is_dirty(path):
                raise SourceWorkspaceError(
                    "source workspace transition checkout has uncommitted changes. "
                    "Recovery: commit them on the predecessor branch, then retry the transition."
                )
            physical_revision = self._head_revision(path)
            physical_branch = self._head_branch(path)
            if physical_revision == predecessor.revision and physical_branch == (
                None if predecessor.detached else f"refs/heads/{predecessor.branch}"
            ):
                self._restore_transition_target_ref(journal)
                return
            expected_successor_branch = f"refs/heads/{journal.successor.branch}"
            if not (
                physical_revision == journal.successor.revision
                and physical_branch == expected_successor_branch
            ):
                raise SourceWorkspaceError("source workspace transition checkout is ambiguous")
            removed = _git(self.repo_root, "worktree", "remove", str(path), check=False)
            if removed.returncode:
                raise SourceWorkspaceError(
                    removed.stderr.strip() or "source workspace transition removal failed"
                )
        self._restore_transition_target_ref(journal)
        if not predecessor.detached:
            if predecessor.branch is None:
                raise SourceWorkspaceError(
                    "source workspace transition predecessor branch is invalid"
                )
            branch_head = _git(
                self.repo_root,
                "rev-parse",
                "--verify",
                f"refs/heads/{predecessor.branch}",
                check=False,
            )
            if branch_head.returncode or branch_head.stdout.strip() != predecessor.revision:
                raise SourceWorkspaceError("source workspace transition predecessor branch changed")
            holder = self._branch_holder(predecessor.branch)
            if holder is not None and holder.resolve() != path:
                raise SourceWorkspaceError("source workspace transition predecessor branch is held")
        self._replace_worktree_locked(
            path,
            predecessor.revision,
            branch=None if predecessor.detached else predecessor.branch,
            owns_branch=not predecessor.detached,
            deadline=None,
        )
        if not self._physical_matches_receipt(predecessor):
            raise SourceWorkspaceError("source workspace transition predecessor recovery failed")

    def _local_branch_revision(self, branch: str) -> str | None:
        """Return one local branch revision, or ``None`` when it is absent."""
        ref = f"refs/heads/{branch}"
        present = _git(self.repo_root, "show-ref", "--verify", "--quiet", ref, check=False)
        if present.returncode == 1:
            return None
        if present.returncode != 0:
            raise SourceWorkspaceError("cannot inspect source workspace transition target branch")
        result = _git(self.repo_root, "rev-parse", "--verify", ref, check=False)
        if result.returncode != 0:
            raise SourceWorkspaceError("cannot inspect source workspace transition target branch")
        revision = result.stdout.strip()
        if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision) is None:
            raise SourceWorkspaceError("source workspace transition target branch is invalid")
        return revision

    def _restore_transition_target_ref(
        self, journal: _ImplementationWriterTransitionJournal
    ) -> None:
        """Restore the journal-proved local target ref by compare-and-swap."""
        branch = journal.successor.branch
        if branch is None:  # pragma: no cover - rejected by journal validation
            raise SourceWorkspaceError("source workspace transition target branch is invalid")
        current = self._local_branch_revision(branch)
        prior = journal.target_ref_revision
        if current == prior:
            return
        holder = self._branch_holder(branch)
        if holder is not None:
            raise SourceWorkspaceError(
                f"source workspace transition target branch is held: {holder}"
            )
        if journal.phase not in {
            "successor_creating",
            "successor_created",
            "authority_minted",
            "receipt_pending",
        }:
            raise SourceWorkspaceError("source workspace transition target branch changed")
        if current != journal.successor.revision:
            raise SourceWorkspaceError("source workspace transition target branch changed")
        ref = f"refs/heads/{branch}"
        if prior is None:
            result = _git(
                self.repo_root,
                "update-ref",
                "-d",
                ref,
                current,
                check=False,
            )
        else:
            result = _git(
                self.repo_root,
                "update-ref",
                ref,
                prior,
                current,
                check=False,
            )
        if result.returncode != 0 or self._local_branch_revision(branch) != prior:
            raise SourceWorkspaceError("source workspace transition target branch recovery failed")

    def _branch_holder(self, branch: str) -> Path | None:
        """Return the attached or rebasing worktree that holds a local branch."""
        manager = WorktreeManager(repo_root=self.repo_root, base_dir=self.base_dir)
        try:
            return manager._worktree_holding_branch(branch)
        except RuntimeError as exc:
            raise SourceWorkspaceError("cannot inspect source workspace branch holder") from exc

    def _lane_lock_path(self, item_number: int, lane: SourceLane) -> Path:
        return WorktreeManager.source_lane_lock_path(self.repo_root, item_number, lane.value)

    def _receipt_path(self, item_number: int, lane: SourceLane) -> Path:
        return self.state_dir / f"{item_number}-{lane.value}.json"

    def _read_receipt_for_dirty_claim_locked(
        self, item_number: int, lane: SourceLane
    ) -> SourceWorkspaceReceipt | None:
        """Read one receipt for a dirty-claim claim path under the lane lock.

        A stale nested dirty claim is translated into the typed
        ``DIRTY_CLAIM_STALE`` cause. Every other failure is re-raised unchanged.
        The stale record contents are never logged.

        Args:
            item_number: The item whose implementation lane is held by the caller.
            lane: The source lane whose receipt is read.

        Returns:
            The parsed receipt, or None when the record is absent.

        Raises:
            SourceWorkspacePreparationError: When the nested dirty claim is stale.
            SourceWorkspaceError: For any other unreadable record.

        """
        try:
            return self._read_receipt(item_number, lane)
        except SourceWorkspaceError as exc:
            if exc.diagnostic is None or exc.diagnostic.field != "receipt.dirty_claim":
                raise
            cause = exc.__cause__ if isinstance(exc.__cause__, WorkspaceBindingError) else exc
            raise SourceWorkspacePreparationError(
                SourceWorkspacePreparationCause.DIRTY_CLAIM_STALE, "stale dirty claim record"
            ) from cause
        except WorkspaceBindingError as exc:
            raise SourceWorkspacePreparationError(
                SourceWorkspacePreparationCause.DIRTY_CLAIM_STALE, "stale dirty claim record"
            ) from exc

    def _read_receipt(self, item_number: int, lane: SourceLane) -> SourceWorkspaceReceipt | None:
        path = self._receipt_path(item_number, lane)
        if path.is_symlink():
            raise _deterministic_source_error(
                f"refusing symlinked source receipt: {path}",
                "receipt.file_type",
                "regular_file",
                "symlink",
            )
        if not path.exists():
            return None
        if not path.is_file():
            raise _deterministic_source_error(
                f"refusing invalid source receipt: {path}",
                "receipt.file_type",
                "regular_file",
                "non_regular",
            )
        try:
            data = _terminal_read_bytes(path)
        except SourceWorkspaceError:
            raise
        except OSError as exc:
            raise SourceWorkspaceError(f"cannot read source workspace receipt: {path}") from exc
        try:
            payload = _terminal_json_object(data)
        except (OSError, UnicodeError, ValueError) as exc:
            raise _deterministic_source_error(
                f"cannot read source workspace receipt: {path}",
                "receipt.content",
                "utf8_json_object",
                "invalid",
            ) from exc
        return SourceWorkspaceReceipt.from_dict(payload)

    def _require_receipt(self, item_number: int, lane: SourceLane) -> SourceWorkspaceReceipt:
        receipt = self._read_receipt(item_number, lane)
        if receipt is None:
            raise _deterministic_source_error(
                "source workspace receipt does not exist",
                "receipt",
                "present",
                "missing",
            )
        return receipt

    def _write_receipt(self, receipt: SourceWorkspaceReceipt) -> None:
        path = self._receipt_path(receipt.item_number, receipt.lane)
        content = json.dumps(receipt.to_dict(), sort_keys=True, indent=2) + "\n"
        if len(content.encode("utf-8")) > _SOURCE_EVIDENCE_MAX_BYTES:
            raise _deterministic_source_error(
                "source workspace receipt exceeds the evidence limit",
                "receipt.size",
                "within_limit",
                "exceeds_limit",
            )
        write_secure(path, content)
        self._fsync_state_dir()

    def _reject_foreign_owner(
        self,
        receipt: SourceWorkspaceReceipt | None,
        item_number: int,
        lane: SourceLane,
    ) -> None:
        if receipt is None:
            return
        expected_ownership_key = self.ownership_key(item_number, lane)
        if (
            receipt.ownership_key != expected_ownership_key
            or receipt.repository != self.repository
            or receipt.repository_identity != self.repository_identity
            or receipt.item_number != item_number
            or receipt.lane is not lane
        ):
            path = self.path_for(item_number, lane).resolve()
            receipt_path = self._receipt_path(item_number, lane).resolve()
            raise SourceWorkspaceError(
                f"source workspace is owned by another repository: {receipt.ownership_key}",
                recovery=self._recovery(
                    SourceWorkspaceRecoveryKind.FOREIGN_OWNER,
                    item_number=item_number,
                    path=path,
                    receipt_path=receipt_path,
                    manual_action=(
                        f"Use the repository run that owns {receipt.ownership_key}. Do not "
                        f"change {path} or {receipt_path} from this run."
                    ),
                ),
            )
