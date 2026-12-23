"""Tests for durable one-use dirty writer claims."""

import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from hephaestus.agents.workspace import DirtyPlanIdentity, SourceLane
from hephaestus.automation.pipeline.host_capabilities import WorkerCapabilities
from hephaestus.config.child_environments import build_git_child_env
from hephaestus.git.snapshot import _dirty_worktree_content_snapshot
from hephaestus.git.source_worktree import SourceWorkspaceError, SourceWorkspaceManager
from tests.unit.agents.test_dirty_workspace import _claim
from tests.unit.automation.pipeline.conftest import FakeSigningProvider
from tests.unit.automation.test_rebase_recovery import (
    _registered_git_fixture,
    _source_registration_fixture,
)
from tests.unit.automation.test_source_worktree import _repository

if TYPE_CHECKING:
    from hephaestus.automation.pipeline.git_jobs import GitJob
    from hephaestus.automation.pipeline.stages import StageContext
    from hephaestus.automation.pipeline.stages.implementation import ImplementationStage
    from hephaestus.automation.pipeline.work_item import WorkItem
    from hephaestus.automation.pipeline.worker_pool import WorkerPool


def test_dirty_claim_consumes_before_turn_and_rejects_replay(tmp_path: Path) -> None:
    """A failed writer turn leaves a consumed receipt and all pending content."""
    repo, _, head = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="example/project")
    claim = replace(_claim(), reservation_base_sha=head)
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(
        12, claim=claim, expected_generation=original.generation
    )
    identity = DirtyPlanIdentity(
        claim.plan_revision, claim.plan_fingerprint, claim.review_fingerprint, claim.allowed_paths
    )
    with pytest.raises(RuntimeError, match="provider failed"):
        with manager.acquire(binding, dirty_plan_identity=identity):
            receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
            assert receipt.dirty_claim is not None
            assert receipt.dirty_claim.state == "consumed"
            raise RuntimeError("provider failed")
    with pytest.raises(SourceWorkspaceError):
        with manager.acquire(binding, dirty_plan_identity=identity):
            pytest.fail("a consumed turn ran again")
    assert (original.cwd / "tracked.txt").read_text() == "pending\n"


@pytest.mark.parametrize(
    "change",
    ["plan", "review", "scope", "empty_scope", "generation", "content", "issue", "repository"],
)
def test_dirty_job_validates_changed_inputs_before_turn(tmp_path: Path, change: str) -> None:
    """Ownership and approval stay exact while plan path metadata may change."""
    import hashlib

    from hephaestus.automation.pipeline.jobs import AgentJob, DirtyDirectPlanInput
    from hephaestus.automation.pipeline.worker_pool import _agent_workspace_lease
    from hephaestus.automation.review_journal import plan_fingerprint

    repo, _, head = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="project")
    plan = "## Files to Modify\n- `tracked.txt`\n"
    review = "The plan is complete.\nstate:plan-go"
    claim = replace(
        _claim(),
        reservation_base_sha=head,
        plan_fingerprint=plan_fingerprint(plan),
        review_fingerprint=hashlib.sha256(review.encode()).hexdigest(),
    )
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(
        12, claim=claim, expected_generation=original.generation
    )
    inputs = DirtyDirectPlanInput(5, plan, 5, review, ("tracked.txt",))
    if change == "plan":
        inputs = replace(inputs, plan=plan + "Changed behavior.\n")
    elif change == "review":
        inputs = replace(inputs, review="Different approval.\nstate:plan-go")
    elif change == "scope":
        inputs = replace(inputs, allowed_paths=("other.txt",))
    elif change == "empty_scope":
        inputs = replace(inputs, allowed_paths=())
    elif change == "generation":
        binding = replace(binding, generation=binding.generation + 1)
    elif change == "content":
        (original.cwd / "tracked.txt").write_text("changed after claim\n")
    job = AgentJob(
        repo="project",
        issue=12,
        agent="codex",
        model="gpt-6-astra:low",
        prompt_builder=lambda: "prompt",
        cwd=original.cwd,
        timeout_s=30,
        workspace=binding,
        dirty_plan=inputs,
    )
    if change == "issue":
        job = replace(job, issue=13)
    elif change == "repository":
        job = replace(job, repo="foreign")
    if change in {"scope", "empty_scope"}:
        with _agent_workspace_lease(
            job, deadline_s=time.monotonic() + job.timeout_s, shutdown=threading.Event()
        ):
            stored = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
            assert stored.dirty_claim is not None and stored.dirty_claim.state == "consumed"
        return
    with pytest.raises(SourceWorkspaceError):
        with _agent_workspace_lease(
            job, deadline_s=time.monotonic() + job.timeout_s, shutdown=threading.Event()
        ):
            pytest.fail("changed inputs reached the provider turn")
    stored = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    assert stored.dirty_claim is not None and stored.dirty_claim.state == "armed"


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "owner",
        "label",
        "review",
        "missing",
        "skip",
        "blocked",
    ],
)
def test_fresh_plan_read_requires_owned_matching_approval(failure: str | None) -> None:
    """Neither approval prose nor a stale review can authorize a dirty claim."""
    from dataclasses import asdict

    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.worker_pool import _dirty_plan_from_read
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )

    plan = "## Files to Modify\n- `tracked.txt`\n"
    review = "The plan is complete.\nstate:plan-go"
    comments = [
        IssueComment(render_current_plan(plan, revision=5), viewer_did_author=failure != "owner"),
        IssueComment(
            render_current_review(
                review if failure != "review" else "The plan is approved.",
                revision=5,
            ),
            viewer_did_author=True,
        ),
    ]
    receipt = DirtyDirectPrStateRead(
        "example/project",
        12,
        _claim().branch,
        (),
        None,
        plan_journal=None
        if failure == "missing"
        else FrozenJson.snapshot([asdict(c) for c in comments]),
        issue_state="OPEN",
        issue_labels=("state:plan-no-go",)
        if failure == "label"
        else (
            ("state:plan-go", f"state:{failure}")
            if failure in {"skip", "blocked"}
            else ("state:plan-go",)
        ),
    )
    if failure is None:
        assert _dirty_plan_from_read(receipt).allowed_paths == ("tracked.txt",)
    else:
        with pytest.raises(SourceWorkspaceError):
            _dirty_plan_from_read(receipt)


