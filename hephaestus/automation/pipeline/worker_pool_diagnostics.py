"""Helpers extracted from worker_pool.py: diagnostics."""

from __future__ import annotations

import hashlib
import logging
import subprocess
import threading
import time
from collections.abc import Iterator
from contextlib import (
    AbstractContextManager,
    contextmanager,
)
from pathlib import Path
from typing import cast

import hephaestus.agents.claude_invoke as claude_invoke
import hephaestus.agents.codex_adapter_admission as codex_adapter_admission
import hephaestus.git.git_utils as git_utils
from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.agents.runtime import (
    requires_codex_implementation_isolation,
    run_agent_text,
    uses_direct_agent_runner,
)
from hephaestus.agents.workspace import (
    DirtyPlanIdentity,
    SourceLane,
    WorkspaceBinding,
    WorkspaceKind,
)
from hephaestus.automation.agent_config import AGENT_COMMIT_MESSAGE
from hephaestus.automation.pipeline.github_jobs import (
    DirtyDirectPrStateRead,
)
from hephaestus.automation.pipeline.jobs import (
    AgentJob,
    DirtyDirectPlanInput,
    validate_job_workspace,
)
from hephaestus.automation.pipeline.repo_intake_cleanup import RepoIntakeCleanupFailure
from hephaestus.automation.review_journal import (
    IssueComment,
    journal_snapshot,
    parse_plan_review_state,
    plan_fingerprint,
)
from hephaestus.git.repo_intake import (
    RepoIntakeManager,
)
from hephaestus.git.source_worktree import (
    FleetAttemptFence,
    SourceWorkspaceError,
    SourceWorkspaceManager,
    _PreparationDeadline,
)


