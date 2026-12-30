"""Git worktree management for parallel issue implementation.

Provides:
- Thread-safe worktree creation and cleanup
- Branch management
- Worktree state tracking

Layout note
-----------
Queue-pipeline source worktrees use the deterministic
``auto-{N}-impl`` and ``auto-{N}-review`` paths. Compatibility callers without
``source_lane`` retain the historical ``issue-{N}`` paths and review generations.
For a verified intake checkout, the default worker directory is
``state_root/build/.worktrees``, outside the checkout. Other repositories retain
``repo_root/build/.worktrees``. An invalid intake receipt stops path selection.

An interrupted run preserves its worktrees. Inspect the registered paths with
``git -C <repo> worktree list`` before recovery. Follow the automation runtime
recovery runbook for an old worker that is inside an intake checkout.

"""

import logging
import re
import secrets
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hephaestus.config.child_environments import read_approved_parent_env
from hephaestus.git.git_utils import (
    _detached_rebase_branch_ref,
    get_repo_root,
    is_clean_working_tree,
    issue_auto_impl_branch_name,
    run,
)
from hephaestus.git.runtime import (
    _format_git_failure_context,
    current_operation_shutdown,
    git_metadata_lock_path,
    operation_deadline,
    operation_file_lock,
    remaining_operation_timeout,
)
from hephaestus.git.worktree_receipt import (
    WorktreeCreationReceiptError as WorktreeCreationReceiptError,
    WorktreeReceiptDiagnostic,
    WorktreeReceiptDisposition,
)
from hephaestus.git.writer import ImplementationWriterHandoff
from hephaestus.utils.git import _is_full_commit_sha
from hephaestus.utils.helpers import run_subprocess
from hephaestus.utils.worktree_identity import source_worktree_name

logger = logging.getLogger(__name__)

_AUTOMATION_PROMPT_PREFIXES = (
    ".claude-pr-review-",
    ".claude-address-review-",
    ".claude-prompt-",
    ".claude-followup-",
)


def _timeout_kw(timeout: int | None) -> dict[str, Any]:
    """Return a ``run`` kwargs fragment only when a timeout was provided."""
    return {} if timeout is None else {"timeout": timeout}


def _log_worktree_list_failure(
    error: subprocess.TimeoutExpired | subprocess.CalledProcessError,
    command: list[str],
    cwd: Path | None,
) -> None:
    """Log one redacted worktree listing failure with full context."""
    # The formatter redacts secrets from every field.
    context = _format_git_failure_context(command, cwd, error)
    if isinstance(error, subprocess.TimeoutExpired):
        # codeql[py/clear-text-logging-sensitive-data]
        logger.error("Subprocess timed out; %s", context)
        return
    # codeql[py/clear-text-logging-sensitive-data]
    logger.error(
        "Subprocess failed with exit code %s; %s",
        error.returncode,
        context,
    )


def _normalize_trunk_githash(trunk_githash: str | None) -> str | None:
    """Return a usable explicitly supplied trunk commit-ish."""
    trunk = (trunk_githash or "").strip()
    if not trunk or trunk == "unknown":
        return None
    return trunk


def _looks_like_sha(ref: str) -> bool:
    """Return True when ``ref`` looks like a raw hex commit-ish."""
    return len(ref) >= 7 and all(ch in "0123456789abcdefABCDEF" for ch in ref)


def _is_direct_worktree_nonce(value: str) -> bool:
    """Return whether ``value`` is the coordinator's UUID4 hex token."""
    return len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


class WorktreeDirtyError(Exception):
    """Raised when a worktree cannot be removed because it contains uncommitted changes."""

    def __init__(self, issue_number: int | str, path: Path) -> None:
        """Initialize with the affected issue number and worktree path."""
        self.issue_number = issue_number
        self.path = path
        super().__init__(f"Worktree for issue #{issue_number} at {path} has uncommitted changes")


class RemoteGitRefreshError(RuntimeError):
    """Raised when the required remote base refresh does not complete."""


def _deterministic_receipt_error(
    message: str,
    *,
    recovery: dict[str, object] | None = None,
    field: str = "writer.receipt",
    expected: str = "valid",
    actual: str = "invalid",
) -> WorktreeCreationReceiptError:
    """Build a terminal receipt failure without exposing the original message."""
    return WorktreeCreationReceiptError(
        message,
        recovery=recovery,
        disposition=WorktreeReceiptDisposition.DETERMINISTIC,
        diagnostic=WorktreeReceiptDiagnostic(field, expected, actual),
    )


def _receipt_error_from_exception(
    message: str,
    exc: Exception,
    *,
    recovery: dict[str, object] | None = None,
) -> WorktreeCreationReceiptError:
    """Preserve typed source-receipt metadata across a mixed exception wrapper."""
    source_recovery = getattr(exc, "recovery", None)
    if recovery is None and isinstance(source_recovery, dict):
        recovery = source_recovery
    elif recovery is None and source_recovery is not None:
        to_dict = getattr(source_recovery, "to_dict", None)
        if callable(to_dict):
            recovery = to_dict()
    return WorktreeCreationReceiptError(
        message,
        recovery=recovery,
        disposition=getattr(exc, "disposition", WorktreeReceiptDisposition.OPERATIONAL),
        diagnostic=getattr(exc, "diagnostic", None),
    )


BRANCH_WORKTREE_OWNED = "branch_worktree_owned"
ADOPTED_HEAD_VALIDATION_FAILED = "adopted_head_validation_failed"
ADOPTED_HEAD_TRANSPORT_FAILED = "adopted_head_transport_failed"
ADOPTED_HEAD_FAILURES = frozenset({ADOPTED_HEAD_VALIDATION_FAILED, ADOPTED_HEAD_TRANSPORT_FAILED})


class BranchWorktreeOwnedError(RuntimeError):
    """A different issue already owns the requested writer branch."""

    def __init__(self, branch: str, owner_path: Path) -> None:
        """Initialize the error with the branch and owning worktree."""
        self.branch = branch
        self.owner_path = owner_path
        super().__init__(f"{branch!r} is already checked out at {owner_path}")


# Direct-scope predicates that prove deterministic stale local state. A retry
# cannot clear any of them, because the same branch, base SHA, and local Git
# state stay in place (#2905).
STALE_PREDICATE_IN_MEMORY_KEY = "in_memory_key"
STALE_PREDICATE_PATH = "path"
STALE_PREDICATE_BRANCH_HOLDER = "branch_holder"
STALE_PREDICATE_LOCAL_REF = "local_ref"
# The direct writer's checkout pin sits at the reservation base only before the
# implementation-start rebase. After the writer publishes a rebased head the
# main checkout no longer matches the advanced pin; a retry may still accept
# the pin while the managed writer lane proves it, otherwise the state is
# deterministically stale (#3672).
STALE_PREDICATE_CHECKOUT_PIN = "checkout_pin_mismatch"


class DirectScopeStaleStateError(RuntimeError):
    """A direct-scope allocation met deterministic stale local state.

    ``predicate`` names the failed check, so the pipeline can report a stable
    error kind and stop instead of spending its transient Git retry budget.
    """

    def __init__(self, predicate: str, branch: str, detail: str) -> None:
        """Initialize the error with its predicate, branch, and detail."""
        self.predicate = predicate
        self.branch = branch
        self.detail = detail
        super().__init__(f"direct scope refuses stale {detail}")


@dataclass(frozen=True, slots=True)
class ImplementationWriterAuthority:
    """Opaque, single-use authority for one process-created writer checkout."""

    token: str


@dataclass(frozen=True, slots=True)
class _ImplementationWriterAuthorityRecord:
    """Private process-local facts bound to an implementation writer authority."""

    issue_number: int
    branch: str
    path: Path
    revision: str
    predecessor_evidence: object | None = None


_IMPLEMENTATION_WRITER_AUTHORITIES: dict[str, _ImplementationWriterAuthorityRecord] = {}
_IMPLEMENTATION_WRITER_AUTHORITIES_LOCK = threading.Lock()


def _mint_implementation_writer_authority(
    *,
    issue_number: int,
    branch: str,
    path: Path,
    revision: str,
    predecessor_evidence: object | None = None,
) -> ImplementationWriterAuthority:
    """Mint one opaque process-local authority after a verified writer create."""
    if not _is_full_commit_sha(revision):
        raise _deterministic_receipt_error("implementation writer revision is invalid")
    authority = ImplementationWriterAuthority(secrets.token_urlsafe(32))
    record = _ImplementationWriterAuthorityRecord(
        issue_number=issue_number,
        branch=branch,
        path=path.resolve(),
        revision=revision,
        predecessor_evidence=predecessor_evidence,
    )
    with _IMPLEMENTATION_WRITER_AUTHORITIES_LOCK:
        for token, existing in tuple(_IMPLEMENTATION_WRITER_AUTHORITIES.items()):
            if existing.path == record.path:
                del _IMPLEMENTATION_WRITER_AUTHORITIES[token]
        _IMPLEMENTATION_WRITER_AUTHORITIES[authority.token] = record
    return authority


def consume_implementation_writer_authority(
    authority: object,
    *,
    issue_number: int,
    branch: str,
    path: Path,
    revision: str,
) -> object | None:
    """Validate and consume a writer authority exactly once."""
    if not isinstance(authority, ImplementationWriterAuthority):
        raise _deterministic_receipt_error("implementation writer authority is missing")
    with _IMPLEMENTATION_WRITER_AUTHORITIES_LOCK:
        record = _IMPLEMENTATION_WRITER_AUTHORITIES.get(authority.token)
        if (
            record is None
            or record.issue_number != issue_number
            or record.branch != branch
            or record.path != path.resolve()
            or record.revision != revision
        ):
            raise _deterministic_receipt_error(
                "implementation writer authority is invalid or stale"
            )
        del _IMPLEMENTATION_WRITER_AUTHORITIES[authority.token]
    return record.predecessor_evidence


