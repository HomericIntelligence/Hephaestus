"""Git utility functions for repository operations.

Provides helpers for:
- Repository root discovery
- Repository owner/name detection
- Safe git operations with error handling
- Git lock cleanup
"""

import logging
import os
import re
import shlex
import subprocess
import threading
from collections.abc import Callable, Collection
from pathlib import Path
from typing import Any

import hephaestus.git.runtime as _git_runtime
from hephaestus.constants import agent_git_timeout
from hephaestus.git.commit_runtime import (
    CommitIssueMetadata,
    CommitMessageAgent,
    commit_changes as _commit_changes,
)
from hephaestus.utils.git import _is_full_commit_sha
from hephaestus.utils.retry import retry_with_backoff

logger = logging.getLogger(__name__)

COMMIT_POLICY_REWRITE_EXEC = "git commit --amend --no-edit -S -s --allow-empty"

# Keep the historical patchable/public names while making their compatibility
# re-export role explicit to static analyzers and type checkers.
clear_repo_caches = _git_runtime.clear_repo_caches
get_repo_info = _git_runtime.get_repo_info
get_repo_root = _git_runtime.get_repo_root
get_repo_slug = _git_runtime.get_repo_slug
issue_ref = _git_runtime.issue_ref
pr_ref = _git_runtime.pr_ref
run = _git_runtime.run
operation_deadline = _git_runtime.operation_deadline
remaining_operation_timeout = _git_runtime.remaining_operation_timeout


class BranchPublicationError(RuntimeError):
    """Base error for branch publication with an exact remote lease."""


class BranchPublicationRemoteHeadChangedError(BranchPublicationError):
    """The remote branch no longer has the expected commit."""

    def __init__(
        self,
        message: str = "Branch publication observed a different remote head",
        *,
        failure_kind: str = "remote_head_changed",
    ) -> None:
        """Retain the safe post-failure ownership classification."""
        super().__init__(message)
        self.failure_kind = failure_kind


class BranchPublicationRemoteHeadUnchangedError(BranchPublicationError):
    """Publication failed while the remote branch retained its expected commit."""

    def __init__(
        self,
        message: str = "Branch publication failed while the remote head remained unchanged",
        *,
        failure_kind: str = "remote_head_unchanged",
    ) -> None:
        """Retain the safe local publication-failure classification."""
        super().__init__(message)
        self.failure_kind = failure_kind


class BranchPublicationRemoteProbeError(BranchPublicationError):
    """The remote branch could not be checked after publication failed."""

    def __init__(
        self,
        message: str = "Branch publication failed and the remote head could not be verified",
        *,
        failure_kind: str = "remote_probe_failed",
    ) -> None:
        """Retain whether the authoritative probe failed by timeout or transport."""
        super().__init__(message)
        self.failure_kind = failure_kind


class DirectBranchReservationCollisionError(RuntimeError):
    """An absent-only direct branch reservation found an existing remote ref."""

    def __init__(self, branch_name: str) -> None:
        """Record the ref whose existence was confirmed by the remote probe."""
        self.branch_name = branch_name
        super().__init__(f"Direct-scope branch {branch_name} already exists")


class SigningEnvironmentUnavailableError(RuntimeError):
    """A required controlled signing environment could not be obtained."""


def _timeout_kw(timeout: int | None) -> dict[str, Any]:
    """Return a ``run`` kwargs fragment only when a timeout was provided."""
    return {} if timeout is None else {"timeout": timeout}


_REBASE_STATE_DIRS = ("rebase-merge", "rebase-apply")
_MAX_GIT_REF_LENGTH = 1024


def _detached_rebase_branch_ref(
    worktree_path: Path,
    *,
    common_git_dir: Path,
    runner: Callable[..., subprocess.CompletedProcess[str]] = run,
    timeout: int | None = None,
    shutdown: threading.Event | None = None,
) -> str | None:
    """Return a worktree's active rebase branch, if present.

    The probe is deliberate and read-only: it reads the ``head-name``
    metadata of a rebase in progress and refuses symlinked, escaping, or
    invalid metadata. ``runner`` defaults to the module ``run`` helper so a
    caller with its own controlled Git environment can inject its pathway.
    """
    if not worktree_path.is_dir():
        raise RuntimeError(f"Detached worktree path is unavailable: {worktree_path}")
    discovered: set[str] = set()
    execution_options = _timeout_kw(timeout)
    if shutdown is not None:
        execution_options["shutdown"] = shutdown
    for state_dir in _REBASE_STATE_DIRS:
        result = runner(
            [
                "git",
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                f"{state_dir}/head-name",
            ],
            cwd=worktree_path,
            capture_output=True,
            check=False,
            log_errors=False,
            **execution_options,
        )
        raw_path = (result.stdout or "").strip()
        if result.returncode != 0 or not raw_path or "\n" in raw_path:
            raise RuntimeError(f"Cannot inspect detached worktree metadata: {worktree_path}")
        metadata_path = Path(raw_path)
        if metadata_path.is_symlink():
            raise RuntimeError(f"Rebase metadata path is a symlink: {metadata_path}")
        resolved_path = metadata_path.resolve(strict=False)
        if not resolved_path.is_relative_to(common_git_dir):
            raise RuntimeError(f"Rebase metadata escapes common Git directory: {metadata_path}")
        if not resolved_path.exists():
            continue
        if not resolved_path.is_file() or resolved_path.stat().st_size > _MAX_GIT_REF_LENGTH:
            raise RuntimeError(f"Rebase branch metadata is invalid: {metadata_path}")
        raw_ref = resolved_path.read_text(encoding="utf-8")
        ref = raw_ref.removesuffix("\n")
        if (
            not ref.startswith("refs/heads/")
            or not ref.removeprefix("refs/heads/")
            or len(ref) > _MAX_GIT_REF_LENGTH
            or any(ord(character) < 32 or ord(character) == 127 for character in ref)
        ):
            raise RuntimeError(f"Rebase branch metadata is invalid: {metadata_path}")
        discovered.add(ref)
    if len(discovered) > 1:
        raise RuntimeError(f"Detached worktree has conflicting rebase metadata: {worktree_path}")
    return next(iter(discovered), None)