@pytest.mark.parametrize("review_revision", [None, 4, 5], ids=["missing", "older", "current"])
@pytest.mark.parametrize("plan", ["## Files to Modify\n- `tracked.txt`\n", "No file section.\n"])
def test_fresh_plan_read_treats_revision_and_paths_as_informational(
    review_revision: int | None, plan: str
) -> None:
    """Plan approval binds revision and fingerprints, not review markers or paths."""
    from dataclasses import asdict

    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.worker_pool import _dirty_plan_from_read
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )

    rendered_review = render_current_review("The plan is complete.\nstate:plan-go", revision=5)
    if review_revision is None:
        rendered_review = rendered_review.replace("<!-- revision: 5 -->\n", "")
    elif review_revision != 5:
        rendered_review = rendered_review.replace(
            "<!-- revision: 5 -->", f"<!-- revision: {review_revision} -->"
        )
    comments = [
        IssueComment(render_current_plan(plan, revision=5), viewer_did_author=True),
        IssueComment(rendered_review, viewer_did_author=True),
    ]
    receipt = DirtyDirectPrStateRead(
        "example/project",
        12,
        _claim().branch,
        (),
        None,
        plan_journal=FrozenJson.snapshot([asdict(comment) for comment in comments]),
        issue_state="OPEN",
        issue_labels=("state:plan-go",),
    )

    parsed = _dirty_plan_from_read(receipt)

    assert parsed.revision == 5
    assert parsed.review_revision == review_revision
    assert parsed.allowed_paths == (() if plan == "No file section.\n" else ("tracked.txt",))


@pytest.mark.parametrize("started", [False, True])
def test_claim_git_operation_keeps_original_direct_branch(
    tmp_path: Path,
    started: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dirty restart claims its owned branch without another reservation."""
    import queue
    import threading
    from dataclasses import asdict
    from unittest.mock import MagicMock, patch

    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = _claim().branch
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    comments = [
        IssueComment(
            render_current_plan("## Files to Modify\n- `tracked.txt`", revision=5),
            viewer_did_author=True,
        ),
        IssueComment(render_current_review("state:plan-go", revision=5), viewer_did_author=True),
    ]
    runner = MagicMock()
    runner.run.return_value = DirtyDirectPrStateRead(
        "example/project",
        12,
        branch,
        (),
        None,
        plan_journal=FrozenJson.snapshot([asdict(c) for c in comments]),
        issue_state="OPEN",
        issue_labels=("state:plan-go",),
    )
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    if started:
        from hephaestus.automation.pipeline.jobs import JobResult

        start_job = GitJob(
            repo="project",
            op="rebase",
            timeout_s=30,
            expected_repository="example/project",
            kwargs={
                "repo_root": str(repo),
                "cwd": original.cwd,
                "issue_number": 12,
                "branch": branch,
            },
        )
        path, identity = pool._initial_start_identity(start_job)
        pool._record_initial_start(
            start_job, JobResult(ok=True, value={"head_sha": head}), path, identity
        )
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=head),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            claim_job = GitJob(
                repo="project",
                op="claim_dirty_direct_continuation",
                timeout_s=30,
                expected_repository="example/project",
                kwargs={"repo_root": str(repo), "issue_number": 12},
            )
            if started:
                stage, item, ctx, claim_job, claim_state = _dirty_restart_claim_request(
                    pool, repo, manager
                )
            result = pool._run_git(claim_job)
        assert result.ok, result.error
        assert result.value["implementation_started"] is started
        assert result.value["branch"] == branch
        assert result.value["source_workspace"]["schema_version"] == 2
        assert manager._require_receipt(12, SourceLane.IMPLEMENTATION).dirty_claim is not None
        assert runner.run.call_count == 1
        if started:
            from hephaestus.automation.pipeline.stages import Continue

            item.state = claim_state
            stage.on_job_done(item, result, ctx)
            assert stage.step(item, ctx) == Continue(next_state="IMPLEMENT_WAIT")
    finally:
        pool._executor.shutdown()


def _claim_predicate_scaffold(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> "tuple[Path, str, SourceWorkspaceManager, WorkerPool, GitJob]":
    """Build one dirty direct writer ready for a remote-lane-state claim probe."""
    import queue
    import threading
    from dataclasses import asdict
    from unittest.mock import MagicMock

    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = _claim().branch
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    comments = [
        IssueComment(
            render_current_plan("## Files to Modify\n- `tracked.txt`", revision=5),
            viewer_did_author=True,
        ),
        IssueComment(render_current_review("state:plan-go", revision=5), viewer_did_author=True),
    ]
    runner = MagicMock()
    runner.run.return_value = DirtyDirectPrStateRead(
        "example/project",
        12,
        branch,
        (),
        None,
        plan_journal=FrozenJson.snapshot([asdict(c) for c in comments]),
        issue_state="OPEN",
        issue_labels=("state:plan-go",),
    )
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    claim_job = GitJob(
        repo="project",
        op="claim_dirty_direct_continuation",
        timeout_s=30,
        expected_repository="example/project",
        kwargs={"repo_root": str(repo), "issue_number": 12},
    )
    return repo, branch, manager, pool, claim_job


def test_claim_fails_closed_when_the_remote_lane_read_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed authenticated remote read stops the claim before any snapshot."""
    from unittest.mock import patch

    from hephaestus.automation.pipeline.jobs import JobResult

    _repo, _branch, manager, pool, claim_job = _claim_predicate_scaffold(tmp_path, monkeypatch)
    failure = JobResult(ok=False, error="cannot verify remote writer head")
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=failure),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            result = pool._run_git(claim_job)
        assert result.ok is False
        assert result.error == "cannot verify remote writer head"
        assert manager._require_receipt(12, SourceLane.IMPLEMENTATION).dirty_claim is None
    finally:
        pool._executor.shutdown()


def test_claim_continues_local_only_when_the_remote_lane_is_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirmed-absent remote lane continues the claim from the local lane head."""
    from unittest.mock import patch

    _repo, branch, manager, pool, claim_job = _claim_predicate_scaffold(tmp_path, monkeypatch)
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=None),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            result = pool._run_git(claim_job)
        assert result.ok, result.error
        assert result.value["implementation_started"] is False
        assert result.value["branch"] == branch
        assert result.value["source_workspace"]["schema_version"] == 2
        assert manager._require_receipt(12, SourceLane.IMPLEMENTATION).dirty_claim is not None
    finally:
        pool._executor.shutdown()


def test_claim_continues_from_the_local_lane_head_when_the_remote_lane_moved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A moved remote lane head only warns; the claim keeps the local lane head."""
    import hashlib
    import logging
    from unittest.mock import patch

    _repo, branch, manager, pool, claim_job = _claim_predicate_scaffold(tmp_path, monkeypatch)
    moved_remote_head = hashlib.sha1(b"moved remote lane head").hexdigest()
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=moved_remote_head),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
            caplog.at_level(logging.WARNING, logger="hephaestus.automation.pipeline.worker_pool"),
        ):
            result = pool._run_git(claim_job)
        assert result.ok, result.error
        assert result.value["implementation_started"] is False
        assert result.value["branch"] == branch
        assert "dirty direct reservation moved on origin" in caplog.text
        assert manager._require_receipt(12, SourceLane.IMPLEMENTATION).dirty_claim is not None
    finally:
        pool._executor.shutdown()


