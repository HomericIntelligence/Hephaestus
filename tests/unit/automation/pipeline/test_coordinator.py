"""Coordinator event-loop tests (epic #1809, #1817).

Covers: quiescence with FakeWorkerPool/FakeStageGitHub, the journal-order
invariant (durable mutation precedes the queue push in one shared trace),
downstream-first drain order, per-repo in-flight cap, zero-work convergence,
the loop budget, the non-blocking rate-budget park, dry-run
asserts-no-submit, poisoned-item isolation, and FAIL_BACK routing.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import stat
import subprocess
import sys
import threading
from collections import deque
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from hephaestus.agents.runtime import AgentRunResult
from hephaestus.agents.workspace import SourceLane
from hephaestus.automation.athena_jobs import AthenaSkillJob
from hephaestus.automation.direct_review_recovery import record_direct_review_recovery
from hephaestus.automation.pipeline import worker_pool as worker_pool_module
from hephaestus.automation.pipeline.admission import PlanFileClaim
from hephaestus.automation.pipeline.coordinator import Coordinator
from hephaestus.automation.pipeline.coordinator_types import (
    _FAIL_BACK_CAP,
    _IMPLEMENTATION_FILE_CLAIMS_PAYLOAD,
    PipelineConfig,
)
from hephaestus.automation.pipeline.direct_scope_keys import (
    DIRECT_SCOPE_BASE_SHA_KEY,
    DIRECT_SCOPE_RESERVATION_KEY,
)
from hephaestus.automation.pipeline.events import RepositoryBusyEvent
from hephaestus.automation.pipeline.github_jobs import (
    GitHubJob,
    MergeWaitCycleCompleted,
    RunMergeWaitCycleRequest,
)
from hephaestus.automation.pipeline.jobs import (
    WORKTREE_MATERIALIZED_KEY,
    AgentJob,
    BuildTestJob,
    GitJob,
    JobHandle,
    JobResult,
)
from hephaestus.automation.pipeline.queues import CompletionQueue
from hephaestus.automation.pipeline.repo_intake_cleanup import RepoIntakeCleanupFailure
from hephaestus.automation.pipeline.routing import (
    Disposition,
    PipelineScope,
    StageName,
    StageOutcome,
)
from hephaestus.automation.pipeline.seeding import SeedEntry
from hephaestus.automation.pipeline.stage_base import JobRequest, Stage
from hephaestus.automation.pipeline.stages.durable_request import PENDING_GITHUB_REQUEST
from hephaestus.automation.pipeline.stages.implementation import DIRTY_RECOVERY_WAIT
from hephaestus.automation.pipeline.work_item import ItemKind, ItemResult, WorkItem
from hephaestus.automation.pipeline.worker_pool import WorkerPool
from hephaestus.automation.state_labels import STATE_NEEDS_PLAN
from hephaestus.git.repo_intake import (
    RepoIntakeError,
    RepoIntakeManager,
)
from hephaestus.git.source_worktree import SourceWorkspaceManager
from hephaestus.resilience import (
    all_circuit_breaker_snapshots,
    get_circuit_breaker,
    reset_all_circuit_breakers,
)
from tests.unit.automation.pipeline.conftest import (
    FakeWorkerPool,
    claim_test_item,
    fake_worker_factories,
    script_source_passes,
)
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub


def _agent_job(repo: str = "repo-a", issue: int = 1) -> AgentJob:
    return AgentJob(
        repo=repo,
        issue=issue,
        agent="claude",
        model="m",
        prompt_builder=lambda **kwargs: "prompt",
        cwd=Path("/tmp"),
        timeout_s=10,
        descr="stub agent job",
    )


def _reject_worker_output(_output: str) -> None:
    """Raise a deterministic parse error for a worker result test."""
    raise ValueError("invalid output")


def _worker_diagnostic_streams(diagnostic_name: str, stream: str) -> tuple[str, str]:
    """Put test output in the selected worker diagnostic stream."""
    if diagnostic_name == "stdout_tail":
        return stream, ""
    return "", stream


def _git(path: Path, *args: str) -> str:
    """Run one test Git command and return its standard output."""
    return subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _writer_repository(tmp_path: Path) -> tuple[Path, str]:
    """Create one local repository and bare origin for writer handoff tests."""
    repo = tmp_path / "writer-repository"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "Test User")
    (repo / "tracked.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "initial")
    revision = _git(repo, "rev-parse", "HEAD")
    remote = tmp_path / "writer-remote.git"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "--set-upstream", "origin", "main")
    return repo, revision


def _complete_rebase_discovery(coordinator: Coordinator, handle: JobHandle, item: WorkItem) -> None:
    """Complete the source read before inspecting the rebase request."""
    assert isinstance(handle.job, GitJob)
    assert handle.job.op == "discover_pending_rebase"
    receipt = item.payload["_impl_source_receipt"]
    assert hasattr(receipt, "to_dict")
    coordinator._handle_completion(
        handle,
        JobResult(
            ok=True,
            value={
                "discovery_request_id": handle.job.kwargs["discovery_request_id"],
                "source_workspace": item.payload["_impl_source_workspace"],
                "source_receipt": receipt.to_dict(),
                "rebase_recovery_candidate": None,
            },
        ),
    )


@dataclass(frozen=True)
class _CallerState:
    """Store the complete caller state that intake must preserve."""

    head: str
    branch: str
    index: str
    tracked_content: bytes
    untracked_content: bytes
    status: str


def _caller_state(repo: Path) -> _CallerState:
    """Capture the caller state that repository intake must not change."""
    return _CallerState(
        head=_git(repo, "rev-parse", "HEAD"),
        branch=_git(repo, "symbolic-ref", "--quiet", "--short", "HEAD"),
        index=_git(repo, "diff", "--cached", "--binary"),
        tracked_content=(repo / "tracked.txt").read_bytes(),
        untracked_content=(repo / "untracked.txt").read_bytes(),
        status=_git(repo, "status", "--porcelain", "--untracked-files=all"),
    )


@dataclass(frozen=True)
class _LocalIntakeGitRunner:
    """Run intake Git operations against a local bare remote."""

    remote: Path

    def __call__(
        self,
        command: list[str],
        *,
        cwd: Path | None = None,
        check: bool = True,
        timeout: int | None = None,
        env: dict[str, str] | None = None,
        log_errors: bool = True,
        input_text: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Replace the GitHub and fetch boundaries with local operations."""
        del log_errors
        if command[0] == "gh":
            return subprocess.CompletedProcess(command, 0, "main\n", "")
        adjusted = list(command)
        if "fetch" in adjusted:
            adjusted[adjusted.index("origin")] = str(self.remote)
        return subprocess.run(
            adjusted,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=check,
            timeout=timeout,
            env=env,
            input=input_text,
        )