def issue_auto_impl_branch_name(issue_number: int | str) -> str:
    """Return the canonical branch name for an issue implementation PR."""
    return f"{issue_number}-auto-impl"


def _has_pending_commit_input(
    worktree_path: Path,
    *,
    timeout: int | None,
    git_env: dict[str, str] | None,
    manifest_supplied: bool,
) -> bool:
    """Return whether commit work exists without reading an inspected manifest again."""
    if manifest_supplied:
        return True
    status_kwargs: dict[str, Any] = {
        "capture_output": True,
        **_timeout_kw(timeout),
    }
    if git_env is not None:
        status_kwargs["env"] = git_env
    result = run(
        ["git", "status", "--porcelain"],
        cwd=worktree_path,
        **status_kwargs,
    )
    return bool(result.stdout.strip())


def _commit_helper_kwargs(
    *,
    allowed_paths: Collection[str] | None,
    expected_tree_sha: str | None,
    return_commit_sha: bool,
    agent_model: str | None,
    pi_dir: Path | None,
    timeout: int | None,
    git_message_timeout: int,
    signing_env_factory: Callable[[], dict[str, str]] | None,
    git_env: dict[str, str] | None,
    manifest_supplied: bool,
    expected_add_paths: tuple[str, ...] | None,
    expected_update_paths: tuple[str, ...] | None,
    disable_hooks: bool,
    claude_message_agent: CommitMessageAgent | None,
) -> dict[str, Any]:
    """Build arguments for the product-layer commit helper."""
    kwargs: dict[str, Any] = {
        "allowed_paths": allowed_paths,
        "git_message_timeout": git_message_timeout,
    }
    optional = {
        "expected_tree_sha": expected_tree_sha,
        "agent_model": agent_model,
        "pi_dir": pi_dir,
        "git_timeout": timeout,
        "git_env": git_env,
    }
    kwargs.update({key: value for key, value in optional.items() if value is not None})
    if return_commit_sha:
        kwargs["return_commit_sha"] = True
    if signing_env_factory is not None:
        kwargs["signing_env"] = signing_env_factory()
    if manifest_supplied:
        kwargs["expected_add_paths"] = expected_add_paths
        kwargs["expected_update_paths"] = expected_update_paths
    if disable_hooks:
        kwargs["disable_hooks"] = True
    if claude_message_agent is not None:
        kwargs["claude_message_agent"] = claude_message_agent
    return kwargs


def commit_if_changes(
    issue_number: int,
    worktree_path: Path,
    agent: str = "claude",
    *,
    agent_model: str | None = None,
    pi_dir: Path | None = None,
    committed_log_message: str = "Committed changes for issue #%s",
    allowed_paths: Collection[str] | None = None,
    expected_tree_sha: str | None = None,
    return_commit_sha: bool = False,
    timeout: int | None = None,
    git_message_timeout: int = 1200,
    signing_env_factory: Callable[[], dict[str, str]] | None = None,
    git_env: dict[str, str] | None = None,
    expected_add_paths: tuple[str, ...] | None = None,
    expected_update_paths: tuple[str, ...] | None = None,
    disable_hooks: bool = False,
    issue_title: str = "",
    issue_body: str = "",
    claude_message_agent: CommitMessageAgent | None = None,
) -> bool | str:
    """Commit pending changes in *worktree_path* if the worktree is dirty.

    Args:
        issue_number: GitHub issue number used by the commit helper.
        worktree_path: Path to the git worktree to inspect.
        agent: Agent name forwarded to the commit helper.
        agent_model: Explicit model and reasoning effort forwarded to the
            commit-message helper.
        pi_dir: Operator-global Pi directory for message generation.
        committed_log_message: ``logging`` format string for a successful commit.
        allowed_paths: Optional exact path allowlist forwarded to the commit
            helper. When set, only those porcelain paths may be staged.
        expected_tree_sha: Optional immutable tree required after staging.
        return_commit_sha: Return the exact commit SHA instead of ``True``.
        timeout: Optional timeout in seconds for local git commands.
        signing_env_factory: Optional lazy provider for the controlled Git
            signing environment. It is invoked only after a dirty check.
        git_env: Optional isolated environment for Git inspection and staging.
        expected_add_paths: Bounded inspected paths to add without re-enumeration.
        expected_update_paths: Bounded inspected paths to update without re-enumeration.
        disable_hooks: Disable commit hooks for a host-validated recovery commit.
        issue_title: Issue title captured before the Git job was enqueued.
        issue_body: Issue body captured before the Git job was enqueued.
        claude_message_agent: Host-owned Claude commit-message adapter.

    Returns:
        The exact commit SHA when ``return_commit_sha`` is true. Otherwise,
        return ``True`` when a commit was created or ``False`` for a no-op.

    """
    manifest_supplied = expected_add_paths is not None or expected_update_paths is not None
    if not _has_pending_commit_input(
        worktree_path,
        timeout=timeout,
        git_env=git_env,
        manifest_supplied=manifest_supplied,
    ):
        logger.info("No changes to commit for issue #%s", issue_number)
        return False

    if not isinstance(issue_title, str) or not issue_title.strip():
        raise ValueError("commit issue title is unavailable")
    if not isinstance(issue_body, str):
        raise ValueError("commit issue body is unavailable")

    try:
        commit_kwargs = _commit_helper_kwargs(
            allowed_paths=allowed_paths,
            expected_tree_sha=expected_tree_sha,
            return_commit_sha=return_commit_sha,
            agent_model=agent_model,
            pi_dir=pi_dir,
            timeout=timeout,
            git_message_timeout=git_message_timeout,
            signing_env_factory=signing_env_factory,
            git_env=git_env,
            manifest_supplied=manifest_supplied,
            expected_add_paths=expected_add_paths,
            expected_update_paths=expected_update_paths,
            disable_hooks=disable_hooks,
            claude_message_agent=claude_message_agent,
        )
        committed_sha = _commit_changes(
            CommitIssueMetadata(issue_number, issue_title, issue_body),
            worktree_path,
            agent,
            **commit_kwargs,
        )
        logger.info(committed_log_message, issue_number)
        if return_commit_sha:
            if not isinstance(committed_sha, str):
                raise RuntimeError("Commit helper did not return the committed revision")
            return committed_sha
        return True
    except SigningEnvironmentUnavailableError:
        raise
    except RuntimeError as e:
        logger.warning("Commit skipped for issue #%s: %s", issue_number, e)
        return False