def test_renamed_lane_fails_cleanly_without_poisoning_the_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A renamed lane branch stops the claim cleanly; the v1 receipt stays retryable."""
    from unittest.mock import patch

    from tests.unit.automation.test_source_worktree import _git

    _repo, _branch, manager, pool, claim_job = _claim_predicate_scaffold(tmp_path, monkeypatch)
    lane_path = manager.path_for(12, SourceLane.IMPLEMENTATION)
    _git(lane_path, "branch", "-m", "operator/direct-fix")
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=None),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            result = pool._run_git(claim_job)
        assert result.ok is False
        receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert receipt.schema_version == 1
        assert receipt.dirty_claim is None
    finally:
        pool._executor.shutdown()


@pytest.mark.parametrize(
    "failure",
    ["go_after_nogo", "missing_journal", "malformed_journal", "closed_issue", "skipped_label"],
)
@pytest.mark.parametrize("started", [False, True], ids=["fresh", "started"])
def test_dirty_direct_plan_evidence_failure_uses_normal_writer_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: str,
    started: bool,
) -> None:
    """A failed plan-evidence read falls back to normal writer preparation."""
    import queue
    import threading
    from dataclasses import asdict
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.jobs import GitJob, JobResult
    from hephaestus.automation.pipeline.stages import (
        Continue,
        JobRequest,
        StageContext,
    )
    from hephaestus.automation.pipeline.stages.implementation import ImplementationStage
    from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )
    from hephaestus.automation.state_labels import STATE_PLAN_GO
    from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = _claim().branch
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    comments = [
        IssueComment(
            render_current_plan("## Files to Modify\n- `tracked.txt`", revision=5),
            viewer_did_author=True,
        ),
        IssueComment(
            render_current_review("state:plan-go", revision=5),
            viewer_did_author=True,
        ),
    ]
    issue_state = "OPEN"
    labels: tuple[str, ...] = ("state:plan-go",)
    plan_journal: FrozenJson | None = FrozenJson.snapshot([asdict(c) for c in comments])
    if failure == "go_after_nogo":
        labels = ("state:plan-go", "state:plan-no-go")
    elif failure == "missing_journal":
        plan_journal = None
    elif failure == "malformed_journal":
        plan_journal = FrozenJson.snapshot(["not-a-journal-row"])
    elif failure == "closed_issue":
        issue_state = "CLOSED"
    else:
        labels = ("state:plan-go", "state:skip")
    read = DirtyDirectPrStateRead(
        "example/project",
        12,
        branch,
        (),
        None,
        plan_journal=plan_journal,
        issue_state=issue_state,
        issue_labels=labels,
    )
    runner = MagicMock()
    runner.run.return_value = read
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    if started:
        start_job = GitJob(
            repo="project",
            op="rebase",
            timeout_s=30,
            expected_repository="example/project",
            kwargs={
                "repo_root": str(repo),
                "cwd": original.cwd,
                "issue_number": 12,
                "branch": branch,
            },
        )
        path, identity = pool._initial_start_identity(start_job)
        pool._record_initial_start(
            start_job, JobResult(ok=True, value={"head_sha": head}), path, identity
        )
    receipt_before = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    snapshot_before = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=head),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
            caplog.at_level(logging.WARNING, logger="hephaestus.automation.pipeline.worker_pool"),
        ):
            stage = ImplementationStage()
            item = WorkItem(repo="project", kind=ItemKind.ISSUE, issue=12, state="WORKTREE_WAIT")
            item.branch = branch
            item.payload["implementation_started"] = started
            ctx = StageContext(
                config=PipelineConfig(org="example", repos=["project"]),
                org="example",
                dry_run=False,
                github=FakeStageGitHub(labels=[STATE_PLAN_GO]),
                paths=SimpleNamespace(repo_root=repo, source_workspaces=manager),
            )
            claim = stage.step(item, ctx)
            assert isinstance(claim, JobRequest) and isinstance(claim.job, GitJob)
            assert claim.job.op == "claim_dirty_direct_continuation"
            assert claim.job.kwargs["probe"] is True
            result = pool._run_git(claim.job)

        assert result.ok, result.error
        assert result.value["dirty_direct_not_applicable"] is True
        assert result.value["preserved_worktree"] == str(receipt_before.path)
        assert runner.run.call_count == 1
        assert "dirty direct plan evidence" in caplog.text
        assert "#12" in caplog.text
        receipt_after = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert receipt_after == receipt_before
        assert receipt_after.schema_version == 1
        assert receipt_after.dirty_claim is None
        assert _dirty_worktree_content_snapshot(original.cwd, timeout=10) == snapshot_before

        item.state = claim.on_done_state
        stage.on_job_done(item, result, ctx)
        assert stage.step(item, ctx) == Continue(next_state="WORKTREE_WAIT")
        assert item.worktree == str(receipt_before.path)
        item.state = "WORKTREE_WAIT"
        next_request = stage.step(item, ctx)
        assert isinstance(next_request, JobRequest) and isinstance(next_request.job, GitJob)
        assert next_request.job.op == "create_worktree"
        assert next_request.job.kwargs["branch_name"] == branch
        assert next_request.job.kwargs.get("preserve_started_lane", False) is started
    finally:
        pool._executor.shutdown()


def _dirty_restart_claim_request(
    pool: "WorkerPool", repo: Path, manager: SourceWorkspaceManager
) -> "tuple[ImplementationStage, WorkItem, StageContext, GitJob, str]":
    """Drive fresh publication discovery before the existing dirty claim owner."""
    from types import SimpleNamespace

    from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
    from hephaestus.automation.pipeline.git_jobs import GitJob
    from hephaestus.automation.pipeline.stages import Continue, JobRequest, StageContext
    from hephaestus.automation.pipeline.stages.implementation import ImplementationStage
    from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
    from hephaestus.automation.state_labels import STATE_PLAN_GO
    from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

    stage = ImplementationStage()
    item = WorkItem(repo="project", kind=ItemKind.ISSUE, issue=12, state="GATE")
    ctx = StageContext(
        config=PipelineConfig(org="example", repos=["project"]),
        org="example",
        dry_run=False,
        github=FakeStageGitHub(labels=[STATE_PLAN_GO]),
        paths=SimpleNamespace(repo_root=repo, source_workspaces=manager),
    )
    assert stage.on_enter(item, ctx) is None
    discovery = stage.step(item, ctx)
    assert isinstance(discovery, JobRequest) and isinstance(discovery.job, GitJob)
    assert discovery.job.op == "discover_first_publication"
    result = pool._run_git(discovery.job)
    assert result.ok, result.error
    stage.on_job_done(item, result, ctx)
    assert stage.step(item, ctx) == Continue(next_state="WORKTREE_WAIT")
    item.state = "WORKTREE_WAIT"
    claim = stage.step(item, ctx)
    assert isinstance(claim, JobRequest) and isinstance(claim.job, GitJob)
    assert claim.job.op == "claim_dirty_direct_continuation"
    return stage, item, ctx, claim.job, claim.on_done_state


def test_post_timeout_probe_claim_adopts_the_published_lane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A timed-out writer's own lane is adopted from its advanced receipt."""
    import queue
    import threading
    from dataclasses import asdict
    from unittest.mock import MagicMock, patch

    from hephaestus.automation.pipeline.github_jobs import DirtyDirectPrStateRead, FrozenJson
    from hephaestus.automation.pipeline.jobs import GitJob, JobResult
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from hephaestus.automation.review_journal import (
        IssueComment,
        render_current_plan,
        render_current_review,
    )
    from tests.unit.automation.test_source_worktree import _git

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = _claim().branch
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    # The start rebase publication advances the receipt to the writer's own head.
    _git(original.cwd, "commit", "--allow-empty", "-m", "published start head")
    advanced = _git(original.cwd, "rev-parse", "HEAD")
    receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    manager._write_receipt(replace(receipt, revision=advanced, generation=receipt.generation + 1))
    comments = [
        IssueComment(
            render_current_plan("## Files to Modify\n- `tracked.txt`", revision=5),
            viewer_did_author=True,
        ),
        IssueComment(render_current_review("state:plan-go", revision=5), viewer_did_author=True),
    ]
    runner = MagicMock()
    runner.run.return_value = DirtyDirectPrStateRead(
        "example/project",
        12,
        branch,
        (),
        None,
        plan_journal=FrozenJson.snapshot([asdict(c) for c in comments]),
        issue_state="OPEN",
        issue_labels=("state:plan-go",),
    )
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    start_job = GitJob(
        repo="project",
        op="rebase",
        timeout_s=30,
        expected_repository="example/project",
        kwargs={
            "repo_root": str(repo),
            "cwd": original.cwd,
            "issue_number": 12,
            "branch": branch,
        },
    )
    path, identity = pool._initial_start_identity(start_job)
    pool._record_initial_start(
        start_job, JobResult(ok=True, value={"head_sha": advanced}), path, identity
    )
    try:
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=advanced),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            stage, item, ctx, claim_job, claim_state = _dirty_restart_claim_request(
                pool, repo, manager
            )
            assert claim_job.kwargs["probe"] is True
            result = pool._run_git(claim_job)
        assert head != advanced
        assert result.ok, result.error
        assert result.value["implementation_started"] is True
        assert result.value["branch"] == branch
        assert "dirty_direct_not_applicable" not in result.value
        assert result.value["direct_scope_reservation"] == {
            "branch": branch,
            "base_sha": advanced,
            "created_by_this_attempt": False,
        }
        assert result.value["source_workspace"]["revision"] == advanced
        armed = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert armed.dirty_claim is not None and armed.dirty_claim.state == "armed"

        from hephaestus.automation.pipeline.stages import Continue

        item.state = claim_state
        stage.on_job_done(item, result, ctx)
        assert stage.step(item, ctx) == Continue(next_state="IMPLEMENT_WAIT")
        assert item.payload["_direct_scope_base_sha"] == advanced

        # A second probe on the active lane changes nothing.
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=advanced),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            repeat = pool._run_git(claim_job)
        assert not repeat.ok
        after = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert after == armed
    finally:
        pool._executor.shutdown()