class _OrderedWorkerPool(WorkerPool):
    """Record terminal calls around a real worker pool."""

    def __init__(self, *, events: list[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._events = events

    def shutdown(self, *, mark_interrupted: bool = True) -> None:
        """Shut down the real pool and record the completed call."""
        super().shutdown(mark_interrupted=mark_interrupted)
        self._events.append("main_shutdown")

    def cleanup_repo_intakes(self) -> list[RepoIntakeCleanupFailure]:
        """Run real intake cleanup and record the completed call."""
        failures = super().cleanup_repo_intakes()
        self._events.append("main_cleanup")
        return failures


class _OrderedAuxiliaryPool(FakeWorkerPool):
    """Record terminal calls for the auxiliary test lane."""

    def __init__(self, events: list[str]) -> None:
        super().__init__()
        self._events = events

    def shutdown(self, *, mark_interrupted: bool = True) -> None:
        """Shut down the fake lane and record the completed call."""
        super().shutdown(mark_interrupted=mark_interrupted)
        self._events.append("auxiliary_shutdown")


@dataclass(frozen=True)
class _ExitSeed:
    """Select one coordinator exit path for a terminal-lifecycle test."""

    case: str
    coordinator: Coordinator

    def __call__(self) -> int:
        """Set the selected terminal state or raise its fatal error."""
        if self.case == "fatal":
            raise RuntimeError("injected fatal failure")
        if self.case == "interrupt":
            self.coordinator.shutdown.set()
        return 0


@dataclass(frozen=True)
class _SummaryReporter:
    """Record summary publication and its selected failure path."""

    case: str
    events: list[str]

    def __call__(self, *_args: object, **_kwargs: object) -> None:
        """Record the report call or raise its selected error."""
        self.events.append("summary")
        if self.case == "report_failure":
            raise RuntimeError("injected report failure")


class StubStage(Stage):
    """Scripted stage: each step() pops the next scripted StepResult."""

    def __init__(self, *results: Any, enter: Any = None) -> None:
        self.results = deque(results)
        self.enter_result = enter
        self.calls: list[tuple[str, Any]] = []

    def on_enter(self, item: WorkItem, ctx: Any) -> Any:
        self.calls.append(("enter", item.issue or item.repo))
        return self.enter_result

    def step(self, item: WorkItem, ctx: Any) -> Any:
        self.calls.append(("step", item.issue or item.repo))
        if not self.results:
            return StageOutcome(Disposition.FINISH_FAIL, "script exhausted")
        return self.results.popleft()

    def on_job_done(self, item: WorkItem, result: JobResult, ctx: Any) -> None:
        self.calls.append(("job_done", result.ok))


def make_coordinator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    repos: list[str] | None = None,
    issues: list[int] | None = None,
    seed_entries: list[list[SeedEntry]] | None = None,
    loops: int = 1,
    max_workers: int = 1,
    parallel_repos: int = 1,
    dry_run: bool = False,
    serialize_file_overlap: bool = True,
    github: FakeStageGitHub | None = None,
    github_job_runner: Any | None = None,
    enable_learn: bool = True,
    agent: str = "claude",
) -> tuple[Coordinator, FakeWorkerPool, FakeStageGitHub]:
    """Build a Coordinator wired to fakes, with seeding scripted per pass."""
    config = PipelineConfig(
        org="org",
        repos=repos if repos is not None else ["repo-a"],
        issues=issues if issues is not None else [],
        loops=loops,
        max_workers=max_workers,
        parallel_repos=parallel_repos,
        dry_run=dry_run,
        serialize_file_overlap=serialize_file_overlap,
        enable_learn=enable_learn,
        agent=agent,
        projects_dir=tmp_path,
        rate_guard_enabled=False,
    )
    gh = github or FakeStageGitHub()
    pool = FakeWorkerPool(github_job_runner=github_job_runner)
    coordinator = Coordinator(
        config, github=gh, **fake_worker_factories(pool, None), install_signals=False
    )
    script_source_passes(coordinator, monkeypatch, seed_entries or [[]])
    return coordinator, pool, gh


def _issue_item(
    issue: int = 1, stage: StageName = StageName.PLANNING, repo: str = "repo-a"
) -> WorkItem:
    return WorkItem(repo=repo, kind=ItemKind.ISSUE, issue=issue, stage=stage, state="ENTER")


class TestCoordinatorHealth:
    """Cover readiness status transitions from coordinator-owned state."""

    def test_health_snapshot_reports_ok_and_stopping_with_shutdown_precedence(
        self,
        tmp_path: Path,
    ) -> None:
        """Shutdown takes precedence over an otherwise degraded snapshot."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                alert_queue_depth_threshold=0,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator._health_snapshot()["status"] == "ok"

        coordinator.queues[StageName.PLANNING].push(_issue_item(44, StageName.PLANNING))
        assert coordinator._health_snapshot()["status"] == "degraded"

        coordinator.shutdown.set()
        assert coordinator._health_snapshot()["status"] == "stopping"

    @pytest.mark.parametrize("condition", ["queue_depth", "open_breaker", "stalled_ticks"])
    def test_health_snapshot_reports_each_defined_degradation(
        self,
        tmp_path: Path,
        condition: str,
    ) -> None:
        """Each alert condition makes the coordinator not ready."""
        breakers: dict[str, dict[str, Any]] = {}
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                alert_queue_depth_threshold=0,
                circuit_breaker_snapshot_provider=lambda: breakers,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        if condition == "queue_depth":
            coordinator.queues[StageName.PLANNING].push(_issue_item(44, StageName.PLANNING))
        elif condition == "open_breaker":
            breakers["github"] = {"state": "open"}
        else:
            coordinator._stalled_ticks = 3

        assert coordinator._health_snapshot()["status"] == "degraded"

    def test_health_snapshot_recovers_after_degradation_clears(self, tmp_path: Path) -> None:
        """Readiness returns to ok when the active alert condition clears."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                alert_queue_depth_threshold=0,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator.queues[StageName.PLANNING].push(_issue_item(44, StageName.PLANNING))

        assert coordinator._health_snapshot()["status"] == "degraded"

        coordinator.queues[StageName.PLANNING].pop()
        assert coordinator._health_snapshot()["status"] == "ok"

    def test_health_snapshot_reports_snapshot_provider_failure_as_error(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A broken breaker provider is logged but cannot make readiness pass."""

        def failing_provider() -> dict[str, dict[str, Any]]:
            raise RuntimeError("secret breaker failure")

        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                circuit_breaker_snapshot_provider=failing_provider,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        with caplog.at_level(logging.ERROR):
            snapshot = coordinator._health_snapshot()

        assert snapshot["status"] == "error"
        assert snapshot["circuit_breakers"] == {}
        assert snapshot["snapshot_errors"] == ["circuit_breaker_snapshot_provider_failed"]
        assert "secret breaker failure" not in json.dumps(snapshot)
        assert "circuit-breaker snapshot provider failed" in caplog.text


def test_dirty_recovery_completion_is_stored_before_recovery_state_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Coordinator callback order cannot skip the recovery receipt gate."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
    item = _issue_item(2920, StageName.IMPLEMENTATION)
    item.state = "DIRTY_DECISION_WAIT"
    item.pr = 3000
    item.branch = "2920-auto-impl"
    item.worktree = str(tmp_path / "issue-2920")
    item.payload.update(
        {
            "dirty_decision": "COMMIT",
            "dirty_recovery_inflight": True,
            "dirty_recovery_next_state": "REBASE_WAIT",
            "worktree_head_sha": "a" * 40,
        }
    )
    job = GitJob(repo="repo-a", op="recover_dirty_worktree", timeout_s=60)
    handle = JobHandle(job=job, on_done_state=DIRTY_RECOVERY_WAIT)
    claim_test_item(coordinator, item)
    coordinator.in_flight[handle] = item
    coordinator.inflight_per_repo[item.repo] = 1
    receipt = {
        "outcome": "failed",
        "failure_kind": "remote_postflight_drift",
        "action_applied": True,
        "current_head": "b" * 40,
    }

    coordinator._handle_completion(handle, JobResult(ok=False, value=receipt))

    assert item.payload["dirty_recovery_receipt"] == receipt
    assert item.stage is StageName.FINISHED
    assert item.result is not None and item.result.passed is False
    assert item.result.reason == "dirty_recovery_remote_postflight_drift"
    assert "_impl_source_revision" not in item.payload


def test_source_workspace_failure_logs_cause_and_action_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A categorized writer failure logs its hidden drift cause and action once."""
    coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, enable_learn=False)
    item = _issue_item(4024, StageName.IMPLEMENTATION)
    item.state = "WORKTREE_WAIT"
    item.branch = "4024-auto-impl"
    writer = tmp_path / "build" / ".worktrees" / "auto-4024-impl"
    detail = (
        "implementation writer predecessor is invalid because source workspace "
        f"revision drifted and is preserved: {writer}"
    )
    action = (
        f"Preserve the current checkout at {writer}. Restore its branch and HEAD to "
        f"old-writer-branch@{'a' * 40}, or use the approved source-workspace cleanup "
        "after you preserve the work. Then rerun issue #4024."
    )
    job = GitJob(
        repo="repo-a",
        op="create_worktree",
        timeout_s=60,
        kwargs={"issue_number": 4024, "branch_name": item.branch, "source_lane": "impl"},
    )
    handle = JobHandle(job=job, on_done_state="DIRTY_DECISION_WAIT")
    claim_test_item(coordinator, item)
    coordinator.in_flight[handle] = item
    coordinator.inflight_per_repo[item.repo] = 1
    result = JobResult(
        ok=False,
        error="worktree creation failed: writer_transition",
        value={
            "source_workspace_creation_failure": "writer_transition",
            "source_workspace_log_detail": detail,
            "source_workspace_recovery": {
                "kind": "revision_drift",
                "item_number": 4024,
                "path": str(writer),
                "receipt_path": str(writer.parent / "4024-impl.json"),
                "manual_action": action,
            },
        },
    )

    with caplog.at_level(logging.WARNING):
        coordinator._handle_completion(handle, result)

    assert caplog.text.count("source workspace revision drifted and is preserved") == 1
    assert caplog.text.count(action) == 1
    assert "worktree job failed: worktree creation failed: writer_transition" in caplog.text


def test_detailed_source_workspace_error_does_not_duplicate_cause(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A detailed ownership error logs its cause once and the action once."""
    coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, enable_learn=False)
    item = _issue_item(4024, StageName.IMPLEMENTATION)
    item.state = "WORKTREE_WAIT"
    item.branch = "4024-auto-impl"
    writer = tmp_path / "build" / ".worktrees" / "auto-4024-impl"
    cause = (
        "implementation writer predecessor is invalid because source workspace "
        f"revision drifted and is preserved: {writer}"
    )
    action = (
        f"Preserve the current checkout at {writer}. Restore its branch and HEAD to "
        f"old-writer-branch@{'a' * 40}, or use the approved source-workspace cleanup "
        "after you preserve the work. Then rerun issue #4024."
    )
    job = GitJob(
        repo="repo-a",
        op="create_worktree",
        timeout_s=60,
        kwargs={"issue_number": 4024, "branch_name": item.branch, "source_lane": "impl"},
    )
    handle = JobHandle(job=job, on_done_state="DIRTY_DECISION_WAIT")
    claim_test_item(coordinator, item)
    coordinator.in_flight[handle] = item
    coordinator.inflight_per_repo[item.repo] = 1
    result = JobResult(
        ok=False,
        error=f"source_workspace_ownership_unavailable: {cause}",
        value={
            "source_workspace_recovery": {
                "kind": "revision_drift",
                "item_number": 4024,
                "path": str(writer),
                "receipt_path": str(writer.parent / "4024-impl.json"),
                "manual_action": action,
            },
        },
    )

    with caplog.at_level(logging.WARNING):
        coordinator._handle_completion(handle, result)

    assert caplog.text.count(cause) == 1
    assert caplog.text.count(action) == 1


def test_oversized_source_workspace_log_detail_is_omitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Oversized log detail is omitted while the recovery action still logs."""
    coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, enable_learn=False)
    item = _issue_item(4024, StageName.IMPLEMENTATION)
    item.state = "WORKTREE_WAIT"
    item.branch = "4024-auto-impl"
    writer = tmp_path / "build" / ".worktrees" / "auto-4024-impl"
    detail = "oversized source workspace detail: " + "x" * 600
    action = f"Preserve the current checkout at {writer}. Then rerun issue #4024."
    job = GitJob(
        repo="repo-a",
        op="create_worktree",
        timeout_s=60,
        kwargs={"issue_number": 4024, "branch_name": item.branch, "source_lane": "impl"},
    )
    handle = JobHandle(job=job, on_done_state="DIRTY_DECISION_WAIT")
    claim_test_item(coordinator, item)
    coordinator.in_flight[handle] = item
    coordinator.inflight_per_repo[item.repo] = 1
    result = JobResult(
        ok=False,
        error="worktree creation failed: writer_transition",
        value={
            "source_workspace_creation_failure": "writer_transition",
            "source_workspace_log_detail": detail,
            "source_workspace_recovery": {
                "kind": "revision_drift",
                "item_number": 4024,
                "path": str(writer),
                "receipt_path": str(writer.parent / "4024-impl.json"),
                "manual_action": action,
            },
        },
    )

    with caplog.at_level(logging.WARNING):
        coordinator._handle_completion(handle, result)

    assert detail not in caplog.text
    assert caplog.text.count(action) == 1


class TestQuiescence:
    """Full-run tests driving seeded items to the finished ledger."""

    def test_direct_issue_reuses_one_stable_branch_across_source_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Independent sessions select the same issue branch."""
        base_sha = "a" * 40
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[617],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        items = []
        for _ in range(2):
            coordinator = Coordinator(
                config,
                github=FakeStageGitHub(labels=["state:plan-go"]),
                **fake_worker_factories(FakeWorkerPool(), None),
                install_signals=False,
            )
            coordinator._begin_direct_issue_source("repo-a", base_sha)
            assert coordinator._direct_issue_source is not None
            assert coordinator._drain_direct_issue_source() == 1
            items.append(coordinator.queues[StageName.IMPLEMENTATION].snapshot()[0])

        assert [item.branch for item in items] == ["617-auto-impl", "617-auto-impl"]
        assert all(item.payload["_direct_scope_base_sha"] == base_sha for item in items)

    def test_direct_issue_with_open_replacement_pr_does_not_allocate_a_fresh_branch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The exact ``Closes #N`` rediscovery path remains an adopted PR path."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[617],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(labels=["state:plan-go"], open_pr=812),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator._begin_direct_issue_source("repo-a", "a" * 40)

        assert coordinator._drain_direct_issue_source() == 1
        item = coordinator.queues[StageName.PR_REVIEW].snapshot()[0]

        assert item.pr == 812
        assert item.branch == ""
        assert item.payload["existing_pr"] is True

    def test_duplicate_explicit_issue_is_ejected_from_source_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A repeated explicit issue cannot run after its first copy finishes."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[617, 617],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(labels=["state:plan-go"]),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator._begin_direct_issue_source("repo-a", "a" * 40)

        assert coordinator._drain_direct_issue_source() == 1
        assert coordinator._direct_issue_source is None
        assert [item.issue for item in coordinator.items] == [617]

    def test_direct_issue_source_rotates_overlap_and_admits_independent_work(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An overlapping candidate cannot consume worker 2's live-work permit."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[22, 23],
            loops=1,
            max_workers=2,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        plans = {22: {"shared.py"}, 23: {"independent.py"}}
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda issue, **_kwargs: plans[issue],
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(labels=["state:plan-go"]),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        active = _issue_item(21, StageName.IMPLEMENTATION)
        assert coordinator._try_acquire_work_permit(active)
        _fake_in_flight_item(coordinator, active, claimed_files={"shared.py"})
        coordinator._begin_direct_issue_source("repo-a", "a" * 40)

        assert coordinator._drain_direct_issue_source() == 1
        queued = coordinator.queues[StageName.IMPLEMENTATION].snapshot()
        assert [item.issue for item in queued] == [23]
        assert queued[0].payload["_implementation_file_claims"] == {
            (("org", "repo-a"), "independent.py")
        }

    def test_direct_issue_source_caches_unchanged_overlap_block(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blocked cursor is rescanned only after active file claims change."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[22],
            loops=1,
            max_workers=2,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        fetches: list[int] = []

        def planned(issue: int, **_kwargs: Any) -> set[str]:
            fetches.append(issue)
            return {"shared.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            planned,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(labels=["state:plan-go"]),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        active = _issue_item(21, StageName.IMPLEMENTATION)
        assert coordinator._try_acquire_work_permit(active)
        _fake_in_flight_item(coordinator, active, claimed_files={"shared.py"})
        coordinator._begin_direct_issue_source("repo-a", "a" * 40)

        assert coordinator._drain_direct_issue_source() == 0
        assert coordinator._drain_direct_issue_source() == 0
        assert fetches == [22]

        coordinator._park_resumable(active)
        assert coordinator._drain_direct_issue_source() == 1
        assert fetches == [22, 22]

    def test_metrics_server_starts_for_run_and_stops_on_teardown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Coordinator teardown closes the explicit local listener on every normal exit."""
        from hephaestus.observability import server as server_mod

        created: list[object] = []

        class FakeMetricsServer:
            def __init__(self, *args: object, **kwargs: object) -> None:
                del args, kwargs
                self.started = False
                self.stopped = False
                created.append(self)

            def start(self) -> None:
                self.started = True

            def stop(self) -> None:
                self.stopped = True

        monkeypatch.setattr(server_mod, "MetricsHTTPServer", FakeMetricsServer)
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=[],
                loops=1,
                projects_dir=tmp_path,
                metrics_port=9123,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator.run() == 0
        assert len(created) == 1
        assert created[0].started is True  # type: ignore[attr-defined]
        assert created[0].stopped is True  # type: ignore[attr-defined]

    def test_explicit_issue_scope_suppresses_repo_discovery_seed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--issues N scopes the run to N instead of reconstructing the whole repo."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1850],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        gh = FakeStageGitHub(merged_pr=1851, issue_state="CLOSED")

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator.run() == 0
        assert [item.issue for item in coordinator.items] == [1850]
        assert all(item.kind is not ItemKind.REPO for item in coordinator.items)

    def test_zero_work_convergence_exits_before_loop_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """All-terminal seeds produce zero actionable work: exit after one pass."""
        seed = [
            SeedEntry(kind="issue", identifier=5, stage=StageName.FINISHED, reason="PR merged"),
        ]
        coordinator, _, _ = make_coordinator(
            tmp_path, monkeypatch, seed_entries=[seed, seed, seed], loops=5
        )

        exit_code = coordinator.run()

        assert exit_code == 0
        assert coordinator._loops_run == 1  # converged, budget not consumed
        assert len(coordinator.ledger) == 1
        assert coordinator.ledger[0].passed

    def test_loop_budget_bounds_reseeding(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Actionable work each pass re-seeds only up to --loops."""
        seed = [SeedEntry(kind="issue", identifier=7, stage=StageName.PLANNING, reason="r")]
        coordinator, _, _ = make_coordinator(
            tmp_path, monkeypatch, seed_entries=[seed, seed, seed, seed], loops=2
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            StageOutcome(Disposition.SKIP, "skip"),
            StageOutcome(Disposition.SKIP, "skip"),
        )

        exit_code = coordinator.run()

        assert coordinator._loops_run == 2
        assert exit_code == 1  # SKIP counts as non-passing (fail-skip-blocked)
        assert [result.reason for result in coordinator.ledger] == ["skip: skip", "skip: skip"]

    def test_reseed_with_only_repo_seeds_is_zero_work_convergence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Repo pushes do not keep a zero-work reseed alive."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, loops=2)
        coordinator._loops_run = 1
        coordinator._pass_work_count = 1

        def reseed_repo_only() -> int:
            coordinator._pass_work_count = 0
            return 1

        monkeypatch.setattr(coordinator, "_seed_pass", reseed_repo_only)

        assert coordinator._reseed_if_converged() is False
        assert coordinator._loops_run == 2

    def test_poisoned_item_routes_finished_fail_and_loop_survives(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stage exception fails the ITEM, not the loop."""
        seed = [
            SeedEntry(kind="issue", identifier=1, stage=StageName.PLANNING, reason="poison"),
            SeedEntry(kind="issue", identifier=2, stage=StageName.PLAN_REVIEW, reason="ok"),
        ]
        coordinator, _, _ = make_coordinator(
            tmp_path, monkeypatch, seed_entries=[seed], parallel_repos=2
        )

        class PoisonStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                raise RuntimeError("boom")

        coordinator.stages[StageName.PLANNING] = PoisonStage()
        coordinator.stages[StageName.PLAN_REVIEW] = StubStage(
            StageOutcome(Disposition.FINISH_PASS, "fine")
        )

        exit_code = coordinator.run()

        assert exit_code == 1
        reasons = sorted(result.reason for result in coordinator.ledger)
        assert any(reason.startswith("poisoned: boom") for reason in reasons)
        assert any(reason == "fine" for reason in reasons)

    def test_wrapped_comment_journal_failure_parks_instead_of_poisoning(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A wrapped GitHub comment read error retries instead of failing the item."""
        from hephaestus.automation.review_journal import CommentJournalReadError

        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=6165,
            stage=StageName.PLAN_REVIEW,
            state="REVIEW_WAIT",
        )
        cause = subprocess.CalledProcessError(
            1, ["gh", "api", "/repos/org/repo-a/issues/6165/comments"]
        )
        failure = CommentJournalReadError("failed to read issue comments")
        failure.__cause__ = cause

        assert coordinator._park_recoverable_exception(item, failure) is True

        assert item.payload["_recoverable_github_retries"] == 1
        assert coordinator.ledger == []
        assert len(coordinator.timers) == 1

    def test_duplicate_plan_owner_ejection_keeps_run_successful(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A benign duplicate-owner terminal result must not make the run exit 1."""
        seed = [
            SeedEntry(kind="issue", identifier=271, stage=StageName.PLANNING, reason="duplicate")
        ]
        coordinator, _, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            seed_entries=[seed],
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            StageOutcome(
                Disposition.FINISH_PASS,
                "plan is being worked by another pipeline item; ejected from queue",
            )
        )

        assert coordinator.run() == 0
        assert coordinator.ledger == [
            ItemResult(
                passed=True,
                reason="plan is being worked by another pipeline item; ejected from queue",
                final_stage=StageName.PLANNING,
            )
        ]

    def test_issue_seed_with_existing_pr_marks_pr_review_adoption(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue-scoped drive-green input retains its existing-PR provenance."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        entry = SeedEntry(
            kind="issue",
            identifier=601,
            stage=StageName.PR_REVIEW,
            reason="open PR awaiting review",
            pr_number=701,
        )

        item = coordinator._entry_to_item(entry, "repo-a")

        assert item.kind is ItemKind.ISSUE
        assert item.pr == 701
        assert item.payload["existing_pr"] is True

    def test_direct_unlinked_pr_finishes_failed_before_review(self, tmp_path: Path) -> None:
        """A PR number cannot substitute for linked issue requirements."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                prs=[701],
                projects_dir=tmp_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(pr_issue=None),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entries = [
            coordinator._seed_direct_pr_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.prs
        ] + [
            coordinator._seed_direct_issue_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.issues
        ]

        assert len(entries) == 1
        assert entries[0].stage is StageName.FINISHED
        assert entries[0].passed is False
        assert "no linked issue" in entries[0].reason

    def test_direct_pr_metadata_context_enters_checkout_bound_review(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A direct seed needs metadata, not an unverified remote diff."""
        github = FakeStageGitHub(
            pr_issue=700,
            issue_title="Review the migration",
            issue_body="Preserve the requirements context.",
            pr_review_context={
                "pr_description": "Closes #700\n\nCarry review inputs.",
                "pr_head_sha": "a" * 40,
                "pr_base_branch": "main",
            },
        )
        config = PipelineConfig(
            org="org", repos=["repo-a"], prs=[701], projects_dir=tmp_path, rate_guard_enabled=False
        )
        coordinator = Coordinator(
            config,
            github=github,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entries = [
            coordinator._seed_direct_pr_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.prs
        ] + [
            coordinator._seed_direct_issue_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.issues
        ]
        item = coordinator._entry_to_item(entries[0], "repo-a")

        assert entries[0].stage is StageName.PR_REVIEW
        assert item.stage is StageName.PR_REVIEW
        assert item.pr == 701
        assert item.issue == 700
        assert item.payload["issue_title"] == "Review the migration"
        assert item.payload["issue_body"] == "Preserve the requirements context."
        assert item.payload["pr_description"].startswith("Closes #700")
        assert "pr_diff" not in item.payload


def _fake_in_flight_item(
    coordinator: Coordinator,
    item: WorkItem,
    *,
    claimed_files: set[str] | None = None,
) -> JobHandle:
    """Register *item* as in-flight under a synthetic handle (no real submit)."""
    handle = JobHandle(
        job=AgentJob(
            repo=item.repo,
            issue=item.issue or 0,
            agent="claude",
            model="m",
            prompt_builder=lambda **_kw: "p",
            cwd=Path("."),
            timeout_s=1,
        ),
        on_done_state=item.stage,
    )
    claim_test_item(coordinator, item)
    coordinator.in_flight[handle] = item
    if claimed_files:
        repo = (coordinator.config.org, item.repo)
        item.payload["_implementation_file_claims"] = frozenset(
            (repo, path) for path in claimed_files
        )
    coordinator.inflight_per_repo[item.repo] += 1
    return handle


class TestFatalTeardown:
    """Fatal-exception exit must reap the pool + park in-flight items (#2059)."""

    def test_fatal_teardown_keeps_ownership_until_both_lanes_stop(self, tmp_path: Path) -> None:
        """Fatal teardown must not clear ownership while a lane is active."""

        class BlockingShutdownPool(FakeWorkerPool):
            def __init__(self) -> None:
                super().__init__()
                self.shutdown_started = threading.Event()
                self.release_shutdown = threading.Event()

            def shutdown(self, *, mark_interrupted: bool = True) -> None:
                super().shutdown(mark_interrupted=mark_interrupted)
                self.shutdown_started.set()
                assert self.release_shutdown.wait(timeout=2)

        main = BlockingShutdownPool()
        auxiliary = BlockingShutdownPool()
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(main, auxiliary),
            install_signals=False,
        )
        main_item = _issue_item(41, StageName.IMPLEMENTATION)
        _fake_in_flight_item(coordinator, main_item)
        auxiliary_item = _issue_item(42, StageName.LEARNING)
        auxiliary_handle = JobHandle(
            job=GitJob(repo="repo-a", op="remove_worktree", timeout_s=1),
            on_done_state="DONE",
        )
        claim_test_item(coordinator, auxiliary_item)
        coordinator.auxiliary_in_flight[auxiliary_handle] = auxiliary_item
        coordinator._fatal = True

        shutdown_thread = threading.Thread(target=coordinator._shutdown_pool)
        shutdown_thread.start()
        try:
            assert main.shutdown_started.wait(timeout=1)
            assert main_item in coordinator.in_flight.values()
            assert auxiliary_item in coordinator.auxiliary_in_flight.values()
            main.release_shutdown.set()
            assert auxiliary.shutdown_started.wait(timeout=1)
            assert main_item in coordinator.in_flight.values()
            assert auxiliary_item in coordinator.auxiliary_in_flight.values()
        finally:
            main.release_shutdown.set()
            auxiliary.release_shutdown.set()
            shutdown_thread.join(timeout=2)

        assert not shutdown_thread.is_alive()
        assert coordinator.in_flight == {}
        assert coordinator.auxiliary_in_flight == {}

    def test_fatal_exception_shuts_down_pool_and_parks_in_flight(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fatal (non-signal) exit cancels the pool and never leaks in-flight work.

        Before #2059, ``run()``'s finally only reaped on the signal path
        (``self.shutdown`` set), so a fatal exception left the executor and its
        in-flight AgentJob subprocesses running.
        """
        coordinator, pool, _ = make_coordinator(tmp_path, monkeypatch)
        in_flight = _issue_item(42, StageName.IMPLEMENTATION)
        _fake_in_flight_item(coordinator, in_flight)

        def boom() -> None:
            raise RuntimeError("fatal boom")

        # Raise OUTSIDE _run_item's per-item guard so it reaches run()'s except.
        monkeypatch.setattr(coordinator, "_drain_queues", boom)

        exit_code = coordinator.run()

        # Fatal teardown must signal active workers without reporting exit 130.
        assert pool.shutdown_event.is_set()
        assert not coordinator.shutdown.is_set()
        assert coordinator.force_shutdown_event.is_set()
        assert coordinator._fatal is True
        assert exit_code == 1
        # Pool reaped exactly once; in-flight maps cleared.
        assert pool.shutdown_calls == 1
        assert coordinator.in_flight == {}
        assert not coordinator.inflight_per_repo
        # The in-flight item was parked RESUMABLE (never silently dropped).
        assert in_flight.result is not None
        assert not in_flight.result.passed
        assert in_flight.result.reason == "resumable at implementation"

    def test_fatal_during_signal_shutdown_preserves_interrupt_exit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fatal error after an operator signal must keep exit 130."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch)

        def interrupt_then_boom() -> None:
            coordinator.shutdown.set()
            raise RuntimeError("fatal after interrupt")

        monkeypatch.setattr(coordinator, "_seed_pass", interrupt_then_boom)

        assert coordinator.run() == 130
        assert coordinator._fatal is True
        assert coordinator.shutdown.is_set()

    def test_signal_teardown_shuts_down_pool_once(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Signal path + finally must not double-shutdown the pool (idempotent guard)."""
        coordinator, pool, _ = make_coordinator(tmp_path, monkeypatch)
        in_flight = _issue_item(7, StageName.IMPLEMENTATION)
        _fake_in_flight_item(coordinator, in_flight)

        # Trip an immediate (second-signal) shutdown before the first tick's
        # top-of-loop check, so _teardown_immediate runs and breaks the loop.
        original_seed = coordinator._seed_pass

        def seed_then_immediate() -> int:
            pushed = original_seed()
            coordinator._immediate = True
            return pushed

        monkeypatch.setattr(coordinator, "_seed_pass", seed_then_immediate)

        exit_code = coordinator.run()

        assert coordinator.shutdown.is_set()
        assert exit_code == 130  # interrupt
        assert pool.shutdown_calls == 1  # _teardown_immediate + finally == once
        assert coordinator.in_flight == {}
        assert in_flight.result is not None
        assert in_flight.result.reason == "resumable at implementation"


class TestJournalOrder:
    """The durable-mutation-precedes-queue-push invariant, in one shared trace."""

    def test_durable_mutation_precedes_queue_push(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Every push of a mutated item appears AFTER its durable write."""
        seed = [SeedEntry(kind="issue", identifier=9, stage=StageName.PLANNING, reason="r")]
        coordinator, _, gh = make_coordinator(tmp_path, monkeypatch, seed_entries=[seed])

        original_log = gh._log

        def shared_log(name: str, *args: Any) -> None:
            original_log(name, *args)
            coordinator.event_log.append(("mutation", name, args))

        gh._log = shared_log  # type: ignore[method-assign]

        class MutatingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                # Durable write immediately before the ADVANCE outcome that
                # causes the queue push (the house journal-order pattern).
                ctx.github.add_labels(item.issue, ["state:plan-go"])
                return StageOutcome(Disposition.ADVANCE, "go")

        coordinator.stages[StageName.PLANNING] = MutatingStage()
        coordinator.stages[StageName.PLAN_REVIEW] = StubStage(
            StageOutcome(Disposition.FINISH_PASS, "done")
        )

        coordinator.run()

        trace = coordinator.event_log
        mutation_idx = next(
            i for i, entry in enumerate(trace) if entry[:2] == ("mutation", "gh_issue_add_labels")
        )
        push_idx = next(i for i, entry in enumerate(trace) if entry[:2] == ("push", "plan_review"))
        assert mutation_idx < push_idx, f"push preceded durable mutation: {trace}"


class TestDrainOrder:
    """Downstream-first queue draining."""

    def test_downstream_first(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """merge_wait drains before review, planning, and repo."""
        # This test intentionally fills four distinct stages before draining;
        # the coordinator-wide permit budget must be large enough to admit
        # that four-item fixture.
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, max_workers=4)
        for stage in (
            StageName.PLANNING,
            StageName.MERGE_WAIT,
            StageName.PR_REVIEW,
            StageName.REPO,
        ):
            coordinator.stages[stage] = StubStage(StageOutcome(Disposition.FINISH_PASS, "x"))
        coordinator._push_item(_issue_item(1, StageName.PLANNING), StageName.PLANNING, enter=True)
        coordinator._push_item(
            _issue_item(2, StageName.MERGE_WAIT), StageName.MERGE_WAIT, enter=True
        )
        coordinator._push_item(_issue_item(3, StageName.PR_REVIEW), StageName.PR_REVIEW, enter=True)
        repo_item = WorkItem(repo="repo-a", kind=ItemKind.REPO, stage=StageName.REPO)
        coordinator._push_item(repo_item, StageName.REPO, enter=True)
        coordinator.event_log.clear()

        coordinator._drain_queues()

        drained = [entry[1] for entry in coordinator.event_log if entry[0] == "drain"]
        assert drained.index("merge_wait") < drained.index("pr_review")
        assert drained.index("pr_review") < drained.index("planning")
        assert drained.index("planning") < drained.index("repo")


class TestPlanningFairness:
    """PLANNING and IMPLEMENTATION alternate after successful dispatches."""

    @pytest.mark.parametrize("target_stage", [StageName.PLANNING, StageName.IMPLEMENTATION])
    @pytest.mark.parametrize("block_other_stage", [False, True], ids=["empty-peer", "blocked-peer"])
    def test_delay_less_retry_waits_for_next_drain_tick(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        target_stage: StageName,
        block_other_stage: bool,
    ) -> None:
        """One outer tick attempts a delay-less retry once and retains its queue lease."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            serialize_file_overlap=False,
            enable_learn=False,
        )
        other_stage = (
            StageName.IMPLEMENTATION if target_stage is StageName.PLANNING else StageName.PLANNING
        )
        target = _issue_item(1, target_stage)
        blocked = _issue_item(2, other_stage)
        target_stage_runner = StubStage(
            StageOutcome(Disposition.RETRY, "retry next tick"),
            StageOutcome(Disposition.RETRY, "retry next tick"),
            StageOutcome(Disposition.RETRY, "retry next tick"),
            StageOutcome(Disposition.FINISH_PASS, "old loop exhausted the script"),
        )
        coordinator.stages[target_stage] = target_stage_runner
        coordinator.stages[other_stage] = StubStage(StageOutcome(Disposition.FINISH_PASS, "done"))
        assert coordinator._push_item(target, target_stage, enter=True) is True
        if block_other_stage:
            assert coordinator._push_item(blocked, other_stage, enter=True) is True
            admit = coordinator._admit

            def admit_unless_blocked(item: WorkItem) -> bool:
                return item is not blocked and admit(item)

            monkeypatch.setattr(coordinator, "_admit", admit_unless_blocked)

        for tick in range(1, 4):
            coordinator._drain_queues()

            steps = [call for call in target_stage_runner.calls if call[0] == "step"]
            assert steps == [("step", 1)] * tick
            assert coordinator.queues[target_stage].snapshot() == [target]
            assert id(target) not in coordinator._leases
            assert id(target) not in coordinator._pending_handoffs
            assert id(target) in coordinator._live_work_permit_ids
            if block_other_stage:
                assert coordinator.queues[other_stage].snapshot() == [blocked]
                assert id(blocked) not in coordinator._leases

    def test_planning_reserve_and_round_robin_start_planner_at_capacity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The reserve admits one planner without exceeding C main AgentJobs."""
        coordinator, pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=20,
            serialize_file_overlap=False,
            enable_learn=False,
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage(
            *(
                JobRequest(_agent_job(issue=number), on_done_state="VERIFY")
                for number in range(1, 21)
            )
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            JobRequest(_agent_job(issue=21), on_done_state="VERIFY")
        )
        for number in range(1, 21):
            item = _issue_item(number, StageName.IMPLEMENTATION)
            assert coordinator._push_item(item, StageName.IMPLEMENTATION, enter=True) is True
        planner = _issue_item(21, StageName.PLANNING)
        assert coordinator._push_item(planner, StageName.PLANNING, enter=True) is True

        coordinator._drain_queues()

        assert len(pool.submitted) == 20
        assert pool.submitted_claims[1] == ("repo-a#21", "planning")
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 1
        assert coordinator.queues[StageName.PLANNING].snapshot() == []

    def test_fair_turn_persists_across_completion_drained_ticks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ready IMPLEMENTATION retry cannot consume PLANNING's next turn."""
        coordinator, pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=1, enable_learn=False
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage(
            JobRequest(_agent_job(issue=1), on_done_state="VERIFY"),
            StageOutcome(Disposition.RETRY, "retry once"),
            JobRequest(_agent_job(issue=1), on_done_state="VERIFY"),
            StageOutcome(Disposition.FINISH_PASS, "done"),
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            JobRequest(_agent_job(issue=2), on_done_state="VERIFY"),
            StageOutcome(Disposition.FINISH_PASS, "done"),
        )
        implementation = _issue_item(1, StageName.IMPLEMENTATION)
        planner = _issue_item(2, StageName.PLANNING)
        assert coordinator._push_item(implementation, StageName.IMPLEMENTATION, enter=True) is True
        assert coordinator._push_item(planner, StageName.PLANNING, enter=True) is True

        dispatched_stages: list[str] = []
        for _ in range(3):
            coordinator._drain_queues()
            dispatched_stages.extend(stage for _, stage in pool.submitted_claims)
            del pool.submitted_claims[:]
            coordinator._drain_completions()
            if coordinator.timers:
                _deadline, sequence, parked = coordinator.timers[0]
                coordinator.timers[0] = (0.0, sequence, parked)
                coordinator._wake_timers()

        assert dispatched_stages == ["implementation", "planning", "implementation"]

    def test_empty_preferred_stage_does_not_consume_a_turn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dispatching PLANNING with IMPLEMENTATION empty leaves IMPLEMENTATION next."""
        coordinator, pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=1, enable_learn=False
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            JobRequest(_agent_job(issue=1), on_done_state="VERIFY"),
            StageOutcome(Disposition.FINISH_PASS, "done"),
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage(
            JobRequest(_agent_job(issue=2), on_done_state="VERIFY")
        )
        planner = _issue_item(1, StageName.PLANNING)
        assert coordinator._push_item(planner, StageName.PLANNING, enter=True) is True

        coordinator._drain_queues()
        coordinator._drain_completions()
        coordinator._drain_queues()  # Release the terminal PLANNING permit.
        implementation = _issue_item(2, StageName.IMPLEMENTATION)
        assert coordinator._push_item(implementation, StageName.IMPLEMENTATION, enter=True) is True
        coordinator._drain_queues()

        assert [stage for _, stage in pool.submitted_claims] == ["planning", "implementation"]

    def test_overlap_blocked_preferred_stage_does_not_consume_a_turn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An overlap deferral leaves PLANNING eligible without taking IMPLEMENTATION's turn."""
        coordinator, pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            serialize_file_overlap=True,
            enable_learn=False,
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage(
            JobRequest(_agent_job(issue=1), on_done_state="VERIFY"),
            JobRequest(_agent_job(issue=2), on_done_state="VERIFY"),
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            JobRequest(_agent_job(issue=11), on_done_state="VERIFY"),
            StageOutcome(Disposition.FINISH_PASS, "done"),
            JobRequest(_agent_job(issue=12), on_done_state="VERIFY"),
            StageOutcome(Disposition.FINISH_PASS, "done"),
        )
        claim = frozenset({(("org", "repo-a"), "src/shared.py")})
        owner = _issue_item(1, StageName.IMPLEMENTATION)
        owner.payload[_IMPLEMENTATION_FILE_CLAIMS_PAYLOAD] = claim
        assert coordinator._push_item(owner, StageName.IMPLEMENTATION, enter=True)
        assert coordinator._push_item(
            _issue_item(11, StageName.PLANNING), StageName.PLANNING, enter=True
        )
        coordinator._drain_queues()
        # Keep the owner in flight while draining the planner's completion.
        pool.completion_q.get_nowait()
        coordinator._handle_completion(*pool.completion_q.get_nowait())
        coordinator._drain_queues()
        assert [stage for _, stage in pool.submitted_claims] == ["implementation", "planning"]
        assert owner in coordinator.in_flight.values()
        del pool.submitted_claims[:]

        blocked = _issue_item(2, StageName.IMPLEMENTATION)
        blocked.payload[_IMPLEMENTATION_FILE_CLAIMS_PAYLOAD] = claim
        assert coordinator._push_item(blocked, StageName.IMPLEMENTATION, enter=True)
        assert coordinator._push_item(
            _issue_item(12, StageName.PLANNING), StageName.PLANNING, enter=True
        )
        coordinator._drain_queues()

        assert [stage for _, stage in pool.submitted_claims] == ["planning"]
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [blocked]
        del pool.submitted_claims[:]

        owner.payload[_IMPLEMENTATION_FILE_CLAIMS_PAYLOAD] = frozenset()
        coordinator._drain_completions()
        coordinator._drain_queues()

        assert [stage for _, stage in pool.submitted_claims] == ["implementation"]


class TestAdmission:
    """Per-repo in-flight cap via the distinct inflight_per_repo Counter."""

    def test_per_repo_cap_defers_second_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """max_workers=1: the second same-repo item is not admitted."""
        coordinator, pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=1, parallel_repos=2
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            JobRequest(_agent_job(issue=1), on_done_state="VERIFY"),
            JobRequest(_agent_job(issue=2), on_done_state="VERIFY"),
        )
        coordinator._push_item(_issue_item(1), StageName.PLANNING, enter=True)
        coordinator._push_item(_issue_item(2), StageName.PLANNING, enter=True)

        coordinator._drain_queues()

        assert len(pool.submitted) == 1
        assert coordinator.inflight_per_repo["repo-a"] == 1
        assert len(coordinator.queues[StageName.PLANNING]) == 1

    def test_global_work_window_defers_second_repo_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The global work window caps jobs across repositories and stage queues.

        With C=1, a second item in a different stage cannot be admitted while
        the first is in flight. The global permit rejects it before the worker
        admission check, rather than allowing one item per stage queue.
        """
        coordinator, pool, _ = make_coordinator(
            tmp_path, monkeypatch, repos=["repo-a", "repo-b"], max_workers=1
        )
        coordinator.stages[StageName.MERGE_WAIT] = StubStage(
            JobRequest(_agent_job(repo="repo-a", issue=1), on_done_state="V"),
        )
        coordinator.stages[StageName.PR_REVIEW] = StubStage(
            JobRequest(_agent_job(repo="repo-b", issue=2), on_done_state="V"),
        )
        assert (
            coordinator._push_item(_issue_item(1, repo="repo-a"), StageName.MERGE_WAIT, enter=True)
            is True
        )
        assert (
            coordinator._push_item(_issue_item(2, repo="repo-b"), StageName.PR_REVIEW, enter=True)
            is False
        )
        coordinator._drain_queues()

        assert len(pool.submitted) == 1
        assert coordinator.inflight_per_repo["repo-a"] == 1
        assert coordinator.inflight_per_repo["repo-b"] == 0
        assert coordinator.queues[StageName.PR_REVIEW].snapshot() == []


class TestReviewedHeadRestart:
    """A restart removes local proof and requires a fresh review."""


class TestDryRun:
    """Dry-run: stages' JobRequests are logged-and-advanced; _submit asserts."""

    def test_job_request_advances_without_submission(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """[dry-run] a requested job is logged and the item ADVANCEs."""
        seed = [SeedEntry(kind="issue", identifier=3, stage=StageName.PLANNING, reason="r")]
        coordinator, pool, _ = make_coordinator(
            tmp_path, monkeypatch, seed_entries=[seed], dry_run=True
        )
        coordinator.stages[StageName.PLANNING] = StubStage(
            JobRequest(_agent_job(issue=3), on_done_state="VERIFY")
        )
        coordinator.stages[StageName.PLAN_REVIEW] = StubStage(
            StageOutcome(Disposition.FINISH_PASS, "done")
        )

        exit_code = coordinator.run()

        assert exit_code == 0
        assert pool.submitted == []
        assert not any(entry[0] == "submit" for entry in coordinator.event_log)

    def test_submit_asserts_in_dry_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """_submit is guarded by an assert: dry-run must never reach it."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, dry_run=True)
        request = JobRequest(_agent_job(), on_done_state="VERIFY")

        with pytest.raises(AssertionError, match="dry-run must never submit"):
            coordinator._submit(claim_test_item(coordinator, _issue_item(1)), request)

    @pytest.mark.parametrize(
        ("delay", "prefix"),
        [(None, "[dry-run] would retry: "), (30.0, "[dry-run] would wait 30.0s: ")],
    )
    def test_retry_finishes_the_preview_instead_of_stalling(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        delay: float | None,
        prefix: str,
    ) -> None:
        """A preview cannot make the change a retry waits for (#2948)."""
        coordinator, pool, _ = make_coordinator(tmp_path, monkeypatch, dry_run=True)
        item = _issue_item(850)
        if delay is not None:
            item.payload["retry_delay_s"] = delay
        note = f"exclusive {STATE_NEEDS_PLAN} label was not confirmed"

        coordinator._route(
            claim_test_item(coordinator, item), StageOutcome(Disposition.RETRY, note)
        )

        assert item.stage is StageName.FINISHED
        assert item.result is not None
        assert item.result.passed is False
        assert item.result.reason == prefix + note
        assert pool.submitted == []

    def test_dry_run_retry_does_not_starve_the_next_issue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An item that retries on unchanged preview labels still ends (#2948)."""
        seeds = [
            [
                SeedEntry(kind="issue", identifier=850, stage=StageName.PLANNING, reason="r"),
                SeedEntry(kind="issue", identifier=851, stage=StageName.PLANNING, reason="r"),
            ]
        ]
        coordinator, pool, _ = make_coordinator(
            tmp_path, monkeypatch, seed_entries=seeds, dry_run=True
        )
        retry = StageOutcome(
            Disposition.RETRY, f"exclusive {STATE_NEEDS_PLAN} label was not confirmed"
        )
        coordinator.stages[StageName.PLANNING] = StubStage(retry, retry)

        exit_code = coordinator.run()

        # A preview that cannot proceed is not a pass, so the run reports it.
        assert exit_code == 1
        assert pool.submitted == []
        assert len(coordinator.ledger) == 2
        assert all(
            result.reason.startswith("[dry-run] would retry: ") for result in coordinator.ledger
        )
        assert all(STATE_NEEDS_PLAN in result.reason for result in coordinator.ledger)


class TestFailBackRouting:
    """The Disposition->action table's FAIL_BACK rows."""

    def test_diagnostic_failure_reason_is_durable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A raw worker failure becomes one safe durable terminal reason."""
        del monkeypatch
        event_log_path = tmp_path / "pipeline-events.jsonl"
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        item = _issue_item(2797, StageName.IMPLEMENTATION)
        item.state = "REBASE_WAIT"
        credential_value = "DIAGNOSTIC_" + "VALUE"
        job = GitJob(repo="repo-a", op="rebase", timeout_s=60)
        handle = JobHandle(job=job, on_done_state="REBASE_WAIT")
        claim_test_item(coordinator, item)
        coordinator.in_flight[handle] = item
        coordinator.inflight_per_repo[item.repo] = 1

        coordinator._handle_completion(
            handle,
            JobResult(
                ok=False,
                error="publish failed: transport failure",
                value={
                    "failure_kind": "publish_transport_failed",
                    "publication_failure_diagnostic": {
                        "failure_kind": "publication",
                        "phase": "push",
                        "head_sha": "a" * 40,
                        "returncode": 1,
                        "exception_class": "CalledProcessError",
                        "remote_state": "unchanged",
                    },
                },
                stderr_tail=f"hook rejected api_key={credential_value}",
            ),
        )

        assert item.result is not None
        assert item.result.reason.startswith("implementation_rebase_failed: ")
        assert "failure_kind=publication" in item.result.reason
        assert "stderr=hook rejected api_key=<redacted>" in item.result.reason
        assert credential_value not in item.result.reason
        assert len(item.result.reason) <= 500
        event_text = event_log_path.read_text()
        assert credential_value not in event_text
        assert "api_key=<redacted>" in event_text

    def test_merge_admission_outcome_is_journaled_before_apply(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The merge admission outcome and evidence are recorded in the complete event."""
        del monkeypatch
        event_log_path = tmp_path / "pipeline-events.jsonl"
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        item = _issue_item(3186, StageName.MERGE_WAIT)
        item.pr = 42
        item.state = "MERGE_APPLY"
        item.payload["reviewed_pr_head_sha"] = "a" * 40
        import threading

        request = RunMergeWaitCycleRequest(
            issue_number=3186,
            pr_number=42,
            deadline_s=60.0,
            cancellation=threading.Event(),
        )
        item.payload[PENDING_GITHUB_REQUEST] = request
        receipt = MergeWaitCycleCompleted(
            request=request,
            outcome="auto_merge_enabled",
            attempted=True,
        )
        item.payload["_merge_wait_cycle_receipt"] = receipt

        job = GitHubJob(
            repo="repo-a",
            repo_root=Path(tmp_path),
            request=request,
            descr="merge_wait_admission_cycle",
        )
        handle = JobHandle(job=job, on_done_state="MERGE_APPLY")
        claim_test_item(coordinator, item)
        coordinator.in_flight[handle] = item
        coordinator.inflight_per_repo[item.repo] = 1

        coordinator._handle_completion(
            handle,
            JobResult(
                ok=True,
                value=receipt,
            ),
        )

        # The complete event should contain the merge_admission fields
        event_text = event_log_path.read_text()
        assert "merge_admission" in event_text
        assert "auto_merge_enabled" in event_text
        assert "attempted" in event_text
        # No raw GitHub payload should appear
        assert "headRefOid" not in event_text

    def test_merge_wait_late_thread_stand_down_is_terminal_not_rerouted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stale-ownership handoff must never enter an automatic label path."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(3, StageName.MERGE_WAIT)
        item.pr = 12
        item.state = "MERGE"

        coordinator._push_item(item, StageName.MERGE_WAIT, enter=False)
        coordinator._route(
            claim_test_item(coordinator, item),
            StageOutcome(Disposition.FINISH_FAIL, "unresolved_review_threads"),
        )

        assert item.stage is StageName.FINISHED
        assert item.result is not None
        assert item.result.reason == "unresolved_review_threads"
        assert not coordinator.queues[StageName.PR_REVIEW]

    def test_named_reason_routes_to_mapped_stage(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """pr_review FAIL_BACK(agent_error) regresses to implementation."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(4, StageName.PR_REVIEW)
        coordinator._push_item(item, StageName.PR_REVIEW, enter=False)
        coordinator.event_log.clear()

        coordinator._route(
            claim_test_item(coordinator, item), StageOutcome(Disposition.FAIL_BACK, "agent_error")
        )

        assert item.stage is StageName.IMPLEMENTATION
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 1

    def test_changed_plan_fail_back_forces_a_new_planning_epoch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The coordinator keeps plan drift through the planning handoff."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(4, StageName.PLAN_REVIEW)
        coordinator._push_item(item, StageName.PLAN_REVIEW, enter=False)

        coordinator._route(
            claim_test_item(coordinator, item),
            StageOutcome(Disposition.FAIL_BACK, "plan_changed"),
        )

        assert item.stage is StageName.PLANNING
        assert len(coordinator.queues[StageName.PLANNING]) == 1
        assert item.payload["update_plan_required"] is True

    def test_a_thread_blocked_merge_routes_back_to_review(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A merge GitHub blocks on open review threads returns to review."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(5, StageName.MERGE_WAIT)
        item.pr = 13
        item.state = "MERGE"
        coordinator._push_item(item, StageName.MERGE_WAIT, enter=False)

        coordinator._route(
            claim_test_item(coordinator, item),
            StageOutcome(Disposition.FAIL_BACK, "merge_blocked_by_unresolved_threads"),
        )

        assert item.stage is StageName.PR_REVIEW
        assert len(coordinator.queues[StageName.PR_REVIEW]) == 1
        assert item.state == "ENTER"

    def test_empty_pr_diff_routes_to_substantive_implementation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The empty-diff review guard must reach the marker's consumer."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(4, StageName.PR_REVIEW)
        item.payload["empty_diff_reimplementation"] = True
        coordinator._push_item(item, StageName.PR_REVIEW, enter=False)

        coordinator._route(
            claim_test_item(coordinator, item), StageOutcome(Disposition.FAIL_BACK, "empty_pr_diff")
        )

        assert item.stage is StageName.IMPLEMENTATION
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 1
        assert item.payload["empty_diff_reimplementation"] is True

    def test_unknown_reason_uses_default_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unmapped reason falls back to the '*' target."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(5, StageName.PLANNING)

        coordinator._route(
            claim_test_item(coordinator, item), StageOutcome(Disposition.FAIL_BACK, "mystery")
        )

        # planning "*" -> finished(fail)
        assert item.stage is StageName.FINISHED
        assert item.result is not None and not item.result.passed

    def test_stage_absent_from_route_table_finishes_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A poisoned item whose stage is not in the run's routes finishes failed (#2294).

        Under a partial ``--stages`` scope, ``trimmed_routes`` can omit
        ``StageName.REPO`` even though the seeder always pushes a REPO item.
        Routing a poisoned REPO item must fail closed to the sink, not raise
        ``KeyError`` and crash the whole run.
        """
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        # Simulate a scope-trimmed route table with no REPO entry. Assign a
        # fresh copy so the module-level ROUTES dict (aliased by the default
        # unscoped path) is never mutated across tests.
        coordinator._routes = {
            s: r for s, r in coordinator._routes.items() if s is not StageName.REPO
        }
        item = WorkItem(
            repo="repo-a", kind=ItemKind.REPO, issue=None, stage=StageName.REPO, state="ENTER"
        )

        coordinator._route(
            claim_test_item(coordinator, item),
            StageOutcome(Disposition.FINISH_FAIL, "poisoned: boom"),
        )

        assert item.stage is StageName.FINISHED
        assert item.result is not None and not item.result.passed
        assert "poisoned: boom" in item.result.reason

    def test_dirty_recovery_failure_routes_to_finished_with_worktree_evidence(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Coordinator routing retains partial recovery evidence for Finished."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(2920, StageName.IMPLEMENTATION)
        item.worktree = str(tmp_path / "issue-2920")
        receipt = {
            "outcome": "failed",
            "failure_kind": "remote_postflight_drift",
            "action_applied": True,
            "current_head": "b" * 40,
        }
        item.payload["dirty_recovery_receipt"] = receipt

        coordinator._route(
            claim_test_item(coordinator, item),
            StageOutcome(
                Disposition.FINISH_FAIL,
                "dirty_recovery_remote_postflight_drift",
            ),
        )

        assert item.stage is StageName.FINISHED
        assert item.worktree == str(tmp_path / "issue-2920")
        assert item.payload["dirty_recovery_receipt"] == receipt
        assert item.result is not None and item.result.passed is False

    def test_dry_run_fail_back_finishes_instead_of_regressing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dry-run FAIL_BACK finishes with the would-regress note.

        Dry-run cannot write gate labels, so a real regression would
        ping-pong until the safety cap while burning live reads.
        """
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, dry_run=True)
        item = _issue_item(7, StageName.IMPLEMENTATION)

        coordinator._route(
            claim_test_item(coordinator, item), StageOutcome(Disposition.FAIL_BACK, "plan_not_go")
        )

        assert item.stage is StageName.FINISHED
        assert item.result is not None
        assert item.result.reason == "[dry-run] would fail_back: plan_not_go"

    def test_fail_back_safety_cap_terminates_cycles(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A pathological regress cycle terminates at the global cap."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(6, StageName.PR_REVIEW)
        item.payload["_fail_backs"] = _FAIL_BACK_CAP

        coordinator._route(
            claim_test_item(coordinator, item), StageOutcome(Disposition.FAIL_BACK, "agent_error")
        )

        assert item.stage is StageName.FINISHED
        assert item.result is not None
        assert "safety cap" in item.result.reason


class TestImplementationAdmission:
    """Topological order + file-overlap reuse for the implementation queue."""

    def test_direct_writer_completion_dispatches_implementation_agent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A promoted direct writer reaches the bound implementation agent."""
        repo, base_revision = _writer_repository(tmp_path)
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            serialize_file_overlap=False,
        )
        nonce = "b" * 32
        branch = f"7-auto-impl-direct-{nonce}"
        source_manager = SourceWorkspaceManager(repo, repository="repo-a")
        binding = source_manager.prepare_bounded(
            7, SourceLane.IMPLEMENTATION, base_revision, branch=branch
        )
        writer_path = binding.cwd
        receipt = source_manager._require_receipt(7, SourceLane.IMPLEMENTATION)
        prepare_source = MagicMock(wraps=source_manager.prepare_bounded)
        monkeypatch.setattr(source_manager, "prepare_bounded", prepare_source)
        item = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=7,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=branch,
            payload={
                DIRECT_SCOPE_BASE_SHA_KEY: base_revision,
                "issue_title": "Promote the direct writer",
                "issue_body": "Dispatch from the promoted workspace.",
            },
        )
        paths = coordinator._ctx_for(item).paths
        paths.repo_root = repo
        paths.source_workspaces = source_manager
        worktree_job = GitJob(
            repo="repo-a",
            op="create_worktree",
            timeout_s=60,
            kwargs={
                "issue_number": 7,
                "branch_name": branch,
                "repo_root": str(repo),
                "source_lane": "impl",
                "base_sha": base_revision,
                "direct_worktree_nonce": nonce,
            },
        )
        worktree_handle = JobHandle(
            job=worktree_job,
            on_done_state="DIRTY_DECISION_WAIT",
        )
        claim_test_item(coordinator, item)
        coordinator.in_flight[worktree_handle] = item
        coordinator.inflight_per_repo[item.repo] = 1

        coordinator._handle_completion(
            worktree_handle,
            JobResult(
                ok=True,
                value={
                    "path": str(writer_path),
                    "impl_source_revision": base_revision,
                    "source_workspace": binding.to_dict(),
                    "source_receipt": receipt.to_dict(),
                    "direct_scope_reservation": {
                        "branch": branch,
                        "base_sha": base_revision,
                    },
                },
            ),
        )

        assert item.worktree == str(writer_path)
        assert item.payload["_impl_source_revision"] == base_revision
        assert item.payload["_impl_source_workspace"] == binding.to_dict()
        assert item.payload["_impl_source_receipt"] == receipt
        assert item.payload[DIRECT_SCOPE_RESERVATION_KEY] == {
            "branch": branch,
            "base_sha": base_revision,
            "created_by_this_attempt": False,
        }
        discovery_handle, _discovery_result = coordinator.completion_q.get_nowait()
        _complete_rebase_discovery(coordinator, discovery_handle, item)
        rebase_handle, _rebase_result = coordinator.completion_q.get_nowait()
        assert isinstance(rebase_handle.job, GitJob)
        assert rebase_handle.job.op == "rebase"
        coordinator._handle_completion(
            rebase_handle,
            JobResult(
                ok=True,
                value={
                    "head_sha": item.payload["_impl_source_revision"],
                    "implementation_started": True,
                    "direct_scope_reservation": item.payload.get(DIRECT_SCOPE_RESERVATION_KEY),
                },
            ),
        )

        advice_handle, advice_result = coordinator.completion_q.get_nowait()
        assert coordinator.in_flight[advice_handle] is item
        assert isinstance(advice_handle.job, AthenaSkillJob)
        assert advice_handle.job.request.workspace == binding
        assert advice_handle.job.request.cwd == writer_path

        coordinator._handle_completion(advice_handle, advice_result)

        implementation_handle = next(iter(coordinator.in_flight))
        assert isinstance(implementation_handle.job, AgentJob)
        assert implementation_handle.job.descr == "implement"
        assert implementation_handle.job.issue == 7
        assert implementation_handle.job.cwd == writer_path
        assert implementation_handle.job.workspace == binding
        assert implementation_handle.job.workspace.revision == base_revision
        assert item.payload["_impl_source_receipt"] == receipt
        assert source_manager._require_receipt(7, SourceLane.IMPLEMENTATION) == receipt
        prepare_source.assert_not_called()
        assert item.state == "IMPLEMENT_WAIT"
        assert item.result is None

    def test_restarted_direct_writer_reaches_implementation_agent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        require_git_worktree_list_z: None,
    ) -> None:
        """A real direct-writer restart reaches the implementation request."""
        repo, revision = _writer_repository(tmp_path)
        first_branch = f"7-auto-impl-direct-{'a' * 32}"
        second_branch = f"7-auto-impl-direct-{'b' * 32}"
        completion_q: CompletionQueue = queue.Queue()
        worker = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=completion_q,
            lock_dir=tmp_path / "locks",
        )
        remote_git_env = worker_pool_module._controlled_git_env()
        first_job = GitJob(
            repo="repo-a",
            op="create_worktree",
            timeout_s=60,
            expected_repository="org/repo-a",
            kwargs={
                "issue_number": 7,
                "branch_name": first_branch,
                "repo_root": str(repo),
                "source_lane": "impl",
                "base_sha": revision,
                "direct_worktree_nonce": "a" * 32,
            },
        )
        second_job = GitJob(
            repo="repo-a",
            op="create_worktree",
            timeout_s=60,
            expected_repository="org/repo-a",
            kwargs={
                "issue_number": 7,
                "branch_name": second_branch,
                "repo_root": str(repo),
                "source_lane": "impl",
                "base_sha": revision,
                "direct_worktree_nonce": "b" * 32,
            },
        )
        try:
            with patch.object(
                worker,
                "_authenticated_remote_git_configuration",
                return_value=(remote_git_env, ("-c", "credential.helper=")),
            ):
                assert worker._run_git(first_job).ok is True
                restarted_result = worker._run_git(second_job)
        finally:
            worker.shutdown(mark_interrupted=False)

        trusted_git = worker_pool_module._trusted_git_executable()
        assert trusted_git is not None
        assert remote_git_env["PATH"].split(os.pathsep)[0] == str(Path(trusted_git).parent)
        assert restarted_result.ok is True
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            serialize_file_overlap=False,
        )
        source_manager = SourceWorkspaceManager(repo, repository="repo-a")
        item = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=7,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=second_branch,
            payload={
                DIRECT_SCOPE_BASE_SHA_KEY: revision,
                "issue_title": "Recover the direct writer",
                "issue_body": "Continue after a clean restart.",
            },
        )
        paths = coordinator._ctx_for(item).paths
        paths.repo_root = repo
        paths.source_workspaces = source_manager
        worktree_handle = JobHandle(job=second_job, on_done_state="DIRTY_DECISION_WAIT")
        claim_test_item(coordinator, item)
        coordinator.in_flight[worktree_handle] = item
        coordinator.inflight_per_repo[item.repo] = 1

        coordinator._handle_completion(worktree_handle, restarted_result)

        discovery_handle, _discovery_result = coordinator.completion_q.get_nowait()
        _complete_rebase_discovery(coordinator, discovery_handle, item)
        rebase_handle, _rebase_result = coordinator.completion_q.get_nowait()
        assert isinstance(rebase_handle.job, GitJob)
        assert rebase_handle.job.op == "rebase"
        coordinator._handle_completion(
            rebase_handle,
            JobResult(
                ok=True,
                value={
                    "head_sha": item.payload["_impl_source_revision"],
                    "implementation_started": True,
                    "direct_scope_reservation": item.payload.get(DIRECT_SCOPE_RESERVATION_KEY),
                },
            ),
        )

        advice_handle, advice_result = coordinator.completion_q.get_nowait()
        assert isinstance(advice_handle.job, AthenaSkillJob)
        coordinator._handle_completion(advice_handle, advice_result)

        implementation_handle = next(iter(coordinator.in_flight))
        assert isinstance(implementation_handle.job, AgentJob)
        assert implementation_handle.job.descr == "implement"
        assert implementation_handle.job.issue == 7
        assert implementation_handle.job.cwd == Path(str(restarted_result.value["path"]))
        assert item.payload["_impl_source_revision"] == revision
        assert item.state == "IMPLEMENT_WAIT"

    def test_restarted_adopted_writer_reaches_implementation_agent(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        require_git_worktree_list_z: None,
    ) -> None:
        """A real adopted-writer restart reaches the implementation request."""
        repo, revision = _writer_repository(tmp_path)
        branch = "7-adopted"
        _git(repo, "switch", "-c", branch)
        _git(repo, "push", "--set-upstream", "origin", branch)
        _git(repo, "switch", "main")
        completion_q: CompletionQueue = queue.Queue()
        worker = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=completion_q,
            lock_dir=tmp_path / "locks",
        )
        remote_git_env = worker_pool_module._controlled_git_env()
        job = GitJob(
            repo="repo-a",
            op="create_worktree",
            timeout_s=60,
            expected_repository="org/repo-a",
            kwargs={
                "issue_number": 7,
                "branch_name": branch,
                "repo_root": str(repo),
                "source_lane": "impl",
                "sync_to_remote": True,
                "pr_number": 7,
                "implementation_adoption_head": revision,
            },
        )
        try:
            with (
                patch.object(
                    worker,
                    "_authenticated_remote_git_configuration",
                    return_value=(remote_git_env, ("-c", "credential.helper=")),
                ),
                patch.object(worker, "_sync_worktree_to_remote_branch"),
            ):
                assert worker._run_git(job).ok is True
                restarted_result = worker._run_git(job)
        finally:
            worker.shutdown(mark_interrupted=False)

        trusted_git = worker_pool_module._trusted_git_executable()
        assert trusted_git is not None
        assert remote_git_env["PATH"].split(os.pathsep)[0] == str(Path(trusted_git).parent)
        assert restarted_result.ok is True
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            serialize_file_overlap=False,
        )
        source_manager = SourceWorkspaceManager(repo, repository="repo-a")
        item = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=7,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=branch,
            payload={
                "issue_title": "Recover the adopted writer",
                "issue_body": "Continue after a clean adopted restart.",
            },
        )
        paths = coordinator._ctx_for(item).paths
        paths.repo_root = repo
        paths.source_workspaces = source_manager
        worktree_handle = JobHandle(job=job, on_done_state="DIRTY_DECISION_WAIT")
        claim_test_item(coordinator, item)
        coordinator.in_flight[worktree_handle] = item
        coordinator.inflight_per_repo[item.repo] = 1

        coordinator._handle_completion(worktree_handle, restarted_result)

        discovery_handle, _discovery_result = coordinator.completion_q.get_nowait()
        _complete_rebase_discovery(coordinator, discovery_handle, item)
        rebase_handle, _rebase_result = coordinator.completion_q.get_nowait()
        assert isinstance(rebase_handle.job, GitJob)
        assert rebase_handle.job.op == "rebase"
        coordinator._handle_completion(
            rebase_handle,
            JobResult(
                ok=True,
                value={
                    "head_sha": item.payload["_impl_source_revision"],
                    "implementation_started": True,
                    "direct_scope_reservation": item.payload.get(DIRECT_SCOPE_RESERVATION_KEY),
                },
            ),
        )

        advice_handle, advice_result = coordinator.completion_q.get_nowait()
        assert isinstance(advice_handle.job, AthenaSkillJob)
        coordinator._handle_completion(advice_handle, advice_result)

        implementation_handle = next(iter(coordinator.in_flight))
        assert isinstance(implementation_handle.job, AgentJob)
        assert implementation_handle.job.descr == "implement"
        assert implementation_handle.job.issue == 7
        assert implementation_handle.job.cwd == Path(str(restarted_result.value["path"]))
        assert item.payload["_impl_source_revision"] == revision
        assert item.state == "IMPLEMENT_WAIT"

    def test_relative_writer_path_matches_an_absolute_git_holder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A relative configured worktree still verifies Git's absolute holder path."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=2, issues=[22, 23]
        )
        monkeypatch.chdir(tmp_path)
        shared_branch = "shared-head"
        owner_path = tmp_path / "repo-a" / "build" / ".worktrees" / "issue-2268"
        owner_path.mkdir(parents=True)
        owner = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2268,
            stage=StageName.IMPLEMENTATION,
            branch=shared_branch,
            worktree="repo-a/build/.worktrees/issue-2268",
        )
        sibling = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2269,
            stage=StageName.IMPLEMENTATION,
            branch=shared_branch,
        )
        coordinator._pipeline_writer_worktrees[("repo-a", shared_branch)] = owner

        assert (
            coordinator._branch_worktree_owner_status(sibling, shared_branch, str(owner_path))
            == "verified"
        )

    @pytest.mark.parametrize(
        ("owner_pr", "sibling_pr"),
        [(3001, 3002), (3001, 3001)],
        ids=("distinct-prs", "consolidated-pr"),
    )
    def test_reversed_worktree_completions_wait_for_one_shared_head_writer(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        owner_pr: int,
        sibling_pr: int,
    ) -> None:
        """A collision waits for its owner completion, for either shared-head topology."""
        repo, revision = _writer_repository(tmp_path)
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            serialize_file_overlap=False,
        )
        shared_branch = "shared-head"
        source_manager = SourceWorkspaceManager(repo, repository="repo-a")
        binding = source_manager.prepare_bounded(
            2268, SourceLane.IMPLEMENTATION, revision, branch=shared_branch
        )
        owner_path = binding.cwd
        receipt = source_manager._require_receipt(2268, SourceLane.IMPLEMENTATION)
        owner = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2268,
            pr=owner_pr,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=shared_branch,
            payload={"existing_pr": True},
        )
        sibling = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2269,
            pr=sibling_pr,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=shared_branch,
            payload={"existing_pr": True},
        )
        for item in (owner, sibling):
            paths = coordinator._ctx_for(item).paths
            paths.repo_root = repo
            paths.source_workspaces = source_manager
        coordinator._push_item(owner, StageName.IMPLEMENTATION, enter=False)
        coordinator._push_item(sibling, StageName.IMPLEMENTATION, enter=False)
        owner_lease = coordinator._claim_item(StageName.IMPLEMENTATION)
        sibling_lease = coordinator._claim_item(StageName.IMPLEMENTATION)
        assert owner_lease is owner
        assert sibling_lease is sibling
        owner_job = GitJob(
            repo="repo-a",
            op="create_worktree",
            timeout_s=60,
            kwargs={"issue_number": 2268, "branch_name": shared_branch},
        )
        sibling_job = GitJob(
            repo="repo-a",
            op="create_worktree",
            timeout_s=60,
            kwargs={"issue_number": 2269, "branch_name": shared_branch},
        )
        owner_handle = JobHandle(job=owner_job, on_done_state="DIRTY_DECISION_WAIT")
        sibling_handle = JobHandle(job=sibling_job, on_done_state="DIRTY_DECISION_WAIT")
        claim_test_item(coordinator, owner)
        coordinator.in_flight[owner_handle] = owner
        claim_test_item(coordinator, sibling)
        coordinator.in_flight[sibling_handle] = sibling
        coordinator.inflight_per_repo["repo-a"] = 2

        # The collision reaches the coordinator first even though the owner
        # allocated the branch first. It must defer rather than fail closed or
        # incorrectly start another implementation session.
        coordinator._handle_completion(
            sibling_handle,
            JobResult(
                ok=False,
                error="branch_worktree_owned",
                value={"branch": shared_branch, "owner_path": str(owner_path)},
            ),
        )
        assert sibling.result is None
        assert sibling.payload["branch_worktree_owner"] == {
            "branch": shared_branch,
            "owner_path": str(owner_path),
        }
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []
        assert len(coordinator.timers) == 1
        coordinator._drain_implementation()
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []
        assert len(coordinator.timers) == 1
        assert sibling.attempts["implement"] == 0
        assert "git_error_retries" not in sibling.payload

        # The owner completion then establishes the only durable writer
        # receipt. Re-running the sibling consumes its retained receipt and
        # terminally supersedes it without an implementation agent job.
        coordinator._handle_completion(
            owner_handle,
            JobResult(
                ok=True,
                value={
                    "path": str(owner_path),
                    "source_workspace": binding.to_dict(),
                    "source_receipt": receipt.to_dict(),
                    "impl_source_revision": binding.revision,
                    "dirty": False,
                    "status": "",
                    "diff": "",
                },
            ),
        )
        _deadline, sequence, parked_item = coordinator.timers[0]
        coordinator.timers[0] = (0.0, sequence, parked_item)
        coordinator._wake_timers()
        claimed = coordinator._claim_item(StageName.IMPLEMENTATION)
        assert claimed is sibling
        coordinator._run_item(claim_test_item(coordinator, sibling))

        assert owner.pr == owner_pr
        assert sibling.pr == sibling_pr
        assert owner.branch == sibling.branch == shared_branch
        assert owner.worktree == str(owner_path)
        assert coordinator._pipeline_writer_worktrees[("repo-a", shared_branch)] is owner
        assert sibling.result is not None and sibling.result.passed
        assert "superseded" in sibling.result.reason
        assert sibling.worktree == ""
        assert coordinator.queues[StageName.FINISHED].snapshot() == [sibling]
        assert not any(isinstance(handle.job, AgentJob) for handle in coordinator.in_flight)

        # If the sole writer later fails, only its checkout is preserved and
        # shown in rerun guidance; the superseded sibling never aliases it.
        owner.result = ItemResult(
            passed=False,
            reason="writer failed",
            final_stage=StageName.PR_REVIEW,
        )
        coordinator.preserved.append(("repo-a", 2268, str(owner_path)))
        assert coordinator._active_preserved_worktrees() == [("repo-a", 2268, str(owner_path))]

    def test_external_branch_holder_fails_closed_without_a_writer_registration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A manually held branch cannot be mistaken for a redundant pipeline sibling."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=1,
            serialize_file_overlap=False,
        )
        item = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2269,
            pr=3002,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch="shared-head",
            payload={"existing_pr": True},
        )
        coordinator._push_item(item, StageName.IMPLEMENTATION, enter=False)
        claimed = coordinator._claim_item(StageName.IMPLEMENTATION)
        assert claimed is item
        stage = coordinator.stages[StageName.IMPLEMENTATION]
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="branch_worktree_owned",
                value={
                    "branch": "shared-head",
                    "owner_path": str(tmp_path / "manual-worktree"),
                },
            ),
            coordinator._ctx_for(item),
        )
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, coordinator._ctx_for(item))
        assert isinstance(outcome, StageOutcome)
        coordinator._route(claim_test_item(coordinator, item), outcome)

        assert item.result is not None and not item.result.passed
        assert item.result.reason == "branch_worktree_owner_unverified"
        assert item.worktree == ""
        assert coordinator._pipeline_writer_worktrees == {}
        assert coordinator.queues[StageName.FINISHED].snapshot() == [item]

    def test_pending_branch_owner_that_fails_to_register_leaves_sibling_failed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deferred collision fails closed if the candidate owner allocation fails."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            serialize_file_overlap=False,
        )
        shared_branch = "shared-head"
        owner = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2268,
            pr=3001,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=shared_branch,
            payload={"existing_pr": True},
        )
        sibling = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2269,
            pr=3002,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=shared_branch,
            payload={"existing_pr": True},
        )
        coordinator._push_item(owner, StageName.IMPLEMENTATION, enter=False)
        coordinator._push_item(sibling, StageName.IMPLEMENTATION, enter=False)
        assert coordinator._claim_item(StageName.IMPLEMENTATION) is owner
        assert coordinator._claim_item(StageName.IMPLEMENTATION) is sibling
        owner_handle = JobHandle(
            job=GitJob(
                repo="repo-a",
                op="create_worktree",
                timeout_s=60,
                kwargs={"issue_number": 2268, "branch_name": shared_branch},
            ),
            on_done_state="DIRTY_DECISION_WAIT",
        )
        sibling_handle = JobHandle(
            job=GitJob(
                repo="repo-a",
                op="create_worktree",
                timeout_s=60,
                kwargs={"issue_number": 2269, "branch_name": shared_branch},
            ),
            on_done_state="DIRTY_DECISION_WAIT",
        )
        claim_test_item(coordinator, owner)
        coordinator.in_flight[owner_handle] = owner
        claim_test_item(coordinator, sibling)
        coordinator.in_flight[sibling_handle] = sibling
        coordinator.inflight_per_repo["repo-a"] = 2

        coordinator._handle_completion(
            sibling_handle,
            JobResult(
                ok=False,
                error="branch_worktree_owned",
                value={
                    "branch": shared_branch,
                    "owner_path": str(tmp_path / "manual-worktree"),
                },
            ),
        )
        coordinator._handle_completion(owner_handle, JobResult(ok=False, error="disk full"))

        assert coordinator._pipeline_writer_worktrees == {}
        _deadline, sequence, parked_item = coordinator.timers[0]
        coordinator.timers[0] = (0.0, sequence, parked_item)
        coordinator._wake_timers()
        claimed = coordinator._claim_item(StageName.IMPLEMENTATION, index=1)
        assert claimed is sibling
        coordinator._run_item(claim_test_item(coordinator, sibling))

        assert sibling.result is not None and not sibling.result.passed
        assert sibling.result.reason == "branch_worktree_owner_unverified"
        assert sibling.worktree == ""
        assert coordinator.queues[StageName.FINISHED].snapshot() == [sibling]

    def test_materialized_owner_sync_failure_remains_the_verified_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A post-create sync retry cannot make a sibling fail as unverified."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            serialize_file_overlap=False,
        )
        shared_branch = "shared-head"
        owner_path = tmp_path / "repo-a" / "build" / ".worktrees" / "issue-2268"
        owner_path.mkdir(parents=True)
        owner = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2268,
            pr=3001,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=shared_branch,
            payload={"existing_pr": True},
        )
        sibling = WorkItem(
            repo="repo-a",
            kind=ItemKind.ISSUE,
            issue=2269,
            pr=3002,
            stage=StageName.IMPLEMENTATION,
            state="WORKTREE_WAIT",
            branch=shared_branch,
            payload={"existing_pr": True},
        )
        coordinator._push_item(owner, StageName.IMPLEMENTATION, enter=False)
        coordinator._push_item(sibling, StageName.IMPLEMENTATION, enter=False)
        assert coordinator._claim_item(StageName.IMPLEMENTATION) is owner
        assert coordinator._claim_item(StageName.IMPLEMENTATION) is sibling
        owner_handle = JobHandle(
            job=GitJob(
                repo="repo-a",
                op="create_worktree",
                timeout_s=60,
                kwargs={"issue_number": 2268, "branch_name": shared_branch},
            ),
            on_done_state="DIRTY_DECISION_WAIT",
        )
        sibling_handle = JobHandle(
            job=GitJob(
                repo="repo-a",
                op="create_worktree",
                timeout_s=60,
                kwargs={"issue_number": 2269, "branch_name": shared_branch},
            ),
            on_done_state="DIRTY_DECISION_WAIT",
        )
        claim_test_item(coordinator, owner)
        coordinator.in_flight[owner_handle] = owner
        claim_test_item(coordinator, sibling)
        coordinator.in_flight[sibling_handle] = sibling
        coordinator.inflight_per_repo["repo-a"] = 2

        coordinator._handle_completion(
            sibling_handle,
            JobResult(
                ok=False,
                error="branch_worktree_owned",
                value={"branch": shared_branch, "owner_path": str(owner_path)},
            ),
        )
        coordinator._handle_completion(
            owner_handle,
            JobResult(
                ok=False,
                error="worktree post-create preparation failed: sync timeout",
                value={"path": str(owner_path), WORKTREE_MATERIALIZED_KEY: True},
            ),
        )

        assert owner.worktree == str(owner_path)
        assert coordinator._pipeline_writer_worktrees[("repo-a", shared_branch)] is owner
        _deadline, sequence, parked_item = coordinator.timers[0]
        coordinator.timers[0] = (0.0, sequence, parked_item)
        coordinator._wake_timers()
        claimed = coordinator._claim_item(StageName.IMPLEMENTATION, index=1)
        assert claimed is sibling
        coordinator._run_item(claim_test_item(coordinator, sibling))

        assert sibling.result is not None and sibling.result.passed
        assert "superseded" in sibling.result.reason
        assert not any(isinstance(handle.job, AgentJob) for handle in coordinator.in_flight)

    def test_full_downstream_retains_implementation_lease_until_handoff(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """C=1 keeps a completed implementation item leased when review is full.

        Implementation has its own topological drain, so it must claim through
        the same lease protocol as every other stage.  Popping the source queue
        directly drops that ownership: a full PR-review queue then turns an
        already-completed implementation action into a poisoned terminal item.
        """
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch)
        implementation = StubStage(StageOutcome(Disposition.ADVANCE, "PR opened"))
        coordinator.stages[StageName.IMPLEMENTATION] = implementation

        item = _issue_item(21, StageName.IMPLEMENTATION)
        coordinator._push_item(item, StageName.IMPLEMENTATION, enter=True)
        # The global C=1 invariant prevents ordinary admission of both the
        # implementation item and a review blocker.  Inject a stale full
        # destination to exercise the defensive lossless-handoff path: it
        # must retain the source lease rather than poison a completed action.
        blocker = _issue_item(22, StageName.PR_REVIEW)
        coordinator.queues[StageName.PR_REVIEW].push(blocker)

        coordinator._drain_implementation()

        assert implementation.calls == [("enter", 21), ("step", 21)]
        assert coordinator.queues[StageName.PR_REVIEW].snapshot() == [blocker]
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 0
        assert coordinator.queues[StageName.IMPLEMENTATION].occupancy == 1
        assert coordinator._leases[id(item)].item is item
        assert coordinator._pending_handoffs[id(item)].target is StageName.PR_REVIEW
        assert item.result is None

        # Re-draining while the destination remains full must not re-run the
        # completed implementation action.
        coordinator._drain_implementation()
        assert implementation.calls == [("enter", 21), ("step", 21)]

        coordinator.queues[StageName.PR_REVIEW].pop()
        coordinator._drain_pending_handoffs()

        assert coordinator.queues[StageName.PR_REVIEW].snapshot() == [item]
        assert id(item) not in coordinator._leases
        assert id(item) not in coordinator._pending_handoffs
        assert item.stage is StageName.PR_REVIEW

    def test_retry_and_overlap_deferral_preserve_implementation_fifo_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A source retry remains ahead of a later overlap-deferred item."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage(
            StageOutcome(Disposition.RETRY, "retry next tick")
        )
        retrying = _issue_item(21, StageName.IMPLEMENTATION)
        deferred = _issue_item(22, StageName.IMPLEMENTATION)
        coordinator._push_item(retrying, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(deferred, StageName.IMPLEMENTATION, enter=True)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"shared.py"},
        )

        coordinator._drain_implementation()

        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [retrying, deferred]

    @pytest.mark.nightly
    def test_duplicate_issue_numbers_collapse_to_first_queued(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A duplicate issue work item is dropped, not fatal (#1952 regression).

        A transient retry/fail-back can re-enqueue an issue while a prior copy
        is still queued. The drain must keep the first-queued item, terminalize
        the later duplicate as superseded, and dispatch normally — never crash
        the whole org-wide run.
        """
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        # No real plan comment exists for the fake issue; fail open (None) so
        # the overlap selector dispatches without a GitHub fetch (#1952).
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda issue, **_kwargs: None,
        )
        ran: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                ran.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        first = _issue_item(21, StageName.IMPLEMENTATION)
        duplicate = _issue_item(21, StageName.IMPLEMENTATION)
        # Inject the collision BELOW the upstream idempotency guard (#2107):
        # push straight onto the queue (the same raw API the drain uses to
        # re-push deferred items, coordinator.py:873) so this test exercises
        # the drain-level safety net for a duplicate that arrived by a path
        # the upstream guard does not cover.
        for it in (first, duplicate):
            it.payload["_enter_pending"] = True
            coordinator._seen_item_ids.add(id(it))
            coordinator.items.append(it)
            coordinator.queues[StageName.IMPLEMENTATION].push(it)

        coordinator._drain_implementation()

        # First-queued item dispatched exactly once; duplicate never ran.
        assert ran == [21]
        # The duplicate was terminalized as superseded (kept out of dispatch).
        assert duplicate.stage is StageName.FINISHED
        assert duplicate.result is not None
        assert duplicate.result.passed
        assert "superseded" in duplicate.result.reason
        # Implementation queue is drained — no duplicate left behind.
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []
        # Repo-scoped reason string (#2057).
        assert duplicate.result.reason == "repo-a#21 superseded by queued duplicate"

    @pytest.mark.nightly
    def test_cross_repo_same_issue_number_both_dispatch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Two repos sharing an issue number are DISTINCT work — never collapsed (#2057).

        The implementation queue is stage-keyed, so one drain round can hold
        ``A#71`` and ``B#71``. Dedup is per-repo: both must dispatch; neither may
        be silently terminalized as a duplicate of the other.
        """
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            repos=["repo-a", "repo-b"],
            max_workers=2,
            serialize_file_overlap=False,
        )
        # No real plan comments exist for the fake issues; fail open (None) so
        # the overlap selector dispatches without a GitHub fetch (#2057).
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda issue, **_kwargs: None,
        )
        ran: list[str] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                ran.append(f"{item.repo}#{item.issue}")
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        a71 = _issue_item(71, StageName.IMPLEMENTATION, repo="repo-a")
        b71 = _issue_item(71, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(a71, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(b71, StageName.IMPLEMENTATION, enter=True)

        coordinator._drain_implementation()

        # BOTH ran — the cross-repo pair is not collapsed.
        assert sorted(ran) == ["repo-a#71", "repo-b#71"]
        # Neither was terminalized as a superseded duplicate.
        assert a71.result is None or "superseded" not in (a71.result.reason or "")
        assert b71.result is None or "superseded" not in (b71.result.reason or "")
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []

    @pytest.mark.nightly
    def test_three_duplicates_collapse_to_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """3+ copies of one issue: first dispatches, ALL later copies terminalize (#2057)."""
        # serialize_file_overlap=False: the raw admission path must not consult
        # live plan claims (GitHub) for the injected items.
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            parallel_repos=2,
            serialize_file_overlap=False,
        )
        # No real plan comment exists for the fake issue; fail open (None) so
        # the overlap selector dispatches without a GitHub fetch (#2057).
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda issue, **_kwargs: None,
        )
        ran: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                ran.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        first = _issue_item(21, StageName.IMPLEMENTATION)
        dup2 = _issue_item(21, StageName.IMPLEMENTATION)
        dup3 = _issue_item(21, StageName.IMPLEMENTATION)
        # Inject the collisions BELOW the upstream idempotency guard (#2107):
        # push straight onto the queue (the same raw API the drain uses to
        # re-push deferred items, coordinator.py:873) so this test exercises
        # the drain-level safety net for duplicates that arrived by a path the
        # upstream guard does not cover. (The guard would otherwise drop dup2/
        # dup3 at push time, so they'd never reach the drain-level collapse.)
        for it in (first, dup2, dup3):
            it.payload["_enter_pending"] = True
            coordinator._seen_item_ids.add(id(it))
            coordinator.items.append(it)
            coordinator.queues[StageName.IMPLEMENTATION].push(it)

        # Drive the full loop, not one drain shot: FINISHED is an auxiliary
        # lane (learning_queue_capacity=1), so a single _drain_implementation
        # round collapses only the first duplicate and pends the rest until
        # the finished sink releases the auxiliary permit. run() pumps those
        # rounds + pending handoffs the way the live pipeline does.
        coordinator.run()

        assert ran == [21]  # dispatched exactly once
        for dup in (dup2, dup3):  # every later copy terminalized
            assert dup.stage is StageName.FINISHED
            assert dup.result is not None
            assert dup.result.passed
            assert "superseded" in dup.result.reason
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []

    def test_issue_none_items_never_deduped_or_terminalized(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """issue=None items bypass issue-number dedup — never collapsed, never terminalized (#2057).

        The number-keyed topo/overlap dispatch path only handles issue items, so
        issue=None items are left queued (re-pushed) rather than dispatched here.
        The invariant this guards: two issue=None items must NOT be treated as
        duplicates of each other (``None == None``) and terminalized.
        """
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        pr_a = WorkItem(
            repo="repo-a", kind=ItemKind.PR, pr=500, stage=StageName.IMPLEMENTATION, state="ENTER"
        )
        pr_b = WorkItem(
            repo="repo-a", kind=ItemKind.PR, pr=501, stage=StageName.IMPLEMENTATION, state="ENTER"
        )
        coordinator._push_item(pr_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(pr_b, StageName.IMPLEMENTATION, enter=True)

        coordinator._drain_implementation()

        # Neither was terminalized as a duplicate of the other.
        assert pr_a.result is None
        assert pr_b.result is None
        # Both remain queued for their proper stage handling (order preserved).
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [pr_a, pr_b]

    def test_reseed_while_queued_refuses_second_entry(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A new (repo, issue) already queued is refused upstream (#2107).

        The drain-level dedup warning must NOT fire, proving the duplicate never
        entered the queue in the first place.
        """
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        first = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        reseed = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")  # new object, same key
        coordinator._push_item(first, StageName.IMPLEMENTATION, enter=True)

        with caplog.at_level(logging.INFO):
            coordinator._push_item(reseed, StageName.IMPLEMENTATION, enter=True)

        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [first]
        assert "already queued/in-flight" in caplog.text
        # The drain-level dedup net was never exercised.
        assert "dropping duplicate work item" not in caplog.text

    def test_cross_repo_same_issue_number_both_enqueue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """(#2058) same issue number in different repos remain distinct work."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        a = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        b = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(b, StageName.IMPLEMENTATION, enter=True)
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [a, b]

    def test_same_item_repush_not_blocked_by_guard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An already-tracked item re-pushing itself (retry/advance) is allowed."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        item = _issue_item(21, StageName.PLANNING, repo="repo-a")
        coordinator._push_item(item, StageName.PLANNING, enter=True)
        coordinator.queues[StageName.PLANNING].pop()  # simulate drain popping it
        coordinator._push_item(item, StageName.PLANNING, enter=False)  # retry re-push
        assert coordinator.queues[StageName.PLANNING].snapshot() == [item]

    def test_reseed_while_in_flight_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A (repo, issue) held in in_flight blocks a new seed of the same key."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        live = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        claim_test_item(coordinator, live)
        coordinator.in_flight[cast(Any, "h1")] = live  # simulate dispatched/in-flight
        reseed = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        coordinator._push_item(reseed, StageName.IMPLEMENTATION, enter=True)
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []

    def test_topo_order_and_overlap_reuse(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dependency order leads the common repo-scoped overlap admission pass."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        # 21 depends on 22 (payload dependency): topo order runs 22 first.
        item_a = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        item_a.payload["dependencies"] = [22]
        item_b = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-a")
        coordinator._push_item(item_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(item_b, StageName.IMPLEMENTATION, enter=True)
        seen_fetches: list[tuple[int, object]] = []

        def _planned_files(issue: int, **_kwargs: Any) -> set[str]:
            seen_fetches.append((issue, _kwargs["github"]))
            return {"shared.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            _planned_files,
        )

        coordinator._drain_implementation()

        assert run_order == [22]  # dependency first; 21 deferred by overlap
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 1
        assert seen_fetches == [
            (22, coordinator._ctx_for_repo("repo-a").github),
            (21, coordinator._ctx_for_repo("repo-a").github),
        ]

    def test_topology_uses_seeded_issue_body_before_stale_payload_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Normal issue-body declarations supply current queue topology."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=1)
        dependent = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        dependent.payload.update(
            {
                "issue_body": "Depends on #22",
                "dependencies": [999],
            }
        )
        prerequisite = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-a")

        selected = coordinator._select_implementation_dispatch([dependent, prerequisite])

        assert selected == [prerequisite, dependent]
        assert dependent.payload["dependencies"] == [22]

    def test_aged_dependent_never_overtakes_its_queued_prerequisite(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Aging prioritizes ready work but never reverses an in-queue dependency."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        dependent = _issue_item(21, StageName.IMPLEMENTATION)
        dependent.payload["dependencies"] = [22, 999]
        dependent.payload["file_overlap_deferrals"] = 100
        prerequisite = _issue_item(22, StageName.IMPLEMENTATION)
        coordinator._push_item(dependent, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(prerequisite, StageName.IMPLEMENTATION, enter=True)
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda issue, **_kwargs: {f"planned-{issue}.py"},
        )

        coordinator._drain_implementation()

        assert run_order == [22, 21]

    def test_overlap_gate_reuses_admission_snapshot_at_parallel_submission(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A mutable plan cannot change its claim after overlap admission."""
        coordinator, pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)

        class SubmittingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                return JobRequest(_agent_job(item.repo, item.issue or 0), StageName.IMPLEMENTATION)

        coordinator.stages[StageName.IMPLEMENTATION] = SubmittingStage()
        first = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        second = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-a")
        coordinator._push_item(first, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(second, StageName.IMPLEMENTATION, enter=True)
        fetches: list[int] = []

        def _planned_files(issue: int, **_kwargs: Any) -> set[str]:
            fetches.append(issue)
            if fetches.count(issue) > 1:
                raise AssertionError("submission must reuse the admission snapshot")
            return {f"planned-{issue}.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            _planned_files,
        )

        coordinator._drain_implementation()

        assert fetches == [21, 22]
        assert len(pool.submitted) == 2
        assert coordinator._active_implementation_file_claims() == {
            (("org", "repo-a"), "planned-21.py"),
            (("org", "repo-a"), "planned-22.py"),
        }

    def test_overlap_gate_reuses_empty_admission_snapshot_at_submission(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A fail-open plan lookup is still an immutable submission snapshot."""
        coordinator, pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)

        class SubmittingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                return JobRequest(_agent_job(item.repo, item.issue or 0), StageName.IMPLEMENTATION)

        coordinator.stages[StageName.IMPLEMENTATION] = SubmittingStage()
        coordinator._push_item(
            _issue_item(21, StageName.IMPLEMENTATION), StageName.IMPLEMENTATION, enter=True
        )
        coordinator._push_item(
            _issue_item(22, StageName.IMPLEMENTATION), StageName.IMPLEMENTATION, enter=True
        )
        fetches: list[int] = []

        def _planned_files(issue: int, **_kwargs: Any) -> set[str] | None:
            fetches.append(issue)
            if issue == 21:
                if fetches.count(issue) > 1:
                    raise AssertionError("unknown plan must not be re-fetched at submission")
                return None
            return {"shared.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            _planned_files,
        )

        coordinator._drain_implementation()

        assert fetches == [21, 22]
        assert len(pool.submitted) == 2

    def test_overlap_gate_reuses_snapshot_for_every_implementation_subjob(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Worktree/agent/test/push turns share one admission snapshot (#2309)."""
        coordinator, pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)

        class MultiJobStage(Stage):
            completed = 0

            def on_enter(self, item: WorkItem, ctx: Any) -> None:
                del item, ctx
                return None

            def step(self, item: WorkItem, ctx: Any) -> Any:
                del ctx
                if self.completed < 2:
                    return JobRequest(
                        _agent_job(item.repo, item.issue or 0), StageName.IMPLEMENTATION
                    )
                return StageOutcome(Disposition.SKIP, "completed")

            def on_job_done(self, item: WorkItem, result: JobResult, ctx: Any) -> None:
                del item, result, ctx
                self.completed += 1

        coordinator.stages[StageName.IMPLEMENTATION] = MultiJobStage()
        item = _issue_item(21, StageName.IMPLEMENTATION)
        coordinator._push_item(item, StageName.IMPLEMENTATION, enter=True)
        fetches: list[int] = []

        def _planned_files(issue: int, **_kwargs: Any) -> set[str]:
            fetches.append(issue)
            if len(fetches) > 1:
                raise AssertionError(
                    "every implementation sub-job must reuse the admission snapshot"
                )
            return {"hephaestus/automation/pipeline/coordinator.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            _planned_files,
        )

        coordinator._drain_implementation()
        coordinator._drain_completions()
        coordinator._drain_completions()

        assert len(pool.submitted) == 2
        assert fetches == [21]
        assert "_implementation_file_claims" not in item.payload

    def test_reviewed_pr_realized_diff_blocks_overlapping_direct_issue(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A PR under review retains its plan and newly verified diff claims."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=2,
            issues=[22, 23],
            github=FakeStageGitHub(labels=["state:plan-go"]),
        )
        active = _issue_item(21, StageName.PR_REVIEW)
        active.pr = 701
        active.payload["_implementation_file_claims"] = {(("org", "repo-a"), "planned.py")}
        active.payload["review_changed_paths"] = ["AGENTS.md"]
        assert coordinator._push_item(active, StageName.PR_REVIEW, enter=True)

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        plans = {22: {"AGENTS.md"}, 23: {"independent.py"}}
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda issue, **_kwargs: plans[issue],
        )
        coordinator._begin_direct_issue_source("repo-a", "a" * 40)
        source = coordinator._direct_issue_source
        assert source is not None
        source.issues = deque([22, 23])

        assert coordinator._drain_direct_issue_source() == 1
        queued = coordinator.queues[StageName.IMPLEMENTATION].snapshot()
        assert [item.issue for item in queued] == [23]
        assert coordinator._active_implementation_file_claims() >= {
            (("org", "repo-a"), "planned.py"),
            (("org", "repo-a"), "AGENTS.md"),
        }

    def test_reviewed_pr_rename_claims_source_and_destination(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A verified rename prevents work against either side of the move."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        active = _issue_item(21, StageName.PR_REVIEW)
        active.pr = 701
        active.payload["review_changed_paths"] = ["old.py", "new.py"]
        assert coordinator._push_item(active, StageName.PR_REVIEW, enter=True)

        claims = coordinator._active_implementation_file_claims()

        assert claims >= {
            (("org", "repo-a"), "old.py"),
            (("org", "repo-a"), "new.py"),
        }

    def test_remediation_candidate_does_not_block_itself_but_blocks_peer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A returning PR keeps exclusive ownership without self-deadlocking."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        plan_claim = (("org", "repo-a"), "planned.py")
        realized_claim = (("org", "repo-a"), "shared.py")
        returning = _issue_item(21, StageName.PR_REVIEW)
        assert coordinator._push_item(returning, StageName.PR_REVIEW, enter=True)
        returning.payload["_implementation_file_claims"] = {plan_claim}
        returning.payload["review_changed_paths"] = ["shared.py"]
        coordinator._route(
            claim_test_item(coordinator, returning),
            StageOutcome(Disposition.FAIL_BACK, "agent_error"),
        )
        assert returning.stage is StageName.IMPLEMENTATION
        overlapping = _issue_item(22, StageName.IMPLEMENTATION)
        overlapping.payload["_implementation_file_claims"] = {realized_claim}
        independent = _issue_item(23, StageName.IMPLEMENTATION)
        independent_claim = (("org", "repo-a"), "independent.py")
        independent.payload["_implementation_file_claims"] = {independent_claim}

        dispatch = coordinator._select_file_overlap_implementation_items(
            [(returning, "#21"), (overlapping, "#22"), (independent, "#23")]
        )

        assert dispatch == [returning, independent]
        assert independent.payload["_implementation_file_claims"] == frozenset({independent_claim})
        assert returning.payload["_implementation_file_claims"] == {
            plan_claim,
            realized_claim,
        }
        later_dispatch = coordinator._select_file_overlap_implementation_items(
            [(overlapping, "#22")]
        )
        assert later_dispatch == []
        assert overlapping.payload["file_overlap_deferrals"] == 1

    def test_remediation_candidate_still_honors_same_claim_owned_by_peer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Excluding self ownership must not subtract a peer's equal claim."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        claim = (("org", "repo-a"), "shared.py")
        returning = _issue_item(21, StageName.IMPLEMENTATION)
        returning.payload["_implementation_file_claims"] = {claim}
        peer = _issue_item(20, StageName.PR_REVIEW)
        peer.payload["_implementation_file_claims"] = {claim}
        assert coordinator._push_item(peer, StageName.PR_REVIEW, enter=True)

        dispatch = coordinator._select_file_overlap_implementation_items([(returning, "#21")])

        assert dispatch == []
        assert returning.payload["file_overlap_deferrals"] == 1

    def test_returning_candidate_cycle_admits_one_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A queued claim cycle admits one item and keeps its peers serialized."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=3)
        claim_ab = (("org", "repo-a"), "ab.py")
        claim_bc = (("org", "repo-a"), "bc.py")
        claim_ca = (("org", "repo-a"), "ca.py")
        first = _issue_item(21, StageName.IMPLEMENTATION)
        second = _issue_item(22, StageName.IMPLEMENTATION)
        third = _issue_item(23, StageName.IMPLEMENTATION)
        claims_by_item: dict[int, set[PlanFileClaim]] = {
            id(first): {claim_ab, claim_ca},
            id(second): {claim_ab, claim_bc},
            id(third): {claim_bc, claim_ca},
        }
        for item in (first, second, third):
            item.kind = ItemKind.PR
            item.pr = (item.issue or 0) + 100
            item.worktree = str(tmp_path / f"writer-{item.issue}")
            item.payload["_implementation_file_claims"] = claims_by_item[id(item)]
            assert coordinator._push_item(item, StageName.IMPLEMENTATION, enter=True)

        dispatch = coordinator._select_file_overlap_implementation_items(
            [(first, "#21"), (second, "#22"), (third, "#23")]
        )

        assert dispatch == [first]
        assert first.payload["_implementation_file_claims"] == frozenset({claim_ab, claim_ca})
        assert second.payload["file_overlap_deferrals"] == 1
        assert third.payload["file_overlap_deferrals"] == 1

    def test_overlap_claims_survive_review_and_merge_wait_until_finished(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Implementation ownership ends only when the active PR lifecycle ends."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        item = _issue_item(21, StageName.IMPLEMENTATION)
        claim = (("org", "repo-a"), "shared.py")
        item.payload["_implementation_file_claims"] = {claim}

        coordinator._clear_implementation_file_claims_on_exit(item, StageName.PR_REVIEW)
        assert item.payload["_implementation_file_claims"] == {claim}

        item.stage = StageName.PR_REVIEW
        coordinator._clear_implementation_file_claims_on_exit(item, StageName.MERGE_WAIT)

        item.stage = StageName.MERGE_WAIT
        coordinator._clear_implementation_file_claims_on_exit(item, StageName.FINISHED)
        assert "_implementation_file_claims" not in item.payload

    @pytest.mark.parametrize(
        ("max_workers", "serialize_file_overlap"),
        [(1, True), (2, False)],
    )
    def test_overlap_claim_capture_is_off_without_parallel_serialization(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        max_workers: int,
        serialize_file_overlap: bool,
    ) -> None:
        """Disabled overlap serialization makes no per-subjob plan lookup."""
        coordinator, pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            max_workers=max_workers,
            serialize_file_overlap=serialize_file_overlap,
        )
        item = _issue_item(21, StageName.IMPLEMENTATION)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(
                AssertionError("disabled overlap serialization must not fetch plan claims")
            ),
        )

        coordinator._submit(
            claim_test_item(coordinator, item),
            JobRequest(_agent_job(item.repo, item.issue or 0), item.stage),
        )

        assert len(pool.submitted) == 1

    def test_overlap_gate_checks_ambiguous_numbers_against_active_claims(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A cross-repo number collision cannot bypass same-repo reservations."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=2, parallel_repos=2
        )
        run_repos: list[str] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_repos.append(item.repo)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        _fake_in_flight_item(
            coordinator,
            _issue_item(8, StageName.IMPLEMENTATION, repo="repo-a"),
            claimed_files={"shared.py"},
        )
        repo_a = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-a")
        repo_b = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(repo_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(repo_b, StageName.IMPLEMENTATION, enter=True)
        repo_b.payload["_implementation_file_claims"] = frozenset({(("org", "repo-b"), "other.py")})
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"shared.py"},
        )

        coordinator._drain_implementation()

        assert run_repos == ["repo-b"]
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [repo_a]

    def test_ambiguous_overlap_deferral_ages_then_selects_after_claim_release(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A same-number item ages while blocked and runs when its repo claim releases."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path, monkeypatch, repos=["repo-a", "repo-b"], max_workers=2, parallel_repos=2
        )
        run_repos: list[str] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_repos.append(item.repo)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active_handle = _fake_in_flight_item(
            coordinator,
            _issue_item(8, StageName.IMPLEMENTATION, repo="repo-a"),
            claimed_files={"shared.py"},
        )
        repo_a = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-a")
        repo_b = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(repo_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(repo_b, StageName.IMPLEMENTATION, enter=True)
        repo_b.payload["_implementation_file_claims"] = frozenset({(("org", "repo-b"), "other.py")})
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"shared.py"},
        )

        coordinator._drain_implementation()

        assert run_repos == ["repo-b"]
        assert repo_a.payload["file_overlap_deferrals"] == 1
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [repo_a]

        coordinator._handle_completion(active_handle, JobResult(ok=True))
        run_repos.clear()
        coordinator._drain_implementation()

        assert run_repos == ["repo-a"]
        assert "file_overlap_deferrals" not in repo_a.payload

    def test_queued_overlap_is_recorded_once_until_active_claims_change(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stable in-flight claim must not create a polling hot loop."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        run_issues: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_issues.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active_handle = _fake_in_flight_item(
            coordinator,
            _issue_item(8, StageName.IMPLEMENTATION),
            claimed_files={"shared.py"},
        )
        blocked = _issue_item(7, StageName.IMPLEMENTATION)
        coordinator._push_item(blocked, StageName.IMPLEMENTATION, enter=True)
        fetches = 0

        def fetch_planned_files(_issue: int, **_kwargs: Any) -> set[str]:
            nonlocal fetches
            fetches += 1
            return {"shared.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            fetch_planned_files,
        )

        coordinator._drain_implementation()
        coordinator._drain_implementation()

        assert fetches == 1
        assert blocked.payload["file_overlap_deferrals"] == 1
        assert run_issues == []

        coordinator._handle_completion(active_handle, JobResult(ok=True))
        run_issues.clear()
        coordinator._drain_implementation()

        assert run_issues == [7]
        assert "file_overlap_deferrals" not in blocked.payload

    def test_ambiguous_aged_overlap_beats_a_recurring_regular_contender(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An aged same-number item claims its file before a newly recurring regular item."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path,
            monkeypatch,
            repos=["repo-a", "repo-b"],
            max_workers=2,
            parallel_repos=2,
        )
        run_order: list[str] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(f"{item.repo}#{item.issue}")
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active_a_handle = _fake_in_flight_item(
            coordinator,
            _issue_item(8, StageName.IMPLEMENTATION, repo="repo-a"),
            claimed_files={"shared.py"},
        )
        _fake_in_flight_item(
            coordinator,
            _issue_item(6, StageName.IMPLEMENTATION, repo="repo-b"),
            claimed_files={"other.py"},
        )
        ambiguous_a = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-a")
        ambiguous_b = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(ambiguous_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(ambiguous_b, StageName.IMPLEMENTATION, enter=True)
        ambiguous_b.payload["_implementation_file_claims"] = frozenset(
            {(("org", "repo-b"), "other.py")}
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"shared.py"},
        )

        coordinator._drain_implementation()

        assert ambiguous_a.payload["file_overlap_deferrals"] == 1
        assert ambiguous_b.payload["file_overlap_deferrals"] == 1
        assert run_order == []

        coordinator._handle_completion(active_a_handle, JobResult(ok=True))
        recurring_regular = _issue_item(9, StageName.IMPLEMENTATION, repo="repo-a")
        coordinator._push_item(recurring_regular, StageName.IMPLEMENTATION, enter=True)
        run_order.clear()
        coordinator._drain_implementation()

        assert run_order == ["repo-a#7"]
        assert "file_overlap_deferrals" not in ambiguous_a.payload
        assert ambiguous_b.payload["file_overlap_deferrals"] == 1
        assert recurring_regular.payload["file_overlap_deferrals"] == 1
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [
            ambiguous_b,
            recurring_regular,
        ]

    @pytest.mark.parametrize(
        ("initial_deferrals", "expected_deferrals", "expected_level"),
        [
            (9, 10, logging.INFO),
            (10, 11, logging.WARNING),
            (11, 12, logging.WARNING),
        ],
        ids=("10-info", "11-warning", "12-warning"),
    )
    def test_ambiguous_overlap_deferral_uses_normal_warning_threshold(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        initial_deferrals: int,
        expected_deferrals: int,
        expected_level: int,
    ) -> None:
        """Ambiguous overlap deferrals use the normal INFO-to-WARNING boundary."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path, monkeypatch, repos=["repo-a", "repo-b"], max_workers=2, parallel_repos=2
        )
        _fake_in_flight_item(
            coordinator,
            _issue_item(8, StageName.IMPLEMENTATION, repo="repo-a"),
            claimed_files={"shared.py"},
        )
        repo_a = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-a")
        repo_a.payload["file_overlap_deferrals"] = initial_deferrals
        repo_b = _issue_item(7, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(repo_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(repo_b, StageName.IMPLEMENTATION, enter=True)
        repo_b.payload["_implementation_file_claims"] = frozenset({(("org", "repo-b"), "other.py")})
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"shared.py"},
        )

        with caplog.at_level(logging.INFO, logger="hephaestus.automation.pipeline.coordinator"):
            coordinator._drain_implementation()

        assert repo_a.payload["file_overlap_deferrals"] == expected_deferrals
        matching_records = [
            record
            for record in caplog.records
            if record.message
            == (
                "implementation repo-a#7 deferred (file overlap); "
                f"deferrals={expected_deferrals} threshold=10"
            )
        ]
        assert [record.levelno for record in matching_records] == [expected_level]

    def test_overlap_gate_defers_queued_work_that_conflicts_with_inflight_implementation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An active implementation claims its plan files before a later item runs."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        queued = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-a")
        fetches: list[int] = []

        def _planned_files(issue: int, **_kwargs: Any) -> set[str]:
            fetches.append(issue)
            if issue == 21 and fetches.count(21) > 1:
                raise AssertionError("an active plan must not be fetched after submission")
            return {"hephaestus/automation/pipeline/coordinator.py"}

        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            _planned_files,
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage(
            JobRequest(_agent_job("repo-a", 21), StageName.IMPLEMENTATION)
        )
        assert coordinator._push_item(active, StageName.IMPLEMENTATION, enter=True)
        coordinator._drain_implementation()
        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        coordinator._push_item(queued, StageName.IMPLEMENTATION, enter=True)

        coordinator._drain_implementation()

        assert run_order == []
        assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == [queued]
        assert fetches == [21, 22]

    def test_file_overlap_aging_escapes_an_actual_inflight_conflict(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deferred hot-file issue outranks a newly queued peer once released."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=3)
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active = _issue_item(20, StageName.IMPLEMENTATION)
        active_handle = _fake_in_flight_item(
            coordinator,
            active,
            claimed_files={"hephaestus/automation/pipeline/coordinator.py"},
        )
        starved = _issue_item(22, StageName.IMPLEMENTATION)
        coordinator._push_item(starved, StageName.IMPLEMENTATION, enter=True)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"hephaestus/automation/pipeline/coordinator.py"},
        )

        coordinator._drain_implementation()

        assert run_order == []
        assert starved.payload["file_overlap_deferrals"] == 1

        younger = _issue_item(21, StageName.IMPLEMENTATION)
        coordinator._push_item(younger, StageName.IMPLEMENTATION, enter=True)
        coordinator._handle_completion(active_handle, JobResult(ok=True))
        run_order.clear()
        coordinator._drain_implementation()

        assert run_order == [22]
        assert "file_overlap_deferrals" not in starved.payload
        assert younger.payload["file_overlap_deferrals"] == 1

    def test_overlap_gate_releases_deferred_item_after_inflight_implementation_finishes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A deferred overlap becomes eligible as soon as its active peer leaves the stage."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        active_handle = _fake_in_flight_item(
            coordinator,
            active,
            claimed_files={"hephaestus/automation/pipeline/coordinator.py"},
        )
        queued = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-a")
        coordinator._push_item(queued, StageName.IMPLEMENTATION, enter=True)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"hephaestus/automation/pipeline/coordinator.py"},
        )

        coordinator._drain_implementation()
        coordinator._handle_completion(active_handle, JobResult(ok=True))
        run_order.clear()  # active completion is not the queued-item dispatch under test
        coordinator._drain_implementation()

        assert run_order == [22]
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 0

    def test_overlap_gate_keeps_same_paths_in_different_repositories_independent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A path overlap is meaningful only inside the repository that owns it."""
        coordinator, _pool, _ = make_coordinator(tmp_path, monkeypatch, max_workers=2)
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        _fake_in_flight_item(
            coordinator,
            active,
            claimed_files={"hephaestus/automation/pipeline/coordinator.py"},
        )
        queued = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-b")
        coordinator._push_item(queued, StageName.IMPLEMENTATION, enter=True)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: {"hephaestus/automation/pipeline/coordinator.py"},
        )

        coordinator._drain_implementation()

        assert run_order == [22]
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 0

    def test_overlap_gate_opt_out_ignores_inflight_work(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The documented opt-out preserves intentionally concurrent dispatch."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=2, serialize_file_overlap=False
        )
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        active = _issue_item(21, StageName.IMPLEMENTATION, repo="repo-a")
        _fake_in_flight_item(
            coordinator,
            active,
            claimed_files={"hephaestus/automation/pipeline/coordinator.py"},
        )
        queued = _issue_item(22, StageName.IMPLEMENTATION, repo="repo-a")
        coordinator._push_item(queued, StageName.IMPLEMENTATION, enter=True)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._fetch_planned_files",
            lambda _issue, **_kwargs: (_ for _ in ()).throw(
                AssertionError("overlap lookup must be disabled")
            ),
        )

        coordinator._drain_implementation()

        assert run_order == [22]
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 0

    def test_file_overlap_serialization_can_be_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--no-serialize-file-overlap lets all ready implementation items dispatch."""
        coordinator, _pool, _ = make_coordinator(
            tmp_path, monkeypatch, max_workers=2, serialize_file_overlap=False
        )
        run_order: list[int] = []

        class RecordingStage(StubStage):
            def step(self, item: WorkItem, ctx: Any) -> Any:
                run_order.append(item.issue or 0)
                return StageOutcome(Disposition.SKIP, "recorded")

        coordinator.stages[StageName.IMPLEMENTATION] = RecordingStage()
        item_a = _issue_item(21, StageName.IMPLEMENTATION)
        item_b = _issue_item(22, StageName.IMPLEMENTATION)
        coordinator._push_item(item_a, StageName.IMPLEMENTATION, enter=True)
        coordinator._push_item(item_b, StageName.IMPLEMENTATION, enter=True)
        coordinator._drain_implementation()

        assert run_order == [21, 22]
        assert len(coordinator.queues[StageName.IMPLEMENTATION]) == 0


class TestDurableEventLog:
    """Optional JSONL event log mirrors the coordinator's in-memory event log."""

    def test_event_log_write_rejects_symlink(
        self,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An event-log symlink cannot redirect diagnostic records."""
        target = tmp_path / "target"
        target.write_text("existing data\n", encoding="utf-8")
        event_log_path = tmp_path / "pipeline-events.jsonl"
        event_log_path.symlink_to(target)
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        with caplog.at_level(logging.WARNING):
            coordinator._record_event("probe")

        assert target.read_text(encoding="utf-8") == "existing data\n"
        assert coordinator._event_log_disabled is True
        assert any(
            "failed to write pipeline event log" in record.message for record in caplog.records
        )

    def test_event_log_write_creates_private_regular_file(self, tmp_path: Path) -> None:
        """A new event log is a private regular file owned by the process user."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        coordinator._record_event("probe")

        status = event_log_path.lstat()
        assert stat.S_ISREG(status.st_mode)
        assert stat.S_IMODE(status.st_mode) == 0o600
        assert status.st_uid == os.geteuid()

    def test_event_log_write_creates_missing_private_parent(self, tmp_path: Path) -> None:
        """An explicit nested event path creates a secure missing parent."""
        event_log_path = tmp_path / "nested" / "missing" / "pipeline-events.jsonl"
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        coordinator._record_event("probe")

        assert json.loads(event_log_path.read_text(encoding="utf-8"))["event"] == "probe"
        assert coordinator._event_log_disabled is False
        for directory in (event_log_path.parent.parent, event_log_path.parent):
            status = directory.lstat()
            assert stat.S_ISDIR(status.st_mode)
            assert stat.S_IMODE(status.st_mode) == 0o700
            assert status.st_uid == os.geteuid()

    def test_run_start_records_bounded_executable_provenance(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The first run event identifies the package and exact source revision."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path / "secret-checkout",
            event_log_path=event_log_path,
            package_version="1.2.3",
            source_revision="a" * 40,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        coordinator.run()

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        run_start = records[0]
        assert run_start["event"] == "run_start"
        assert run_start["fields"][0]["package_version"] == "1.2.3"
        assert run_start["fields"][0]["source_revision"] == "a" * 40
        assert run_start["fields"][0]["run_identity"] == config.run_identity
        assert "secret-checkout" not in json.dumps(run_start)

    def test_observability_tick_zeroes_previous_circuit_breaker_state(self, tmp_path: Path) -> None:
        """A transition leaves exactly one active state gauge for each breaker."""
        snapshots: dict[str, dict[str, Any]] = {"github": {"state": "closed"}}
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                metrics_port=9123,
                circuit_breaker_snapshot_provider=lambda: snapshots,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        coordinator._emit_observability_tick()
        snapshots["github"]["state"] = "open"
        coordinator._emit_observability_tick()

        assert coordinator._metrics_registry is not None
        rendered = coordinator._metrics_registry.render_prometheus()
        assert 'hephaestus_circuit_breaker_state{name="github",state="closed"} 0' in rendered
        assert 'hephaestus_circuit_breaker_state{name="github",state="open"} 1' in rendered

    def test_observability_tick_drops_malformed_circuit_breaker_state(self, tmp_path: Path) -> None:
        """A malformed optional breaker snapshot cannot stop metric emission."""
        snapshots: dict[str, dict[str, Any]] = {"github": {"state": "unexpected"}}
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                metrics_port=9123,
                circuit_breaker_snapshot_provider=lambda: snapshots,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        coordinator._emit_observability_tick()
        snapshots["github"]["state"] = "open"
        coordinator._emit_observability_tick()

        assert coordinator._metrics_registry is not None
        rendered = coordinator._metrics_registry.render_prometheus()
        assert 'hephaestus_circuit_breaker_state{name="github",state="unexpected"}' not in rendered
        assert 'hephaestus_circuit_breaker_state{name="github",state="open"} 1' in rendered

    def test_observability_tick_zeroes_removed_inflight_repo(self, tmp_path: Path) -> None:
        """A repo that leaves the in-flight counter no longer reports active work."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                metrics_port=9123,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator.inflight_per_repo["repo-a"] = 1

        coordinator._emit_observability_tick()
        del coordinator.inflight_per_repo["repo-a"]
        coordinator._emit_observability_tick()

        assert coordinator._metrics_registry is not None
        assert 'hephaestus_pipeline_inflight_per_repo{repo="repo-a"} 0' in (
            coordinator._metrics_registry.render_prometheus()
        )

    def test_observability_tick_snapshots_lifecycle_and_deduplicates_alerts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A metrics-enabled coordinator durably records only alert transitions."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            metrics_port=9123,
            alert_queue_depth_threshold=0,
            circuit_breaker_snapshot_provider=all_circuit_breaker_snapshots,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator.queues[StageName.PLANNING].push(_issue_item(44, StageName.PLANNING))
        breaker = get_circuit_breaker("github-observed", failure_threshold=1)
        with pytest.raises(ConnectionError):
            breaker.call(lambda: (_ for _ in ()).throw(ConnectionError("down")))

        coordinator._emit_observability_tick()
        coordinator._emit_observability_tick()
        coordinator.queues[StageName.PLANNING].pop()
        reset_all_circuit_breakers()
        coordinator._emit_observability_tick()

        events = [entry for entry in coordinator.event_log if entry[0].startswith("alert_")]
        assert [(event[0], event[1]["name"]) for event in events] == [
            ("alert_fired", "circuit_breaker_open"),
            ("alert_fired", "queue_depth_exceeds"),
            ("alert_fired", "queue_saturated"),
            ("alert_resolved", "circuit_breaker_open"),
            ("alert_resolved", "queue_depth_exceeds"),
            ("alert_resolved", "queue_saturated"),
        ]
        snapshots = [entry[1] for entry in coordinator.event_log if entry[0] == "metrics_snapshot"]
        assert snapshots[0]["queue_depths"]["planning"] == 1
        # The registry reflects the latest resolved lifecycle state, not a stale
        # historical high-water mark.
        assert coordinator._metrics_registry is not None
        assert 'hephaestus_pipeline_queue_depth{stage="planning"} 0' in (
            coordinator._metrics_registry.render_prometheus()
        )

    def test_snapshot_and_tick_expose_stalled_ticks(self, tmp_path: Path) -> None:
        """Stall state is exported in the snapshot and as a gauge."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                metrics_port=9123,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator._stalled_ticks = 2

        assert coordinator._observability_snapshot()["stalled_ticks"] == 2
        coordinator._emit_observability_tick()

        assert coordinator._metrics_registry is not None
        rendered = coordinator._metrics_registry.render_prometheus()
        assert "hephaestus_pipeline_stalled_ticks 2" in rendered
        assert "hephaestus_pipeline_loops_total 0" in rendered

    def test_auxiliary_lane_exports_nonzero_depth_inflight_failure_and_time(
        self, tmp_path: Path
    ) -> None:
        """Auxiliary queue, ownership, duration, and failure stay observable."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                metrics_port=9123,
                max_workers=2,
                learning_queue_capacity=2,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), FakeWorkerPool()),
            install_signals=False,
        )
        coordinator._push_item(_issue_item(10, StageName.PLANNING), StageName.PLANNING, enter=False)
        coordinator._push_item(_issue_item(11, StageName.LEARNING), StageName.LEARNING, enter=False)
        _fake_in_flight_item(coordinator, _issue_item(12, StageName.IMPLEMENTATION))
        auxiliary_item = _issue_item(13, StageName.LEARNING)
        auxiliary_handle = JobHandle(
            job=GitJob(repo="repo-a", op="remove_worktree", timeout_s=1),
            on_done_state="DONE",
        )
        claim_test_item(coordinator, auxiliary_item)
        coordinator.auxiliary_in_flight[auxiliary_handle] = auxiliary_item
        coordinator.stages[StageName.LEARNING] = StubStage()

        snapshot = coordinator._observability_snapshot()
        assert snapshot["lane_queue_depths"] == {"main": 1, "auxiliary": 1}
        assert snapshot["inflight_by_lane"] == {"main": 1, "auxiliary": 1}
        coordinator._emit_observability_tick()

        assert coordinator._metrics_registry is not None
        rendered = coordinator._metrics_registry.render_prometheus()
        assert 'hephaestus_pipeline_lane_queue_depth{lane="main"} 1' in rendered
        assert 'hephaestus_pipeline_lane_queue_depth{lane="auxiliary"} 1' in rendered
        assert 'hephaestus_pipeline_lane_inflight_jobs{lane="main"} 1' in rendered
        assert 'hephaestus_pipeline_lane_inflight_jobs{lane="auxiliary"} 1' in rendered

        coordinator.shutdown.set()
        coordinator._handle_completion(
            auxiliary_handle,
            JobResult(ok=False, error="delivery failed", duration_s=2.5),
            auxiliary=True,
        )

        rendered = coordinator._metrics_registry.render_prometheus()
        assert 'hephaestus_pipeline_jobs_total{outcome="failed",stage="learning"} 1' in rendered
        assert "hephaestus_pipeline_auxiliary_job_seconds_total 2.5" in rendered
        assert coordinator._auxiliary_job_count == 1
        assert coordinator._auxiliary_job_failure_count == 1

    def test_completion_increments_jobs_total_by_stage_and_outcome(self, tmp_path: Path) -> None:
        """Each completed job increments the jobs_total counter by outcome."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                max_workers=2,
                projects_dir=tmp_path,
                metrics_port=9123,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage()

        ok_item = _issue_item(1, StageName.IMPLEMENTATION)
        ok_handle = _fake_in_flight_item(coordinator, ok_item)
        coordinator._handle_completion(ok_handle, JobResult(ok=True, duration_s=1.5))

        fail_item = _issue_item(2, StageName.IMPLEMENTATION)
        fail_handle = _fake_in_flight_item(coordinator, fail_item)
        coordinator._handle_completion(fail_handle, JobResult(ok=False, duration_s=0.5))

        assert coordinator._metrics_registry is not None
        rendered = coordinator._metrics_registry.render_prometheus()
        assert 'hephaestus_pipeline_jobs_total{outcome="ok",stage="implementation"} 1' in rendered
        assert (
            'hephaestus_pipeline_jobs_total{outcome="failed",stage="implementation"} 1' in rendered
        )
        assert "hephaestus_pipeline_agent_job_seconds_total 2" in rendered

    def test_agent_job_seconds_counter_clamps_negative_duration(self, tmp_path: Path) -> None:
        """A negative duration is clamped so Counter.inc never raises."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                metrics_port=9123,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage()
        item = _issue_item(3, StageName.IMPLEMENTATION)
        handle = _fake_in_flight_item(coordinator, item)

        coordinator._handle_completion(handle, JobResult(ok=True, duration_s=-1.0))

        assert coordinator._metrics_registry is not None
        rendered = coordinator._metrics_registry.render_prometheus()
        assert "hephaestus_pipeline_agent_job_seconds_total 0" in rendered

    def test_completion_persists_direct_agent_session_by_logical_role(self, tmp_path: Path) -> None:
        """The next loop turn can resume the direct agent's saved context."""
        coordinator = Coordinator(
            PipelineConfig(
                org="org", repos=["repo-a"], projects_dir=tmp_path, rate_guard_enabled=False
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        coordinator.stages[StageName.IMPLEMENTATION] = StubStage()
        item = _issue_item(4, StageName.IMPLEMENTATION)
        handle = JobHandle(
            job=AgentJob(
                repo="repo-a",
                issue=4,
                agent="codex",
                model="m",
                prompt_builder=lambda: "p",
                cwd=Path("."),
                timeout_s=1,
                session_agent="implementer",
            ),
            on_done_state=StageName.IMPLEMENTATION,
        )
        claim_test_item(coordinator, item)
        coordinator.in_flight[handle] = item
        coordinator.inflight_per_repo[item.repo] += 1

        coordinator._handle_completion(handle, JobResult(ok=True, session_id="codex-session"))

        assert item.session_ids == {"implementer": "codex-session"}

    def test_event_log_path_persists_queue_events(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Configured event_log_path receives JSONL queue/event records."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        item = _issue_item(44, StageName.PLANNING)

        coordinator._push_item(item, StageName.PLANNING, enter=True)

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        assert records[-1]["event"] == "push"
        assert records[-1]["fields"] == ["planning", "repo-a#44"]
        assert coordinator.event_log[-1] == ("push", "planning", "repo-a#44")

    def test_stage_event_rejects_foreign_raw_content_before_jsonl_write(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Foreign event objects cannot inject reviewer text into the log."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        @dataclass(frozen=True)
        class UnsafeEvent:
            reviewer_summary: str

        with pytest.raises(TypeError, match="unsupported stage event"):
            coordinator._ctx_for_repo("repo-a").emit_event(
                cast(Any, UnsafeEvent("untrusted reviewer data"))
            )
        assert not event_log_path.exists()

    def test_repository_busy_stage_event_is_written_as_structured_jsonl(
        self, tmp_path: Path
    ) -> None:
        """The coordinator persists the typed terminal contention record."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        coordinator._ctx_for_repo("repo-a").emit_event(
            RepositoryBusyEvent("repo-a", "clone", 15.0, 8.5)
        )

        record = json.loads(event_log_path.read_text())
        assert record["event"] == "repository_busy"
        assert record["fields"] == [
            {
                "repository": "repo-a",
                "operation": "clone",
                "elapsed_s": 15.0,
                "cumulative_lock_wait_s": 8.5,
            }
        ]

    def test_event_log_path_persists_job_completion_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Job completions are durable without logging raw agent output."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        stage = StubStage()
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            stages={StageName.PLANNING: stage},
            install_signals=False,
        )
        item = _issue_item(44, StageName.PLANNING)

        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(issue=44), "REVIEWED")
        )
        coordinator._drain_completions()

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        complete = next(record for record in records if record["event"] == "complete")
        assert complete["fields"] == [
            "AgentJob",
            "repo-a#44",
            "planning",
            "REVIEWED",
            {
                "descr": "stub agent job",
                "duration_s": 0.0,
                "error": None,
                "interrupted": False,
                "lane": "main",
                "ok": True,
            },
        ]
        assert "stdout_tail" not in complete["fields"][-1]
        assert "stderr_tail" not in complete["fields"][-1]

    def test_lock_timeout_event_records_verified_holder(self, tmp_path: Path) -> None:
        """A durable completion keeps the closed verified-holder fields."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        pool = FakeWorkerPool()
        pool.queue_result(
            JobResult(
                ok=False,
                error="lock_timeout",
                value={
                    "failure_kind": "lock_timeout",
                    "repository": "repo-a",
                    "waiting_operation": "clone",
                    "waiting_process_id": 43,
                    "holder_operation": "commit_push",
                    "holder_process_id": 42,
                    "holder_acquired_at": "2026-09-03T12:00:00Z",
                    "holder_source": "owner_sidecar",
                    "wait_duration_s": 2.5004,
                },
            )
        )
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.REPO: StubStage()},
            install_signals=False,
        )
        item = WorkItem(repo="repo-a", kind=ItemKind.REPO, stage=StageName.REPO)
        job = GitJob(
            "repo-a",
            "clone",
            60,
            repository_lock_wait_timeout_s=120,
            kwargs={"repo": "org/repo-a", "dest": str(tmp_path / "repo-a")},
        )

        coordinator._submit(claim_test_item(coordinator, item), JobRequest(job, "CLONE_WAIT"))
        coordinator._drain_completions()

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        complete = next(record for record in records if record["event"] == "complete")
        contention = complete["fields"][-1]["lock"]
        assert contention == {
            "failure_kind": "lock_timeout",
            "repository": "repo-a",
            "waiting_operation": "clone",
            "waiting_process_id": 43,
            "holder_operation": "commit_push",
            "holder_process_id": 42,
            "holder_acquired_at": "2026-09-03T12:00:00Z",
            "holder_source": "owner_sidecar",
            "wait_duration_s": 2.5,
        }

    def test_event_log_completion_records_worker_id(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Completion records include the worker that executed the submitted job."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        pool = FakeWorkerPool()
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.PLANNING: StubStage()},
            install_signals=False,
        )
        result = JobResult(ok=True, value="done")
        object.__setattr__(result, "worker_id", "hephaestus-pipeline-worker_0")
        pool.queue_result(result)
        item = _issue_item(45, StageName.PLANNING)

        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(issue=45), "REVIEWED")
        )
        coordinator._drain_completions()

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        complete = next(record for record in records if record["event"] == "complete")
        assert complete["fields"][-1]["worker_id"] == "hephaestus-pipeline-worker_0"

    def test_job_event_retains_bounded_rebase_failure_diagnostic(self) -> None:
        """Host-owned, redacted rebase evidence survives in the durable event."""
        fields = Coordinator._job_result_event_fields(
            JobResult(
                ok=False,
                error="host rebase continuation signing failed",
                value={
                    "failure_kind": "signing",
                    "phase": "rebase_continue",
                    "returncode": 128,
                    "receipt_error": "receipt unavailable",
                },
                stdout_tail="safe stdout",
                stderr_tail="safe stderr",
            )
        )

        assert fields["rebase_failure_diagnostic"] == {
            "failure_kind": "signing",
            "phase": "rebase_continue",
            "returncode": 128,
            "receipt_error": "receipt unavailable",
            "stdout_tail": "safe stdout",
            "stderr_tail": "safe stderr",
        }

    def test_event_log_redacts_nested_rebase_failure_diagnostics(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Signing recovery evidence never leaks credentials into JSONL events."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        receipt_secret = "sk" + "-live_12345678901234567890"
        stdout_secret = "AKIA" + "1234567890ABCDEF"
        stderr_secret = "sk" + "_live_0123456789abcdef"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        pool = FakeWorkerPool()
        pool.queue_result(
            JobResult(
                ok=False,
                error="host rebase continuation signing failed",
                value={
                    "failure_kind": "continuation",
                    "phase": "rebase_continue",
                    "returncode": 128,
                    "receipt_error": f"receipt token={receipt_secret}",
                },
                stdout_tail=f"AWS credential {stdout_secret}",
                stderr_tail=f"signing credential {stderr_secret}",
            )
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.PLANNING: StubStage()},
            install_signals=False,
        )

        coordinator._submit(
            claim_test_item(coordinator, _issue_item(47, StageName.PLANNING)),
            JobRequest(_agent_job(issue=47), "REVIEWED"),
        )
        coordinator._drain_completions()

        event_text = event_log_path.read_text()
        assert receipt_secret not in event_text
        assert stdout_secret not in event_text
        assert stderr_secret not in event_text
        assert "<redacted>" in event_text

    @pytest.mark.parametrize(
        ("worker_path", "diagnostic_name"),
        (
            ("host_file", "stdout_tail"),
            ("host_file", "stderr_tail"),
            ("worker_result", "stdout_tail"),
            ("worker_result", "stderr_tail"),
            ("called_process", "stdout_tail"),
            ("called_process", "stderr_tail"),
            ("codex_parse_failure", "stdout_tail"),
            ("codex_success", "stdout_tail"),
            ("agent_parse_failure", "stdout_tail"),
            ("agent_success", "stdout_tail"),
            ("build_result", "stdout_tail"),
            ("build_result", "stderr_tail"),
        ),
        ids=(
            "host-file-stdout",
            "host-file-stderr",
            "worker-result-stdout",
            "worker-result-stderr",
            "called-process-stdout",
            "called-process-stderr",
            "codex-parse-failure",
            "codex-success",
            "agent-parse-failure",
            "agent-success",
            "build-result-stdout",
            "build-result-stderr",
        ),
    )
    def test_event_log_redacts_credentials_before_worker_tail_bounds(
        self,
        tmp_path: Path,
        worker_path: str,
        diagnostic_name: str,
    ) -> None:
        """Each worker path redacts a credential before its first tail bound."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        credential_value = "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"
        stream = f"api_key={credential_value}\n" + ("p" * 3980)
        first_bounded_tail = stream[-4000:]
        surviving_suffixes = tuple(
            credential_value[index:]
            for index in range(len(credential_value))
            if credential_value[index:] in first_bounded_tail
        )
        assert len(credential_value) == 32
        assert surviving_suffixes
        stdout, stderr = _worker_diagnostic_streams(diagnostic_name, stream)

        job: AgentJob | BuildTestJob
        worker = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            if worker_path == "host_file":
                source = tmp_path / "source"
                scratch = tmp_path / "scratch"
                source.mkdir()
                scratch.mkdir()
                stream_name = {"stdout_tail": "stdout", "stderr_tail": "stderr"}[diagnostic_name]
                result = worker_pool_module._run_bounded_host_command(
                    (
                        sys.executable,
                        "-c",
                        "import sys; getattr(sys, sys.argv[1]).write(sys.argv[2])",
                        stream_name,
                        stream,
                    ),
                    validation_argv=("uv", "run", "pytest"),
                    source=source,
                    scratch=scratch,
                    environment=dict(os.environ),
                    timeout_s=10,
                    shutdown=threading.Event(),
                )
                job = BuildTestJob("repo-a", source, ("uv", "run", "pytest"), 10)
            elif worker_path == "worker_result":
                job = BuildTestJob("repo-a", tmp_path, ("test-command",), 10)
                first_result = JobResult(
                    ok=False,
                    error="rc=1",
                    stdout_tail=stdout,
                    stderr_tail=stderr,
                )
                with patch.object(worker, "_execute_job", return_value=first_result):
                    result = worker._run(job)
            elif worker_path == "called_process":
                job = replace(_agent_job(issue=48), cwd=tmp_path)
                failure = subprocess.CalledProcessError(
                    1,
                    ("agent",),
                    output=stdout,
                    stderr=stderr,
                )
                with (
                    patch.object(worker_pool_module, "_validate_source_operation_job"),
                    patch.object(
                        worker_pool_module,
                        "_agent_workspace_lease",
                        return_value=nullcontext(tmp_path),
                    ),
                    patch.object(worker, "_invoke_agent", side_effect=failure),
                ):
                    result = worker._run_agent(job)
            elif worker_path.startswith("codex_"):
                parse = {
                    "codex_parse_failure": _reject_worker_output,
                    "codex_success": None,
                }[worker_path]
                job = replace(_agent_job(issue=48), agent="codex", cwd=tmp_path, parse=parse)
                with (
                    patch.object(
                        worker_pool_module,
                        "_uses_codex_implementation_adapter",
                        return_value=True,
                    ),
                    patch.object(worker_pool_module, "validate_agent_execution_support"),
                    patch.object(
                        worker,
                        "_run_codex_implementation",
                        return_value=AgentRunResult(stream, "", "session-48"),
                    ),
                ):
                    result = worker._invoke_agent(
                        job,
                        tmp_path,
                        deadline_s=60.0,
                        remaining_timeout=lambda: 10,
                    )
            elif worker_path.startswith("agent_"):
                parse = {
                    "agent_parse_failure": _reject_worker_output,
                    "agent_success": None,
                }[worker_path]
                job = replace(_agent_job(issue=48), agent="codex", cwd=tmp_path, parse=parse)
                breaker = MagicMock()
                breaker.call.side_effect = lambda operation: operation()
                with (
                    patch.object(
                        worker_pool_module,
                        "_uses_codex_implementation_adapter",
                        return_value=False,
                    ),
                    patch.object(worker_pool_module, "resolve_agent", return_value="codex"),
                    patch.object(worker_pool_module, "validate_agent_execution_support"),
                    patch.object(worker_pool_module, "get_circuit_breaker", return_value=breaker),
                    patch.object(
                        worker_pool_module,
                        "run_agent_session",
                        return_value=AgentRunResult(stream, "", "session-48"),
                    ),
                ):
                    result = worker._invoke_agent(
                        job,
                        tmp_path,
                        deadline_s=60.0,
                        remaining_timeout=lambda: 10,
                    )
            else:
                job = BuildTestJob("repo-a", tmp_path, ("test-command",), 10)
                completed = subprocess.CompletedProcess(
                    job.argv,
                    1,
                    stdout=stdout,
                    stderr=stderr,
                )
                with (
                    patch.object(worker_pool_module, "build_python_phase_env", return_value={}),
                    patch.object(worker_pool_module, "run_subprocess", return_value=completed),
                ):
                    result = worker._run_build_test(job)
        finally:
            worker.shutdown()

        pool = FakeWorkerPool()
        pool.queue_result(result)
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                loops=1,
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.PLANNING: StubStage()},
            install_signals=False,
        )

        coordinator._submit(
            claim_test_item(coordinator, _issue_item(48, StageName.PLANNING)),
            JobRequest(job, "REVIEWED"),
        )
        coordinator._drain_completions()

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        complete = next(record for record in records if record["event"] == "complete")
        durable_diagnostic = complete["fields"][-1]["diagnostics"][diagnostic_name]
        assert credential_value not in durable_diagnostic
        assert all(suffix not in durable_diagnostic for suffix in surviving_suffixes)
        assert "api_key=<redacted>" in durable_diagnostic

    def test_event_log_redacts_worker_pem_before_git_assignments(self, tmp_path: Path) -> None:
        """A worker and its durable event mask a complete assigned PEM block."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        begin = "-----BEGIN " + "PRIVATE KEY" + "-----"
        end = "-----END " + "PRIVATE KEY" + "-----"
        key_material = "TEST ONLY PRIVATE KEY BODY"
        stream = f"before\nclient_secret={begin}\n{key_material}\n{end}\nafter"
        job = BuildTestJob("repo-a", tmp_path, ("test-command",), 10)
        worker = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            with patch.object(
                worker,
                "_execute_job",
                return_value=JobResult(ok=False, error="rc=1", stderr_tail=stream),
            ):
                result = worker._run(job)
        finally:
            worker.shutdown()

        assert key_material not in result.stderr_tail
        assert result.stderr_tail == "before\nclient_secret=<redacted>\nafter"

        pool = FakeWorkerPool()
        pool.queue_result(result)
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                loops=1,
                projects_dir=tmp_path,
                event_log_path=event_log_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.PLANNING: StubStage()},
            install_signals=False,
        )
        coordinator._submit(
            claim_test_item(coordinator, _issue_item(49, StageName.PLANNING)),
            JobRequest(job, "REVIEWED"),
        )
        coordinator._drain_completions()

        event_text = event_log_path.read_text()
        assert key_material not in event_text
        assert "client_secret=<redacted>" in event_text

    def test_submit_forwards_claim_context_to_worker_pool(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Submitted jobs carry item/stage context for worker-claim logging."""
        config = PipelineConfig(
            org="org", repos=["repo-a"], loops=1, projects_dir=tmp_path, rate_guard_enabled=False
        )
        pool = FakeWorkerPool()
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.PLANNING: StubStage()},
            install_signals=False,
        )
        item = _issue_item(46, StageName.PLANNING)

        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(issue=46), "REVIEWED")
        )

        assert pool.submitted_claims == [("repo-a#46", "planning")]

    def test_event_log_path_sanitizes_job_error_text(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Job completions persist safe error classes, not raw error text."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        stage = StubStage()
        pool = FakeWorkerPool()
        pool.queue_result(JobResult(ok=False, error="token=secret private-endpoint"))
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(pool, None),
            stages={StageName.PLANNING: stage},
            install_signals=False,
        )
        item = _issue_item(44, StageName.PLANNING)

        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(issue=44), "REVIEWED")
        )
        coordinator._drain_completions()

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        text = event_log_path.read_text()
        complete = next(record for record in records if record["event"] == "complete")
        assert "token=secret" not in text
        assert "private-endpoint" not in text
        assert complete["fields"][-1]["error"] == "error"

    def test_event_log_path_persists_resumable_records(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Interrupted items leave durable resumable breadcrumbs."""
        event_log_path = tmp_path / "pipeline-events.jsonl"
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            loops=1,
            projects_dir=tmp_path,
            event_log_path=event_log_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        item = _issue_item(44, StageName.PR_REVIEW)
        item.state = "REVIEW_WAIT"

        coordinator._park_resumable(item)

        records = [json.loads(line) for line in event_log_path.read_text().splitlines()]
        assert records[-1]["event"] == "resumable"
        assert records[-1]["fields"] == ["repo-a#44", "pr_review", "REVIEW_WAIT"]

    def test_park_resumable_does_not_keep_private_buffer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """RESUMABLE parking should not accumulate hidden coordinator state."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(44, StageName.PR_REVIEW)
        item.state = "REVIEW_WAIT"

        coordinator._park_resumable(item)

        assert "_resumable" not in coordinator.__dict__

    def test_park_resumable_reports_a_receipt_backed_recovery_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An interrupt after remote drift keeps the current-run recovery guidance."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        repo_root = tmp_path / "repo-a"
        worktree = repo_root / "build" / ".worktrees" / "review-pr-44"
        worktree.mkdir(parents=True)
        (worktree / ".git").mkdir()
        record_direct_review_recovery(
            repo_root=repo_root,
            issue=44,
            pr=1001,
            worktree=worktree,
            branch="44-auto",
            expected_remote_sha="a" * 40,
            source_sha="b" * 40,
        )
        item = _issue_item(44, StageName.PR_REVIEW)
        item.pr = 1001

        coordinator._park_resumable(item)

        assert coordinator._active_recovery_worktrees() == [("repo-a", 44, str(worktree.resolve()))]

    def test_park_resumable_reports_an_unreceipted_detached_push_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A shutdown preserves inspection guidance even when receipt creation failed."""
        coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
        item = _issue_item(44, StageName.PR_REVIEW)
        item.pr = 1001
        worktree = tmp_path / "review-pr-1001"
        worktree.mkdir()
        item.worktree = str(worktree)
        item.state = "PUSH_WAIT"
        item.payload["direct_pr_worktree"] = item.worktree
        item.payload["detached_push_failure"] = "remote_changed_unrecorded"

        coordinator._park_resumable(item)

        assert coordinator._active_recovery_worktrees() == [("repo-a", 44, str(worktree))]


class TestPipelineScopeWiring:
    """Scope-trimmed routing + the planner CLI's --force re-plan override (#1820)."""

    @pytest.fixture(autouse=True)
    def _stub_open_issue_filter(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep scope-wiring tests unit-local; filter behavior has its own test."""
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )

    def _scoped_config(
        self,
        tmp_path: Path,
        *,
        issues: list[int],
        force: bool = False,
        parallel_repos: int = 1,
    ) -> PipelineConfig:

        return PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=issues,
            loops=1,
            parallel_repos=parallel_repos,
            projects_dir=tmp_path,
            scope=PipelineScope(frozenset({StageName.PLANNING, StageName.PLAN_REVIEW})),
            force=force,
            rate_guard_enabled=False,
        )

    def test_scoped_routes_include_finished_sink(self, tmp_path: Path) -> None:
        """A scoped run's route table always carries the FINISHED sink row."""
        config = self._scoped_config(tmp_path, issues=[1])
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        # Auxiliary learning and the FINISHED sink are implicit in every scope.
        assert set(coordinator._routes) == {
            StageName.PLANNING,
            StageName.PLAN_REVIEW,
            StageName.LEARNING,
            StageName.FINISHED,
        }
        # PLANNING.next (PLAN_REVIEW) stays in scope; PLAN_REVIEW.next
        # (IMPLEMENTATION) is out of scope -> rewritten to FINISHED.
        assert coordinator._routes[StageName.PLANNING].next == StageName.PLAN_REVIEW
        assert coordinator._routes[StageName.PLAN_REVIEW].next == StageName.FINISHED

    def test_full_run_uses_global_routes(self, tmp_path: Path) -> None:
        """Without a scope the coordinator routes through the full ROUTES table.

        It uses a COPY of ROUTES, not the shared object itself, so an
        in-place edit of ``self._routes`` can never corrupt the module-level
        table for other runs (#2294).
        """
        from hephaestus.automation.pipeline.routing import ROUTES

        config = PipelineConfig(
            org="org", repos=["repo-a"], loops=1, projects_dir=tmp_path, rate_guard_enabled=False
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator._routes == ROUTES
        assert coordinator._routes is not ROUTES

    def test_direct_issue_scope_hydrates_issue_context_payload(self, tmp_path: Path) -> None:
        """Explicit --issues seeding preserves the real issue title/body for prompts."""
        gh = FakeStageGitHub(
            labels=["state:needs-plan"],
            issue_title="Hydrate planner context",
            issue_body="Use the real issue body.",
        )
        config = self._scoped_config(tmp_path, issues=[1881])
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entries = [
            coordinator._seed_direct_pr_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.prs
        ] + [
            coordinator._seed_direct_issue_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.issues
        ]
        item = coordinator._entry_to_item(entries[0], "repo-a")

        assert entries[0].issue_title == "Hydrate planner context"
        assert entries[0].issue_body == "Use the real issue body."
        assert item.payload["issue_title"] == "Hydrate planner context"
        assert item.payload["issue_body"] == "Use the real issue body."

    def test_seed_pass_filters_closed_explicit_issues_before_classification(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Closed explicit --issues are dropped before pipeline classification (#1899)."""

        class RecordingGitHub(FakeStageGitHub):
            def __init__(self) -> None:
                super().__init__(labels=["state:needs-plan"])
                self.issue_json_calls: list[int] = []

            def gh_issue_json(self, issue_number: int) -> dict[str, Any]:
                self.issue_json_calls.append(issue_number)
                return super().gh_issue_json(issue_number)

        def fake_filter(
            repo: tuple[str, str], issue_numbers: list[int], **_kwargs: Any
        ) -> list[int]:
            assert repo == ("org", "repo-a")
            assert issue_numbers == [1, 2, 3]
            return [1, 3]

        gh = RecordingGitHub()
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            fake_filter,
        )
        config = self._scoped_config(tmp_path, issues=[1, 2, 3], parallel_repos=2)
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator._seed_pass() == 1
        coordinator._drain_queues()
        coordinator._drain_completions()
        coordinator._drain_completions()
        coordinator._drain_direct_pr_source()
        coordinator._drain_direct_issue_source()
        assert [item.issue for item in coordinator.items] == [1, 3]
        assert gh.issue_json_calls == [1, 3]

    def test_at_or_past_plan_go_issue_clamps_to_finished(self, tmp_path: Path) -> None:
        """A plan-go issue classifies to IMPLEMENTATION; the scope clamps it to FINISHED-pass."""
        gh = FakeStageGitHub(labels=["state:plan-go"])
        config = self._scoped_config(tmp_path, issues=[1])
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator.run() == 0
        assert len(coordinator.ledger) == 1
        result = coordinator.ledger[0]
        assert result.passed
        assert result.final_stage is StageName.FINISHED
        # The item never entered an out-of-scope IMPLEMENTATION stage.
        assert all(item.stage is StageName.FINISHED for item in coordinator.items)

    def test_force_reroutes_plan_go_issue_to_planning(self, tmp_path: Path) -> None:
        """--force re-routes an at-or-past-plan-go issue back to the scope's first stage."""
        gh = FakeStageGitHub(labels=["state:plan-go"])
        config = self._scoped_config(tmp_path, issues=[1], force=True)
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entries = [
            coordinator._seed_direct_pr_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.prs
        ] + [
            coordinator._seed_direct_issue_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.issues
        ]

        assert len(entries) == 1
        assert entries[0].stage is StageName.PLANNING
        assert "force re-plan" in entries[0].reason

    def test_force_reroutes_open_pr_with_plan_go_to_planning(self, tmp_path: Path) -> None:
        """An existing PR cannot suppress an explicitly requested fresh plan epoch."""
        gh = FakeStageGitHub(labels=["state:plan-go"], open_pr=77)
        config = self._scoped_config(tmp_path, issues=[1], force=True)
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entries = [
            coordinator._seed_direct_pr_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.prs
        ] + [
            coordinator._seed_direct_issue_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.issues
        ]

        assert len(entries) == 1
        assert entries[0].stage is StageName.PLANNING
        assert "force re-plan" in entries[0].reason

    def test_force_is_propagated_to_stage_context(self, tmp_path: Path) -> None:
        """The stage sees the same force value that changed seed routing."""
        config = self._scoped_config(tmp_path, issues=[1], force=True)

        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator._ctx_for_repo("repo-a").config.force is True

    def test_codex_isolation_inputs_are_propagated_to_stage_context(self, tmp_path: Path) -> None:
        """The stage receives each typed Codex isolation input."""
        lock_path = (tmp_path / "deployment-lock.json").absolute()
        digest = "c" * 64
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            projects_dir=tmp_path,
            scope=PipelineScope(frozenset({StageName.PLANNING, StageName.PLAN_REVIEW})),
            codex_isolation_adapter="production",
            codex_isolation_deployment_lock=lock_path,
            codex_isolation_deployment_lock_sha256=digest,
            rate_guard_enabled=False,
        )

        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator._ctx_for_repo("repo-a").config.codex_isolation_adapter == "production"
        assert (
            coordinator._ctx_for_repo("repo-a").config.codex_isolation_deployment_lock == lock_path
        )
        assert (
            coordinator._ctx_for_repo("repo-a").config.codex_isolation_deployment_lock_sha256
            == digest
        )

    def test_force_leaves_pre_scope_stage_untouched(self, tmp_path: Path) -> None:
        """--force must NOT pull a PRE-scope stage forward into the scope.

        Regression (#1820 review): under a later scope (e.g.
        implementation->pr_review) a PLANNING classification is upstream of the
        scope. force is a redo knob for work at-or-past the scope, not a
        fast-forward that advances un-started upstream work into it.
        """
        # Scope starts at IMPLEMENTATION; PLANNING is pre-scope.
        scope = PipelineScope(frozenset({StageName.IMPLEMENTATION, StageName.PR_REVIEW}))
        config = self._scoped_config(tmp_path, issues=[1], force=True)
        config = replace(config, scope=scope)
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entry = coordinator._seed_direct_issue_entry(
            "repo-a", 1, github=coordinator._ctx_for_repo("repo-a").github
        )
        stage, reason = entry.stage, entry.reason

        assert stage is StageName.PLANNING  # left untouched, NOT forced to IMPLEMENTATION
        assert "force re-plan" not in reason

    def test_needs_plan_issue_seeds_into_planning_within_scope(self, tmp_path: Path) -> None:
        """An in-scope PLANNING classification is preserved (no clamp)."""
        gh = FakeStageGitHub(labels=["state:needs-plan"])
        config = self._scoped_config(tmp_path, issues=[1])
        coordinator = Coordinator(
            config,
            github=gh,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        entries = [
            coordinator._seed_direct_pr_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.prs
        ] + [
            coordinator._seed_direct_issue_entry(
                "repo-a", number, github=coordinator._ctx_for_repo("repo-a").github
            )
            for number in coordinator.config.issues
        ]

        assert len(entries) == 1
        assert entries[0].stage is StageName.PLANNING


class TestConfigWiring:
    """PipelineConfig fields reach the per-repo StageContext the stages read."""

    def test_budget_override_takes_precedence_over_routes_default(self, tmp_path: Path) -> None:
        """Budget overrides take precedence over the routing-table default."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            projects_dir=tmp_path,
            budget_overrides={"merge": 3},
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        ctx = coordinator._ctx_for_repo("repo-a")

        assert ctx.budget("merge") == 3

    def test_pipeline_config_is_stage_context_authority(self, tmp_path: Path) -> None:
        """Every stage receives the exact authoritative PipelineConfig object."""
        config = PipelineConfig(
            org="org",
            repos=["repo-a"],
            projects_dir=tmp_path,
            no_advise=True,
            enable_learn=False,
            nitpick=True,
            reset_plan_review_sessions=frozenset({42}),
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        ctx = coordinator._ctx_for_repo("repo-a")

        assert ctx.config is config
        assert ctx.config.enable_advise is False
        assert ctx.config.enable_learn is False
        assert ctx.config.nitpick is True
        # Caller-owned configuration stays immutable; the per-run consumption
        # copy lives on the StageContext (POLA).
        assert ctx.config.reset_plan_review_sessions == frozenset({42})
        reset_issues = ctx.plan_review_session_resets
        assert reset_issues == {42}
        reset_issues.discard(42)
        assert not reset_issues
        assert ctx.config.reset_plan_review_sessions == frozenset({42})


@pytest.mark.parametrize("stage", [StageName.PLANNING, StageName.PR_REVIEW, StageName.MERGE_WAIT])
def test_manual_rebase_routes_selected_item_then_retains_normal_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: StageName
) -> None:
    """A manual rebase runs before the selected item's normal stage."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
    coordinator.config = replace(coordinator.config, rebase=True)
    entry = SeedEntry("issue", 8, stage, "selected", pr_number=18)
    item = coordinator._prepare_direct_item(entry, "repo-a", "")
    assert item.stage is StageName.IMPLEMENTATION
    assert item.payload["manual_rebase_required"] is True
    assert item.payload["manual_rebase_resume_stage"] == stage.value
    assert coordinator._push_item(item, item.stage, enter=True)
    linked = SeedEntry("pr", 18, StageName.PR_REVIEW, "selected", issue_number=8)
    repeated = coordinator._prepare_direct_item(linked, "repo-a", "")
    assert repeated.stage is StageName.PR_REVIEW
    assert not repeated.payload.get("manual_rebase_required")


def test_manual_rebase_does_not_override_terminal_selection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A closed or skipped item retains its terminal result."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
    coordinator.config = replace(coordinator.config, rebase=True)
    item = coordinator._prepare_direct_item(
        SeedEntry("issue", 8, StageName.FINISHED, "closed"), "repo-a", ""
    )
    assert item.stage is StageName.FINISHED
    assert not item.payload.get("manual_rebase_required")


def test_manual_rebase_request_survives_full_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full queue must not consume a manual rebase request."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch)
    coordinator.config = replace(coordinator.config, rebase=True)
    entry = SeedEntry("issue", 8, StageName.PLANNING, "selected")
    item = coordinator._prepare_direct_item(entry, "repo-a", "")
    with patch.object(coordinator.queues[item.stage], "offer", return_value=False):
        assert not coordinator._push_item(item, item.stage, enter=True, defer_if_full=True)
    retry = coordinator._prepare_direct_item(entry, "repo-a", "")
    assert retry.stage is StageName.IMPLEMENTATION
    assert retry.payload["manual_rebase_required"] is True
    assert coordinator._push_item(retry, retry.stage, enter=True)
    later = coordinator._prepare_direct_item(entry, "repo-a", "")
    assert later.stage is StageName.PLANNING
    assert not later.payload.get("manual_rebase_required")


@pytest.mark.parametrize("rebase", [False, True])
def test_update_plan_runs_once_and_follows_manual_rebase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rebase: bool
) -> None:
    """Update a selected plan once, after an optional manual rebase."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, issues=[8])
    coordinator.config = replace(coordinator.config, rebase=rebase, update_plan=True)
    stage, reason, _ = coordinator._scope_seed_decision(
        8, StageName.IMPLEMENTATION, "plan approved", None, repo="repo-a"
    )
    assert stage is StageName.PLANNING
    entry = SeedEntry("issue", 8, stage, reason)
    item = coordinator._prepare_direct_item(entry, "repo-a", "")
    assert item.payload["update_plan_required"] is True
    if rebase:
        assert item.stage is StageName.IMPLEMENTATION
        assert item.payload["manual_rebase_resume_stage"] == StageName.PLANNING.value
    else:
        assert item.stage is StageName.PLANNING
    assert coordinator._push_item(item, item.stage, enter=True)
    repeated_stage, _, _ = coordinator._scope_seed_decision(
        8, StageName.IMPLEMENTATION, "plan approved", None, repo="repo-a"
    )
    assert repeated_stage is StageName.IMPLEMENTATION
    repeated = coordinator._prepare_direct_item(
        SeedEntry("issue", 8, repeated_stage, "plan approved"), "repo-a", ""
    )
    assert not repeated.payload.get("update_plan_required")


@pytest.mark.parametrize("stage", [None, StageName.FINISHED, StageName.LEARNING])
def test_update_plan_preserves_excluded_and_terminal_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: StageName | None
) -> None:
    """A plan update does not reopen excluded or complete work."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, issues=[8])
    coordinator.config = replace(coordinator.config, update_plan=True)
    selected, _, _ = coordinator._scope_seed_decision(8, stage, "closed", None, repo="repo-a")
    assert selected is stage


def test_update_plan_does_not_change_unselected_pr_issue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A selected PR does not expand the plan-update issue selection."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, issues=[8])
    coordinator.config = replace(coordinator.config, update_plan=True, prs=[19])
    selected, _, _ = coordinator._scope_seed_decision(
        9, StageName.PR_REVIEW, "PR selected", None, repo="repo-a"
    )
    assert selected is StageName.PR_REVIEW
    item = coordinator._prepare_direct_item(
        SeedEntry("pr", 19, selected, "PR selected", issue_number=9), "repo-a", ""
    )
    assert not item.payload.get("update_plan_required")


def test_update_plan_request_survives_full_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full queue retains the requested plan update."""
    coordinator, _, _ = make_coordinator(tmp_path, monkeypatch, issues=[8])
    coordinator.config = replace(coordinator.config, update_plan=True)
    item = coordinator._prepare_direct_item(
        SeedEntry("issue", 8, StageName.PLANNING, "selected"), "repo-a", ""
    )
    with patch.object(coordinator.queues[item.stage], "offer", return_value=False):
        assert not coordinator._push_item(item, item.stage, enter=True, defer_if_full=True)
    selected, _, _ = coordinator._scope_seed_decision(
        8, StageName.IMPLEMENTATION, "plan approved", frozenset({StageName.PLANNING}), repo="repo-a"
    )
    assert selected is StageName.PLANNING


def test_update_plan_same_issue_number_in_two_repositories(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each selected repository has its own plan-update request."""
    coordinator, _, _ = make_coordinator(
        tmp_path, monkeypatch, repos=["repo-a", "repo-b"], issues=[8]
    )
    coordinator.config = replace(coordinator.config, update_plan=True)
    entry = SeedEntry("issue", 8, StageName.PLANNING, "selected")
    first = coordinator._prepare_direct_item(entry, "repo-a", "")
    assert coordinator._push_item(first, first.stage, enter=True)
    second = coordinator._prepare_direct_item(entry, "repo-b", "")
    assert second.payload.get("update_plan_required") is True
    first_stage, _, _ = coordinator._scope_seed_decision(
        8, StageName.IMPLEMENTATION, "plan approved", None, repo="repo-a"
    )
    second_stage, _, _ = coordinator._scope_seed_decision(
        8, StageName.IMPLEMENTATION, "plan approved", None, repo="repo-b"
    )
    assert first_stage is StageName.IMPLEMENTATION
    assert second_stage is StageName.PLANNING


@pytest.mark.parametrize("case", ["normal", "fatal", "interrupt", "report_failure"])
def test_run_cleans_up_intakes_after_shutdown_and_reporting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    """All run exits preserve the caller and remove the launch-owned intake."""
    events: list[str] = []

    caller, _revision = _writer_repository(tmp_path)
    remote = tmp_path / "writer-remote.git"
    _git(caller, "remote", "set-url", "origin", "https://github.com/acme/repo.git")
    (caller / "tracked.txt").write_text("staged\n", encoding="utf-8")
    _git(caller, "add", "tracked.txt")
    (caller / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
    (caller / "untracked.txt").write_text("keep\n", encoding="utf-8")
    before = _caller_state(caller)

    pools: list[_OrderedWorkerPool] = []

    # ``run_identity`` keeps a default so the factory satisfies the
    # ``WorkerFactory`` protocol; the coordinator introspects the signature
    # and passes the run identity when the parameter exists.
    def main_factory(*, run_identity: str = "unknown", **kwargs: Any) -> _OrderedWorkerPool:
        pool = _OrderedWorkerPool(
            events=events,
            lock_dir=tmp_path / "locks",
            run_identity=run_identity,
            **kwargs,
        )
        pools.append(pool)
        return pool

    auxiliary = _OrderedAuxiliaryPool(events)
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=[],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(),
        pool_factory=main_factory,
        auxiliary_pool_factory=auxiliary.factory,
        install_signals=False,
    )
    main = pools[0]
    run_intake_git = _LocalIntakeGitRunner(remote)

    intake_job = GitJob(
        repo="repo-a",
        op="prepare_intake",
        timeout_s=30,
        kwargs={"repo": "acme/repo", "caller_root": str(caller)},
    )
    with (
        patch.object(worker_pool_module, "_trusted_gh_executable", return_value="gh"),
        patch.object(worker_pool_module, "_trusted_remote_git_config", return_value=()),
        patch("hephaestus.git.git_utils.run", side_effect=run_intake_git),
    ):
        intake_result = main._git_prepare_intake(intake_job)
    assert intake_result.ok
    assert isinstance(intake_result.value, dict)
    intake_path = Path(str(intake_result.value["path"]))
    assert intake_path.is_dir()
    manager = RepoIntakeManager(
        caller,
        repository="acme/repo",
        gh_command="gh",
        timeout_s=30,
        git_runner=run_intake_git,
        git_env=worker_pool_module._controlled_git_env(),
        remote_config=(),
        launch_identity=coordinator.config.run_identity,
    )
    with pytest.raises(RepoIntakeError, match="repository_intake_launch_in_use"):
        with manager.owner():
            pass
    original_finalize = coordinator._finalize_resumable

    def finalize() -> None:
        original_finalize()
        events.append("resumable")

    monkeypatch.setattr(coordinator, "_seed_pass", _ExitSeed(case, coordinator))
    monkeypatch.setattr(coordinator, "_finalize_resumable", finalize)
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.coordinator_runtime.summary_mod.print_summary",
        _SummaryReporter(case, events),
    )

    if case == "report_failure":
        with pytest.raises(RuntimeError, match="injected report failure"):
            coordinator.run()
    else:
        coordinator.run()

    assert _caller_state(caller) == before
    assert not intake_path.exists()
    assert "main_cleanup" in events
    assert events == [
        "main_shutdown",
        "auxiliary_shutdown",
        "resumable",
        "summary",
        "main_cleanup",
    ]


def make_admission_coordinator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, dry_run: bool = False
) -> tuple[Coordinator, FakeWorkerPool, FakeStageGitHub]:
    """Build one coordinator with bounded real capacity for admission tests."""
    return make_coordinator(tmp_path, monkeypatch, max_workers=4, dry_run=dry_run)


def _decomposition_epoch(seed: str = "coordinator admission epoch") -> str:
    """Return one 64-hex requirements-epoch identity for admission tests."""
    import hashlib

    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


_ADMISSION_PARENT_BODY = "The authoritative parent issue body."


def _decomposition_unit_payload(node_id: str, **overrides: Any) -> dict[str, Any]:
    """Return one valid closed-schema work-unit payload."""
    payload: dict[str, Any] = {
        "node_id": node_id,
        "title": f"Implement {node_id}",
        "owned_behavior": f"Node {node_id} owns one parser behavior.",
        "repository_paths": ("hephaestus/utils/parser.py",),
        "acceptance_criteria": ("The parser rejects malformed payloads.",),
        "failure_behavior": "The parser raises ValueError.",
        "verification_commands": ("uv run pytest tests/unit/utils/test_parser.py",),
        "expected_evidence": "The focused parser test passes.",
        "prerequisites": (),
        "requirement_ids": ("req-" + "0" * 12,),
        "finding_ids": (),
        "single_pr": True,
    }
    payload.update(overrides)
    return payload


def _publish_decomposition_records(
    gh: FakeStageGitHub,
    parent: int,
    *,
    epoch: str,
    tree: list[dict[str, Any]],
    bindings: dict[str, int],
    revision: int = 3,
) -> None:
    """Publish the complete durable record set for one sealed tree."""
    from hephaestus.automation.pipeline.plan_journal import (
        DecompositionBindings,
        DecompositionIntent,
        DecompositionSeal,
        DecompositionTransitionReceipt,
        publish_decomposition_bindings,
        publish_decomposition_intent,
        publish_decomposition_seal,
        publish_decomposition_transition,
    )

    seal = DecompositionSeal(
        requirements_epoch=epoch,
        draft_digest="c" * 64,
        nodes=tuple(dict(unit) for unit in tree),
    )
    publish_decomposition_seal(parent, seal, gh)
    publish_decomposition_bindings(
        parent,
        DecompositionBindings(
            requirements_epoch=epoch,
            seal_digest=seal.seal_digest,
            bindings=tuple(sorted(bindings.items())),
        ),
        gh,
    )
    publish_decomposition_transition(
        parent,
        DecompositionTransitionReceipt(
            requirements_epoch=epoch,
            labels_added=("epic", "state:skip"),
            labels_removed=("state:needs-plan",),
            needs_plan_confirmed=tuple(sorted(bindings)),
            summary_confirmed=True,
        ),
        gh,
    )
    publish_decomposition_intent(
        parent,
        DecompositionIntent(
            repository="org/repo-a",
            parent=parent,
            requirements_epoch=epoch,
            trigger="convergence",
            source_plan_revision=revision,
            source_plan_fingerprint="b" * 64,
            requirement_manifest=({"identifier": "req-" + "0" * 12, "digest": "d" * 64},),
            finding_manifest=(),
            created_at="2026-01-01T00:00:00+00:00",
        ),
        gh,
    )


def _admission_child_payloads(
    parent: int,
    node_bindings: dict[str, int],
    *,
    epoch: str,
    revision: int = 3,
    prerequisite_issues: dict[str, int] | None = None,
) -> dict[int, str]:
    """Render the exact expected body for each bound child."""
    from hephaestus.automation.plan_decomposition import (
        child_recovery_marker,
        normalize_work_unit,
        render_child_body,
    )

    prerequisites = prerequisite_issues or {}
    bodies: dict[int, str] = {}
    for node_id, issue_number in sorted(node_bindings.items(), key=lambda entry: entry[1]):
        unit = normalize_work_unit(_decomposition_unit_payload(node_id))
        assert unit is not None
        bodies[issue_number] = render_child_body(
            parent_issue=parent,
            unit=unit,
            prerequisite_issues={
                prerequisite: issue
                for prerequisite, issue in prerequisites.items()
                if prerequisite in unit.prerequisites
            },
            plan_revision=revision,
            requirements_epoch=epoch,
            marker=child_recovery_marker(
                repository="org/repo-a",
                parent_issue=parent,
                requirements_epoch=epoch,
                generation=1,
                node_id=node_id,
            ),
        )
    return bodies


def _seed_admission_children(
    gh: FakeStageGitHub,
    bodies: dict[int, str],
    node_bindings: dict[str, int],
    *,
    labels: dict[int, set[str]] | None = None,
) -> None:
    """Seed each bound child issue with its sealed title, body, and labels."""
    for node_id, issue_number in node_bindings.items():
        gh.issues[issue_number] = {
            "title": f"Implement {node_id}",
            "body": bodies[issue_number],
            "state": "OPEN",
        }
    for issue_number, label_set in (labels or {}).items():
        gh.labels[issue_number] = set(label_set)


def _admission_parent_item(
    parent: int, children: list[dict[str, Any]], *, body: str = "The parent body"
) -> WorkItem:
    item = WorkItem(repo="repo-a", kind=ItemKind.ISSUE, issue=parent, stage=StageName.PLAN_REVIEW)
    item.payload["issue_body"] = body
    item.payload["decomposition_children"] = children
    item.state = "VERIFY"
    return item


def test_agent_heartbeat_event_uses_current_pid_and_independent_cadence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A quiet agent emits its own event without an implementer checkpoint."""
    from hephaestus.automation.pipeline.agent_heartbeat import AgentHeartbeatRegistry

    coordinator, _pool, _gh = make_coordinator(tmp_path, monkeypatch)
    clock = [100.0]
    coordinator._agent_heartbeats = AgentHeartbeatRegistry(clock=lambda: clock[0])
    record_event = MagicMock()
    monkeypatch.setattr(coordinator, "_record_event", record_event)

    with coordinator._agent_heartbeats.observe(
        "org/repo-a#3871", "implementation", "claude"
    ) as track:
        with track(97531):
            coordinator._observe_agent_heartbeats()
            clock[0] += 59.0
            coordinator._observe_agent_heartbeats()
            clock[0] += 1.0
            coordinator._observe_agent_heartbeats()

    assert record_event.call_args_list == [
        (
            (
                "agent_heartbeat",
                "org/repo-a#3871",
                {
                    "stage": "implementation",
                    "provider": "claude",
                    "elapsed_s": 0.0,
                    "pid": 97531,
                },
            ),
            {},
        ),
        (
            (
                "agent_heartbeat",
                "org/repo-a#3871",
                {
                    "stage": "implementation",
                    "provider": "claude",
                    "elapsed_s": 60.0,
                    "pid": 97531,
                },
            ),
            {},
        ),
    ]


def test_coordinator_injects_heartbeat_registry_into_supporting_worker_factory(
    tmp_path: Path,
) -> None:
    """The coordinator shares its clock-backed registry with a capable pool."""
    from hephaestus.automation.pipeline.agent_heartbeat import AgentHeartbeatRegistry

    captured: list[AgentHeartbeatRegistry] = []

    def pool_factory(
        *,
        size: int,
        shutdown: threading.Event,
        completion_q: CompletionQueue,
        agent_heartbeats: AgentHeartbeatRegistry | None = None,
        **_kwargs: object,
    ) -> FakeWorkerPool:
        assert agent_heartbeats is not None
        captured.append(agent_heartbeats)
        return FakeWorkerPool(size=size, shutdown=shutdown, completion_q=completion_q)

    auxiliary = FakeWorkerPool()
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=[],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(),
        pool_factory=pool_factory,
        auxiliary_pool_factory=auxiliary.factory,
        install_signals=False,
    )

    assert captured == [coordinator._agent_heartbeats]


class _WatchPassStage(Stage):
    """Complete each watched issue without a worker job and record its number."""

    def __init__(self, events: list[tuple[str, int]]) -> None:
        self._events = events

    def on_enter(self, item: WorkItem, ctx: Any) -> None:
        del item, ctx

    def step(self, item: WorkItem, ctx: Any) -> StageOutcome:
        del ctx
        assert item.issue is not None
        self._events.append(("complete", item.issue))
        return StageOutcome(Disposition.FINISH_PASS, f"completed #{item.issue}")

    def on_job_done(self, item: WorkItem, result: Any, ctx: Any) -> None:
        del item, result, ctx
        raise AssertionError("the watched-pass stage must not submit a job")


def test_watch_admits_new_lane_without_relaunch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A watched explicit scope admits a discovered issue without a new run."""
    events: list[tuple[str, int]] = []
    snapshots = deque([[1], [1, 2]])
    active_snapshot = [1]
    discovery_calls: list[list[int]] = []
    waits: list[float] = []

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        nonlocal active_snapshot
        if snapshots:
            active_snapshot = snapshots.popleft()
        discovery_calls.append(list(active_snapshot))
        for number in active_snapshot:
            yield {"number": number, "labels": [], "title": f"Issue {number}"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        allowed = set(active_snapshot)
        return [number for number in issues if number in allowed]

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    now = [0.0]

    def clock() -> float:
        return now[0]

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=2,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=clock,
    )

    def fake_wait(timeout: float) -> None:
        waits.append(timeout)
        now[0] += 1.0
        coordinator._drain_completions()

    monkeypatch.setattr(coordinator, "_wait_for_completion", fake_wait)
    coordinator.stages[StageName.PLANNING] = _WatchPassStage(events)
    seed_pass = MagicMock(wraps=coordinator._seed_pass)
    monkeypatch.setattr(coordinator, "_seed_pass", seed_pass)

    assert coordinator.run() == 0

    assert events == [("complete", 1), ("complete", 2)]
    assert seed_pass.call_count == 1
    assert coordinator._loops_run == 1
    assert coordinator._terminal_summary.total == 2
    assert coordinator._terminal_summary.dispositions == {"pass": 2}
    assert coordinator._terminal_issue_keys == {("repo-a", 1), ("repo-a", 2)}
    assert discovery_calls[:2] == [[1], [1, 2]]
    assert waits
    assert coordinator._direct_issue_source is None
    assert coordinator._all_idle()


def test_watch_resets_idle_window_after_admitted_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """New work resets the idle window so a later issue is still admitted."""
    events: list[tuple[str, int]] = []
    snapshots = deque([[1], [1, 2], [1, 2, 3]])
    active_snapshot = [1]
    discovery_calls: list[list[int]] = []

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        nonlocal active_snapshot
        if snapshots:
            active_snapshot = snapshots.popleft()
        discovery_calls.append(list(active_snapshot))
        for number in active_snapshot:
            yield {"number": number, "labels": [], "title": f"Issue {number}"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        allowed = set(active_snapshot)
        return [number for number in issues if number in allowed]

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    now = [0.0]

    def fake_wait(timeout: float) -> None:
        del timeout
        now[0] += 1.0
        coordinator._drain_completions()

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=2,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: now[0],
    )
    monkeypatch.setattr(coordinator, "_wait_for_completion", fake_wait)
    coordinator.stages[StageName.PLANNING] = _WatchPassStage(events)

    assert coordinator.run() == 0
    assert events == [("complete", 1), ("complete", 2), ("complete", 3)]
    assert discovery_calls[:3] == [[1], [1, 2], [1, 2, 3]]
    assert coordinator._direct_issue_source is None
    assert coordinator._all_idle()


def test_watch_empty_pass_waits_then_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unchanged watched snapshot waits one poll and then exits at the bound."""
    events: list[tuple[str, int]] = []
    discovery_calls: list[list[int]] = []

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        discovery_calls.append([1])
        yield {"number": 1, "labels": [], "title": "Issue 1"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        return [number for number in issues if number == 1]

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    now = [0.0]

    def clock() -> float:
        return now[0]

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=clock,
    )

    def fake_wait(timeout: float) -> None:
        del timeout
        now[0] += 1.0
        coordinator._drain_completions()

    monkeypatch.setattr(coordinator, "_wait_for_completion", fake_wait)
    coordinator.stages[StageName.PLANNING] = _WatchPassStage(events)

    assert coordinator.run() == 0
    assert events == [("complete", 1)]
    assert discovery_calls == [[1]]
    assert coordinator._terminal_summary.total == 1
    assert coordinator._direct_issue_source is None


def test_watch_deadline_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An expired idle window exits without another discovery poll."""
    discovery_calls: list[int] = []

    def fail_iter(*_args: Any, **_kwargs: Any) -> Any:
        discovery_calls.append(1)
        yield {"number": 2, "labels": [], "title": "Issue 2"}

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        fail_iter,
    )
    now = [10.0]

    def clock() -> float:
        return now[0]

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=clock,
    )
    coordinator._direct_scope_repo = "repo-a"
    coordinator._direct_scope_base_sha = "a" * 40
    coordinator._idle_since = 10.0
    now[0] = 11.0

    assert coordinator._watch_explicit_scope() is False
    assert discovery_calls == []
    assert coordinator._direct_issue_source is None


def test_watch_terminal_exclusion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A terminal issue stays excluded even when GitHub still reports it open."""
    active_snapshot = [1, 2]

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        for number in active_snapshot:
            yield {"number": number, "labels": [], "title": f"Issue {number}"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        return [number for number in issues if number in active_snapshot]

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=5,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: 0.0,
    )
    coordinator._direct_scope_repo = "repo-a"
    coordinator._direct_scope_base_sha = "b" * 40
    coordinator._idle_since = 0.0
    terminal = WorkItem(repo="repo-a", kind=ItemKind.ISSUE, issue=1, stage=StageName.FINISHED)
    terminal.result = ItemResult(passed=True, reason="done", final_stage=StageName.FINISHED)
    coordinator._record_terminal_result(terminal)

    assert coordinator._watch_explicit_scope() is True
    source = coordinator._direct_issue_source
    assert source is not None
    assert list(source.issues) == [2]
    assert source.repo == "repo-a"
    assert source.base_sha == "b" * 40
    assert ("repo-a", 1) in coordinator._terminal_issue_keys


def test_watch_live_exclusion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A candidate that is still live is not admitted again by the watch."""
    active_snapshot = [1, 2, 3]

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        for number in active_snapshot:
            yield {"number": number, "labels": [], "title": f"Issue {number}"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        return [number for number in issues if number in active_snapshot]

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=5,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: 0.0,
    )
    coordinator._direct_scope_repo = "repo-a"
    coordinator._direct_scope_base_sha = "c" * 40
    coordinator._idle_since = 0.0
    terminal = WorkItem(repo="repo-a", kind=ItemKind.ISSUE, issue=1, stage=StageName.FINISHED)
    terminal.result = ItemResult(passed=True, reason="done", final_stage=StageName.FINISHED)
    coordinator._record_terminal_result(terminal)
    live = _issue_item(2, StageName.PLANNING)
    assert coordinator._push_item(live, StageName.PLANNING, enter=True) is True
    assert ("repo-a", 2) in coordinator._live_issue_keys()

    assert coordinator._watch_explicit_scope() is True
    source = coordinator._direct_issue_source
    assert source is not None
    assert list(source.issues) == [3]


@pytest.mark.parametrize(
    ("issues", "prs", "watch_seconds"),
    [
        ([], [], 5),
        ([1], [2], 5),
        ([1], [], 0),
    ],
)
def test_watch_library_config_rejects_invalid_scope(
    tmp_path: Path,
    issues: list[int],
    prs: list[int],
    watch_seconds: int,
) -> None:
    """A library caller cannot silently disable or mix the watch scope."""
    with pytest.raises(ValueError, match="watch_issues requires"):
        Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                issues=issues,
                prs=prs,
                loops=1,
                watch_issues=watch_seconds,
                projects_dir=tmp_path,
                rate_guard_enabled=False,
            ),
            github=FakeStageGitHub(),
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )


def test_watch_rebuild_waits_one_idle_poll(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A watch sweep that rebuilds the source still waits one idle poll."""
    active_snapshot = [1, 2]

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        for number in active_snapshot:
            yield {"number": number, "labels": [], "title": f"Issue {number}"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        return list(issues)

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    now = [0.0]

    def fake_wait(timeout: float) -> None:
        del timeout
        now[0] += 1.0

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=5,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: now[0],
    )
    coordinator._direct_scope_repo = "repo-a"
    coordinator._direct_scope_base_sha = "e" * 40
    coordinator._idle_since = 0.0
    monkeypatch.setattr(coordinator, "_wait_for_completion", fake_wait)

    assert coordinator._watch_explicit_scope() is True
    assert coordinator._direct_issue_source is not None
    assert now[0] == 1.0


def test_watch_excluded_open_issue_not_readmitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An excluded open issue is recorded and not re-admitted every sweep."""
    events: list[tuple[str, int]] = []
    discovery_calls = 0
    active_snapshot = [1, 2]

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        nonlocal discovery_calls
        del shutdown, network_timeout
        discovery_calls += 1
        for number in active_snapshot:
            yield {"number": number, "labels": [], "title": f"Issue {number}"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        return list(issues)

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    now = [0.0]

    def fake_wait(timeout: float) -> None:
        del timeout
        now[0] += 1.0
        coordinator._drain_completions()

    gh = FakeStageGitHub(labels=["state:needs-plan"])
    gh.labels[2] = {"state:skip"}
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=3,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=gh,
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: now[0],
    )
    monkeypatch.setattr(coordinator, "_wait_for_completion", fake_wait)
    coordinator.stages[StageName.PLANNING] = _WatchPassStage(events)

    with caplog.at_level(logging.INFO):
        assert coordinator.run() == 0

    assert events == [("complete", 1)]
    assert ("repo-a", 2) in coordinator._excluded_issue_keys
    assert sum("seed excluded" in r.getMessage() for r in caplog.records) == 1
    assert sum("watched issue scope refreshed" in r.getMessage() for r in caplog.records) == 1
    assert discovery_calls <= 5
    assert coordinator._direct_issue_source is None


def test_watch_no_base_sha_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A watch cannot refresh before the direct bootstrap finalizes."""
    discovery_calls: list[int] = []

    def fail_iter(*_args: Any, **_kwargs: Any) -> Any:
        discovery_calls.append(1)
        yield {"number": 2, "labels": [], "title": "Issue 2"}

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        fail_iter,
    )
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=5,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: 0.0,
    )
    coordinator._idle_since = 0.0

    assert coordinator._watch_explicit_scope() is False
    assert discovery_calls == []
    assert coordinator._direct_issue_source is None


def test_watch_refresh_failure_warns_once_per_streak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Repeated refresh failures in one streak log one warning."""

    def failing_iter(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("failed to list open issues")

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        failing_iter,
    )
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=5,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: 0.0,
    )
    coordinator._direct_scope_repo = "repo-a"
    coordinator._direct_scope_base_sha = "d" * 40
    coordinator._idle_since = 0.0
    monkeypatch.setattr(coordinator, "_idle_wait", lambda: None)

    with caplog.at_level(logging.WARNING):
        assert coordinator._watch_explicit_scope() is True
        assert coordinator._watch_explicit_scope() is True

    warnings = [
        record
        for record in caplog.records
        if "watched issue scope refresh failed" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_watch_wave_mode_suppresses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A checkpointed wave takes precedence over the watched refresh."""
    discovery_calls: list[int] = []

    def fail_iter(*_args: Any, **_kwargs: Any) -> Any:
        discovery_calls.append(1)
        yield {"number": 2, "labels": [], "title": "Issue 2"}

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        fail_iter,
    )
    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=5,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=lambda: 0.0,
    )
    coordinator._wave_mode_active = True
    coordinator._direct_scope_repo = "repo-a"
    coordinator._direct_scope_base_sha = "a" * 40
    coordinator._idle_since = 0.0

    assert coordinator._reseed_if_converged() is False
    assert discovery_calls == []
    assert coordinator._direct_issue_source is None


@pytest.mark.parametrize("failure_kind", ["enumeration", "filter"])
def test_watch_refresh_failure_waits_and_exits_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure_kind: str,
) -> None:
    """A discovery or filter failure warns, waits one poll, and exits cleanly."""
    events: list[tuple[str, int]] = []
    filter_calls = 0

    def scripted_iter(_org: str, _repo: str, *, shutdown: Any, network_timeout: float) -> Any:
        del shutdown, network_timeout
        if failure_kind == "enumeration":
            raise RuntimeError("failed to list open issues")
        yield {"number": 2, "labels": [], "title": "Issue 2"}

    def scripted_filter(_repo: Any, issues: list[int], **_kwargs: Any) -> list[int]:
        nonlocal filter_calls
        filter_calls += 1
        if failure_kind == "filter" and filter_calls > 1:
            raise RuntimeError("filter failed")
        return list(issues)

    monkeypatch.setattr(
        "hephaestus.automation.loop_repo_manager._iter_open_issue_meta",
        scripted_iter,
    )
    monkeypatch.setattr(
        "hephaestus.automation.pipeline.admission._filter_open_issues",
        scripted_filter,
    )
    now = [0.0]

    def clock() -> float:
        return now[0]

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=["repo-a"],
            issues=[1],
            loops=1,
            watch_issues=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=FakeStageGitHub(labels=["state:needs-plan"]),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        monotonic=clock,
    )

    def fake_wait(timeout: float) -> None:
        del timeout
        now[0] += 1.0
        coordinator._drain_completions()

    monkeypatch.setattr(coordinator, "_wait_for_completion", fake_wait)
    coordinator.stages[StageName.PLANNING] = _WatchPassStage(events)

    with caplog.at_level(logging.WARNING):
        assert coordinator.run() == 0

    assert coordinator._fatal is False
    assert events == [("complete", 1)]
    assert coordinator._direct_issue_source is None
    assert "watched issue scope refresh failed" in caplog.text
    assert "retry on the next idle poll" in caplog.text