def push_branch(
    branch_name: str,
    worktree_path: Path,
    *,
    source_sha: str | None = None,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
) -> None:
    """Push *branch_name* to ``origin``.

    Args:
        branch_name: Branch name to push.
        worktree_path: Path to the git worktree.
        source_sha: Optional immutable commit to publish to the branch.
        timeout: Optional timeout in seconds for the push.
        env: Optional controlled environment for remote authentication.
        remote_config: Trusted command-scope Git transport configuration.

    Raises:
        RuntimeError: If the push fails.

    """
    if source_sha is not None and not _is_full_commit_sha(source_sha):
        raise RuntimeError("The Git push source commit is invalid")
    source = f"{source_sha}:refs/heads/{branch_name}" if source_sha is not None else branch_name
    try:
        run_kwargs = _timeout_kw(timeout)
        if env is not None:
            run_kwargs["env"] = env
        run(
            ["git", *remote_config, "push", "origin", source],
            cwd=worktree_path,
            **run_kwargs,
        )
        logger.info("Pushed branch %s to origin", branch_name)
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to push branch {branch_name}: {e}") from e


def publish_branch_if_absent(
    branch_name: str,
    source_sha: str,
    worktree_path: Path,
    *,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
) -> None:
    """Publish an exact implementation commit with an absent-only server lease.

    Keep normal hooks. The reservation helper's metadata-only exception does not
    apply to implementation changes.
    """
    if not _is_full_commit_sha(source_sha):
        raise ValueError("The first-publication source commit is invalid.")
    ref = f"refs/heads/{branch_name}"
    run_kwargs = _timeout_kw(timeout)
    if env is not None:
        run_kwargs["env"] = env
    run(["git", "check-ref-format", ref], cwd=worktree_path, **run_kwargs)
    run(
        [
            "git",
            *remote_config,
            "push",
            f"--force-with-lease={ref}:",
            "origin",
            f"{source_sha}:{ref}",
        ],
        cwd=worktree_path,
        **run_kwargs,
    )


def reserve_remote_branch_if_absent(
    branch_name: str,
    base_sha: str,
    repo_root: Path,
    *,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
) -> None:
    """Atomically create ``origin/<branch_name>`` at ``base_sha`` only when absent.

    A direct CLI scope needs a server-side ownership proof before an agent can
    begin writing its deterministic implementation branch.  An empty
    ``--force-with-lease`` expectation makes the receive-pack reject a branch
    that appeared after the caller's local inspection.

    This metadata-only push is the sole automation push that uses
    ``--no-verify``.  It publishes an already-resolved base commit, not agent
    changes, so running a repository pre-push suite cannot validate anything
    new and can make branch claiming depend on ambient checkout artifacts.  The
    later implementation push does not use this exception and remains subject
    to every configured hook.  Git pre-commit hooks are unaffected because
    this function creates no commit.

    Args:
        branch_name: Branch name to reserve.
        base_sha: Exact commit to publish as the initial branch value.
        repo_root: Repository that owns the remote.
        timeout: Optional timeout in seconds for each remote command.
        env: Optional controlled environment for remote authentication.
        remote_config: Trusted command-scope Git transport configuration.

    """
    try:
        run_kwargs = _timeout_kw(timeout)
        if env is not None:
            run_kwargs["env"] = env
        run(
            [
                "git",
                *remote_config,
                "push",
                "--no-verify",
                f"--force-with-lease=refs/heads/{branch_name}:",
                "origin",
                f"{base_sha}:refs/heads/{branch_name}",
            ],
            cwd=repo_root,
            **run_kwargs,
        )
    except subprocess.CalledProcessError as exc:
        if _remote_branch_exists(
            branch_name,
            repo_root,
            timeout=timeout,
            env=env,
            remote_config=remote_config,
        ):
            raise DirectBranchReservationCollisionError(branch_name) from exc
        raise RuntimeError(f"Failed to reserve direct-scope branch {branch_name}: {exc}") from exc