def test_consumed_dirty_binding_cannot_be_armed_again(tmp_path: Path) -> None:
    """A consumed claim does not regain authority after its content is restored."""
    repo, _, head = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="example/project")
    claim = replace(_claim(), reservation_base_sha=head)
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(12, claim=claim, expected_generation=1)
    identity = DirtyPlanIdentity(
        5, claim.plan_fingerprint, claim.review_fingerprint, claim.allowed_paths
    )
    with manager.acquire(binding, dirty_plan_identity=identity):
        pass
    with pytest.raises(SourceWorkspaceError):
        manager.claim_dirty_direct_continuation(
            12, claim=claim, expected_generation=binding.generation
        )


def test_dirty_publication_records_controlled_commit_before_push(tmp_path: Path) -> None:
    """A failed push retains the exact local commit in the consumed receipt."""
    from tests.unit.automation.test_source_worktree import _git

    repo, _, head = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="example/project")
    claim = replace(_claim(), reservation_base_sha=head)
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(12, claim=claim, expected_generation=1)
    identity = DirtyPlanIdentity(
        5, claim.plan_fingerprint, claim.review_fingerprint, claim.allowed_paths
    )
    with manager.acquire(binding, dirty_plan_identity=identity):
        pass
    with manager.dirty_direct_publication(binding) as advance:
        _git(original.cwd, "commit", "-am", "controlled test commit")
        new_head = _git(original.cwd, "rev-parse", "HEAD")
        advance(new_head)
    receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    assert receipt.revision == new_head
    assert receipt.generation == binding.generation + 1
    assert receipt.dirty_claim is not None and receipt.dirty_claim.state == "consumed"
    assert "dirty-direct-continuation" in receipt.obligations
    manager.finish_dirty_direct_publication(12, expected_head=new_head, pr_number=17)
    completed = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    assert completed.schema_version == 1
    assert completed.revision == new_head
    assert completed.dirty_claim is None
    assert "dirty-direct-continuation" not in completed.obligations
    with pytest.raises(SourceWorkspaceError):
        with manager.acquire(binding, dirty_plan_identity=identity):
            pytest.fail("publication gave another writer turn")


def test_dirty_publication_missing_runner_preserves_before_stage(tmp_path: Path) -> None:
    """Publication cannot stage content without fresh locked PR evidence."""
    import queue
    import threading
    from unittest.mock import patch

    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    manager = SourceWorkspaceManager(repo, repository="project")
    claim = replace(_claim(), reservation_base_sha=head)
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(12, claim=claim, expected_generation=1)
    identity = DirtyPlanIdentity(
        5, claim.plan_fingerprint, claim.review_fingerprint, claim.allowed_paths
    )
    with manager.acquire(binding, dirty_plan_identity=identity):
        pass
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    try:
        with patch("hephaestus.git.commit_runtime._stage_commit_paths") as stage:
            result = pool._run_git(
                GitJob(
                    repo="project",
                    op="publish_dirty_direct_continuation",
                    timeout_s=30,
                    expected_repository="example/project",
                    kwargs={
                        "repo_root": str(repo),
                        "issue_number": 12,
                        "source_workspace": binding.to_dict(),
                    },
                )
            )
        assert not result.ok
        assert result.value["phase"] == "pre_stage"
        assert result.value["committed"] is False
        stage.assert_not_called()
        assert _dirty_worktree_content_snapshot(original.cwd, timeout=10) == snapshot
    finally:
        pool._executor.shutdown()