def _cleanup_launch_intake(
    owner_context: AbstractContextManager[None],
    manager: RepoIntakeManager,
) -> RepoIntakeCleanupFailure | None:
    """Remove one launch intake once; report preserved failures."""
    try:
        manager.cleanup()
    except Exception as exc:
        logging.getLogger(__name__).exception("repository-intake cleanup failed; path retained")
        return RepoIntakeCleanupFailure(
            path=str(manager.launch_dir),
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        try:
            owner_context.__exit__(None, None, None)
        except Exception:
            logging.getLogger(__name__).exception("repository-intake owner lock release failed")
    return None


def _invoke_claude_commit_message(
    issue_number: int,
    prompt: str,
    worktree_path: Path,
    agent: str,
    timeout: int,
    model: str,
    pi_dir: Path | None,
) -> str:
    """Run a commit-message request from the approved worker adapter."""

    def remaining_timeout() -> int:
        """Check the active Git operation before session or provider work."""
        remaining_s = cast(float, git_utils.remaining_operation_timeout(timeout))
        if remaining_s < 1:
            raise subprocess.TimeoutExpired("commit-message operation deadline", 0)
        return min(timeout, int(remaining_s))

    timeout = remaining_timeout()
    if (
        requires_codex_implementation_isolation(agent)
        and codex_adapter_admission.host_requires_codex_isolation()
    ):
        # Commit-message turns have no adapter operation. On supported hosts,
        # do not start native Codex against shared host state. The commit
        # helper logs this failure and uses its deterministic fallback.
        raise RuntimeError(
            "Codex commit-message generation uses the deterministic fallback on supported hosts"
        )
    if uses_direct_agent_runner(agent):
        result = run_agent_text(
            agent,
            prompt,
            cwd=worktree_path,
            timeout=timeout,
            model=model,
            sandbox="read-only",
            approval="never",
            execution_request=ExecutionRequest(
                AgentRole.IMPLEMENTER,
                AgentOperation.GIT_MESSAGE,
                SessionLifecycle.ONE_SHOT,
            ),
            pi_dir=pi_dir,
        )
        return (result.stdout or "").strip()
    stdout, _ = claude_invoke.invoke_claude_with_session(
        repo=git_utils.get_repo_slug(worktree_path),
        issue=issue_number,
        agent=AGENT_COMMIT_MESSAGE,
        prompt=prompt,
        model=model,
        cwd=worktree_path,
        timeout=timeout,
        remaining_timeout=remaining_timeout,
        output_format="text",
        allowed_tools="Read,Glob,Grep",
    )
    return (stdout or "").strip()


def _dirty_agent_plan_identity(job: AgentJob) -> DirtyPlanIdentity:
    """Validate frozen plan inputs without using the claim as plan evidence."""
    binding = job.workspace
    if (
        binding is None
        or type(job.issue) is not int
        or job.issue < 1
        or job.issue != binding.item_number
        or job.repo != binding.repository
    ):
        raise SourceWorkspaceError("dirty direct job owner does not match its claim")
    if job.dirty_plan is None:
        raise SourceWorkspaceError("dirty direct job plan is not approved")
    return _dirty_plan_input_identity(job.dirty_plan)


def _dirty_plan_input_identity(plan: DirtyDirectPlanInput) -> DirtyPlanIdentity:
    """Recompute approval identity while retaining plan paths as metadata."""
    if (
        type(plan.revision) is not int
        or plan.revision < 1
        or parse_plan_review_state(plan.review) != "state:plan-go"
    ):
        raise SourceWorkspaceError("dirty direct job plan is not approved")
    return DirtyPlanIdentity(
        plan.revision,
        plan_fingerprint(plan.plan),
        hashlib.sha256(plan.review.encode("utf-8")).hexdigest(),
        plan.allowed_paths,
    )


def _dirty_plan_from_read(receipt: DirtyDirectPrStateRead) -> DirtyDirectPlanInput:
    """Validate complete current plan evidence from the fresh scoped runner."""
    from hephaestus.automation.pipeline.admission import parse_publication_scope_files

    if (
        not receipt.absent
        or receipt.issue_state != "OPEN"
        or bool(set(receipt.issue_labels).intersection({"state:skip", "state:blocked"}))
        or set(receipt.issue_labels).intersection({"state:plan-go", "state:plan-no-go"})
        != {"state:plan-go"}
        or receipt.plan_journal is None
    ):
        raise SourceWorkspaceError("dirty direct current plan evidence is unavailable")
    rows = receipt.plan_journal.thaw()
    if not isinstance(rows, list):
        raise SourceWorkspaceError("dirty direct current plan journal is invalid")
    try:
        comments = [IssueComment(**row) for row in rows if isinstance(row, dict)]
        if len(comments) != len(rows):
            raise ValueError("invalid journal row")
        snapshot = journal_snapshot(comments)
        if not snapshot.current_plan:
            raise SourceWorkspaceError("dirty direct current plan evidence is unavailable")
        if snapshot.current_review_revision is None:
            logging.getLogger(__name__).warning(
                "dirty direct plan review for the current lane carries no revision "
                "marker; binding the review by its text"
            )
        elif snapshot.current_review_revision != snapshot.revision:
            logging.getLogger(__name__).warning(
                "dirty direct plan review revision %s differs from plan revision %s; "
                "binding the review by its text",
                snapshot.current_review_revision,
                snapshot.revision,
            )
        inputs = DirtyDirectPlanInput(
            snapshot.revision,
            snapshot.current_plan,
            snapshot.current_review_revision,
            snapshot.current_review,
            tuple(sorted(parse_publication_scope_files(snapshot.current_plan))),
        )
        _dirty_plan_input_identity(inputs)
        return inputs
    except (TypeError, ValueError, RuntimeError) as exc:
        raise SourceWorkspaceError("dirty direct current plan journal is invalid") from exc


@contextmanager
def _agent_workspace_lease(
    job: AgentJob,
    *,
    deadline_s: float,
    shutdown: threading.Event,
    fleet_fence: FleetAttemptFence | None = None,
) -> Iterator[Path]:
    """Validate a job and hold its source-lane lock for the provider call."""
    binding = job.workspace
    deadline = _PreparationDeadline(deadline_s, time.monotonic, shutdown)
    deadline.remaining()
    if binding is None:
        raise SourceWorkspaceError("agent job requires a workspace binding")
    WorkspaceBinding.from_dict(binding.to_dict())
    if binding.cwd != job.cwd:
        raise SourceWorkspaceError("job cwd does not match its workspace binding")
    if binding.kind is not WorkspaceKind.SOURCE:
        yield validate_job_workspace(job, remaining_timeout=deadline.remaining, shutdown=shutdown)
        return
    if binding.reusable_root is None or binding.repository is None:
        raise RuntimeError("source workspace binding is incomplete")
    manager = SourceWorkspaceManager(
        binding.reusable_root,
        repository=binding.repository,
        base_dir=binding.cwd.parent,
    )
    operation = job.source_operation
    with manager.acquire(
        binding,
        allowed_tools=job.allowed_tools or "",
        dirty_plan_identity=_dirty_agent_plan_identity(job)
        if binding.schema_version == 2
        else None,
        deadline=deadline,
        source_operation=operation,
        **({"fleet_fence": fleet_fence} if fleet_fence is not None else {}),
    ) as leased:
        yield leased


def _validate_source_operation_job(job: AgentJob) -> None:
    """Require the job identity and tool scope for one dirty source operation."""
    operation = job.source_operation
    if operation is None:
        return
    binding = job.workspace
    request = job.execution_request
    expected_operation, tools = {
        "inspect": (AgentOperation.IMPLEMENT_INSPECT, "Read,Glob,Grep"),
        "rebase-conflict": (AgentOperation.REBASE_CONFLICT, "Read,Write,Edit,Glob,Grep"),
        "test-fix": (AgentOperation.TEST_FIX, "Read,Write,Edit,Glob,Grep,Bash"),
    }[operation.kind]
    if (
        binding is None
        or binding.schema_version != 1
        or binding.kind is not WorkspaceKind.SOURCE
        or binding.lane is not SourceLane.IMPLEMENTATION
        or job.issue != binding.item_number
        or binding.repository is None
        or job.repo.casefold()
        not in {binding.repository.casefold(), binding.repository.rsplit("/", 1)[-1].casefold()}
        or request is None
        or request.role is not AgentRole.IMPLEMENTER
        or request.operation is not expected_operation
        or set((job.allowed_tools or "").split(",")) != set(tools.split(","))
        or (operation.kind == "inspect" and job.sandbox != "read-only")
    ):
        raise SourceWorkspaceError("dirty source operation does not match its job")
