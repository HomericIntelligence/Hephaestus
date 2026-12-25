"""Regression tests for the three wave-campaign fixes.

Covered fixes:
- closed issue with no exact closing PR retries, then finishes pass instead of fail.
- transient git_metadata_lock_unavailable gets a longer budget and backoff.
- an initial-implementation record from an earlier run is treated as absent.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from hephaestus.automation.pipeline.routing import Disposition, StageName, StageOutcome
from hephaestus.automation.pipeline.stage_base import StageContext
from hephaestus.automation.pipeline.stages.planning.planning import (
    _closed_issue_snapshot_outcome,
    _source_workspace_preparation_failure,
)
from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
from hephaestus.automation.pipeline.worker_pool import WorkerPool
from hephaestus.git.source_worktree import (
    SourceWorkspacePreparationCause,
    SourceWorkspacePreparationError,
)


def _item(issue: int = 7) -> WorkItem:
    return WorkItem(
        repo="comet",
        issue=issue,
        kind=ItemKind.ISSUE,
        stage=StageName.PLANNING,
        state="PLAN",
    )


def _ctx(github: Any, *, budget: int | None = None) -> StageContext:
    ctx = MagicMock(spec=StageContext)
    ctx.github = github
    ctx.budget = lambda name: budget if name == "source_workspace" else 2
    return ctx


class _ClosedNoPRGitHub:
    def find_merged_pr_for_issue(self, issue: int) -> int | None:
        return None

    def gh_issue_json(self, issue: int) -> dict[str, Any]:
        return {"number": issue, "state": "CLOSED"}


class _LockedGitHub(_ClosedNoPRGitHub):
    pass


def test_closed_issue_without_pr_retries_then_finishes_pass() -> None:
    """Covered by the wave-campaign fixes."""
    item = _item(3)
    ctx = _ctx(_ClosedNoPRGitHub())
    snapshot = {"number": 3, "state": "CLOSED"}

    outcome = _closed_issue_snapshot_outcome(item, ctx, snapshot)
    assert outcome is not None
    assert outcome.disposition is Disposition.RETRY
    assert item.payload["_closed_issue_discovery_retries"] == 1
    assert item.payload["retry_delay_s"] == 5.0

    item.payload["_closed_issue_discovery_retries"] = 2
    outcome = _closed_issue_snapshot_outcome(item, ctx, snapshot)
    assert outcome is not None
    assert outcome.disposition is Disposition.RETRY

    item.payload["_closed_issue_discovery_retries"] = 3
    outcome = _closed_issue_snapshot_outcome(item, ctx, snapshot)
    assert outcome is not None
    assert outcome.disposition is Disposition.FINISH_PASS
    assert "no exact merged closing PR" in outcome.note


def test_transient_lock_unavailable_gets_extended_budget() -> None:
    """Covered by the wave-campaign fixes."""
    item = _item(5)
    ctx = _ctx(_LockedGitHub(), budget=2)

    cause = SourceWorkspacePreparationCause.GIT_METADATA_LOCK_UNAVAILABLE
    error = SourceWorkspacePreparationError(cause)
    outcome = _source_workspace_preparation_failure(item, ctx, error)
    assert outcome is not None
    assert outcome.disposition is Disposition.RETRY
    assert item.attempts["source_workspace"] == 1
    assert item.payload["retry_delay_s"] == 2.0

    item.attempts["source_workspace"] = 4
    outcome = _source_workspace_preparation_failure(item, ctx, error)
    assert outcome is not None
    assert outcome.disposition is Disposition.RETRY

    item.attempts["source_workspace"] = 6
    outcome = _source_workspace_preparation_failure(item, ctx, error)
    assert outcome is not None
    assert outcome.disposition is Disposition.FINISH_FAIL


def test_transient_lock_unavailable_ignores_budget_override() -> None:
    """Covered by the wave-campaign fixes."""
    item = _item(6)
    ctx = _ctx(_LockedGitHub(), budget=1)

    cause = SourceWorkspacePreparationCause.GIT_METADATA_LOCK_UNAVAILABLE
    error = SourceWorkspacePreparationError(cause)
    outcome = _source_workspace_preparation_failure(item, ctx, error)
    assert outcome is not None
    assert outcome.disposition is Disposition.RETRY
    assert item.attempts["source_workspace"] == 1


def _identity(branch: str = "7-auto-impl") -> dict[str, object]:
    return {
        "format": 1,
        "repository": "comet-test",
        "repository_identity": "comet-test:test",
        "issue_number": 7,
        "branch": branch,
    }


def test_initial_record_from_earlier_run_is_treated_as_absent(tmp_path: Path) -> None:
    """Covered by the wave-campaign fixes."""
    path = tmp_path / "7-implementation-start.json"
    stored = {**_identity("7-auto-impl"), "head_sha": "a" * 40}
    stored["issue_number"] = 99
    path.write_text(json.dumps(stored))

    result = WorkerPool._initial_record_matches(path, _identity("7-auto-impl"))
    assert result is None


def test_initial_record_matching_is_returned(tmp_path: Path) -> None:
    """Covered by the wave-campaign fixes."""
    path = tmp_path / "7-implementation-start.json"
    stored = {**_identity("7-auto-impl"), "head_sha": "a" * 40}
    path.write_text(json.dumps(stored))

    result = WorkerPool._initial_record_matches(path, _identity("7-auto-impl"))
    assert result is not None
    assert result["head_sha"] == "a" * 40


def test_initial_record_branch_mismatch_is_treated_as_absent(tmp_path: Path) -> None:
    """Covered by the wave-campaign fixes."""
    path = tmp_path / "7-implementation-start.json"
    stored = {**_identity("7-auto-impl-other"), "head_sha": "a" * 40}
    path.write_text(json.dumps(stored))

    result = WorkerPool._initial_record_matches(path, _identity("7-auto-impl"))
    assert result is None


def _git(path: Path, *args: str) -> str:
    import subprocess

    result = subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _repository(tmp_path: Path) -> tuple[Path, str, str]:
    """Create a tiny repository with two commits (used by the legacy-lane test)."""
    repo = tmp_path / "repository"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "first")
    first = _git(repo, "rev-parse", "HEAD")
    (repo / "tracked.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-am", "second")
    return repo, first, _git(repo, "rev-parse", "HEAD")


def test_legacy_stable_branch_dirty_continuation_is_claimed(tmp_path: Path) -> None:
    """A legacy stable issue branch can continue its dirty writer lane."""
    import queue
    import threading
    from unittest.mock import patch

    from hephaestus.agents.workspace import SourceLane
    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )
    from hephaestus.git.source_worktree import SourceWorkspaceManager

    repo, _first, head = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="comet")
    manager.prepare(7, SourceLane.IMPLEMENTATION, head, branch="7-auto-impl")
    path = manager.path_for(7, SourceLane.IMPLEMENTATION)
    (path / "tracked.txt").write_text("dirty\n", encoding="utf-8")
    from dataclasses import asdict

    plan = "## Files to Modify\n- `tracked.txt`\n"
    rows = [
        asdict(IssueComment(render_current_plan(plan, revision=1), viewer_did_author=True)),
        asdict(
            IssueComment(
                render_current_review("Review body\nstate:plan-go", revision=1),
                viewer_did_author=True,
            )
        ),
    ]

    class Runner:
        @property
        def gh_timeout(self) -> int:
            return 60

        def run(self, job: object, **kwargs: object) -> DirtyDirectPrStateRead:
            del job, kwargs
            return DirtyDirectPrStateRead(
                repository="LLM360/comet",
                issue_number=7,
                branch="7-auto-impl",
                branch_prs=(),
                issue_pr_number=None,
                plan_journal=FrozenJson.snapshot(rows),
                issue_state="OPEN",
                issue_labels=("state:plan-go",),
            )

    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        lock_dir=tmp_path / "locks",
        github_job_runner=Runner(),
    )
    job = GitJob(
        repo="comet",
        op="claim_dirty_direct_continuation",
        timeout_s=60,
        expected_repository="LLM360/comet",
        kwargs={"issue_number": 7, "repo_root": str(repo)},
    )

    with patch.object(pool, "_read_remote_branch_state", return_value=None):
        result = pool._git_claim_dirty_direct_continuation(job)

    assert result.ok is True
    assert result.value.get("dirty_direct_continuation") is True
    assert result.value.get("branch") == "7-auto-impl"


def test_review_workspace_wait_retries_transient_lock_contention(
    monkeypatch, tmp_path: Path
) -> None:
    """The review stage retries the Git metadata lock instead of poisoning."""
    from hephaestus.automation.pipeline.stages.plan_review import plan_review as pr
    from hephaestus.git.source_worktree import SourceWorkspacePreparationCause

    stage = pr.PlanReviewStage()
    cause = SourceWorkspacePreparationCause.GIT_METADATA_LOCK_UNAVAILABLE

    def unavailable(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise SourceWorkspacePreparationError(cause)

    monkeypatch.setattr(pr, "planning_source_workspace_binding", unavailable)

    item = WorkItem(
        repo="comet",
        issue=9,
        kind=ItemKind.ISSUE,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    ctx = _ctx(_ClosedNoPRGitHub(), budget=2)

    outcome = stage._review_workspace_wait(item, ctx)
    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.RETRY
    assert item.attempts.get("source_workspace") == 1
    assert item.payload["retry_delay_s"] == 2.0

    item.attempts["source_workspace"] = 4
    outcome = stage._review_workspace_wait(item, ctx)
    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.RETRY

    item.attempts["source_workspace"] = 6
    outcome = stage._review_workspace_wait(item, ctx)
    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.FINISH_FAIL