def test_failed_commit_helper_cannot_advance_dirty_receipt(tmp_path: Path) -> None:
    """A failed helper cannot authorize a changed physical HEAD."""
    import queue
    import threading
    from unittest.mock import patch

    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from tests.unit.automation.test_source_worktree import _git

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    manager = SourceWorkspaceManager(repo, repository="project")
    claim = replace(_claim(), reservation_base_sha=head)
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(12, claim=claim, expected_generation=1)
    identity = DirtyPlanIdentity(
        5, claim.plan_fingerprint, claim.review_fingerprint, claim.allowed_paths
    )
    with manager.acquire(binding, dirty_plan_identity=identity):
        pass
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    try:

        def fail_after_commit(*args: object, **kwargs: object) -> None:
            _git(original.cwd, "add", "tracked.txt")
            _git(original.cwd, "commit", "-m", "untrusted child")
            raise RuntimeError("commit helper failed")

        with (
            patch.object(pool, "_verify_dirty_direct_plan"),
            patch.object(pool, "_read_remote_branch_head", return_value=head),
            patch.object(pool, "_verify_implementation_edit_scope", return_value=None),
            patch(
                "tests.unit.automation.pipeline.conftest.FakeSigningProvider.environment",
                return_value=build_git_child_env(),
            ),
            patch(
                "hephaestus.git.commit_runtime._commit_with_signature",
                side_effect=fail_after_commit,
            ),
        ):
            result = pool._run_git(
                GitJob(
                    repo="project",
                    op="publish_dirty_direct_continuation",
                    timeout_s=30,
                    expected_repository="example/project",
                    kwargs={
                        "repo_root": str(repo),
                        "issue_number": 12,
                        "source_workspace": binding.to_dict(),
                    },
                )
            )
        assert not result.ok
        assert result.value["phase"] == "pre_stage"
        assert _git(original.cwd, "rev-parse", "HEAD") != head
        receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert receipt.revision == head
        assert receipt.generation == binding.generation
        assert receipt.dirty_claim is not None and receipt.dirty_claim.state == "consumed"
    finally:
        pool._executor.shutdown()