def _remote_branch_exists(
    branch_name: str,
    repo_root: Path,
    *,
    timeout: int | None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
) -> bool:
    """Return whether a remote probe conclusively found ``branch_name``.

    A rejected absent-only lease can mean a competing branch creator, but it
    can also mean authentication, transport, or server trouble.  Only a
    successful post-failure ``ls-remote`` result for the exact ref proves the
    former; every other outcome remains a retriable infrastructure failure.
    """
    expected_ref = f"refs/heads/{branch_name}"
    try:
        run_kwargs = _timeout_kw(timeout)
        if env is not None:
            run_kwargs["env"] = env
        probe = run(
            [
                "git",
                *remote_config,
                "ls-remote",
                "--exit-code",
                "--heads",
                "origin",
                expected_ref,
            ],
            cwd=repo_root,
            check=False,
            log_errors=False,
            **run_kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if probe.returncode != 0:
        return False
    return any(
        line.partition("\t")[2] == expected_ref for line in str(probe.stdout or "").splitlines()
    )


def push_branch_if_remote_matches(
    branch_name: str,
    expected_remote_sha: str,
    worktree_path: Path,
    *,
    source_sha: str | None = None,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
) -> None:
    """Push only an expected fast-forward of a direct-scope reservation.

    The ancestry check prevents a locally rewritten branch from becoming a
    forced update.  The explicit server-side lease then rejects any human or
    competing writer that changed the reservation after admission.

    Args:
        branch_name: Branch name to publish.
        expected_remote_sha: Exact remote value required by the lease.
        worktree_path: Worktree that contains the new commit.
        source_sha: Optional immutable commit to publish to the branch.
        timeout: Optional timeout in seconds for each command.
        env: Optional controlled environment for remote authentication.
        remote_config: Trusted command-scope Git transport configuration.

    """
    if source_sha is not None and not _is_full_commit_sha(source_sha):
        raise RuntimeError("The direct-scope Git push source commit is invalid")
    source = source_sha if source_sha is not None else "HEAD"
    ancestry = run(
        ["git", "merge-base", "--is-ancestor", expected_remote_sha, source],
        cwd=worktree_path,
        check=False,
        **_timeout_kw(timeout),
    )
    if ancestry.returncode != 0:
        raise RuntimeError(
            f"Direct-scope branch {branch_name} is not a fast-forward of its reservation"
        )
    try:
        run_kwargs = _timeout_kw(timeout)
        if env is not None:
            run_kwargs["env"] = env
        run(
            [
                "git",
                *remote_config,
                "push",
                f"--force-with-lease=refs/heads/{branch_name}:{expected_remote_sha}",
                "origin",
                f"{source}:refs/heads/{branch_name}",
            ],
            cwd=worktree_path,
            **run_kwargs,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Failed to publish direct-scope branch {branch_name}: {exc}") from exc


def push_branch_if_observed_remote_matches(
    branch_name: str,
    reservation_base_sha: str,
    observed_remote_sha: str,
    worktree_path: Path,
    *,
    source_sha: str | None = None,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
) -> None:
    """Push a direct-scope branch, leased against its observed remote head.

    A direct writer may legitimately advance its branch past the reservation
    base and observed remote head. Both commits must be ancestors of the source
    so rewritten or divergent history is rejected. The explicit lease pins the
    remote head observed at publication time; it does not establish ancestry.

    Args:
        branch_name: Branch name to publish.
        reservation_base_sha: Original direct-scope reservation base.
        observed_remote_sha: Exact remote value to lease against.
        worktree_path: Worktree that contains the new commits.
        source_sha: Optional immutable commit to publish to the branch.
        timeout: Optional timeout in seconds for each command.
        env: Optional controlled environment for remote authentication.
        remote_config: Trusted command-scope Git transport configuration.

    """
    if not _is_full_commit_sha(reservation_base_sha):
        raise RuntimeError("The direct-scope reservation base commit is invalid")
    if not _is_full_commit_sha(observed_remote_sha):
        raise RuntimeError("The direct-scope observed remote head is invalid")
    if source_sha is not None and not _is_full_commit_sha(source_sha):
        raise RuntimeError("The direct-scope Git push source commit is invalid")
    source = source_sha if source_sha is not None else "HEAD"
    ancestry = run(
        ["git", "merge-base", "--is-ancestor", reservation_base_sha, source],
        cwd=worktree_path,
        check=False,
        **_timeout_kw(timeout),
    )
    if ancestry.returncode != 0:
        raise RuntimeError(
            f"Direct-scope branch {branch_name} is not a fast-forward of its reservation"
        )
    remote_ancestry = run(
        ["git", "merge-base", "--is-ancestor", observed_remote_sha, source],
        cwd=worktree_path,
        check=False,
        **_timeout_kw(timeout),
    )
    if remote_ancestry.returncode != 0:
        raise RuntimeError(
            f"Direct-scope observed remote head is not an ancestor of branch {branch_name}"
        )
    try:
        run_kwargs = _timeout_kw(timeout)
        if env is not None:
            run_kwargs["env"] = env
        run(
            [
                "git",
                *remote_config,
                "push",
                f"--force-with-lease=refs/heads/{branch_name}:{observed_remote_sha}",
                "origin",
                f"{source}:refs/heads/{branch_name}",
            ],
            cwd=worktree_path,
            **run_kwargs,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"Failed to publish direct-scope branch {branch_name}: {exc}") from exc


def delete_reserved_branch_if_unchanged(
    branch_name: str,
    expected_remote_sha: str,
    repo_root: Path,
    *,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
    revalidate_remote: Callable[[], tuple[dict[str, str], tuple[str, ...]]] | None = None,
) -> bool:
    """Delete an unused direct-scope reservation only while it remains ours.

    A stale lease is expected when an external writer took ownership after the
    reservation.  It is reported as ``False`` only after a follow-up ref read
    confirms that the remote no longer points to our expected SHA.  Transport
    and authentication failures raise so callers can retry rather than
    mistaking an unreachable reservation for a safe ownership loss.

    Args:
        branch_name: Reserved branch to delete.
        expected_remote_sha: Exact remote value required by the lease.
        repo_root: Repository that owns the remote.
        timeout: Optional timeout in seconds for each remote command.
        env: Optional controlled environment for remote authentication.
        remote_config: Trusted command-scope Git transport configuration.
        revalidate_remote: Optional provider that revalidates the destination
            after a failed hook-capable push and before the remote probe.

    """
    try:
        run_kwargs = _timeout_kw(timeout)
        if env is not None:
            run_kwargs["env"] = env
        run(
            [
                "git",
                *remote_config,
                "push",
                f"--force-with-lease=refs/heads/{branch_name}:{expected_remote_sha}",
                "origin",
                f":refs/heads/{branch_name}",
            ],
            cwd=repo_root,
            **run_kwargs,
        )
        return True
    except subprocess.CalledProcessError as exc:
        if revalidate_remote is not None:
            env, remote_config = revalidate_remote()
            run_kwargs = _timeout_kw(timeout)
            run_kwargs["env"] = env
        try:
            observed = run(
                [
                    "git",
                    *remote_config,
                    "ls-remote",
                    "--refs",
                    "origin",
                    f"refs/heads/{branch_name}",
                ],
                cwd=repo_root,
                **run_kwargs,
            ).stdout.split()
        except subprocess.CalledProcessError as probe_exc:
            raise RuntimeError(
                f"Failed to release direct-scope branch {branch_name}; "
                "could not verify the remote reservation"
            ) from probe_exc
        if not observed or observed[0] != expected_remote_sha:
            logger.warning(
                "Direct-scope branch %s changed before its reservation could be released",
                branch_name,
            )
            return False
        raise RuntimeError(
            f"Failed to release direct-scope branch {branch_name}; "
            "remote reservation remains unchanged"
        ) from exc


def delete_local_branch_if_unchanged(
    branch_name: str,
    expected_sha: str,
    repo_root: Path,
    *,
    timeout: int | None = None,
) -> bool:
    """Delete a local no-op branch only if it is still at ``expected_sha``.

    The caller holds the shared worktree-metadata lock. It first verifies the
    expected ref value, then uses ``git branch -d`` rather than plumbing ref
    deletion: Git refuses to delete a branch attached to any worktree. A
    changed, absent, or checked-out branch is a safe ``False`` result.
    """
    ref = f"refs/heads/{branch_name}"
    observed = run(
        ["git", "show-ref", "--verify", "--hash", ref],
        cwd=repo_root,
        check=False,
        **_timeout_kw(timeout),
    )
    if observed.returncode == 1 or observed.stdout.strip() != expected_sha:
        return False
    try:
        run(["git", "branch", "-d", branch_name], cwd=repo_root, **_timeout_kw(timeout))
        return True
    except subprocess.CalledProcessError as exc:
        detail = f"{exc.stdout or ''}\n{exc.stderr or ''}".lower()
        if "checked out" in detail or "not fully merged" in detail:
            return False
        raise RuntimeError(
            f"Failed to release local direct-scope branch {branch_name}; ref remains unchanged"
        ) from exc


def push_head_to_branch(
    branch_name: str,
    expected_remote_sha: str,
    worktree_path: Path,
    *,
    source_sha: str,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    remote_config: tuple[str, ...] = (),
    revalidate_remote: Callable[[], tuple[dict[str, str], tuple[str, ...]]] | None = None,
    disable_hooks: bool = False,
    remote: str = "origin",
) -> None:
    """Publish an exact writer commit with the expected remote branch lease.

    The caller supplies the immutable source commit and the expected remote
    commit. After a failed push, read the remote branch to find whether the
    source commit was published or the remote branch changed.

    Set ``disable_hooks`` only for a recovery commit that the host validated.
    This adds a null hook path for one command. Set ``remote`` to a trusted
    literal URL when repository configuration must not select the destination.
    """
    run_kwargs = _timeout_kw(timeout)
    if env is not None:
        run_kwargs["env"] = env
    try:
        command_config = ("-c", f"core.hooksPath={os.devnull}") if disable_hooks else ()
        run(
            [
                "git",
                *command_config,
                *remote_config,
                "push",
                f"--force-with-lease=refs/heads/{branch_name}:{expected_remote_sha}",
                remote,
                f"{source_sha}:refs/heads/{branch_name}",
            ],
            cwd=worktree_path,
            **run_kwargs,
        )
        logger.info(
            "Published the exact source commit to the trusted remote branch %s", branch_name
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        # The rejected push can be a local pre-push-hook failure, transport
        # failure, or a server-side lease rejection.  Never infer which from
        # git's stderr: hook output is untrusted diagnostic content and may
        # contain repository data.  A fresh authoritative ref read classifies
        # only the safe ownership distinction needed by the pipeline.
        if revalidate_remote is not None:
            try:
                env, remote_config = revalidate_remote()
            except subprocess.TimeoutExpired as revalidation_exc:
                raise BranchPublicationRemoteProbeError(
                    failure_kind="timeout"
                ) from revalidation_exc
            except (OSError, RuntimeError, subprocess.SubprocessError) as revalidation_exc:
                raise BranchPublicationRemoteProbeError(
                    failure_kind="transport"
                ) from revalidation_exc
            run_kwargs = _timeout_kw(timeout)
            run_kwargs["env"] = env
        try:
            observed = run(
                [
                    "git",
                    *remote_config,
                    "ls-remote",
                    "--refs",
                    remote,
                    f"refs/heads/{branch_name}",
                ],
                cwd=worktree_path,
                **run_kwargs,
            ).stdout.split()
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as probe_exc:
            raise BranchPublicationRemoteProbeError(
                "Branch publication failed and the remote head could not be verified",
                failure_kind=(
                    "timeout" if isinstance(probe_exc, subprocess.TimeoutExpired) else "transport"
                ),
            ) from probe_exc
        if observed and observed[0] == source_sha:
            # A transport error can arrive after the server accepts the exact
            # source commit. The remote branch already has the required state.
            logger.info("The source commit was published before the push result was lost")
            return
        if not observed or observed[0] != expected_remote_sha:
            raise BranchPublicationRemoteHeadChangedError(
                "Branch publication observed a different remote head",
                failure_kind="lease_drift",
            ) from exc
        if isinstance(exc, subprocess.TimeoutExpired):
            failure_kind = "timeout"
        elif exc.returncode == 1:
            # A local pre-push hook rejection is NOT uniquely identified by
            # ``returncode == 1``: a remote rejection (or another Git failure)
            # can also return 1 while the remote ref remains unchanged.  Git's
            # stderr is deliberately untrusted here, so there is no hook
            # evidence to classify on.  Report the honest unknown category
            # rather than misclassifying a remote/publication failure as a
            # local hook rejection (#2779 keeps these distinct).
            failure_kind = "unknown"
        else:
            failure_kind = "transport"
        raise BranchPublicationRemoteHeadUnchangedError(
            "Branch publication failed while the remote head remained unchanged",
            failure_kind=failure_kind,
        ) from exc


def has_unpushed_commits(
    branch_name: str,
    worktree_path: Path,
    *,
    base_revision: str | None = None,
    timeout: int | None = None,
) -> bool:
    """Return whether ``HEAD`` is ahead of the published or sealed base.

    This is used only by the coordinator-owned commit/push handoff to recover
    an address agent that committed locally despite its prompt.  It performs
    no network operation; worktree synchronization fetched the tracking ref
    before the agent ran.
    """
    remote_ref = f"refs/remotes/origin/{branch_name}"
    remote_probe = run(
        ["git", "rev-parse", "--verify", "--quiet", remote_ref],
        cwd=worktree_path,
        capture_output=True,
        check=False,
        **_timeout_kw(timeout),
    )
    if remote_probe.returncode == 0:
        comparison_base = remote_ref
    elif base_revision is not None:
        comparison_base = base_revision
    else:
        raise RuntimeError("Remote branch is missing and the sealed base is unavailable")
    result = run(
        ["git", "rev-list", "--count", f"{comparison_base}..HEAD"],
        cwd=worktree_path,
        capture_output=True,
        **_timeout_kw(timeout),
    )
    try:
        return int((result.stdout or "0").strip()) > 0
    except ValueError as exc:
        raise RuntimeError(f"Could not count unpushed commits for {branch_name}") from exc


def safe_git_fetch(repo_root: Path, retries: int = 3, *, timeout_s: int | None = None) -> bool:
    """Safely fetch from git remote with retry and exponential backoff.

    Uses the retry_with_backoff decorator for consistent retry behavior
    with jitter to prevent thundering herd problems.

    Args:
        repo_root: Repository root directory
        retries: Number of retry attempts

    Returns:
        True if fetch succeeded, False otherwise

    """

    @retry_with_backoff(
        max_retries=retries,
        initial_delay=1.0,
        backoff_factor=2,
        retry_on=(subprocess.CalledProcessError, subprocess.TimeoutExpired),
        logger=logger.warning,
        jitter=True,
    )
    def _fetch() -> bool:
        run(
            ["git", "fetch", "origin"],
            cwd=repo_root,
            timeout=timeout_s if timeout_s is not None else agent_git_timeout(),
        )
        logger.debug("Git fetch succeeded")
        return True

    try:
        return _fetch()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        logger.error("Git fetch failed after all retries")
        return False


def clean_stale_git_locks(repo_root: Path) -> None:
    """Remove stale git lock files.

    Args:
        repo_root: Repository root directory

    """
    git_dir = repo_root / ".git"
    lock_files = [
        git_dir / "index.lock",
        git_dir / "HEAD.lock",
        git_dir / "refs" / "heads" / "*.lock",
    ]

    for lock_pattern in lock_files:
        if "*" in str(lock_pattern):
            # Handle glob patterns
            parent = lock_pattern.parent
            pattern = lock_pattern.name
            if parent.exists():
                for lock_file in parent.glob(pattern):
                    if lock_file.exists():
                        logger.warning("Removing stale git lock: %s", lock_file)
                        try:
                            lock_file.unlink()
                        except OSError as e:
                            logger.error("Failed to remove lock %s: %s", lock_file, e)
        else:
            # Handle direct paths
            if lock_pattern.exists():
                logger.warning("Removing stale git lock: %s", lock_pattern)
                try:
                    lock_pattern.unlink()
                except OSError as e:
                    logger.error("Failed to remove lock %s: %s", lock_pattern, e)


def get_current_branch(repo_root: Path | None = None, *, timeout: int | None = None) -> str:
    """Get the current git branch name.

    Args:
        repo_root: Repository root (defaults to auto-detect)
        timeout: Optional timeout in seconds for the git command.

    Returns:
        Branch name

    Raises:
        RuntimeError: If unable to determine branch

    """
    if repo_root is None:
        repo_root = get_repo_root()

    try:
        result = run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            check=True,
            **_timeout_kw(timeout),
        )
        return result.stdout.strip()
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to get current branch: {e}") from e


def sync_worktree_to_remote_branch(
    cwd: Path,
    branch: str,
    *,
    remote: str = "origin",
    pr_number: int | None = None,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    fetch_config: tuple[str, ...] = (),
) -> None:
    """Reset ``cwd`` to ``<remote>/<branch>`` so the agent starts from the PR head.

    The worktree may have been created from a stale local branch (e.g.
    ``WorktreeManager`` reused an existing local ref that pointed at the repo's
    old ``main`` tip from a previous run, never noticing that ``origin/<branch>``
    has advanced). Before any agent runs in this worktree, we want HEAD to
    match the PR's actual head on the remote so the agent's commit is built on
    top of the real PR history.

    This runs in two steps in ``cwd``:

    1. ``git fetch <remote> +refs/heads/<branch>:refs/remotes/<remote>/<branch>``
       — materializes the remote-tracking ref so the reset has a current
       target. If that branch ref is unavailable and ``pr_number`` is supplied,
       fetch GitHub's ``refs/pull/N/head`` instead.
    2. ``git reset --hard <remote>/<branch>`` (or ``FETCH_HEAD`` for the pull
       ref fallback) moves HEAD to the PR's actual head.

    The worktree is throwaway (the driver removes it after each issue), so
    ``reset --hard`` is safe here: there is no human work to preserve.

    Args:
        cwd: Worktree path.
        branch: Remote branch name (the PR's head).
        remote: Remote name (default ``origin``).
        pr_number: Optional PR number used to fall back to GitHub's pull ref
            when the head branch is not available on ``remote``.
        timeout: Optional timeout in seconds for each git command.
        env: Optional controlled environment for the fetch and reset commands.
        fetch_config: Trusted Git configuration arguments used only for fetches.

    Raises:
        subprocess.CalledProcessError: If either git command fails. Callers
            should treat this as a hard error — without a synced HEAD the
            subsequent CI-fix push would land on the wrong base.

    """
    logger.info("Syncing worktree at %s to %s/%s before agent run", cwd, remote, branch)
    tracking_ref = f"refs/remotes/{remote}/{branch}"
    run_kwargs = _timeout_kw(timeout)
    if env is not None:
        run_kwargs["env"] = env
    try:
        run(
            [
                "git",
                *fetch_config,
                "fetch",
                remote,
                f"+refs/heads/{branch}:{tracking_ref}",
            ],
            cwd=cwd,
            **run_kwargs,
        )
    except subprocess.CalledProcessError as error:
        if pr_number is None or not _is_missing_remote_ref_error(error):
            raise
        pull_ref = f"refs/pull/{pr_number}/head"
        logger.info(
            "Branch %s is unavailable on %s; syncing worktree at %s from %s",
            branch,
            remote,
            cwd,
            pull_ref,
        )
        run(["git", *fetch_config, "fetch", remote, pull_ref], cwd=cwd, **run_kwargs)
        run(["git", "reset", "--hard", "FETCH_HEAD"], cwd=cwd, **run_kwargs)
        return
    run(["git", "reset", "--hard", f"{remote}/{branch}"], cwd=cwd, **run_kwargs)


def _is_missing_remote_ref_error(error: subprocess.CalledProcessError) -> bool:
    """Return whether a fetch failed because the requested branch ref is absent."""
    diagnostics = "\n".join(
        str(value) for value in (error.stdout, error.stderr) if value is not None
    ).lower()
    return any(
        marker in diagnostics
        for marker in (
            "couldn't find remote ref",
            "could not find remote ref",
            "remote ref does not exist",
        )
    )


def _remove_untracked_files_tracked_by_ref(
    cwd: Path,
    ref: str,
    *,
    timeout: int | None = None,
) -> list[Path]:
    """Remove untracked worktree files whose paths are tracked by ``ref``.

    ``git reset --hard`` intentionally leaves untracked files behind. In reused
    automation worktrees, stale files from a previous failed agent turn can then
    block ``git rebase`` with "untracked working tree files would be overwritten"
    when the base branch has since added those same paths. Deleting only
    untracked files that already exist in the target ref preserves unrelated
    scratch files while unblocking the deterministic rebase path.
    """
    try:
        result = run(
            ["git", "ls-files", "--others", "--exclude-standard", "-z"],
            cwd=cwd,
            log_errors=False,
            **_timeout_kw(timeout),
        )
    except subprocess.CalledProcessError:
        return []

    cwd_resolved = cwd.resolve()
    stdout = result.stdout if isinstance(result.stdout, str) else ""
    removed: list[Path] = []
    for rel in (part for part in stdout.split("\0") if part):
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            logger.warning("Skipping unsafe untracked path before rebase: %s", rel)
            continue
        try:
            run(
                ["git", "cat-file", "-e", f"{ref}:{rel}"],
                cwd=cwd,
                log_errors=False,
                **_timeout_kw(timeout),
            )
        except subprocess.CalledProcessError:
            continue

        target = (cwd / rel_path).resolve()
        try:
            target.relative_to(cwd_resolved)
        except ValueError:
            logger.warning("Skipping untracked path outside worktree before rebase: %s", rel)
            continue
        if not (target.is_file() or target.is_symlink()):
            continue
        target.unlink()
        removed.append(rel_path)

    if removed:
        logger.info(
            "Removed %s stale untracked file(s) tracked by %s before rebase: %s",
            len(removed),
            ref,
            ", ".join(str(path) for path in removed),
        )
    return removed


def _commit_policy_rebase_command(base_ref: str) -> list[str]:
    """Return a rebase command that repairs metadata for replayed commits only.

    Do not amend a commit that the base contains. Thus, an empty replay leaves
    HEAD at the base commit.
    """
    exec_command = (
        f"git merge-base --is-ancestor HEAD {shlex.quote(base_ref)} || {COMMIT_POLICY_REWRITE_EXEC}"
    )
    return [
        "git",
        "rebase",
        "--force-rebase",
        "--empty=drop",
        base_ref,
        "--exec",
        exec_command,
    ]


def is_missing_object_error(exc: subprocess.CalledProcessError) -> bool:
    """Return whether a rebase failed because the object store lacks blobs."""
    parts = [str(exc)]
    for value in (exc.output, exc.stderr):
        if isinstance(value, bytes):
            parts.append(value.decode("utf-8", errors="replace"))
        elif isinstance(value, str):
            parts.append(value)
    text = "\n".join(parts).casefold()
    return "invalid object" in text or "error building trees" in text


def rebase_worktree_onto(  # noqa: C901
    cwd: Path,
    base_branch: str = "main",
    *,
    remote: str = "origin",
    preserve_conflicts: bool = False,
    base_sha: str | None = None,
    timeout: int | None = None,
    env: dict[str, str] | None = None,
    fetch_env: dict[str, str] | None = None,
    fetch_config: tuple[str, ...] = (),
) -> bool:
    """Rebase a worktree and sign each replayed commit.

    Fetch the base unless the caller supplies an exact fetched ``base_sha``.
    Amend only replayed commits. Do not amend commits that the base contains.
    Abort on failure unless ``preserve_conflicts`` is set. With that option,
    leave the rebase paused for the host conflict-resolution process.

    Args:
        cwd: Worktree path.
        base_branch: Base branch name.
        remote: Remote name.
        preserve_conflicts: Leave failed replay state for host continuation.
        base_sha: Exact fetched commit. When set, do not fetch again.
        timeout: Time limit for each Git command, in seconds.
        env: Controlled environment for replay commands.
        fetch_env: Controlled environment for the fetch.
        fetch_config: Trusted Git configuration for the fetch.

    Returns:
        True if the rebase completes. False if replay fails.

    Raises:
        subprocess.CalledProcessError: If the fetch fails.
        ValueError: If the supplied base SHA is invalid.

    """
    base_ref = base_sha or f"{remote}/{base_branch}"
    run_kwargs = _timeout_kw(timeout)
    if env is not None:
        run_kwargs["env"] = env
    fetch_kwargs = _timeout_kw(timeout)
    if fetch_env is not None:
        fetch_kwargs["env"] = fetch_env
    if base_sha is None:
        run(["git", *fetch_config, "fetch", remote, base_branch], cwd=cwd, **fetch_kwargs)
    elif re.fullmatch(r"[0-9a-f]{40}", base_sha) is None:
        raise ValueError("rebase base must be a full commit SHA")
    _remove_untracked_files_tracked_by_ref(cwd, base_ref, timeout=timeout)
    rebase_command = _commit_policy_rebase_command(base_ref)
    try:
        try:
            run(rebase_command, cwd=cwd, **run_kwargs)
        except subprocess.CalledProcessError as exc:
            if not is_missing_object_error(exc):
                raise
            target = base_sha or base_branch
            logger.warning(
                "Rebase at %s hit missing objects; refetching %s/%s and retrying",
                cwd,
                remote,
                target,
            )
            run(["git", "rebase", "--abort"], cwd=cwd, check=False, **run_kwargs)
            fetched = run(
                ["git", *fetch_config, "fetch", "--refetch", "--no-filter", remote, target],
                cwd=cwd,
                check=False,
                **fetch_kwargs,
            )
            if fetched.returncode != 0 and base_sha is not None:
                fetched = run(
                    [
                        "git",
                        *fetch_config,
                        "fetch",
                        "--refetch",
                        "--no-filter",
                        remote,
                        base_branch,
                    ],
                    cwd=cwd,
                    check=False,
                    **fetch_kwargs,
                )
            if fetched.returncode != 0:
                raise
            run(rebase_command, cwd=cwd, **run_kwargs)
        logger.info("Rebased worktree at %s onto %s/%s cleanly", cwd, remote, base_branch)
        return True
    except subprocess.CalledProcessError:
        if base_sha is not None:
            conflicts = run(
                ["git", "diff", "--name-only", "--diff-filter=U", "-z"],
                cwd=cwd,
                **run_kwargs,
            )
            if not conflicts.stdout:
                run(["git", "rebase", "--abort"], cwd=cwd, check=False, **run_kwargs)
                raise
        if not preserve_conflicts:
            # ``check=False`` because an abort error must not mask the original
            # conflict signal.
            run(["git", "rebase", "--abort"], cwd=cwd, check=False, **run_kwargs)
        logger.info(
            "Rebase of worktree at %s onto %s/%s hit conflicts; %s",
            cwd,
            remote,
            base_branch,
            "preserved for host-owned resolution" if preserve_conflicts else "aborted",
        )
        return False


def is_clean_working_tree(repo_root: Path | None = None, *, timeout: int | None = None) -> bool:
    """Check if the working tree is clean (no uncommitted changes).

    Args:
        repo_root: Repository root (defaults to auto-detect)
        timeout: Optional timeout in seconds for the git status probe.

    Returns:
        True if working tree is clean

    """
    if repo_root is None:
        repo_root = get_repo_root()

    try:
        result = run(
            ["git", "status", "--porcelain"],
            cwd=repo_root,
            capture_output=True,
            check=True,
            **_timeout_kw(timeout),
        )
        return len(result.stdout.strip()) == 0
    except subprocess.CalledProcessError:
        return False
