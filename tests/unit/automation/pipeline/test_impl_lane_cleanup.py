"""Behavior tests for the failed writer-lane teardown."""

from __future__ import annotations

import threading
from dataclasses import replace
from pathlib import Path
from typing import Any

from hephaestus.agents.workspace import SourceLane, WorkspaceBinding
from hephaestus.automation.pipeline.git_cleanup import run_cleanup_job
from hephaestus.automation.pipeline.git_jobs import GitJob, PendingRebaseRecord
from hephaestus.automation.pipeline.host_capabilities import CapabilityRequestTarget
from hephaestus.automation.rebase_recovery import PendingRebaseStore
from hephaestus.git.source_worktree import (
    SourceWorkspaceManager,
    _PreparationDeadline,
)
from tests.unit.automation.test_source_worktree import _git, _repository


def _prepare(tmp_path: Path) -> Any:
    """Create a real checkout and a real implementation lane."""
    repo, _, _ = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="example/project")
    binding = manager.prepare(
        42,
        SourceLane.IMPLEMENTATION,
        _git(repo, "rev-parse", "HEAD"),
        branch="42-auto-impl",
    )
    return repo, manager, binding


def _deadline() -> _PreparationDeadline:
    return _PreparationDeadline(10.0, lambda: 0.0, threading.Event())


def _pending_record(manager: SourceWorkspaceManager, *, issue: int = 42) -> PendingRebaseRecord:
    """Write a real pending-rebase record the teardown must remove."""
    workspace = WorkspaceBinding.source(
        cwd=manager.path_for(issue, SourceLane.IMPLEMENTATION),
        reusable_root=manager.repo_root,
        repository="example/project",
        ownership_key=f"example/project:lane:{issue}:impl",
        item_number=issue,
        lane=SourceLane.IMPLEMENTATION,
        revision="a" * 40,
        generation=1,
        detached=False,
    )
    request = CapabilityRequestTarget(
        "example/project",
        issue,
        None,
        manager.repo_root,
        workspace.cwd,
        "a" * 40,
        "rebase",
        "scratch",
        "f" * 32,
        workspace=workspace,
        generation=1,
    )
    intent = PendingRebaseRecord(
        request=request,
        operation="rebase",
        scheduler_repository="example/project",
        branch="42-auto-impl",
        destination="https://github.com/example/project.git",
        publication_mode="none",
        remote_head_sha=None,
        target_base_sha="b" * 40,
        policy_name="hephaestus-adr-v1",
        phase="intent",
        resulting_workspace=None,
        resulting_tree_sha=None,
    )
    store = PendingRebaseStore(manager.common_dir, deadline=_deadline())
    store.write(intent, expected=None)
    pending = replace(
        intent,
        phase="pending_validation",
        resulting_workspace=replace(workspace, revision="a" * 40, generation=2),
        resulting_tree_sha="d" * 40,
    )
    store.write(pending, expected=intent)
    return pending


def _cleanup_job(repo: Path, worktree: Path) -> GitJob:
    return GitJob(
        repo="example/project",
        op="cleanup_impl_lane",
        timeout_s=60,
        kwargs={
            "worktree_path": str(worktree),
            "repo_root": str(repo),
            "issue_number": 42,
            "expected_branch": "42-auto-impl",
        },
    )


def test_teardown_removes_worktree_receipt_and_pending_rebase_record(
    tmp_path: Path,
) -> None:
    """The teardown removes the worktree, receipt, and pending-rebase record."""
    repo, manager, binding = _prepare(tmp_path)
    record = _pending_record(manager)

    result = run_cleanup_job(_cleanup_job(repo, binding.cwd))

    assert result.ok is True
    assert result.value is None or result.value.get("preserved") is False
    assert not binding.cwd.exists()
    assert manager._read_receipt(42, SourceLane.IMPLEMENTATION) is None
    pending_42 = manager.state_dir / "pending-rebases" / f"42-{record.request.request_id}.json"
    assert not pending_42.exists()
    branches = _git(repo, "branch", "--format=%(refname:short)").splitlines()
    assert "42-auto-impl" in branches  # the PR branch is always kept


def test_teardown_preserves_uncommitted_changes(tmp_path: Path) -> None:
    """Dirty lanes are kept, never removed."""
    repo, manager, binding = _prepare(tmp_path)
    (binding.cwd / "uncommitted.txt").write_text("work in progress\n", encoding="utf-8")

    result = run_cleanup_job(_cleanup_job(repo, binding.cwd))

    assert result.ok is True
    assert isinstance(result.value, dict)
    assert result.value["preserved"] is True
    assert binding.cwd.exists()
    assert manager._read_receipt(42, SourceLane.IMPLEMENTATION) is not None


def test_teardown_preserves_a_moved_head(tmp_path: Path) -> None:
    """A lane committed since the receipt is kept, never removed."""
    repo, manager, binding = _prepare(tmp_path)
    _git(binding.cwd, "config", "user.email", "test@example.invalid")
    _git(binding.cwd, "config", "user.name", "Test User")
    (binding.cwd / "tracked.txt").write_text("new work\n", encoding="utf-8")
    _git(binding.cwd, "add", "tracked.txt")
    _git(binding.cwd, "commit", "-m", "new work")

    result = run_cleanup_job(_cleanup_job(repo, binding.cwd))

    assert result.ok is True
    assert isinstance(result.value, dict)
    assert result.value["preserved"] is True
    assert binding.cwd.exists()
    assert manager._read_receipt(42, SourceLane.IMPLEMENTATION) is not None


def test_discard_records_removes_only_the_named_issue(tmp_path: Path) -> None:
    """Only the named issue's records are discarded."""
    _repo, manager, _binding = _prepare(tmp_path)
    record = _pending_record(manager, issue=42)
    other = _pending_record(manager, issue=99)
    pending_dir = manager.state_dir / "pending-rebases"
    pending_42_before = pending_dir / f"42-{record.request.request_id}.json"
    assert pending_42_before.exists()

    store = PendingRebaseStore(manager.common_dir, deadline=_deadline())
    removed = store.discard_records(42)

    assert removed == 1
    pending_42 = pending_dir / f"42-{record.request.request_id}.json"
    pending_99 = pending_dir / f"99-{other.request.request_id}.json"
    assert not pending_42.exists()
    assert pending_99.exists()