@pytest.mark.parametrize(
    "outcome",
    ["success", "remote", "outside_scope", "no_changes", "plan_race", "push_race"],
)
def test_dirty_publication_preserves_exact_scope_and_lease(
    tmp_path: Path, outcome: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Publication warns about plan scope and verifies current evidence before its push."""
    import queue
    import threading
    from unittest.mock import patch

    from hephaestus.automation.pipeline.job_results import JobResult
    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from tests.unit.automation.test_source_worktree import _git

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    manager = SourceWorkspaceManager(repo, repository="project")
    claim = replace(_claim(), reservation_base_sha=head)
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    (original.cwd / "tracked.txt").write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(12, claim=claim, expected_generation=1)
    identity = DirtyPlanIdentity(
        5, claim.plan_fingerprint, claim.review_fingerprint, claim.allowed_paths
    )
    with manager.acquire(binding, dirty_plan_identity=identity):
        pass
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    try:
        if outcome == "outside_scope":
            (original.cwd / "foreign.txt").write_text("outside scope\n")
        elif outcome == "no_changes":
            _git(original.cwd, "restore", "tracked.txt")

        def commit(*args: object, **kwargs: object) -> None:
            _git(original.cwd, "commit", "-m", "host commit test seam")

        with (
            patch.object(
                pool,
                "_verify_dirty_direct_plan",
                side_effect=(
                    [None, SourceWorkspaceError("changed plan")] if outcome == "plan_race" else None
                ),
            ) as plan_read,
            patch.object(
                pool,
                "_read_remote_branch_head",
                return_value=("f" * 40 if outcome == "remote" else head),
            ),
            patch(
                "tests.unit.automation.pipeline.conftest.FakeSigningProvider.environment",
                return_value=build_git_child_env(),
            ),
            patch(
                "hephaestus.git.commit_runtime._commit_with_signature", side_effect=commit
            ) as commit_call,
            patch.object(pool, "_is_exact_recovery_commit", return_value=True),
            patch.object(
                pool,
                "_publish_commit_push",
                return_value=JobResult(
                    ok=outcome != "push_race", value={"pushed": outcome != "push_race"}
                ),
            ) as push,
        ):
            result = pool._run_git(
                GitJob(
                    repo="project",
                    op="publish_dirty_direct_continuation",
                    timeout_s=30,
                    expected_repository="example/project",
                    kwargs={
                        "repo_root": str(repo),
                        "issue_number": 12,
                        "source_workspace": binding.to_dict(),
                    },
                )
            )
        assert result.ok is (outcome in {"success", "outside_scope"})
        receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert receipt.dirty_claim is not None and receipt.dirty_claim.state == "consumed"
        assert "dirty-direct-continuation" in receipt.obligations
        if outcome == "outside_scope":
            assert "implementation changed paths outside the plan scope: foreign.txt" in caplog.text
        if outcome in {"remote", "no_changes"}:
            commit_call.assert_not_called()
            push.assert_not_called()
            assert receipt.revision == head
        else:
            commit_call.assert_called_once()
            assert receipt.revision == _git(original.cwd, "rev-parse", "HEAD")
            assert receipt.revision != head
            assert plan_read.call_count == 2
            if outcome == "plan_race":
                push.assert_not_called()
            else:
                push.assert_called_once()
                assert push.call_args.args[0].kwargs["expected_remote_sha"] == head
    finally:
        pool._executor.shutdown()


@pytest.mark.parametrize(
    "outcome", ["start", "resume", "failure", "drift", "tool_mismatch", "model_mismatch"]
)
def test_native_dirty_codex_turn_keeps_one_use_claim(tmp_path: Path, outcome: str) -> None:
    """Native Codex consumes one valid claim and preserves failed writer content."""
    import queue
    import threading
    from unittest.mock import patch

    from hephaestus.agents.execution_policy import (
        AgentOperation,
        AgentRole,
        ExecutionRequest,
        SessionLifecycle,
    )
    from hephaestus.agents.runtime import AgentRunResult
    from hephaestus.automation.pipeline.jobs import AgentJob, DirtyDirectPlanInput
    from hephaestus.automation.pipeline.worker_pool import WorkerPool, _dirty_plan_input_identity

    repo, _, head = _repository(tmp_path)
    manager = SourceWorkspaceManager(repo, repository="project")
    inputs = DirtyDirectPlanInput(
        5, "## Files to Modify\n- `tracked.txt`\n", 5, "state:plan-go", ("tracked.txt",)
    )
    identity = _dirty_plan_input_identity(inputs)
    claim = replace(
        _claim(),
        reservation_base_sha=head,
        plan_fingerprint=identity.plan_fingerprint,
        review_fingerprint=identity.review_fingerprint,
    )
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=claim.branch)
    pending = original.cwd / "tracked.txt"
    pending.write_text("pending\n")
    snapshot = _dirty_worktree_content_snapshot(original.cwd, timeout=10)
    claim = replace(
        claim,
        index_sha256=snapshot["index_sha256"],
        worktree_sha256=snapshot["worktree_sha256"],
        untracked_sha256=snapshot["untracked_sha256"],
    )
    binding = manager.claim_dirty_direct_continuation(
        12, claim=claim, expected_generation=original.generation
    )
    resume_id = (
        "native-dirty-session" if outcome in {"resume", "tool_mismatch", "model_mismatch"} else None
    )
    job = AgentJob(
        repo="project",
        issue=12,
        agent="codex",
        model="gpt-6-astra:low",
        prompt_builder=lambda: "prompt",
        cwd=original.cwd,
        timeout_s=30,
        workspace=binding,
        dirty_plan=inputs,
        resume_session_id=resume_id,
        resume_selection=("codex", "gpt-6-astra:low") if resume_id else None,
        execution_request=ExecutionRequest(
            AgentRole.IMPLEMENTER,
            AgentOperation.IMPLEMENT,
            SessionLifecycle.RESUME_REQUIRED if resume_id else SessionLifecycle.START_NEW,
        ),
    )
    if outcome in {"tool_mismatch", "model_mismatch"}:
        from hephaestus.automation.pipeline.coordinator_sessions import session_selection_error
        from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem

        previous = ("claude", job.model) if outcome == "tool_mismatch" else ("codex", "other:model")
        job = replace(job, resume_selection=previous)
        error = session_selection_error(
            WorkItem(repo="project", kind=ItemKind.ISSUE, issue=12), job
        )
        assert error == "session tool or model changed; start a new session"
        job = replace(job, session_selection_error=error)
    if outcome == "drift":
        pending.write_text("changed after claim\n")

    def native(*args: object, **kwargs: object) -> AgentRunResult:
        stored = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert stored.dirty_claim is not None and stored.dirty_claim.state == "consumed"
        if outcome == "failure":
            raise RuntimeError("provider failed")
        return AgentRunResult("done", "", "native-dirty-session")

    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    module = "hephaestus.automation.pipeline.worker_pool"
    try:
        with (
            patch(
                "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
                return_value=False,
            ),
            patch(f"{module}.resolve_agent", return_value="codex"),
            patch(f"{module}.run_agent_session", side_effect=native) as start,
            patch(f"{module}.resume_agent_session", side_effect=native) as resume,
            patch.object(pool, "_run_codex_implementation") as adapter,
        ):
            result = pool._run_agent(job)
            assert result.ok is (outcome in {"start", "resume"}), result.error
            blocked = outcome in {"drift", "tool_mismatch", "model_mismatch"}
            expected_calls = 0 if blocked else 1
            assert start.call_count + resume.call_count == expected_calls
            assert resume.call_count == (1 if outcome == "resume" else 0)
            adapter.assert_not_called()
            replay = pool._run_agent(job)
            assert not replay.ok
            assert start.call_count + resume.call_count == expected_calls
        stored = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert stored.dirty_claim is not None
        assert stored.dirty_claim.state == ("armed" if blocked else "consumed")
        assert pending.read_text() == (
            "changed after claim\n" if outcome == "drift" else "pending\n"
        )
    finally:
        pool._executor.shutdown()


@pytest.mark.parametrize("scenario", ["missing", "unregistered", "clean"])
def test_probe_claim_marks_unusable_owned_lane_not_applicable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    """Probes of unusable owned lanes classify instead of claiming (#3080).

    Regression coverage for PR #3472 review F-001: a bounded probe that finds
    an owned receipt whose worktree path is missing, unregistered, or cleanly
    held by a schema-1 writer must answer ``dirty_direct_not_applicable``
    without contacting GitHub evidence or arming a dirty claim.
    """
    import queue
    import threading
    from unittest.mock import MagicMock, patch

    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool

    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = _claim().branch
    manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=branch)
    receipt = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    if scenario == "missing":
        import shutil

        shutil.rmtree(receipt.path)
    elif scenario == "unregistered":
        stray = tmp_path / "stray-writer"
        stray.mkdir()
        (stray / "output.txt").write_text("orphaned\n", encoding="utf-8")
        manager._write_receipt(replace(receipt, path=stray))
    runner = MagicMock()
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    try:
        probe = GitJob(
            repo="project",
            op="claim_dirty_direct_continuation",
            timeout_s=30,
            expected_repository="example/project",
            kwargs={"repo_root": str(repo), "issue_number": 12, "probe": True},
        )
        with (
            patch.object(pool, "_read_remote_branch_head", return_value=head),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            result = pool._run_git(probe)
        assert result.ok, result.error
        assert result.value == {"dirty_direct_not_applicable": True}
        assert runner.run.call_count == 0
        stored = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert stored.dirty_claim is None
    finally:
        pool._executor.shutdown()


def test_probe_claim_classifies_a_foreign_registered_writer_path_not_applicable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer path bound to another repository classifies and never claims.

    Covers the ``_path_is_registered_to_repository`` arm of
    ``WorkerPool._dirty_predecessor_is_gone`` (#3492).
    ``test_probe_claim_marks_unusable_owned_lane_not_applicable`` covers the
    path that lost registration entirely; this row keeps the path in this
    repository's worktree listing and points its Git metadata at a second
    repository, so only the common-directory comparison rejects it.

    Does not duplicate the deterministic direct-scope stale state rows (#2905)
    or the dirty unpublished writer rows in
    ``tests/unit/automation/pipeline/test_dirty_publication_deadline.py``
    (#3008): both keep receipt ownership inside this repository.
    """
    import queue
    import threading
    from unittest.mock import MagicMock

    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool
    from hephaestus.git.worktree_manager import WorktreeManager

    (tmp_path / "foreign").mkdir()
    foreign, _, _ = _repository(tmp_path / "foreign", origin_repository="other/project")
    repo, _, head = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = _claim().branch
    manager.prepare(12, SourceLane.IMPLEMENTATION, head, branch=branch)
    original = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
    # A dirty lane is otherwise claimable, so only the ownership arm can
    # classify this probe as not applicable.
    (original.path / "tracked.txt").write_text("pending\n", encoding="utf-8")
    (original.path / ".git").write_text(f"gitdir: {foreign / '.git'}\n", encoding="utf-8")

    listed = {
        Path(entry["path"]).resolve()
        for entry in WorktreeManager(repo_root=repo, base_dir=manager.base_dir).list_worktrees()
    }
    assert original.path.resolve() in listed, "the path must stay registered to this repository"
    assert manager._path_is_registered_to_repository(original.path) is False

    runner = MagicMock()
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    try:
        probe = GitJob(
            repo="project",
            op="claim_dirty_direct_continuation",
            timeout_s=30,
            expected_repository="example/project",
            kwargs={"repo_root": str(repo), "issue_number": 12, "probe": True},
        )
        result = pool._run_git(probe)
        assert result.ok, result.error
        assert result.value == {"dirty_direct_not_applicable": True}
        assert runner.run.call_count == 0
        stored = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert stored.dirty_claim is None
    finally:
        pool._executor.shutdown()


@pytest.mark.parametrize("orphan_path", ["extant", "absent"])
def test_probe_claim_classifies_a_missing_receipt_without_claiming(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    orphan_path: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A probe without a receipt classifies the lane and starts no claim.

    Covers the ``original is None`` arms of
    ``WorkerPool._dirty_direct_probe_result`` (#3492, revised by #3649). An
    extant lane path with no receipt is quarantined aside (bytes preserved)
    so the never-resumable orphan cannot fail the claim closed on every
    relaunch; an absent path is ``dirty_direct_not_applicable`` so
    preparation can create a fresh writer. Either row answers
    ``dirty_direct_not_applicable`` without contacting GitHub evidence or
    arming a dirty claim.

    Does not duplicate ``test_probe_claim_marks_unusable_owned_lane_not_applicable``
    (a receipt whose path is missing) or ``test_post_timeout_probe_claim_adopts_the_published_lane``
    (a receipt with a real dirty writer).
    """
    import queue
    import threading
    from unittest.mock import MagicMock

    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool

    repo, _, _ = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    lane_path = manager.path_for(12, SourceLane.IMPLEMENTATION)
    if orphan_path == "extant":
        lane_path.mkdir()
        (lane_path / "output.txt").write_text("orphaned\n", encoding="utf-8")
    runner = MagicMock()
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    try:
        probe = GitJob(
            repo="project",
            op="claim_dirty_direct_continuation",
            timeout_s=30,
            expected_repository="example/project",
            kwargs={"repo_root": str(repo), "issue_number": 12, "probe": True},
        )
        with caplog.at_level(logging.WARNING):
            result = pool._run_git(probe)
        assert result.ok, result.error
        assert result.value == {"dirty_direct_not_applicable": True}
        if orphan_path == "extant":
            assert not lane_path.exists()
            quarantined = list(lane_path.parent.glob(f"{lane_path.name}.quarantine-*"))
            assert len(quarantined) == 1
            assert (quarantined[0] / "output.txt").read_text() == "orphaned\n"
            assert "quarantine" in caplog.text
        assert runner.run.call_count == 0
        assert manager._read_receipt(12, SourceLane.IMPLEMENTATION) is None
    finally:
        pool._executor.shutdown()


def test_registered_receiptless_writer_survives_probe_and_create(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A registered writer keeps its path and registration through recovery failure."""
    import queue
    import threading
    from unittest.mock import MagicMock, patch

    from hephaestus.automation.pipeline.jobs import GitJob
    from hephaestus.automation.pipeline.worker_pool import WorkerPool

    repo, first, second = _repository(tmp_path, origin_repository="example/project")
    _registered_git_fixture(repo, monkeypatch)
    _source_registration_fixture(repo, monkeypatch)
    manager = SourceWorkspaceManager(repo, repository="project")
    branch = "12-auto-impl"
    original = manager.prepare(12, SourceLane.IMPLEMENTATION, first, branch=branch)
    manager._receipt_path(12, SourceLane.IMPLEMENTATION).unlink()
    (original.cwd / "output.txt").write_text("recoverable\n", encoding="utf-8")
    runner = MagicMock()
    pool = WorkerPool(
        1,
        threading.Event(),
        queue.Queue(),
        github_job_runner=runner,
        host_capabilities=WorkerCapabilities(None, "unit-worker", FakeSigningProvider()),
    )
    probe = GitJob(
        repo="project",
        op="claim_dirty_direct_continuation",
        timeout_s=30,
        expected_repository="example/project",
        kwargs={"repo_root": str(repo), "issue_number": 12, "probe": True},
    )
    create = GitJob(
        repo="project",
        op="create_worktree",
        timeout_s=30,
        expected_repository="example/project",
        kwargs={
            "repo_root": str(repo),
            "issue_number": 12,
            "branch_name": branch,
            "source_lane": "impl",
            "base_sha": second,
        },
    )
    try:
        probed = pool._run_git(probe)
        assert probed.ok, probed.error
        assert probed.value == {"dirty_direct_not_applicable": True}
        assert original.cwd.exists()
        assert (original.cwd / "output.txt").read_text(encoding="utf-8") == "recoverable\n"
        assert manager._path_is_registered_to_repository(original.cwd)

        with (
            patch.object(pool, "_prepare_direct_scope_worktree", return_value=(second, branch)),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            created = pool._run_git(create)

        assert created.ok is False
        assert created.error is not None
        assert created.error.startswith("worktree creation failed:")
        assert created.value["source_workspace_creation_failure"] == "writer_transition"
        assert "source_workspace_terminal" not in created.value
        assert original.cwd.exists()
        assert manager._path_is_registered_to_repository(original.cwd)
        assert not list(original.cwd.parent.glob(f"{original.cwd.name}.quarantine-*"))
        assert runner.run.call_count == 0
    finally:
        pool._executor.shutdown()


def test_stale_dirty_claim_is_archived_and_reclaimed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale schema-2 receipt is archived, reset to schema 1, and reclaimed."""
    import json
    import stat
    from unittest.mock import patch

    from tests.unit.automation.test_source_worktree import _git

    _repo, branch, manager, pool, claim_job = _claim_predicate_scaffold(tmp_path, monkeypatch)
    try:
        original = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        head = _git(original.path, "rev-parse", "HEAD")
        snapshot = _dirty_worktree_content_snapshot(original.path, timeout=10)
        claim = replace(
            _claim(),
            reservation_base_sha=head,
            index_sha256=snapshot["index_sha256"],
            worktree_sha256=snapshot["worktree_sha256"],
            untracked_sha256=snapshot["untracked_sha256"],
        )
        binding = manager.claim_dirty_direct_continuation(
            12, claim=claim, expected_generation=original.generation
        )
        assert binding.lane is SourceLane.IMPLEMENTATION
        receipt_path = manager._receipt_path(12, SourceLane.IMPLEMENTATION)
        payload = json.loads(receipt_path.read_text())
        pre_generation = payload["generation"]
        payload["dirty_claim"]["nonce"] = "zzzz"
        stale_bytes = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode()
        receipt_path.write_bytes(stale_bytes)

        pre_head = _git(original.path, "rev-parse", "HEAD")
        pre_snapshot = snapshot
        pre_head_branch = _git(original.path, "rev-parse", "--abbrev-ref", "HEAD")

        with (
            patch.object(pool, "_read_remote_branch_state", return_value=None),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            result = pool._run_git(claim_job)

        assert result.ok, result.error
        assert result.value["dirty_direct_continuation"] is True
        assert "dirty_direct_not_applicable" not in result.value

        archives = list(manager.state_dir.glob("12-impl-stale-claim-*.json"))
        assert len(archives) == 1
        assert archives[0].read_bytes() == stale_bytes
        assert stat.S_IMODE(archives[0].stat().st_mode) == 0o600

        assert original.path.exists()
        assert _git(original.path, "rev-parse", "HEAD") == pre_head
        assert _git(original.path, "rev-parse", "--abbrev-ref", "HEAD") == pre_head_branch
        assert manager._path_is_registered_to_repository(original.path)
        assert _dirty_worktree_content_snapshot(original.path, timeout=10) == pre_snapshot

        replacement = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        assert replacement.schema_version == 2
        assert replacement.dirty_claim is not None
        assert replacement.dirty_claim.state == "armed"
        assert replacement.dirty_claim.nonce != payload["dirty_claim"]["nonce"]
        assert replacement.dirty_claim.reservation_base_sha == pre_head
        assert replacement.dirty_claim.branch == branch
        assert replacement.dirty_claim.index_sha256 == pre_snapshot["index_sha256"]
        assert replacement.dirty_claim.worktree_sha256 == pre_snapshot["worktree_sha256"]
        assert replacement.dirty_claim.untracked_sha256 == pre_snapshot["untracked_sha256"]
        assert replacement.generation > pre_generation
        assert "dirty-direct-continuation" in replacement.obligations
    finally:
        pool._executor.shutdown()


def test_invalid_dirty_claim_write_stays_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim that mismatches its physical content never writes a record."""
    from tests.unit.automation.test_source_worktree import _git

    _repo, _branch, manager, pool, _ = _claim_predicate_scaffold(tmp_path, monkeypatch)
    try:
        original = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        head = _git(original.path, "rev-parse", "HEAD")
        bad = replace(
            _claim(),
            reservation_base_sha=head,
            index_sha256="0" * 64,
            worktree_sha256="1" * 64,
            untracked_sha256="2" * 64,
        )
        with pytest.raises(SourceWorkspaceError):
            manager.claim_dirty_direct_continuation(
                12, claim=bad, expected_generation=original.generation
            )
        assert manager._require_receipt(12, SourceLane.IMPLEMENTATION) == original
    finally:
        pool._executor.shutdown()


def test_stale_dirty_claim_reenters_implementation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale claim re-enters the implementation lane."""
    import json
    from types import SimpleNamespace
    from unittest.mock import patch

    from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
    from hephaestus.automation.pipeline.git_jobs import GitJob
    from hephaestus.automation.pipeline.stages import Continue, JobRequest, StageContext
    from hephaestus.automation.pipeline.stages.implementation import ImplementationStage
    from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
    from hephaestus.automation.state_labels import STATE_PLAN_GO
    from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub
    from tests.unit.automation.test_source_worktree import _git

    repo, branch, manager, pool, _ = _claim_predicate_scaffold(tmp_path, monkeypatch)
    try:
        original = manager._require_receipt(12, SourceLane.IMPLEMENTATION)
        head = _git(original.path, "rev-parse", "HEAD")
        snapshot = _dirty_worktree_content_snapshot(original.path, timeout=10)
        claim = replace(
            _claim(),
            reservation_base_sha=head,
            index_sha256=snapshot["index_sha256"],
            worktree_sha256=snapshot["worktree_sha256"],
            untracked_sha256=snapshot["untracked_sha256"],
        )
        manager.claim_dirty_direct_continuation(
            12, claim=claim, expected_generation=original.generation
        )
        from hephaestus.automation.pipeline.jobs import JobResult

        start_job = GitJob(
            repo="project",
            op="rebase",
            timeout_s=30,
            expected_repository="example/project",
            kwargs={
                "repo_root": str(repo),
                "cwd": original.path,
                "issue_number": 12,
                "branch": branch,
            },
        )
        path, identity = pool._initial_start_identity(start_job)
        pool._record_initial_start(
            start_job, JobResult(ok=True, value={"head_sha": head}), path, identity
        )
        receipt_path = manager._receipt_path(12, SourceLane.IMPLEMENTATION)

        payload = json.loads(receipt_path.read_text())
        payload["dirty_claim"]["nonce"] = "zzzz"
        receipt_path.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n")

        stage = ImplementationStage()
        item = WorkItem(repo="project", kind=ItemKind.ISSUE, issue=12, state="WORKTREE_WAIT")
        ctx = StageContext(
            config=PipelineConfig(org="example", repos=["project"]),
            org="example",
            dry_run=False,
            github=FakeStageGitHub(labels=[STATE_PLAN_GO]),
            paths=SimpleNamespace(repo_root=repo, source_workspaces=manager),
        )
        probe = stage.step(item, ctx)
        assert isinstance(probe, JobRequest)
        assert isinstance(probe.job, GitJob)
        assert probe.job.op == "claim_dirty_direct_continuation"
        assert probe.job.kwargs["probe"] is True
        with (
            patch.object(pool, "_read_remote_branch_state", return_value=None),
            patch.object(
                pool,
                "_authenticated_remote_git_configuration",
                return_value=(build_git_child_env(), ()),
            ),
        ):
            result = pool._run_git(probe.job)

        assert result.ok, result.error
        assert result.value["implementation_started"] is True
        assert result.value["branch"] == branch
        assert "dirty_direct_not_applicable" not in result.value
        assert result.value["source_workspace"]["schema_version"] == 2

        item.state = probe.on_done_state
        stage.on_job_done(item, result, ctx)
        assert stage.step(item, ctx) == Continue(next_state="IMPLEMENT_WAIT")
    finally:
        pool._executor.shutdown()