class WorktreeManager:
    """Thread-safe manager for git worktrees.

    Allows parallel issue implementation in isolated worktrees.
    """

    def __init__(
        self,
        base_dir: Path | None = None,
        base_branch: str | None = None,
        repo_root: Path | None = None,
        trunk_githash: str | None = None,
        remote_git_env: Mapping[str, str] | None = None,
        remote_git_config: tuple[str, ...] = (),
    ) -> None:
        """Initialize worktree manager.

        Args:
            base_dir: Worker directory. The default uses the verified intake state
                directory, or the repository directory for other checkouts.
            base_branch: Base branch for worktrees (default: auto-detect from origin/HEAD
                lazily on first use)
            repo_root: Repository checkout to operate in (default: ambient CWD's
                checkout via ``get_repo_root()``). Pass explicitly whenever the
                caller may be handling a repo other than its own CWD (e.g. a
                multi-repo pipeline worker) — every git subprocess this class
                shells out to (``worktree add``, ``fetch``, ``prune``, ...) runs
                with this as ``cwd``.

        """
        self.repo_root = repo_root if repo_root is not None else get_repo_root()
        if base_dir is None:
            base_dir = self.default_base_dir(self.repo_root)
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)

        # Base-branch detection is deferred to first use so that constructing
        # a WorktreeManager in test fixtures or environments without origin/*
        # refs does not raise. The automation loop may pass a session-stable
        # trunk fallback, but issue-major workers may still request a
        # fresh remote base via refresh_base=True before cutting a new branch.
        # An explicit constructor base remains pinned and is never moved.
        loop_trunk = _normalize_trunk_githash(trunk_githash)
        self._base_branch_override = base_branch or loop_trunk
        self._base_branch_override_source = (
            "explicit" if base_branch is not None else "loop_trunk" if loop_trunk else None
        )
        self._base_branch_resolved: str | None = None
        self._remote_git_env = dict(remote_git_env) if remote_git_env is not None else None
        self._remote_git_config = remote_git_config
        # Git 2.36 (2022) added ``worktree list --porcelain -z``. Hosts with an
        # older Git reject ``-z``; probe once per manager and reuse the answer.
        self._worktree_list_z_supported: bool | None = None
        self._pending_implementation_adoptions: dict[
            Path, _ImplementationWriterAuthorityRecord
        ] = {}
        self._implementation_writer_authorities: dict[Path, ImplementationWriterAuthority] = {}
        self.worktrees: dict[int | str, Path] = {}
        self._fresh_branch_creations: set[tuple[Path, str]] = set()
        self.preserved: list[tuple[int | str, Path]] = []
        self.lock = threading.Lock()

        logger.debug("Initialized WorktreeManager at %s", self.base_dir)

    @staticmethod
    def default_base_dir(repo_root: Path, *, repository: str | None = None) -> Path:
        """Keep receipt-bound intake workers outside the intake checkout."""
        from hephaestus.git.repo_intake import intake_worker_base

        root = repo_root.resolve()
        if (root / ".git").exists():
            common_dir = WorktreeManager.git_metadata_lock_path(root).parent.resolve(strict=True)
            selected = intake_worker_base(root, common_dir, repository=repository)
            if selected is not None:
                return selected
        return repo_root / "build" / ".worktrees"

    @staticmethod
    def git_metadata_lock_path(repo_root: Path) -> Path:
        """Return the shared Git metadata lock path."""
        return git_metadata_lock_path(repo_root)

    def _git_metadata_lock_path(self) -> Path:
        """Return the cross-process lock guarding shared git worktree metadata."""
        return self.git_metadata_lock_path(self.repo_root)

    @classmethod
    def source_lane_lock_path(cls, repo_root: Path, issue_number: int, lane: str) -> Path:
        """Return the shared lock path for one deterministic source lane."""
        common_dir = cls.git_metadata_lock_path(repo_root).parent
        return common_dir / "hephaestus-source-workspaces" / f"{issue_number}-{lane}.lock"

    @property
    def base_branch(self) -> str:
        """The base branch, auto-detected on first access."""
        return self._resolve_base_branch()

    def _mint_writer_authority(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        timeout: int | None,
        predecessor_evidence: object | None = None,
    ) -> ImplementationWriterAuthority:
        """Mint authority only after Git proves the attached writer identity."""
        branch = run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        revision = run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        if branch != branch_name or not _is_full_commit_sha(revision):
            raise _deterministic_receipt_error("implementation writer identity is invalid")
        authority = _mint_implementation_writer_authority(
            issue_number=issue_number,
            branch=branch_name,
            path=worktree_path,
            revision=revision,
            predecessor_evidence=predecessor_evidence,
        )
        self._implementation_writer_authorities[worktree_path.resolve()] = authority
        return authority

    def _issue_number_from_branch(self, branch: str) -> int | None:
        """Return the issue number a writer branch names, or None.

        Writer branches are ``<issue>-auto``, ``<issue>-auto-impl``, or, for a
        direct writer, ``<issue>-auto-impl-direct-<hash>``. These mirror the
        names ``_is_issue_automation_branch`` and ``_is_direct_writer_branch``
        already treat as automation-owned.
        """
        match = re.fullmatch(r"(\d+)-auto(?:-impl(?:-direct-[0-9a-f]{32})?)?", branch)
        return int(match.group(1)) if match else None

    def mint_implementation_writer_authority_for_existing(
        self, worktree_path: Path
    ) -> ImplementationWriterAuthority:
        """Mint writer authority for a worktree that already exists on disk.

        Git proves the writer identity, so a cached mint is only an optimisation.
        The branch names the issue (``auto-<issue>-impl``), and the branch check
        in ``_mint_writer_authority`` keeps the mint tied to the attached worktree.
        """
        path = worktree_path.resolve()
        try:
            branch = run(
                ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                cwd=path,
                capture_output=True,
            ).stdout.strip()
        except (subprocess.CalledProcessError, OSError) as exc:
            # A path that Git cannot read proves no writer identity.
            raise WorktreeCreationReceiptError(
                f"implementation writer path {path} is not an attached checkout"
            ) from exc
        issue_number = self._issue_number_from_branch(branch)
        if issue_number is None:
            raise _deterministic_receipt_error(
                f"implementation writer branch {branch!r} does not name an issue"
            )
        return self._mint_writer_authority(
            issue_number=issue_number,
            branch_name=branch,
            worktree_path=path,
            timeout=None,
        )

    def implementation_writer_authority(self, worktree_path: Path) -> ImplementationWriterAuthority:
        """Return the fresh authority minted for a controlled writer path.

        The minted authority is a cache. A process restart empties it, and the
        cached token can also expire. Neither means the writer is untrustworthy:
        Git still proves the identity. So a cache miss re-mints from the
        worktree instead of failing the item (#3606 follow-up).

        A cache miss is worth reporting, because it can also mean a caller lost
        track of a writer it still holds. The warning keeps that visible without
        blocking development.
        """
        path = worktree_path.resolve()
        authority = self._implementation_writer_authorities.get(path)
        if authority is not None:
            with _IMPLEMENTATION_WRITER_AUTHORITIES_LOCK:
                if authority.token in _IMPLEMENTATION_WRITER_AUTHORITIES:
                    return authority
            self._implementation_writer_authorities.pop(path, None)
            logger.warning(
                "implementation writer authority expired for %s; re-minting from Git",
                path,
            )
        else:
            logger.warning(
                "implementation writer authority is not cached for %s; minting from Git",
                path,
            )
        return self.mint_implementation_writer_authority_for_existing(path)

    def mint_adopted_implementation_writer_authority(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        expected_head: str,
        timeout: int | None,
        implementation_writer_handoff: ImplementationWriterHandoff | None = None,
    ) -> ImplementationWriterAuthority:
        """Mint authority after a pending authenticated PR adoption stays exact."""
        path = worktree_path.resolve()
        pending = self._pending_implementation_adoptions.get(path)
        if pending is None or (
            pending.issue_number != issue_number
            or pending.branch != branch_name
            or pending.path != path
            or pending.revision != expected_head
        ):
            raise _deterministic_receipt_error(
                "implementation writer adoption is not authenticated"
            )
        authority = self._mint_writer_authority(
            issue_number=issue_number,
            branch_name=branch_name,
            worktree_path=path,
            timeout=timeout,
            predecessor_evidence=pending.predecessor_evidence if pending is not None else None,
        )
        with _IMPLEMENTATION_WRITER_AUTHORITIES_LOCK:
            record = _IMPLEMENTATION_WRITER_AUTHORITIES.get(authority.token)
        if record is None or (
            record.issue_number != issue_number
            or record.branch != branch_name
            or record.path != path
            or record.revision != expected_head
            or record.predecessor_evidence is not pending.predecessor_evidence
        ):
            with _IMPLEMENTATION_WRITER_AUTHORITIES_LOCK:
                _IMPLEMENTATION_WRITER_AUTHORITIES.pop(authority.token, None)
            self._implementation_writer_authorities.pop(path, None)
            self._pending_implementation_adoptions.pop(path, None)
            raise _deterministic_receipt_error("implementation writer adoption head changed")
        if pending.predecessor_evidence is not None:
            if not isinstance(implementation_writer_handoff, ImplementationWriterHandoff):
                raise _deterministic_receipt_error("implementation writer handoff is missing")
            try:
                implementation_writer_handoff._mark_transition_phase("authority_minted")
            except WorktreeCreationReceiptError:
                raise
            except RuntimeError as exc:
                raise _receipt_error_from_exception(str(exc), exc) from exc
        del self._pending_implementation_adoptions[path]
        return authority

    def _resolve_base_branch(self, *, timeout: int | None = None) -> str:
        """Return the base branch, using ``timeout`` for lazy git detection."""
        if self._base_branch_resolved is not None:
            return self._base_branch_resolved
        if self._base_branch_override is not None:
            self._base_branch_resolved = self._base_branch_override
            return self._base_branch_resolved
        self._base_branch_resolved = self._detect_base_branch(timeout=timeout)
        return self._base_branch_resolved

    def refresh_base_branch(self, *, timeout: int | None = None) -> str:
        """Re-fetch ``origin`` and re-resolve the auto-detected base branch.

        Issue-major loop (#1560): each issue's worktree should branch off the
        FRESHLY-merged trunk, not a snapshot pinned once per loop. Calling this
        before creating a worktree fetches the latest ``origin`` and clears the
        cached ``_base_branch_resolved`` so the next ``base_branch`` access
        re-detects ``origin/HEAD``.

        A no-op only when the base is explicitly pinned with ``base_branch=``.
        The explicitly supplied trunk hash is a loop-start fallback, not an issue-major
        freshness pin, so refresh_base=True deliberately drops it and re-detects
        the current remote base. Returns the effective base branch.
        """
        if self._base_branch_override_source == "explicit":
            return self.base_branch
        if self._base_branch_override_source == "loop_trunk":
            self._base_branch_override = None
            self._base_branch_override_source = None
        with operation_file_lock(self._git_metadata_lock_path()):
            try:
                run(
                    ["git", *self._remote_git_config, "fetch", "origin"],
                    cwd=self.repo_root,
                    capture_output=True,
                    env=self._remote_git_env,
                    **_timeout_kw(timeout),
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RemoteGitRefreshError("remote base refresh failed") from exc
            self._base_branch_resolved = None  # force re-detect on next access
            return self._resolve_base_branch(timeout=timeout)

    def _detect_base_branch(self, *, timeout: int | None = None) -> str:
        try:
            result = run(
                ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "--short"],
                cwd=self.repo_root,
                capture_output=True,
                log_errors=False,
                **_timeout_kw(timeout),
            )
            detected = result.stdout.strip()
            logger.debug("Auto-detected base branch: %s", detected)
            return detected
        except Exception:
            for candidate in ("origin/main", "origin/master"):
                try:
                    run(
                        ["git", "rev-parse", "--verify", candidate],
                        cwd=self.repo_root,
                        capture_output=True,
                        **_timeout_kw(timeout),
                    )
                    logger.warning("Could not auto-detect base branch, found %s", candidate)
                    return candidate
                except Exception:
                    continue
            raise RuntimeError(
                "Could not auto-detect the remote base branch. "
                "Neither 'origin/main' nor 'origin/master' exists. "
                "Run 'git remote set-head origin --auto' or pass "
                "base_branch= explicitly to WorktreeManager()."
            ) from None

    def create_worktree(  # noqa: C901 - compatibility and deterministic lanes share validation
        self,
        issue_number: int,
        branch_name: str | None = None,
        *,
        refresh_base: bool = False,
        base_sha: str | None = None,
        remote_branch_reserved: bool = False,
        isolated: bool = False,
        isolated_generation: int = 0,
        direct_worktree_nonce: str | None = None,
        source_lane: str | None = None,
        implementation_adoption_head: str | None = None,
        implementation_writer_handoff: object = None,
        reuse_dirty_lane: bool = False,
        preserve_started_lane: bool = False,
        timeout: int | None = None,
    ) -> Path:
        """Create a new worktree for an issue.

        Args:
            issue_number: Issue number
            branch_name: Branch name (default: {issue_number}-auto)
            refresh_base: When True, re-fetch origin and re-resolve the
                auto-detected base branch first, so the new branch is cut from
                the freshly-merged trunk. Used by the issue-major loop (#1560)
                so each issue branches off the latest trunk; no-op when the base
                is explicitly pinned. Default False preserves prior behavior for
                all other callers (review, address-review, ci-driver).
            base_sha: Exact synchronized base commit for a direct CLI scope.
                It rejects all worktree/branch reuse and is incompatible with
                ``refresh_base`` so a source cursor cannot silently move from
                its bootstrap snapshot to a newer remote head.
            remote_branch_reserved: Require the caller to have atomically
                reserved the direct-scope branch on ``origin`` at ``base_sha``.
            isolated: When True, create an in-root detached checkout instead of
                reusing another worktree that holds ``branch_name``. PR review
                uses this so a preserved writer checkout is never
                reset or exposed to an agent.
            isolated_generation: Recovery generation for an isolated checkout.
                A nonzero value creates a distinct path so a changed PR head
                is reviewed from a fresh checkout without replacing the
                preserved failed checkout.
            direct_worktree_nonce: Trusted per-run UUID4 hex token for a
                direct issue writer.  It creates a new direct path while
                preserving an interrupted predecessor's checkout.
            source_lane: Opt in to the deterministic ``impl`` or ``review``
                source-reading lane. Legacy callers omit this during migration.
            implementation_adoption_head: Authenticated, exact PR head used
                only to adopt an existing implementation writer branch.
            reuse_dirty_lane: When True, an implementation lane that already
                holds the agent's uncommitted work at the adopted head keeps
                that worktree. The agent continues in that lane.
            preserve_started_lane: Keep a started implementation lane at its
                exact head. Do not delete or fast-forward its branch because
                the base advanced. Ownership and handoff checks still apply.
                Use only with the non-isolated implementation source lane and
                without adoption or a direct-scope base pin. A base refresh is
                compatible because it does not move the lane branch.
            timeout: Optional timeout in seconds for each git command.

        Returns:
            Path to worktree directory

        Raises:
            RuntimeError: If worktree creation fails

        """
        if branch_name is None:
            branch_name = f"{issue_number}-auto"
        self._validate_create_worktree_request(
            issue_number=issue_number,
            branch_name=branch_name,
            refresh_base=refresh_base,
            base_sha=base_sha,
            remote_branch_reserved=remote_branch_reserved,
            isolated=isolated,
            isolated_generation=isolated_generation,
            direct_worktree_nonce=direct_worktree_nonce,
            source_lane=source_lane,
            implementation_adoption_head=implementation_adoption_head,
            preserve_started_lane=preserve_started_lane,
        )
        with self.lock:
            if source_lane not in {None, "impl", "review"}:
                raise RuntimeError("source lane must be 'impl' or 'review'")
            if source_lane == "impl" and isolated:
                raise RuntimeError("implementation source lane cannot be isolated")
            if source_lane == "impl":
                try:
                    if not isinstance(implementation_writer_handoff, ImplementationWriterHandoff):
                        raise _deterministic_receipt_error(
                            "implementation writer handoff is missing",
                            field="writer.handoff",
                            expected="present",
                            actual="missing",
                        )
                    implementation_writer_handoff._validate(
                        self.repo_root,
                        issue_number,
                        self.source_lane_lock_path(self.repo_root, issue_number, "impl"),
                    )
                except WorktreeCreationReceiptError:
                    raise
                except RuntimeError as exc:
                    raise _receipt_error_from_exception(str(exc), exc) from exc
            elif implementation_writer_handoff is not None:
                raise _deterministic_receipt_error(
                    "implementation writer handoff requires the implementation source lane"
                )
            adopting_implementation_writer = implementation_adoption_head is not None
            if adopting_implementation_writer and (
                source_lane != "impl"
                or base_sha is not None
                or refresh_base
                or not isinstance(implementation_adoption_head, str)
                or not _is_full_commit_sha(implementation_adoption_head)
                or not self._remote_git_config
                or self._remote_git_env is None
            ):
                raise _deterministic_receipt_error(
                    "implementation writer adoption requires an authenticated exact head"
                )
            if source_lane == "review" and not isolated:
                raise RuntimeError("review source lane must be isolated")
            isolated_key = (
                source_worktree_name(issue_number, "review")
                if source_lane == "review"
                else f"review-pr-{issue_number}"
            )
            if isolated_generation and source_lane != "review":
                isolated_key = f"{isolated_key}-{isolated_generation}"
            direct_key = (
                source_worktree_name(issue_number, "impl")
                if source_lane == "impl"
                else f"{issue_number}-direct-{direct_worktree_nonce}"
                if direct_worktree_nonce is not None
                else issue_number
            )
            worktree_key: int | str = isolated_key if isolated else direct_key
            worktree_path = self.base_dir / (
                isolated_key
                if isolated
                else str(direct_key)
                if source_lane == "impl"
                else f"issue-{direct_key}"
            )
            if base_sha is not None and (
                refresh_base
                or isolated
                or not remote_branch_reserved
                or not _is_full_commit_sha(base_sha)
            ):
                raise RuntimeError("direct scope base pin invalid")
            if base_sha is None and remote_branch_reserved:
                raise RuntimeError("direct scope reservation requires a base pin")
            if base_sha is None and refresh_base:
                # Refresh acquires the same metadata lock; complete it before
                # entering the lock that serializes holder detection and add.
                self.refresh_base_branch(timeout=timeout)
            if isolated:
                if source_lane == "review":
                    return self._create_deterministic_review_worktree(
                        issue_number,
                        branch_name,
                        refresh_base=refresh_base,
                        timeout=timeout,
                    )
                return self._create_isolated_worktree(
                    issue_number,
                    branch_name,
                    isolated_generation=isolated_generation,
                    refresh_base=refresh_base,
                    timeout=timeout,
                )
            try:
                # The worker owns the source-lane lock for the complete
                # handoff. Do not acquire it here: nested flock calls can
                # release the worker's lock when this scope exits.
                with operation_file_lock(self._git_metadata_lock_path()):
                    direct_predecessor = False
                    direct_target_ref_revision: str | None = None
                    if source_lane == "impl" and not adopting_implementation_writer:
                        direct_predecessor = self._assert_implementation_writer_is_controlled(
                            issue_number=issue_number,
                            branch_name=branch_name,
                            worktree_path=worktree_path,
                            reserved_remote_branch_sha=(
                                base_sha if remote_branch_reserved else None
                            ),
                            implementation_writer_handoff=implementation_writer_handoff,
                            timeout=timeout,
                            preserve_started_lane=preserve_started_lane,
                        )
                    if (
                        base_sha is None
                        and not adopting_implementation_writer
                        and (
                            existing := self._reuse_or_clear_normal_worktree(
                                issue_number=issue_number,
                                worktree_key=worktree_key,
                                worktree_path=worktree_path,
                                branch_name=branch_name,
                                refresh_base=refresh_base,
                                require_exact_registered_branch=direct_worktree_nonce is not None,
                                timeout=timeout,
                            )
                        )
                    ):
                        return existing
                    if source_lane == "impl" and base_sha is not None and worktree_path.exists():
                        try:
                            predecessor_is_clean = is_clean_working_tree(
                                worktree_path, timeout=timeout
                            )
                        except Exception as exc:
                            raise WorktreeCreationReceiptError(
                                "implementation writer predecessor cannot be inspected",
                                recovery=self._implementation_writer_recovery(
                                    issue_number=issue_number,
                                    worktree_path=worktree_path,
                                ),
                            ) from exc
                        if not predecessor_is_clean:
                            raise _deterministic_receipt_error(
                                "implementation writer predecessor changed after authorization",
                                recovery=self._implementation_writer_recovery(
                                    issue_number=issue_number,
                                    worktree_path=worktree_path,
                                ),
                            )
                        # An adopted transition stays on the target branch and
                        # keeps the lane worktree. There is no predecessor
                        # transition to record, so the authority record carries
                        # no predecessor evidence.
                        predecessor_evidence = None
                        reuse_direct_predecessor = False
                        if direct_predecessor:
                            if not isinstance(
                                implementation_writer_handoff, ImplementationWriterHandoff
                            ):  # pragma: no cover - checked before this lock scope
                                raise _deterministic_receipt_error(
                                    "implementation writer handoff is missing"
                                )
                            try:
                                predecessor_revision = run(
                                    ["git", "rev-parse", "HEAD"],
                                    cwd=worktree_path,
                                    capture_output=True,
                                    **_timeout_kw(timeout),
                                ).stdout.strip()
                                predecessor_branch = self._implementation_writer_branch(
                                    worktree_path, timeout=timeout
                                )
                                direct_target_ref_revision = self._local_branch_revision(
                                    branch_name,
                                    timeout=timeout,
                                )
                                self._assert_writer_transition_holder_state(
                                    worktree_path=worktree_path,
                                    predecessor_detached=predecessor_branch is None,
                                    predecessor_branch=(
                                        predecessor_branch.removeprefix("refs/heads/")
                                        if predecessor_branch is not None
                                        else None
                                    ),
                                    successor_branch=branch_name,
                                    timeout=timeout,
                                )
                                predecessor_evidence = (
                                    implementation_writer_handoff._consume_direct_transition(
                                        path=worktree_path,
                                        predecessor_revision=predecessor_revision,
                                        predecessor_branch=predecessor_branch,
                                        branch=branch_name,
                                        base_sha=base_sha,
                                        target_ref_revision=direct_target_ref_revision,
                                    )
                                )
                                predecessor_is_clean = is_clean_working_tree(
                                    worktree_path, timeout=timeout
                                )
                                current_revision = run(
                                    ["git", "rev-parse", "HEAD"],
                                    cwd=worktree_path,
                                    capture_output=True,
                                    **_timeout_kw(timeout),
                                ).stdout.strip()
                                current_branch = self._implementation_writer_branch(
                                    worktree_path, timeout=timeout
                                )
                            except WorktreeCreationReceiptError as exc:
                                if exc.recovery is None:
                                    exc.recovery = self._implementation_writer_recovery(
                                        issue_number=issue_number,
                                        worktree_path=worktree_path,
                                    )
                                raise
                            except Exception as exc:
                                raise _receipt_error_from_exception(
                                    "implementation writer predecessor changed after authorization",
                                    exc,
                                    recovery=self._implementation_writer_recovery(
                                        issue_number=issue_number,
                                        worktree_path=worktree_path,
                                    ),
                                ) from exc
                            if (
                                not predecessor_is_clean
                                or current_revision != predecessor_revision
                                or current_branch != predecessor_branch
                            ):
                                raise _deterministic_receipt_error(
                                    "implementation writer predecessor changed after authorization",
                                    recovery=self._implementation_writer_recovery(
                                        issue_number=issue_number,
                                        worktree_path=worktree_path,
                                    ),
                                )
                            reuse_direct_predecessor = (
                                current_revision == base_sha
                                and current_branch == f"refs/heads/{branch_name}"
                            )
                        if direct_predecessor and not reuse_direct_predecessor:
                            self._remove_direct_writer_conservatively(
                                issue_number=issue_number,
                                worktree_path=worktree_path,
                                expected_revision=predecessor_revision,
                                expected_branch=predecessor_branch,
                                timeout=timeout,
                            )
                        elif not direct_predecessor:
                            self._remove_worktree_path_forcefully(worktree_path, timeout=timeout)
                        if direct_predecessor:
                            if not isinstance(
                                implementation_writer_handoff, ImplementationWriterHandoff
                            ):
                                raise _deterministic_receipt_error(
                                    "implementation writer handoff is missing"
                                )
                            implementation_writer_handoff._mark_transition_phase(
                                "successor_creating"
                            )
                    else:
                        predecessor_evidence = None
                        reuse_direct_predecessor = False
                    if (
                        source_lane == "impl"
                        and base_sha is not None
                        and direct_target_ref_revision is None
                        and branch_name == issue_auto_impl_branch_name(issue_number)
                    ):
                        stable_revision = self._local_branch_revision(branch_name, timeout=timeout)
                        if stable_revision == base_sha:
                            direct_target_ref_revision = stable_revision
                    if not reuse_direct_predecessor:
                        self._validate_direct_scope_worktree_request(
                            base_sha=base_sha,
                            remote_branch_reserved=remote_branch_reserved,
                            refresh_base=refresh_base,
                            isolated=False,
                            worktree_key=worktree_key,
                            worktree_path=worktree_path,
                            branch_name=branch_name,
                            allowed_local_branch_revision=direct_target_ref_revision,
                            timeout=timeout,
                        )
                    try:
                        if adopting_implementation_writer:
                            self._add_authenticated_adopted_implementation_writer(
                                issue_number=issue_number,
                                branch_name=branch_name,
                                worktree_path=worktree_path,
                                expected_head=implementation_adoption_head or "",
                                timeout=timeout,
                                implementation_writer_handoff=implementation_writer_handoff,
                                reuse_dirty_lane=reuse_dirty_lane,
                            )
                        else:
                            started_lane_kwargs = (
                                {"preserve_started_lane": True} if preserve_started_lane else {}
                            )

                            if not reuse_direct_predecessor:
                                if direct_target_ref_revision is None:
                                    self._add_worktree_for_branch(
                                        worktree_path,
                                        branch_name,
                                        base_sha=base_sha,
                                        timeout=timeout,
                                        **started_lane_kwargs,
                                    )
                                else:
                                    self._add_worktree_for_branch(
                                        worktree_path,
                                        branch_name,
                                        base_sha=base_sha,
                                        replace_existing_base_branch=True,
                                        timeout=timeout,
                                        **started_lane_kwargs,
                                    )

                            if source_lane == "impl":
                                if direct_predecessor:
                                    if not isinstance(
                                        implementation_writer_handoff,
                                        ImplementationWriterHandoff,
                                    ):
                                        raise _deterministic_receipt_error(
                                            "implementation writer handoff is missing"
                                        )
                                    implementation_writer_handoff._mark_transition_phase(
                                        "successor_created"
                                    )
                                self._mint_writer_authority(
                                    issue_number=issue_number,
                                    branch_name=branch_name,
                                    worktree_path=worktree_path,
                                    timeout=timeout,
                                    predecessor_evidence=predecessor_evidence,
                                )
                                if direct_predecessor:
                                    if not isinstance(
                                        implementation_writer_handoff,
                                        ImplementationWriterHandoff,
                                    ):
                                        raise _deterministic_receipt_error(
                                            "implementation writer handoff is missing"
                                        )
                                    implementation_writer_handoff._mark_transition_phase(
                                        "authority_minted"
                                    )
                    except Exception:
                        self.worktrees.pop(worktree_key, None)
                        if base_sha is None and source_lane != "impl":
                            self._remove_worktree_path_forcefully(worktree_path, timeout=timeout)
                        elif base_sha is not None and source_lane != "impl":
                            self._release_failed_direct_scope_local_branch(
                                branch_name,
                                base_sha,
                                timeout=timeout,
                            )
                        raise
                self.worktrees[worktree_key] = worktree_path
                logger.info("Created worktree for issue #%s at %s", issue_number, worktree_path)
                return worktree_path

            except (
                BranchWorktreeOwnedError,
                DirectScopeStaleStateError,
                InterruptedError,
                RemoteGitRefreshError,
                WorktreeCreationReceiptError,
                subprocess.TimeoutExpired,
            ):
                raise
            except Exception as e:
                if getattr(
                    e, "disposition", None
                ) is WorktreeReceiptDisposition.DETERMINISTIC and isinstance(
                    getattr(e, "diagnostic", None), WorktreeReceiptDiagnostic
                ):
                    raise _receipt_error_from_exception(str(e), e) from e
                raise RuntimeError(f"Failed to create worktree: {e}") from e

    def _create_deterministic_review_worktree(
        self,
        issue_number: int,
        branch_name: str,
        *,
        refresh_base: bool,
        timeout: int | None,
    ) -> Path:
        """Create or cleanly rebind the single detached review lane."""
        if refresh_base:
            self.refresh_base_branch(timeout=timeout)
        key = source_worktree_name(issue_number, "review")
        path = self.base_dir / key
        try:
            with operation_file_lock(self._git_metadata_lock_path()):
                if path.exists():
                    if not is_clean_working_tree(path):
                        raise RuntimeError(f"deterministic review worktree is dirty: {path}")
                    self._remove_worktree_path_forcefully(path, timeout=timeout)
                self._add_isolated_worktree_for_branch(
                    path,
                    self._review_start_ref(branch_name, timeout=timeout),
                    timeout=timeout,
                    eventual_ref=True,
                )
            self.worktrees[key] = path
            return path
        except (InterruptedError, subprocess.TimeoutExpired):
            raise
        except Exception as exc:
            raise RuntimeError(f"Failed to create worktree: {exc}") from exc

    @staticmethod
    def _validate_create_worktree_request(
        *,
        issue_number: int,
        branch_name: str,
        refresh_base: bool,
        base_sha: str | None,
        remote_branch_reserved: bool,
        isolated: bool,
        isolated_generation: int,
        direct_worktree_nonce: str | None,
        source_lane: str | None,
        implementation_adoption_head: str | None,
        preserve_started_lane: bool = False,
    ) -> None:
        """Validate non-I/O worktree request invariants before acquiring locks."""
        if (
            isinstance(isolated_generation, bool)
            or not isinstance(isolated_generation, int)
            or isolated_generation < 0
        ):
            raise RuntimeError("isolated worktree generation is invalid")
        if isolated_generation and not isolated:
            raise RuntimeError("isolated worktree generation requires isolation")
        if direct_worktree_nonce is not None and (
            isolated
            or not _is_direct_worktree_nonce(direct_worktree_nonce)
            or branch_name != f"{issue_number}-auto-impl-direct-{direct_worktree_nonce}"
        ):
            raise RuntimeError("direct scope worktree nonce is invalid")
        if preserve_started_lane and (
            base_sha is not None
            or isolated
            or source_lane != "impl"
            or implementation_adoption_head is not None
        ):
            raise RuntimeError(
                "preserve_started_lane requires a non-isolated implementation lane "
                "without adoption or a direct scope base pin"
            )
        if base_sha is not None and (
            refresh_base
            or isolated
            or not remote_branch_reserved
            or not _is_full_commit_sha(base_sha)
        ):
            raise RuntimeError("direct scope base pin invalid")
        if base_sha is None and remote_branch_reserved:
            raise RuntimeError("direct scope reservation requires a base pin")

    def _create_isolated_worktree(
        self,
        issue_number: int,
        branch_name: str,
        *,
        isolated_generation: int,
        refresh_base: bool,
        timeout: int | None,
    ) -> Path:
        """Create a collision-free direct-review checkout without cleanup on failure."""
        # An isolated checkout is a recovery artifact as soon as an address
        # agent has written to it. Pick the first free path while holding the
        # cross-process Git lock, rather than trusting one loop's in-memory
        # generation hint. This supports cold-start re-review safely.
        if refresh_base:
            self.refresh_base_branch(timeout=timeout)
        try:
            with operation_file_lock(self._git_metadata_lock_path()):
                worktree_key, worktree_path = self._next_isolated_worktree_slot(
                    issue_number, isolated_generation, timeout=timeout
                )
                self._add_isolated_worktree_for_branch(
                    worktree_path,
                    branch_name,
                    timeout=timeout,
                    eventual_ref=True,
                )
            self.worktrees[worktree_key] = worktree_path
            logger.info(
                "Created isolated review worktree for issue #%s at %s",
                issue_number,
                worktree_path,
            )
            return worktree_path
        except (InterruptedError, subprocess.TimeoutExpired):
            raise
        except Exception as e:
            # Do not remove this path on failure. Another coordinator may have
            # created it while we waited for the metadata lock, or an
            # interrupted Git command may have left the only recoverable
            # address commit there.
            raise RuntimeError(f"Failed to create worktree: {e}") from e

    def _next_isolated_worktree_slot(
        self,
        issue_number: int,
        requested_generation: int,
        *,
        timeout: int | None,
    ) -> tuple[str, Path]:
        """Return an unused detached-review path at or after the requested generation.

        This runs under :meth:`_git_metadata_lock_path`, so two coordinators
        cannot select and create the same recovery worktree concurrently.
        Existing paths are never reused: they may contain an unpublished
        address commit even when ``git status`` reports a clean tree.
        """
        registered_paths = self._registered_worktree_paths(timeout=timeout)
        generation = requested_generation
        while True:
            key = f"review-pr-{issue_number}"
            if generation:
                key = f"{key}-{generation}"
            path = self.base_dir / key
            occupied = key in self.worktrees or path.exists() or path.resolve() in registered_paths
            if not occupied:
                return key, path
            generation += 1

    def _registered_worktree_paths(self, *, timeout: int | None) -> set[Path]:
        """Return Git-registered worktree paths, failing closed on a listing error."""
        return {
            Path(path).resolve()
            for worktree in self.list_worktrees(raise_on_error=True, timeout=timeout)
            if isinstance(path := worktree.get("path"), str) and path
        }

    def _reuse_or_clear_normal_worktree(
        self,
        *,
        issue_number: int,
        worktree_key: int | str,
        worktree_path: Path,
        branch_name: str,
        refresh_base: bool,
        require_exact_registered_branch: bool,
        timeout: int | None,
    ) -> Path | None:
        """Reuse normal worktrees or clear a known-clean path before creation."""
        if worktree_key in self.worktrees:
            logger.warning("Worktree for issue #%s already exists", issue_number)
            return self.worktrees[worktree_key]
        existing = self._worktree_holding_branch(branch_name, timeout=timeout)
        if existing is not None:
            if existing.resolve() == worktree_path.resolve():
                self.worktrees[worktree_key] = existing
                return existing
            raise BranchWorktreeOwnedError(branch_name, existing)
        registered = (
            self._registered_worktree_at_path(worktree_path, timeout=timeout)
            if require_exact_registered_branch
            else None
        )
        if registered is not None and registered.get("branch") != f"refs/heads/{branch_name}":
            # The issue/nonce-derived path is only an identity when Git also
            # proves that the path has the requested branch checked out.  A
            # different registered branch here must never be reused when
            # dirty or force-removed when clean.
            raise BranchWorktreeOwnedError(branch_name, worktree_path)
        if self._reuse_existing_dirty_worktree(
            issue_number,
            worktree_key,
            worktree_path,
            timeout=timeout,
        ):
            return worktree_path
        if worktree_path.exists():
            logger.warning("Removing existing worktree directory: %s", worktree_path)
            self._remove_worktree_path_forcefully(worktree_path, timeout=timeout)
        return None

    def _validate_registered_implementation_writer(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        reserved_remote_branch_sha: str,
        implementation_writer_handoff: ImplementationWriterHandoff,
        timeout: int | None,
    ) -> None:
        """Validate one registered predecessor against its armed transition."""
        try:
            predecessor_revision = run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
            predecessor_branch = self._implementation_writer_branch(worktree_path, timeout=timeout)
            predecessor_is_clean = is_clean_working_tree(worktree_path, timeout=timeout)
            if not predecessor_is_clean:
                raise _deterministic_receipt_error("implementation writer predecessor is not clean")
            self._assert_writer_transition_holder_state(
                worktree_path=worktree_path,
                predecessor_detached=predecessor_branch is None,
                predecessor_branch=(
                    predecessor_branch.removeprefix("refs/heads/")
                    if predecessor_branch is not None
                    else None
                ),
                successor_branch=branch_name,
                timeout=timeout,
            )
            implementation_writer_handoff._validate_direct_transition(
                path=worktree_path,
                predecessor_revision=predecessor_revision,
                predecessor_branch=predecessor_branch,
                branch=branch_name,
                base_sha=reserved_remote_branch_sha,
                target_ref_revision=self._local_branch_revision(
                    branch_name,
                    timeout=timeout,
                ),
            )
        except WorktreeCreationReceiptError as exc:
            if exc.recovery is None:
                exc.recovery = self._implementation_writer_recovery(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                )
            raise
        except Exception as exc:
            raise _receipt_error_from_exception(
                "implementation writer predecessor changed after authorization",
                exc,
                recovery=self._implementation_writer_recovery(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                ),
            ) from exc

    def _validate_registered_started_implementation_writer(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        registered: dict[str, str],
        timeout: int | None,
    ) -> None:
        """Validate one registered started writer lane for exact clean reuse."""
        expected_ref = f"refs/heads/{branch_name}"
        recovery = self._implementation_writer_recovery(
            issue_number=issue_number,
            worktree_path=worktree_path,
        )

        def current_revision() -> str:
            revision = run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
            if not _is_full_commit_sha(revision):
                raise _deterministic_receipt_error(
                    "implementation writer started lane revision is invalid",
                    recovery=recovery,
                )
            return revision

        try:
            registered_branch = registered.get("branch")
            if registered_branch is None:
                raise _deterministic_receipt_error(
                    "implementation writer started lane is detached",
                    recovery=recovery,
                )
            if registered_branch != expected_ref:
                raise _deterministic_receipt_error(
                    "implementation writer started lane is on a different branch",
                    recovery=recovery,
                )
            initial_revision = current_revision()
            if registered.get("commit") != initial_revision:
                raise _deterministic_receipt_error(
                    "implementation writer started lane changed during reuse",
                    recovery=recovery,
                )
            initial_branch = self._implementation_writer_branch(worktree_path, timeout=timeout)
            if initial_branch != expected_ref:
                raise _deterministic_receipt_error(
                    "implementation writer started lane is not attached to its branch",
                    recovery=recovery,
                )
            if not is_clean_working_tree(worktree_path, timeout=timeout):
                raise _deterministic_receipt_error(
                    "implementation writer started lane is dirty",
                    recovery=recovery,
                )
            self._assert_writer_transition_holder_state(
                worktree_path=worktree_path,
                predecessor_detached=False,
                predecessor_branch=branch_name,
                successor_branch=branch_name,
                timeout=timeout,
            )
            if (
                current_revision() != initial_revision
                or self._implementation_writer_branch(worktree_path, timeout=timeout)
                != initial_branch
                or not is_clean_working_tree(worktree_path, timeout=timeout)
                or self._registered_worktree_at_path(worktree_path, timeout=timeout) != registered
            ):
                raise _deterministic_receipt_error(
                    "implementation writer started lane changed during reuse",
                    recovery=recovery,
                )
        except WorktreeCreationReceiptError as exc:
            if exc.recovery is None:
                exc.recovery = recovery
            raise
        except Exception as exc:
            raise _receipt_error_from_exception(
                "implementation writer started lane changed during reuse",
                exc,
                recovery=recovery,
            ) from exc

    def _assert_implementation_writer_is_controlled(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        reserved_remote_branch_sha: str | None,
        implementation_writer_handoff: object,
        timeout: int | None,
        preserve_started_lane: bool = False,
    ) -> bool:
        """Reject unowned pre-existing writer paths or branches before cleanup.

        A registered started implementation lane is validated and accepted
        when preserve_started_lane is True.
        """
        registered = self._registered_worktree_at_path(worktree_path, timeout=timeout)
        if registered is not None:
            if reserved_remote_branch_sha is not None and isinstance(
                implementation_writer_handoff, ImplementationWriterHandoff
            ):
                self._validate_registered_implementation_writer(
                    issue_number=issue_number,
                    branch_name=branch_name,
                    worktree_path=worktree_path,
                    reserved_remote_branch_sha=reserved_remote_branch_sha,
                    implementation_writer_handoff=implementation_writer_handoff,
                    timeout=timeout,
                )
                return True
            if preserve_started_lane:
                self._validate_registered_started_implementation_writer(
                    issue_number=issue_number,
                    branch_name=branch_name,
                    worktree_path=worktree_path,
                    registered=registered,
                    timeout=timeout,
                )
                return False
            raise _deterministic_receipt_error(
                "deterministic implementation writer is already registered and preserved"
            )
        if worktree_path.exists():
            raise _deterministic_receipt_error(
                "deterministic implementation writer is an existing path and preserved"
            )
        holder = self._worktree_holding_branch(branch_name, timeout=timeout)
        if holder is not None:
            # An interrupted attempt leaves its branch checked out in a worktree
            # that a later attempt cannot prove it minted. Refusing that forever
            # blocks the issue: every retry creates the same leftover. Adopt it
            # by discarding it, but only when it provably holds no work.
            if not self._worktree_holds_no_work(holder, timeout=timeout):
                raise _deterministic_receipt_error(
                    "implementation writer branch is held by an unowned worktree"
                )
            logger.warning(
                "discarding an interrupted writer checkout at %s; it holds no work",
                holder,
            )
            self._remove_worktree_path_forcefully(holder, timeout=timeout)
        if (
            reserved_remote_branch_sha is not None
            and branch_name == issue_auto_impl_branch_name(issue_number)
            and self._local_branch_revision(branch_name, timeout=timeout)
            == reserved_remote_branch_sha
        ):
            # A stable issue branch is durable work, not an interrupted
            # per-run allocation. Recreate only its missing checkout.
            return False
        if self._implementation_writer_branch_exists(
            branch_name,
            reserved_remote_branch_sha=reserved_remote_branch_sha,
            timeout=timeout,
        ):
            # The same interrupted attempt can leave only a local branch. Adopt
            # it only when it holds no commit the base does not already have.
            if not self._branch_holds_no_work(branch_name, timeout=timeout):
                raise _deterministic_receipt_error(
                    "implementation writer branch is an unowned existing branch"
                )
            if preserve_started_lane:
                logger.info("preserving started writer branch %s at its current head", branch_name)
            else:
                logger.warning(
                    "discarding an interrupted writer branch %s; it holds no work",
                    branch_name,
                )
                run(
                    ["git", "branch", "-D", branch_name],
                    cwd=self.repo_root,
                    capture_output=True,
                    **_timeout_kw(timeout),
                )
        return False

    def _branch_holds_no_work(self, branch_name: str, *, timeout: int | None = None) -> bool:
        """Return whether a leftover branch carries no commit beyond the base."""
        try:
            base = self._base_ref(timeout=timeout)
            ahead = run(
                ["git", "rev-list", "--count", f"{base}..{branch_name}"],
                cwd=self.repo_root,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
        except Exception as exc:
            logger.warning("cannot prove %s holds no work: %s", branch_name, exc)
            raise WorktreeCreationReceiptError(
                "cannot inspect the implementation writer branch"
            ) from exc
        return ahead == "0"

    def _implementation_writer_recovery(
        self, *, issue_number: int, worktree_path: Path
    ) -> dict[str, object]:
        """Build recovery details for a changed writer checkout."""
        receipt_path = (
            self.git_metadata_lock_path(self.repo_root).parent
            / "hephaestus-source-workspaces"
            / f"{issue_number}-impl.json"
        )
        return {
            "kind": "unproven_predecessor",
            "item_number": issue_number,
            "path": str(worktree_path.resolve()),
            "receipt_path": str(receipt_path.resolve()),
            "manual_action": (
                f"Preserve {worktree_path}; its checkout changed after authorization. "
                "Inspect it before cleanup, then rerun "
                f"issue #{issue_number}."
            ),
        }

    def _remove_direct_writer_conservatively(
        self,
        *,
        issue_number: int,
        worktree_path: Path,
        expected_revision: str,
        expected_branch: str | None,
        timeout: int | None,
    ) -> None:
        """Remove an exact direct predecessor without force or path deletion."""
        try:
            current_is_clean = is_clean_working_tree(worktree_path, timeout=timeout)
            current_revision = run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
            current_branch = self._implementation_writer_branch(worktree_path, timeout=timeout)
        except Exception as exc:
            raise WorktreeCreationReceiptError(
                "implementation writer predecessor cannot be removed safely",
                recovery=self._implementation_writer_recovery(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                ),
            ) from exc
        if (
            not current_is_clean
            or current_revision != expected_revision
            or current_branch != expected_branch
        ):
            raise _deterministic_receipt_error(
                "implementation writer predecessor changed before removal",
                recovery=self._implementation_writer_recovery(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                ),
            )
        try:
            result = run(
                ["git", "worktree", "remove", str(worktree_path)],
                cwd=self.repo_root,
                check=False,
                capture_output=True,
                **_timeout_kw(timeout),
            )
            registered = self._registered_worktree_at_path(worktree_path, timeout=timeout)
        except Exception as exc:
            raise WorktreeCreationReceiptError(
                "implementation writer predecessor removal is unproven",
                recovery=self._implementation_writer_recovery(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                ),
            ) from exc
        if result.returncode or worktree_path.exists() or registered is not None:
            raise WorktreeCreationReceiptError(
                "implementation writer predecessor removal did not complete",
                recovery=self._implementation_writer_recovery(
                    issue_number=issue_number,
                    worktree_path=worktree_path,
                ),
            )

    @staticmethod
    def _implementation_writer_branch(path: Path, *, timeout: int | None) -> str | None:
        """Return the physical branch ref for a writer checkout."""
        result = run(
            ["git", "symbolic-ref", "--quiet", "HEAD"],
            cwd=path,
            capture_output=True,
            check=False,
            **_timeout_kw(timeout),
        )
        if result.returncode == 1:
            return None
        branch = result.stdout.strip()
        if result.returncode:
            raise WorktreeCreationReceiptError(
                "implementation writer checkout branch cannot be verified"
            )
        if not branch.startswith("refs/heads/"):
            raise _deterministic_receipt_error(
                "implementation writer checkout branch cannot be verified",
                field="writer.branch",
                expected="branch_ref",
                actual="invalid",
            )
        return branch

    def _implementation_writer_branch_exists(
        self,
        branch_name: str,
        *,
        reserved_remote_branch_sha: str | None = None,
        timeout: int | None,
    ) -> bool:
        """Return foreign branch presence only when local and remote reads are conclusive."""
        try:
            local = run(
                ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                **_timeout_kw(timeout),
            )
            if local.returncode == 0:
                return True
            if local.returncode != 1:
                raise WorktreeCreationReceiptError(
                    "cannot safely verify local implementation writer branch ownership"
                )
            remotes = run(
                ["git", "remote"],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                **_timeout_kw(timeout),
            )
            if remotes.returncode != 0:
                raise WorktreeCreationReceiptError(
                    "cannot safely determine implementation writer remotes"
                )
            if "origin" not in (remotes.stdout or "").splitlines():
                return False
            if self._remote_git_env is None or not self._remote_git_config:
                raise _deterministic_receipt_error(
                    "cannot safely verify remote implementation writer branch transport"
                )
            remote = run(
                [
                    "git",
                    *self._remote_git_config,
                    "ls-remote",
                    "--heads",
                    "origin",
                    branch_name,
                ],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                log_errors=False,
                env=self._remote_git_env,
                **_timeout_kw(timeout),
            )
        except WorktreeCreationReceiptError:
            raise
        except Exception as exc:
            raise WorktreeCreationReceiptError(
                "cannot safely verify implementation writer branch ownership"
            ) from exc
        if remote.returncode != 0:
            raise WorktreeCreationReceiptError(
                "cannot safely verify remote implementation writer branch ownership"
            )
        remote_branch = f"refs/heads/{branch_name}"
        remote_heads = [
            fields[0]
            for line in (remote.stdout or "").splitlines()
            if len(fields := line.split()) == 2 and fields[1] == remote_branch
        ]
        if not remote_heads:
            return False
        if reserved_remote_branch_sha is not None:
            if remote_heads != [reserved_remote_branch_sha]:
                raise _deterministic_receipt_error(
                    "implementation writer direct reservation changed"
                )
            return False
        return True

    def _validate_direct_scope_worktree_request(
        self,
        *,
        base_sha: str | None,
        remote_branch_reserved: bool,
        refresh_base: bool,
        isolated: bool,
        worktree_key: int | str,
        worktree_path: Path,
        branch_name: str,
        allowed_local_branch_revision: str | None = None,
        timeout: int | None,
    ) -> None:
        """Reject direct-scope inputs that could reuse or move a pinned base."""
        if base_sha is None:
            return
        if refresh_base or not remote_branch_reserved or not _is_full_commit_sha(base_sha):
            raise RuntimeError("direct scope base pin invalid")
        if isolated:
            raise RuntimeError("direct scope base pin cannot create an isolated worktree")
        if worktree_key in self.worktrees:
            raise DirectScopeStaleStateError(
                STALE_PREDICATE_IN_MEMORY_KEY, branch_name, "worktree reuse"
            )
        if worktree_path.exists():
            raise DirectScopeStaleStateError(STALE_PREDICATE_PATH, branch_name, "worktree path")
        holder = self._worktree_holding_branch(branch_name, timeout=timeout)
        if holder is not None:
            raise DirectScopeStaleStateError(
                STALE_PREDICATE_BRANCH_HOLDER, branch_name, f"branch holder at {holder}"
            )
        local_branch_changed = (
            self._direct_scope_local_branch_exists(branch_name, timeout=timeout)
            if allowed_local_branch_revision is None
            else self._local_branch_revision(branch_name, timeout=timeout)
            != allowed_local_branch_revision
        )
        if local_branch_changed:
            raise DirectScopeStaleStateError(
                STALE_PREDICATE_LOCAL_REF, branch_name, "local branch reference"
            )

    def _direct_scope_local_branch_exists(self, branch_name: str, *, timeout: int | None) -> bool:
        """Return whether a local branch exists, propagating lookup failures."""
        local = run(
            ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
            cwd=self.repo_root,
            capture_output=True,
            check=False,
            **_timeout_kw(timeout),
        )
        if local.returncode == 0:
            return True
        if local.returncode != 1:
            raise RuntimeError(f"cannot verify local branch {branch_name!r}")
        return False

    def _local_branch_revision(self, branch_name: str, *, timeout: int | None) -> str | None:
        """Return the exact local branch revision, or ``None`` if it is absent."""
        ref = f"refs/heads/{branch_name}"
        present = run(
            ["git", "show-ref", "--verify", "--quiet", ref],
            cwd=self.repo_root,
            capture_output=True,
            check=False,
            **_timeout_kw(timeout),
        )
        if present.returncode == 1:
            return None
        if present.returncode != 0:
            raise WorktreeCreationReceiptError(
                "cannot safely verify local implementation writer branch"
            )
        result = run(
            ["git", "rev-parse", "--verify", ref],
            cwd=self.repo_root,
            capture_output=True,
            check=False,
            **_timeout_kw(timeout),
        )
        if result.returncode != 0:
            raise WorktreeCreationReceiptError(
                "cannot safely verify local implementation writer branch"
            )
        revision = result.stdout.strip()
        if not _is_full_commit_sha(revision):
            raise _deterministic_receipt_error(
                "local implementation writer branch revision is invalid"
            )
        return revision

    def _release_failed_direct_scope_local_branch(
        self,
        branch_name: str,
        base_sha: str,
        *,
        timeout: int | None,
    ) -> None:
        """Delete only an unattached direct branch left at its immutable base.

        ``git worktree add -b`` can create the local branch before a later
        checkout failure.  Leaving that exact-base branch makes the next
        direct-scope retry look like unsafe reuse.  A holder or a changed head
        is evidence we do not own, so it is deliberately preserved.
        """
        if self._worktree_holding_branch(branch_name, timeout=timeout) is not None:
            return
        local = run(
            ["git", "rev-parse", "--verify", f"refs/heads/{branch_name}"],
            cwd=self.repo_root,
            capture_output=True,
            check=False,
            **_timeout_kw(timeout),
        )
        if local.returncode != 0 or local.stdout.strip() != base_sha:
            return
        run(
            ["git", "branch", "-D", branch_name],
            cwd=self.repo_root,
            **_timeout_kw(timeout),
        )

    def _add_isolated_worktree_for_branch(
        self,
        worktree_path: Path,
        branch_name: str,
        *,
        timeout: int | None = None,
        eventual_ref: bool = False,
    ) -> None:
        """Create a detached checkout without reusing a writer worktree.

        ``git worktree add --detach`` permits the same branch to be checked out
        elsewhere, because the new worktree is not attached to that branch.
        The worker synchronizes this throwaway checkout to the remote PR head
        before any reviewer runs. If a fork head is not locally available, use
        the base only as a temporary checkout; the existing pull-ref fallback
        in that synchronization path supplies the real reviewed commit.

        Args:
            worktree_path: Detached checkout directory to create.
            branch_name: Branch or ref to check out.
            timeout: Optional timeout in seconds for each git command.
            eventual_ref: When True, the later synchronization replaces this
                checkout content, so a base fallback is acceptable. The expected
                missing-ref attempt does not log an ERROR before this fallback.
                When False, a failed add is a hard failure.

        """
        try:
            run(
                ["git", "worktree", "add", "--detach", str(worktree_path), branch_name],
                cwd=self.repo_root,
                log_errors=not eventual_ref,
                **_timeout_kw(timeout),
            )
        except subprocess.CalledProcessError:
            if not eventual_ref:
                raise
            # The head can be a fork branch which is not a local ref. Do not
            # attach or create that branch; the worker will fetch/reset it (or
            # its PR ref fallback) before the review agent receives it.
            run(
                [
                    "git",
                    "worktree",
                    "add",
                    "--detach",
                    str(worktree_path),
                    self._resolve_base_branch(timeout=timeout),
                ],
                cwd=self.repo_root,
                **_timeout_kw(timeout),
            )

    def _review_start_ref(self, branch_name: str, *, timeout: int | None) -> str:
        """Return the ref a detached review checkout starts from.

        A fresh clone has no local branch. ``git worktree add`` resolves a
        short branch name only against ``refs/heads/<branch>`` and fails with
        ``fatal: invalid reference`` when that ref is absent, even though the
        clone has ``origin/<branch>``. Use the remote-tracking ref, and fetch
        it once when this clone has not fetched it yet.

        The fetch uses the supplied operation timeout while the caller holds
        the shared metadata lock. It is a best-effort optimization: the review
        lane can have only the default unauthenticated transport. A failure
        returns the branch name for the base fallback, and the later
        authenticated review synchronization supplies the pull-request head.

        Args:
            branch_name: Pull-request head branch.
            timeout: Optional timeout in seconds for each git command.

        Returns:
            ``origin/<branch>`` when that ref is available, else the branch
            name. A later fetch in the review synchronization supplies a head
            that only ``refs/pull/<N>/head`` holds.

        Raises:
            ValueError: If ``branch_name`` is empty or looks like an option.

        """
        if not branch_name or branch_name.startswith("-"):
            raise ValueError(f"invalid review branch name: {branch_name!r}")
        start_ref = f"origin/{branch_name}"
        tracking_ref = f"refs/remotes/{start_ref}"

        def _has_tracking_ref() -> bool:
            return (
                run(
                    ["git", "rev-parse", "--verify", "--quiet", tracking_ref],
                    cwd=self.repo_root,
                    capture_output=True,
                    check=False,
                    **_timeout_kw(timeout),
                ).returncode
                == 0
            )

        if not _has_tracking_ref():
            logger.info("Review branch %s has no remote-tracking ref; fetching it", branch_name)
            fetched = (
                run(
                    [
                        "git",
                        *self._remote_git_config,
                        "fetch",
                        "origin",
                        f"+refs/heads/{branch_name}:{tracking_ref}",
                    ],
                    cwd=self.repo_root,
                    check=False,
                    env=self._remote_git_env,
                    **_timeout_kw(timeout),
                ).returncode
                == 0
            )
            if not fetched or not _has_tracking_ref():
                logger.warning(
                    "Could not fetch %s for the review checkout; it starts from the base "
                    "branch until the review synchronization supplies the pull-request head",
                    start_ref,
                )
                return branch_name
        revision = run(
            ["git", "rev-parse", "--verify", tracking_ref],
            cwd=self.repo_root,
            **_timeout_kw(timeout),
        ).stdout.strip()
        logger.info("Resolved review start ref %s at %s", start_ref, revision)
        return start_ref

    def _prune_incomplete_worktree_registration(self) -> None:
        """Prune a stale registration after a staged removal does not complete."""
        try:
            with operation_deadline(None, shutdown=threading.Event()):
                run(
                    ["git", "worktree", "prune", "--expire", "now"],
                    cwd=self.repo_root,
                    check=False,
                    timeout=1,
                )
        except Exception as cleanup_error:
            logger.debug(
                "Could not prune the removed worktree metadata after incomplete removal: %s",
                cleanup_error,
            )

    def _handle_worktree_path_removal_failure(
        self,
        worktree_path: Path,
        staged_path: Path | None,
        error: Exception,
    ) -> None:
        """Log a removal failure and preserve staged recovery state."""
        logger.warning(
            "Failed to remove worktree directory %s directly: %s",
            worktree_path,
            error,
        )
        if staged_path is None:
            return
        self._prune_incomplete_worktree_registration()
        raise error

    def _remove_worktree_path_forcefully(
        self,
        worktree_path: Path,
        *,
        timeout: int | None = None,
    ) -> None:
        """Remove a worktree path and prune stale git metadata."""
        # Try git worktree remove first to clean up git metadata.
        try:
            run(
                ["git", "worktree", "remove", "--force", str(worktree_path)],
                cwd=self.repo_root,
                check=False,
                **_timeout_kw(timeout),
            )
        except (InterruptedError, subprocess.TimeoutExpired):
            raise
        except Exception as e:
            logger.debug("git worktree remove failed (expected if not a worktree): %s", e)

        operation_timeout = remaining_operation_timeout(timeout)
        shutdown = current_operation_shutdown()
        staged_path: Path | None = None
        if worktree_path.exists():
            try:
                if operation_timeout is None and shutdown is None:
                    shutil.rmtree(worktree_path)
                else:
                    next_staged_path = worktree_path.with_name(
                        f".{worktree_path.name}.removing-{secrets.token_hex(16)}"
                    )
                    remaining_operation_timeout(timeout)
                    staged_path = next_staged_path
                    worktree_path.rename(staged_path)

                    def _remaining_timeout() -> int | float:
                        remaining = remaining_operation_timeout(timeout)
                        if remaining is None:
                            raise RuntimeError("bounded worktree removal timeout is unavailable")
                        return remaining

                    run_subprocess(
                        [
                            sys.executable,
                            "-I",
                            "-c",
                            "import shutil, sys; shutil.rmtree(sys.argv[1])",
                            str(staged_path),
                        ],
                        cwd=self.repo_root,
                        env=read_approved_parent_env(),
                        timeout=timeout,
                        check=True,
                        log_on_error=False,
                        track_process_group=True,
                        shutdown=shutdown,
                        remaining_timeout=_remaining_timeout,
                    )
            except (InterruptedError, subprocess.TimeoutExpired):
                if staged_path is not None:
                    self._prune_incomplete_worktree_registration()
                raise
            except Exception as e:
                self._handle_worktree_path_removal_failure(worktree_path, staged_path, e)
        try:
            run(
                ["git", "worktree", "prune"],
                cwd=self.repo_root,
                check=False,
                **_timeout_kw(timeout),
            )
        except (InterruptedError, subprocess.TimeoutExpired):
            raise
        except Exception as e:
            logger.debug("git worktree prune failed: %s", e)

    def fetch_adopted_implementation_head(
        self, *, branch_name: str, expected_head: str, timeout: int | None
    ) -> None:
        """Fetch and verify the exact adopted head before writer changes."""
        if self._remote_git_env is None or not self._remote_git_config:
            raise _deterministic_receipt_error("implementation writer adoption transport is absent")
        remote_ref = f"refs/remotes/origin/{branch_name}"
        run(
            [
                "git",
                *self._remote_git_config,
                "fetch",
                "--no-tags",
                "origin",
                f"+refs/heads/{branch_name}:{remote_ref}",
            ],
            cwd=self.repo_root,
            env=self._remote_git_env,
            **_timeout_kw(timeout),
        )
        fetched_head = run(
            ["git", "rev-parse", remote_ref],
            cwd=self.repo_root,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        if fetched_head != expected_head:
            raise _deterministic_receipt_error("implementation writer adoption head changed")

    def _add_authenticated_adopted_implementation_writer(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        expected_head: str,
        timeout: int | None,
        implementation_writer_handoff: ImplementationWriterHandoff | None = None,
        reuse_dirty_lane: bool = False,
    ) -> None:
        """Create one writer from the authenticated, exact adopted PR head.

        This is the only exception to the normal implementation-lane rule
        that rejects an existing branch. The worker supplies trusted Git
        transport configuration and an exact head it obtained before create.
        Check all remote facts before replacing a clean deterministic path.
        """
        self.fetch_adopted_implementation_head(
            branch_name=branch_name, expected_head=expected_head, timeout=timeout
        )
        holder = self._worktree_holding_branch(branch_name, timeout=timeout)
        if holder is not None and holder.resolve() != worktree_path.resolve():
            raise BranchWorktreeOwnedError(branch_name, holder)
        self._assert_unheld_adoption_branch_matches(
            branch_name=branch_name,
            expected_head=expected_head,
            timeout=timeout,
        )
        registered = self._registered_worktree_at_path(worktree_path, timeout=timeout)
        if (
            registered is not None
            and registered.get("branch") != f"refs/heads/{branch_name}"
            and not isinstance(implementation_writer_handoff, ImplementationWriterHandoff)
        ):
            raise BranchWorktreeOwnedError(branch_name, worktree_path)
        predecessor_evidence = None
        if worktree_path.exists():
            predecessor_evidence, kept = self._prepare_existing_adopted_lane(
                issue_number=issue_number,
                branch_name=branch_name,
                worktree_path=worktree_path,
                expected_head=expected_head,
                timeout=timeout,
                implementation_writer_handoff=implementation_writer_handoff,
                reuse_dirty_lane=reuse_dirty_lane,
            )
            if kept:
                return
        run(
            ["git", "worktree", "add", "-B", branch_name, str(worktree_path), expected_head],
            cwd=self.repo_root,
            **_timeout_kw(timeout),
        )
        verified_branch = run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        verified_head = run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        if verified_branch != branch_name or verified_head != expected_head:
            raise _deterministic_receipt_error("implementation writer adoption identity is invalid")
        if predecessor_evidence is not None:
            if not isinstance(implementation_writer_handoff, ImplementationWriterHandoff):
                raise _deterministic_receipt_error("implementation writer handoff is missing")
            implementation_writer_handoff._mark_transition_phase("successor_created")
        self._pending_implementation_adoptions[worktree_path.resolve()] = (
            _ImplementationWriterAuthorityRecord(
                issue_number=issue_number,
                branch=branch_name,
                path=worktree_path.resolve(),
                revision=expected_head,
                predecessor_evidence=predecessor_evidence,
            )
        )

    def _prepare_existing_adopted_lane(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        expected_head: str,
        timeout: int | None,
        implementation_writer_handoff: ImplementationWriterHandoff | None,
        reuse_dirty_lane: bool,
    ) -> tuple[object | None, bool]:
        """Prepare one existing lane for the adoption.

        A clean lane is replaced by the adoption. A lane that holds the
        agent's own work at the adopted head keeps that worktree, and the
        agent continues in that lane.

        Args:
            issue_number: The issue number that owns the lane.
            branch_name: The branch that the adoption expects.
            worktree_path: The lane path.
            expected_head: The head that the adoption expects.
            timeout: Optional timeout in seconds for each git command.
            implementation_writer_handoff: The armed writer handoff.
            reuse_dirty_lane: Whether a dirty lane at the adopted head is kept.

        Returns:
            The predecessor evidence and whether the lane was kept.

        Raises:
            WorktreeCreationReceiptError: If the lane cannot serve the adoption.

        """
        if not is_clean_working_tree(worktree_path, timeout=timeout):
            if not reuse_dirty_lane:
                raise _deterministic_receipt_error(
                    f"authenticated implementation writer is dirty and preserved: {worktree_path}"
                )
            # The lane already holds the agent's work at the adopted head.
            # The agent continues in that lane, so the worktree is kept.
            self._keep_dirty_adopted_lane(
                issue_number=issue_number,
                branch_name=branch_name,
                worktree_path=worktree_path,
                expected_head=expected_head,
                timeout=timeout,
            )
            return None, True
        predecessor_evidence = None
        if isinstance(implementation_writer_handoff, ImplementationWriterHandoff):
            predecessor_revision = run(
                ["git", "rev-parse", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
            predecessor_symbolic_ref = run(
                ["git", "symbolic-ref", "--quiet", "HEAD"],
                cwd=worktree_path,
                capture_output=True,
                check=False,
                **_timeout_kw(timeout),
            )
            predecessor_branch = predecessor_symbolic_ref.stdout.strip() or None
            target_ref_revision = self._local_branch_revision(
                branch_name,
                timeout=timeout,
            )
            self._assert_writer_transition_holder_state(
                worktree_path=worktree_path,
                predecessor_detached=predecessor_branch is None,
                predecessor_branch=(
                    predecessor_branch.removeprefix("refs/heads/")
                    if predecessor_branch is not None
                    else None
                ),
                successor_branch=branch_name,
                timeout=timeout,
            )
            try:
                predecessor_evidence = implementation_writer_handoff._consume_writer_transition(
                    path=worktree_path,
                    predecessor_revision=predecessor_revision,
                    predecessor_detached=predecessor_branch is None,
                    predecessor_branch=(
                        predecessor_branch.removeprefix("refs/heads/")
                        if predecessor_branch is not None
                        else None
                    ),
                    successor_branch=branch_name,
                    successor_revision=expected_head,
                    transition="adopted",
                    target_ref_revision=target_ref_revision,
                )
            except WorktreeCreationReceiptError:
                raise
            except RuntimeError as exc:
                raise _receipt_error_from_exception(str(exc), exc) from exc
        self._remove_worktree_path_forcefully(worktree_path, timeout=timeout)
        if predecessor_evidence is not None:
            if not isinstance(implementation_writer_handoff, ImplementationWriterHandoff):
                raise _deterministic_receipt_error("implementation writer handoff is missing")
            implementation_writer_handoff._mark_transition_phase("successor_creating")
        return predecessor_evidence, False

    def _keep_dirty_adopted_lane(
        self,
        *,
        issue_number: int,
        branch_name: str,
        worktree_path: Path,
        expected_head: str,
        timeout: int | None,
    ) -> None:
        """Keep one implementation lane that holds the agent's own work.

        The lane already holds uncommitted work at the adopted head on the
        adopted branch. The agent continues in that lane, so the adoption
        keeps the worktree and mints the authority for that checkout.

        Args:
            issue_number: The issue number that owns the lane.
            branch_name: The branch that the adoption expects.
            worktree_path: The lane path.
            expected_head: The head that the adoption expects.
            timeout: Optional timeout in seconds for each git command.

        Raises:
            WorktreeCreationReceiptError: If the lane is not at the adopted head.

        """
        verified_branch = run(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        verified_head = run(
            ["git", "rev-parse", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            **_timeout_kw(timeout),
        ).stdout.strip()
        if verified_branch != branch_name or verified_head != expected_head:
            raise _deterministic_receipt_error("implementation writer adoption identity is invalid")
        logger.warning(
            "implementation writer lane %s keeps the agent's uncommitted work at the "
            "adopted head; the agent continues in that lane",
            worktree_path,
        )
        self._pending_implementation_adoptions[worktree_path.resolve()] = (
            _ImplementationWriterAuthorityRecord(
                issue_number=issue_number,
                branch=branch_name,
                path=worktree_path.resolve(),
                revision=expected_head,
                predecessor_evidence=None,
            )
        )

    def _assert_unheld_adoption_branch_matches(
        self,
        *,
        branch_name: str,
        expected_head: str,
        timeout: int | None,
    ) -> None:
        """Reject an unheld local adoption branch unless it matches the remote head."""
        local_ref = f"refs/heads/{branch_name}"
        try:
            local = run(
                ["git", "show-ref", "--verify", "--quiet", local_ref],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                **_timeout_kw(timeout),
            )
        except Exception as exc:
            raise WorktreeCreationReceiptError(
                "cannot safely verify local implementation writer adoption branch"
            ) from exc
        if local.returncode == 1:
            return
        if local.returncode != 0:
            raise WorktreeCreationReceiptError(
                "cannot safely verify local implementation writer adoption branch"
            )
        try:
            local_head = run(
                ["git", "rev-parse", "--verify", local_ref],
                cwd=self.repo_root,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
        except Exception as exc:
            raise WorktreeCreationReceiptError(
                "cannot safely verify local implementation writer adoption branch"
            ) from exc
        if local_head != expected_head:
            raise _deterministic_receipt_error(
                "implementation writer adoption local branch changed"
            )

    def consume_fresh_branch_creation(self, path: Path, branch: str) -> bool:
        """Return one proof that this manager created the local branch."""
        key = (path.resolve(), branch)
        if key not in self._fresh_branch_creations:
            return False
        self._fresh_branch_creations.remove(key)
        return True

    def _add_worktree_for_branch(
        self,
        worktree_path: Path,
        branch_name: str,
        *,
        base_sha: str | None = None,
        replace_existing_base_branch: bool = False,
        preserve_started_lane: bool = False,
        timeout: int | None = None,
    ) -> None:
        """Add a git worktree, choosing the right source for ``branch_name``.

        Resolution order:

        1. The branch exists locally: reuse it without a rebase.
        2. The branch exists only on origin: fetch it and use its current head.
        3. The branch is new: create it from the base branch.

        The pipeline must authorize each rebase through a separate Git job.

        Args:
            worktree_path: Destination path for the worktree.
            branch_name: Branch the worktree should track.
            timeout: Optional timeout in seconds for each git command.

        """
        if base_sha is not None:
            branch_mode = "-B" if replace_existing_base_branch else "-b"
            run(
                [
                    "git",
                    "worktree",
                    "add",
                    branch_mode,
                    branch_name,
                    str(worktree_path),
                    base_sha,
                ],
                cwd=self.repo_root,
                **_timeout_kw(timeout),
            )
            if not replace_existing_base_branch:
                self._fresh_branch_creations.add((worktree_path.resolve(), branch_name))
        elif self._local_branch_exists(branch_name, timeout=timeout):
            if not preserve_started_lane:
                self._refresh_stale_local_branch_if_safe(branch_name, timeout=timeout)
            logger.info("Branch %s already exists, reusing it", branch_name)
            run(
                ["git", "worktree", "add", str(worktree_path), branch_name],
                cwd=self.repo_root,
                **_timeout_kw(timeout),
            )
        elif self._remote_branch_exists(branch_name, timeout=timeout):
            logger.info(
                "Branch %s exists on origin, extending it from origin/%s",
                branch_name,
                branch_name,
            )
            run(
                [
                    "git",
                    "fetch",
                    "origin",
                    f"+refs/heads/{branch_name}:refs/remotes/origin/{branch_name}",
                ],
                cwd=self.repo_root,
                **_timeout_kw(timeout),
            )
            run(
                [
                    "git",
                    "worktree",
                    "add",
                    "-b",
                    branch_name,
                    str(worktree_path),
                    f"origin/{branch_name}",
                ],
                cwd=self.repo_root,
                **_timeout_kw(timeout),
            )
        else:
            run(
                [
                    "git",
                    "worktree",
                    "add",
                    "-b",
                    branch_name,
                    str(worktree_path),
                    self._resolve_base_branch(timeout=timeout),
                ],
                cwd=self.repo_root,
                **_timeout_kw(timeout),
            )
            self._fresh_branch_creations.add((worktree_path.resolve(), branch_name))

    def _refresh_stale_local_branch_if_safe(
        self,
        branch_name: str,
        *,
        timeout: int | None = None,
    ) -> None:
        """Fast-forward a stale local branch that has no work beyond base.

        A killed or superseded automation run can leave ``<issue>-auto-impl``
        pointing at an old base commit. If that branch has no commits that are
        unique relative to ``self.base_branch``, rerunning the loop should not
        ask the implementer to re-create work that already landed on the base.
        If the branch has any unique commits, keep it untouched so in-flight work
        is preserved.
        """
        if not self._is_issue_automation_branch(branch_name):
            return
        try:
            base_branch = self._resolve_base_branch(timeout=timeout)
            result = run(
                [
                    "git",
                    "rev-list",
                    "--left-right",
                    "--count",
                    f"{base_branch}...{branch_name}",
                ],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                **_timeout_kw(timeout),
            )
            if result.returncode != 0:
                return
            parts = (result.stdout or "").strip().split()
            if len(parts) != 2:
                return
            behind_base, ahead_base = (int(parts[0]), int(parts[1]))
        except Exception as e:
            logger.debug("Could not compute divergence for %s: %s", branch_name, e)
            return

        if ahead_base != 0 or behind_base == 0:
            return

        logger.info(
            "Branch %s has no commits beyond %s and is %s commit(s) behind; fast-forwarding",
            branch_name,
            base_branch,
            behind_base,
        )
        run(
            ["git", "branch", "-f", branch_name, base_branch],
            cwd=self.repo_root,
            **_timeout_kw(timeout),
        )

    def _is_issue_automation_branch(self, branch_name: str) -> bool:
        """Return True for branch names owned by the issue automation loop."""
        issue_prefix, sep, suffix = branch_name.partition("-")
        return bool(sep and issue_prefix.isdigit() and suffix in {"auto", "auto-impl"})

    def _local_branch_exists(self, branch_name: str, *, timeout: int | None = None) -> bool:
        """Return True if ``branch_name`` exists in the local repository.

        Args:
            branch_name: Branch name to verify locally.

        Returns:
            True if the branch resolves locally, False otherwise.

        Raises:
            Exception: If the command runner raises an error outside the
                subprocess exception hierarchy, so unexpected failures retain
                their traceback and reach the caller instead of being
                misclassified as a missing branch.

        """
        try:
            result = run(
                ["git", "rev-parse", "--verify", branch_name],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                **_timeout_kw(timeout),
            )
            return result.returncode == 0
        except subprocess.SubprocessError:
            logger.warning(
                "Local branch check failed for %s in %s; treating it as absent",
                branch_name,
                self.repo_root,
                exc_info=True,
            )
            return False

    def _remote_branch_exists(self, branch_name: str, *, timeout: int | None = None) -> bool:
        """Return True if ``branch_name`` exists on origin.

        Uses ``git ls-remote --heads origin <branch>`` and checks for the
        ``refs/heads/<branch>`` ref in the output. Any failure (no network,
        unexpected output) is treated as "not present" so worktree creation
        falls back to the base-branch path rather than crashing.

        Args:
            branch_name: Branch name to look up on origin.

        Returns:
            True if the branch exists on origin, False otherwise.

        """
        try:
            result = run(
                ["git", "ls-remote", "--heads", "origin", branch_name],
                cwd=self.repo_root,
                capture_output=True,
                check=False,
                log_errors=False,
                **_timeout_kw(timeout),
            )
            return f"refs/heads/{branch_name}" in (result.stdout or "")
        except Exception as e:
            logger.debug("ls-remote check failed for %s (treating as absent): %s", branch_name, e)
            return False

    def _is_automation_prompt_artifact(self, path: Path) -> bool:
        """Return True for exact generated agent prompt scratch files."""
        if not path.is_file() or not path.name.endswith(".md"):
            return False
        for prefix in _AUTOMATION_PROMPT_PREFIXES:
            if path.name.startswith(prefix):
                issue_part = path.name.removeprefix(prefix).removesuffix(".md")
                return issue_part.isdigit()
        return False

    def _cleanup_automation_prompt_artifacts(self, worktree_path: Path) -> None:
        """Delete generated prompt scratch files from a worktree root.

        These files are written only as debug/session scratch and are removed
        in normal ``finally`` blocks. If an automation process is killed before
        cleanup, they must not cause a worktree to be treated as meaningfully
        dirty.
        """
        if not worktree_path.exists() or not worktree_path.is_dir():
            return
        for child in worktree_path.iterdir():
            if self._is_automation_prompt_artifact(child):
                child.unlink()

    def _path_is_registered_worktree(
        self,
        worktree_path: Path,
        *,
        timeout: int | None = None,
    ) -> bool:
        """Return True when ``worktree_path`` appears in git's worktree list."""
        return self._registered_worktree_at_path(worktree_path, timeout=timeout) is not None

    def _registered_worktree_at_path(
        self,
        worktree_path: Path,
        *,
        timeout: int | None = None,
        shutdown: threading.Event | None = None,
    ) -> dict[str, str] | None:
        """Return Git's worktree record for ``worktree_path``, if registered."""
        target = worktree_path.resolve()
        cancellation: dict[str, Any] = {"shutdown": shutdown} if shutdown is not None else {}
        for wt in self.list_worktrees(raise_on_error=True, timeout=timeout, **cancellation):
            path = wt.get("path")
            if path and Path(path).resolve() == target:
                return wt
        return None

    def _path_has_contents(self, path: Path) -> bool:
        """Return True if a path exists and contains any directory entries."""
        return path.exists() and path.is_dir() and any(path.iterdir())

    def _reuse_existing_dirty_worktree(
        self,
        issue_number: int,
        worktree_key: int | str,
        worktree_path: Path,
        *,
        timeout: int | None = None,
    ) -> bool:
        """Register and reuse an existing dirty worktree instead of deleting it.

        A previous automation process may have preserved dirty work for an
        issue. A new manager instance has an empty in-memory ``worktrees`` map,
        so create_worktree must inspect the on-disk path before force-removal.
        """
        if not worktree_path.exists():
            return False

        self._cleanup_automation_prompt_artifacts(worktree_path)

        if self._path_is_registered_worktree(worktree_path, timeout=timeout):
            if not is_clean_working_tree(worktree_path, timeout=timeout):
                logger.info(
                    "Reusing dirty existing worktree for issue #%s at %s",
                    issue_number,
                    worktree_path,
                )
                self.worktrees[worktree_key] = worktree_path
                return True
            return False

        if self._path_has_contents(worktree_path):
            raise RuntimeError(
                f"Existing path {worktree_path} is not a registered git worktree and "
                "contains files; refusing to remove it automatically"
            )

        return False

    def remove_worktree(
        self,
        issue_number: int | str,
        force: bool = False,
        *,
        timeout: int | None = None,
    ) -> None:
        """Remove a worktree.

        Args:
            issue_number: Issue number or an internal isolated-worktree key
            force: Force removal even with uncommitted changes
            timeout: Optional timeout in seconds for each git command.

        Raises:
            WorktreeDirtyError: If the worktree has uncommitted changes and force=False
            RuntimeError: If worktree removal fails for another reason

        """
        with self.lock:
            if issue_number not in self.worktrees:
                logger.warning("No worktree found for issue #%s", issue_number)
                return

            worktree_path = self.worktrees[issue_number]

            # Idempotent removal: a legacy/stale registration may point at a
            # directory already removed while recovering an interrupted run.
            # Treat an absent directory as already-removed rather than
            # raising [Errno 2] — drop the key and prune stale git metadata (#1532).
            if not worktree_path.exists():
                logger.info(
                    "Worktree directory for issue #%s already gone (%s); pruning metadata",
                    issue_number,
                    worktree_path,
                )
                try:
                    run(
                        ["git", "worktree", "prune"],
                        cwd=self.repo_root,
                        check=False,
                        **_timeout_kw(timeout),
                    )
                except (InterruptedError, subprocess.TimeoutExpired):
                    raise
                except Exception as exc:
                    logger.debug(
                        "Could not prune metadata for absent worktree issue #%s at %s "
                        "(error type: %s)",
                        issue_number,
                        worktree_path,
                        type(exc).__name__,
                    )
                del self.worktrees[issue_number]
                return

            self._cleanup_automation_prompt_artifacts(worktree_path)

            if not force and not is_clean_working_tree(worktree_path, timeout=timeout):
                raise WorktreeDirtyError(issue_number, worktree_path)

            try:
                cmd = ["git", "worktree", "remove", str(worktree_path)]
                if force:
                    cmd.append("--force")

                with operation_file_lock(self._git_metadata_lock_path()):
                    run(cmd, cwd=self.repo_root, **_timeout_kw(timeout))

                del self.worktrees[issue_number]
                logger.info("Removed worktree for issue #%s", issue_number)

            except (InterruptedError, subprocess.TimeoutExpired):
                raise
            except Exception as e:
                raise RuntimeError(f"Failed to remove worktree: {e}") from e

    def get_worktree(self, issue_number: int | str) -> Path | None:
        """Get worktree path for an issue.

        Args:
            issue_number: Issue number or an internal isolated-worktree key

        Returns:
            Worktree path or None if not found

        """
        with self.lock:
            return self.worktrees.get(issue_number)

    def cleanup_all(self, force: bool = False, *, timeout: int | None = None) -> None:
        """Remove all managed worktrees.

        Dirty worktrees (uncommitted changes) are skipped rather than force-removed.
        They are recorded in ``self.preserved`` so callers can surface a rerun command.

        Args:
            force: Force removal even with uncommitted changes
            timeout: Optional timeout in seconds for each git command.

        Note:
            Known limitation: Releases lock between iterations to avoid
            holding it during slow git operations. If concurrent create_worktree
            is called, new worktrees may be added during cleanup. This is
            acceptable since cleanup_all is typically called during shutdown.

        """
        with self.lock:
            issue_numbers = list(self.worktrees.keys())

        # Remove each distinct directory once. A legacy/stale registration may
        # point at a path already removed by an interrupted run; drop that
        # registration instead of re-running `git worktree remove` on a gone
        # directory (which logged "[Errno 2]" failures before #1532).
        removed_paths: set[Path] = set()
        for issue_num in issue_numbers:
            with self.lock:
                path = self.worktrees.get(issue_num)
            if path is not None and path in removed_paths:
                with self.lock:
                    self.worktrees.pop(issue_num, None)
                logger.debug(
                    "Issue #%s references already-removed worktree %s; dropping registration",
                    issue_num,
                    path,
                )
                continue
            try:
                self.remove_worktree(issue_num, force=force, timeout=timeout)
                if path is not None:
                    removed_paths.add(path)
            except (InterruptedError, subprocess.TimeoutExpired):
                raise
            except WorktreeDirtyError as e:
                logger.info("Preserved dirty worktree for issue #%s at %s", e.issue_number, e.path)
                self.preserved.append((e.issue_number, e.path))
            except Exception as e:
                logger.error("Failed to remove worktree for issue #%s: %s", issue_num, e)

    def prune_worktrees(self, *, timeout: int | None = None) -> None:
        """Prune stale worktree administrative files.

        Useful for cleaning up after manual worktree deletion.
        """
        try:
            run(["git", "worktree", "prune"], cwd=self.repo_root, **_timeout_kw(timeout))
            logger.info("Pruned stale worktrees")
        except (InterruptedError, subprocess.TimeoutExpired):
            raise
        except Exception as e:
            logger.error("Failed to prune worktrees: %s", e)

    def _base_ref(self, *, timeout: int | None = None) -> str:
        """Return the base as a full ref, whichever form detection produced.

        ``_resolve_base_branch`` yields either ``main`` or ``origin/main``
        depending on how it detected the trunk; both name the same remote ref.
        A raw hex SHA (the loop-start trunk fallback, or an explicit
        ``base_branch=<sha>``) is returned unchanged — it is not a ``refs/``
        name, and rewriting it as ``refs/remotes/origin/<sha>`` produces a
        ref that does not exist. Git accepts raw SHAs in ``base..ref``
        rev-list comparisons.
        """
        base = self._resolve_base_branch(timeout=timeout)
        if base.startswith("refs/remotes/"):
            return base
        if _looks_like_sha(base):
            return base
        name = base.removeprefix("refs/heads/").removeprefix("origin/")
        return f"refs/remotes/origin/{name}"

    def _worktree_holds_no_work(self, worktree_path: Path, *, timeout: int | None = None) -> bool:
        """Return whether a leftover checkout provably holds nothing worth keeping.

        An interrupted attempt leaves a worktree the next attempt did not mint.
        Adopting it is only safe when it has no uncommitted changes and no
        commits that the base branch does not already contain.
        """
        try:
            if not is_clean_working_tree(worktree_path, timeout=timeout):
                return False
            base = self._base_ref(timeout=timeout)
            ahead = run(
                ["git", "rev-list", "--count", f"{base}..HEAD"],
                cwd=worktree_path,
                capture_output=True,
                **_timeout_kw(timeout),
            ).stdout.strip()
        except Exception as exc:
            logger.warning("cannot prove %s holds no work: %s", worktree_path, exc)
            raise WorktreeCreationReceiptError(
                "cannot inspect the implementation writer worktree"
            ) from exc
        return ahead == "0"

    def _worktree_holding_branch(
        self,
        branch_name: str,
        *,
        timeout: int | None = None,
    ) -> Path | None:
        """Return the path of the worktree that has ``branch_name`` checked out.

        git refuses to check out the same branch in two worktrees, so before
        adding a worktree we must detect an existing one holding the branch and
        reuse it. ``list_worktrees`` reports the branch as the full ref
        ``refs/heads/<name>``; match on that. Returns ``None`` if no worktree
        holds the branch.
        """
        target_ref = f"refs/heads/{branch_name}"
        try:
            worktrees = self.list_worktrees(raise_on_error=True, timeout=timeout)
        except Exception as e:
            raise RuntimeError(
                f"Cannot safely determine whether branch {branch_name!r} is already "
                "checked out in another worktree"
            ) from e

        for wt in worktrees:
            if wt.get("branch") == target_ref:
                return Path(wt["path"])
        detached = [wt for wt in worktrees if "branch" not in wt]
        if not detached:
            return None

        common_git_dir = self._common_git_dir(timeout=timeout)
        for wt in detached:
            path_value = wt.get("path")
            if not path_value:
                raise RuntimeError("Detached worktree record has no path")
            worktree_path = Path(path_value)
            rebase_ref = self._detached_rebase_head_ref(
                worktree_path,
                common_git_dir=common_git_dir,
                timeout=timeout,
            )
            if rebase_ref == target_ref:
                return worktree_path
        return None

    def _assert_writer_transition_holder_state(
        self,
        *,
        worktree_path: Path,
        predecessor_detached: bool,
        predecessor_branch: str | None,
        successor_branch: str,
        timeout: int | None,
    ) -> None:
        """Require the exact predecessor and target holder sets before removal."""
        if worktree_path.is_symlink():
            raise _deterministic_receipt_error("implementation writer transition path is invalid")
        worktrees = self.list_worktrees(raise_on_error=True, timeout=timeout)
        normalized_path = worktree_path.resolve()
        path_records = [
            worktree
            for worktree in worktrees
            if isinstance(path := worktree.get("path"), str)
            and Path(path).resolve() == normalized_path
        ]
        expected_predecessor_ref = (
            None if predecessor_detached else f"refs/heads/{predecessor_branch}"
        )
        if len(path_records) != 1 or path_records[0].get("branch") != expected_predecessor_ref:
            raise _deterministic_receipt_error("implementation writer predecessor holder changed")

        relevant_refs = {f"refs/heads/{successor_branch}"}
        if predecessor_branch is not None:
            relevant_refs.add(f"refs/heads/{predecessor_branch}")
        holders: dict[str, set[Path]] = {ref: set() for ref in relevant_refs}
        common_git_dir = self._common_git_dir(timeout=timeout)
        for worktree in worktrees:
            path_value = worktree.get("path")
            if not isinstance(path_value, str) or not path_value:
                raise _deterministic_receipt_error("implementation writer holder record is invalid")
            holder_path = Path(path_value).resolve()
            ref = worktree.get("branch")
            if not isinstance(ref, str):
                ref = self._detached_rebase_head_ref(
                    Path(path_value),
                    common_git_dir=common_git_dir,
                    timeout=timeout,
                )
            if ref in holders:
                holders[ref].add(holder_path)

        if predecessor_branch is not None:
            predecessor_ref = f"refs/heads/{predecessor_branch}"
            if holders[predecessor_ref] != {normalized_path}:
                raise _deterministic_receipt_error(
                    "implementation writer predecessor holder changed"
                )
        successor_ref = f"refs/heads/{successor_branch}"
        expected_successor_holders = (
            {normalized_path} if predecessor_branch == successor_branch else set()
        )
        if holders[successor_ref] != expected_successor_holders:
            raise _deterministic_receipt_error("implementation writer target holder changed")

    def _common_git_dir(self, *, timeout: int | None = None) -> Path:
        """Return the repository's resolved common Git metadata directory."""
        result = run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            cwd=self.repo_root,
            capture_output=True,
            check=False,
            log_errors=False,
            **_timeout_kw(timeout),
        )
        raw_path = (result.stdout or "").strip()
        if result.returncode != 0 or not raw_path or "\n" in raw_path:
            raise RuntimeError("Cannot safely resolve common Git metadata directory")
        try:
            common_git_dir = Path(raw_path).resolve(strict=True)
        except OSError as exc:
            raise RuntimeError("Cannot safely resolve common Git metadata directory") from exc
        if not common_git_dir.is_dir():
            raise RuntimeError("Common Git metadata path is not a directory")
        return common_git_dir

    def _detached_rebase_head_ref(
        self,
        worktree_path: Path,
        *,
        common_git_dir: Path,
        timeout: int | None = None,
        shutdown: threading.Event | None = None,
    ) -> str | None:
        """Return a detached worktree's active rebase branch, if present."""
        return _detached_rebase_branch_ref(
            worktree_path,
            common_git_dir=common_git_dir,
            timeout=timeout,
            shutdown=shutdown,
        )

    @staticmethod
    def _worktree_list_command(*, z: bool) -> list[str]:
        """Return the worktree listing command for the selected output form."""
        command = ["git", "worktree", "list", "--porcelain"]
        if z:
            command.append("-z")
        return command

    def _run_worktree_list(
        self,
        *,
        z: bool,
        timeout: int | None,
        shutdown: threading.Event | None,
        log_errors: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        """Run ``git worktree list --porcelain`` with the vetted ``-z`` flag.

        Hosts with Git older than 2.36 reject ``-z``; probe them with this
        runner and retry without it once.
        """
        execution_options = _timeout_kw(timeout)
        if shutdown is not None:
            execution_options["shutdown"] = shutdown
        command = self._worktree_list_command(z=z)
        return run(
            command,
            cwd=self.repo_root,
            capture_output=True,
            log_errors=log_errors,
            **execution_options,
        )

    @staticmethod
    def _parse_worktree_list_z(stdout: str) -> list[dict[str, str]]:
        """Parse NUL-delimited ``worktree list --porcelain -z`` output."""
        worktrees: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for field in stdout.split("\0"):
            if not field:
                if current:
                    worktrees.append(current)
                    current = {}
                continue
            if field.startswith("worktree "):
                current["path"] = field.split(" ", 1)[1]
            elif field.startswith("branch "):
                current["branch"] = field.split(" ", 1)[1]
            elif field.startswith("HEAD "):
                current["commit"] = field.split(" ", 1)[1]
        if current:
            worktrees.append(current)
        return worktrees

    @staticmethod
    def _parse_worktree_list(stdout: str) -> list[dict[str, str]]:
        """Parse newline-delimited ``worktree list --porcelain`` output.

        One record per worktree, records separated by a blank line. Supports
        old hosts without ``-z`` whose paths cannot contain newlines.
        """
        worktrees: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for line in stdout.splitlines():
            if not line:
                if current:
                    worktrees.append(current)
                    current = {}
                continue
            if line.startswith("worktree "):
                current["path"] = line.split(" ", 1)[1]
            elif line.startswith("branch "):
                current["branch"] = line.split(" ", 1)[1]
            elif line.startswith("detached") or line.startswith("locked"):
                continue
            elif line.startswith("HEAD "):
                current["commit"] = line.split(" ", 1)[1]
        if current:
            worktrees.append(current)
        return worktrees

    def list_worktrees(
        self,
        *,
        raise_on_error: bool = False,
        timeout: int | None = None,
        shutdown: threading.Event | None = None,
    ) -> list[dict[str, str]]:
        """List all git worktrees in the repository.

        Args:
            raise_on_error: When True, propagate git/listing failures so callers
                that would otherwise force-remove or collide fail closed.
            timeout: Optional timeout in seconds for the git command.

        Returns:
            List of worktree info dictionaries

        """
        support = self._worktree_list_z_supported
        failure_logged = False
        try:
            if support is True or support is None:
                probe_log_errors = support is not None
                probe_command = self._worktree_list_command(z=True)
                try:
                    result = self._run_worktree_list(
                        z=True,
                        timeout=timeout,
                        shutdown=shutdown,
                        log_errors=probe_log_errors,
                    )
                    self._worktree_list_z_supported = True
                    return self._parse_worktree_list_z(result.stdout)
                except subprocess.TimeoutExpired as exc:
                    if not probe_log_errors:
                        _log_worktree_list_failure(exc, probe_command, self.repo_root)
                    raise
                except subprocess.CalledProcessError as exc:
                    if support is True or exc.returncode != 129:
                        if not probe_log_errors:
                            _log_worktree_list_failure(exc, probe_command, self.repo_root)
                        failure_logged = True
                        raise
                    self._worktree_list_z_supported = False
            # Git older than 2.36 does not accept ``-z``: retry once plain.
            try:
                result = self._run_worktree_list(z=False, timeout=timeout, shutdown=shutdown)
            except subprocess.CalledProcessError:
                failure_logged = True
                raise
            return self._parse_worktree_list(result.stdout)

        except (InterruptedError, subprocess.TimeoutExpired):
            raise
        except Exception as e:
            if not failure_logged:
                logger.error("Failed to list worktrees: %s", e)
            if raise_on_error:
                raise RuntimeError("Failed to list git worktrees") from e
            return []

    def ensure_branch_deleted(self, branch_name: str, *, timeout: int | None = None) -> None:
        """Ensure a branch is deleted from local and remote.

        Args:
            branch_name: Branch name to delete
            timeout: Optional timeout in seconds for each git command.

        """
        # Delete local branch
        try:
            run(
                ["git", "branch", "-D", branch_name],
                cwd=self.repo_root,
                check=False,
                **_timeout_kw(timeout),
            )
            logger.debug("Deleted local branch %s", branch_name)
        except Exception as e:
            logger.warning("Failed to delete local branch %s: %s", branch_name, e)

        # Delete remote branch
        try:
            run(
                ["git", "push", "origin", "--delete", branch_name],
                cwd=self.repo_root,
                check=False,
                **_timeout_kw(timeout),
            )
            logger.debug("Deleted remote branch %s", branch_name)
        except Exception as e:
            logger.warning("Failed to delete remote branch %s: %s", branch_name, e)
