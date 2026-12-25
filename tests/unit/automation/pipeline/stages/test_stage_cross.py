"""Cross-stage composition: the agent_error ping-pong terminates (M1).

The failure mode being pinned: pr_review FAIL_BACK(agent_error) routes to
implementation, whose GATE sees the existing PR and ADVANCEs straight back
to pr_review. Without the M1 bound no budget ever moves, so the cycle spins
forever. The bound: pr_review flags its agent_error fail-backs
(``payload["agent_error_failback"]``), and the implementation GATE consumes
the ``implement`` budget when it re-adopts the PR on such a re-entry;
exhaustion terminates with ``agent_error_exhausted``. No labels are ever
written along the dead cycle.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hephaestus.agents.workspace import SourceLane
from hephaestus.automation.pipeline.coordinator import Coordinator
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.pipeline.jobs import AgentJob, GitJob, JobResult
from hephaestus.automation.pipeline.routing import ROUTES, Disposition, StageName
from hephaestus.automation.pipeline.stages import Continue, JobRequest, StageOutcome
from hephaestus.automation.pipeline.stages.implementation import ImplementationStage
from hephaestus.automation.pipeline.stages.merge_wait import MergeWaitStage
from hephaestus.automation.pipeline.stages.plan_review import PlanReviewStage
from hephaestus.automation.pipeline.stages.planning import PlanningStage
from hephaestus.automation.pipeline.stages.pr_review import PrReviewStage
from hephaestus.automation.review_journal import (
    IssueComment,
    plan_fingerprint,
    render_current_plan,
    render_pending_review,
)
from hephaestus.automation.review_types import ReviewVerdict
from hephaestus.automation.state_labels import STATE_PLAN_GO
from hephaestus.git.source_worktree import SourceWorkspaceReceipt
from tests.unit.automation.pipeline.conftest import (
    FakeWorkerPool,
    claim_test_item,
    fake_worker_factories,
)
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

# Sanity anchors: the reasons this composition exercises are ROUTES rows.
assert ROUTES[StageName.PR_REVIEW].fail_routes["agent_error"] == StageName.IMPLEMENTATION
assert ROUTES[StageName.IMPLEMENTATION].next == StageName.PR_REVIEW
assert ROUTES[StageName.MERGE_WAIT].fail_routes["merge_conflicting"] == StageName.IMPLEMENTATION


def test_current_restart_plan_go_advances_without_review(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A current canonical plan-go restart fast-forwards without another review."""
    github = FakeStageGitHub(labels=[STATE_PLAN_GO])
    plan = "## Exact file scope and ownership\n- `tests/unit/one.py`"
    github.comments[1] = [
        render_current_plan(plan, revision=1),
        render_pending_review(revision=1),
    ]
    ctx = make_ctx(github=github, config_overrides={"agent": "codex", "no_advise": False})
    item = make_work_item(issue=1, stage=StageName.PLAN_REVIEW, state="ENTER")

    outcome = PlanReviewStage().on_enter(item, ctx)

    assert outcome == StageOutcome(Disposition.ADVANCE, "plan already approved")
    assert item.payload["plan_text"] == plan
    assert item.payload["plan_revision"] == 1
    assert github.labels[1] == {STATE_PLAN_GO}
    assert github.mutation_log == []


@pytest.mark.parametrize(
    ("replacement_plan", "replacement_revision"),
    [
        ("## Files to Modify\n- `tests/unit/two.py`", 1),
        ("## Exact file scope and ownership\n- `tests/unit/one.py`", 2),
    ],
    ids=["content-change", "new-revision"],
)
def test_changed_recheck_plan_cannot_reuse_stale_plan_go(
    make_ctx: Any,
    make_work_item: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    replacement_plan: str,
    replacement_revision: int,
) -> None:
    """A recheck GO cannot bind to a plan that changed during its review round."""
    github = FakeStageGitHub(labels=[STATE_PLAN_GO])
    original_plan = "## Exact file scope and ownership\n- `tests/unit/one.py`"
    github.comments[1] = [
        render_current_plan(original_plan, revision=1),
        render_pending_review(revision=1),
    ]
    original_comments = github.issue_comments(1)
    replacement_comments = [
        IssueComment(
            body=body,
            author_login="hephaestus[bot]",
            viewer_did_author=True,
        )
        for body in (
            render_current_plan(replacement_plan, revision=replacement_revision),
            render_pending_review(revision=replacement_revision),
        )
    ]
    reads = iter([original_comments, replacement_comments])
    monkeypatch.setattr(
        github,
        "issue_comments",
        lambda _issue_number: next(reads, replacement_comments),
    )
    ctx = make_ctx(github=github, config_overrides={"agent": "codex", "no_advise": False})
    item = make_work_item(issue=1, stage=StageName.PLAN_REVIEW, state="ENTER")
    item.payload["stale_plan_recheck"] = {
        "plan_sha256": plan_fingerprint(original_plan),
        "age_days": 9,
    }
    original_attempts = dict(item.attempts)

    stage = PlanReviewStage()
    assert stage.on_enter(item, ctx) is None
    assert item.payload["plan_text"] == original_plan
    assert item.payload["plan_revision"] == 1
    assert github.mutation_log == []
    first_turn = stage.step(item, ctx)
    assert isinstance(first_turn, Continue)
    assert first_turn.next_state == "REVIEW_WAIT"
    item.state = first_turn.next_state
    review_request = stage.step(item, ctx)
    assert isinstance(review_request, JobRequest)
    assert review_request.on_done_state == "EVAL"
    stage.on_job_done(
        item,
        JobResult(ok=True, value=ReviewVerdict(None, "GO", "Ready\n\nstate:plan-go")),
        ctx,
    )
    item.state = "EVAL"

    outcome = stage.step(item, ctx)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "plan_changed")
    assert item.attempts == original_attempts
    assert item.payload.get("review_round", 0) == 0
    assert "stale_plan_recheck" not in item.payload
    assert github.labels[1] == {STATE_PLAN_GO}
    assert github.mutation_log == []

    coordinator = Coordinator(
        PipelineConfig(
            org="test-org",
            repos=["test-repo"],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=github,
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
    )
    coordinator._push_item(item, StageName.PLAN_REVIEW, enter=False)
    coordinator._route(claim_test_item(coordinator, item), outcome)

    assert item.stage is StageName.PLANNING
    assert item.payload.get("update_plan_required") is True
    assert PlanningStage().on_enter(item, ctx) is None
    assert item.stage is StageName.PLANNING
    assert STATE_PLAN_GO not in github.labels[1]
    assert item.payload["planning_main_refresh_pending"] is True
    assert "update_plan_required" not in item.payload
    assert PlanningStage().step(item, ctx) == Continue(next_state="FETCH_MAIN_WAIT")


@pytest.mark.parametrize("prior_forced_epoch", [False, True])
def test_missing_restart_plan_cannot_reuse_stale_plan_go(
    make_ctx: Any,
    make_work_item: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    prior_forced_epoch: bool,
) -> None:
    """An absent admission plan forces a new planning epoch before work."""
    github = FakeStageGitHub(labels=[STATE_PLAN_GO])
    ctx = make_ctx(github=github, config_overrides={"agent": "codex"})
    item = make_work_item(
        issue=1,
        stage=StageName.PLAN_REVIEW,
        state="ENTER",
        payload={
            "_synced_default_branch_sha": "a" * 40,
            "plan_text": "cached stale plan",
            "plan_revision": 1,
            "forced_planning_epoch_started": prior_forced_epoch,
        },
    )
    original_payload = dict(item.payload)
    original_attempts = dict(item.attempts)

    review_outcome = PlanReviewStage().on_enter(item, ctx)

    assert review_outcome == StageOutcome(Disposition.FAIL_BACK, "plan_changed")
    assert github.labels[1] == {STATE_PLAN_GO}
    assert github.mutation_log == []
    assert item.payload == original_payload
    assert item.attempts == original_attempts

    coordinator = Coordinator(
        PipelineConfig(
            org="test-org",
            repos=["test-repo"],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        ),
        github=github,
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
    )
    coordinator._push_item(item, StageName.PLAN_REVIEW, enter=False)
    coordinator._route(claim_test_item(coordinator, item), review_outcome)

    assert item.stage is StageName.PLANNING
    assert item.payload["update_plan_required"] is True
    assert PlanningStage().on_enter(item, ctx) is None
    assert item.stage is StageName.PLANNING
    assert STATE_PLAN_GO not in github.labels[1]
    assert item.payload["planning_main_refresh_pending"] is True
    assert "update_plan_required" not in item.payload
    assert PlanningStage().step(item, ctx) == Continue(next_state="FETCH_MAIN_WAIT")


def _adopted_writer_result(item: Any) -> dict[str, object]:
    """Return the current source receipt for the adopted test writer."""
    receipt = SourceWorkspaceReceipt(
        repository=item.repo,
        repository_identity=item.repo + ":test",
        ownership_key=f"{item.repo}:test:{item.issue}:impl",
        item_number=item.issue,
        lane=SourceLane.IMPLEMENTATION,
        path=Path("/tmp/adopted-pr"),
        revision="a" * 40,
        generation=1,
        detached=False,
        branch=item.branch,
    )
    return {
        "path": str(receipt.path),
        "source_workspace": receipt.to_binding(Path("/tmp/repo")).to_dict(),
        "source_receipt": receipt.to_dict(),
        "impl_source_revision": receipt.revision,
        "dirty": False,
    }


def _drive(
    stage: Any,
    item: Any,
    ctx: Any,
    pool: FakeWorkerPool,
    max_steps: int = 60,
    fail_review_panels: bool = False,
) -> Any:
    """Drive one stage pass to its outcome, mirroring the coordinator loop."""
    entry = stage.on_enter(item, ctx)
    if entry is not None:
        return entry
    for _ in range(max_steps):
        result = stage.step(item, ctx)
        if isinstance(result, Continue):
            item.state = result.next_state
            continue
        if isinstance(result, JobRequest):
            if (
                isinstance(result.job, GitJob)
                and result.job.op == "create_worktree"
                and result.job.descr == "direct_pr_review_worktree"
            ):
                stage.on_job_done(
                    item,
                    JobResult(ok=True, value={"path": "/tmp/detached-review", "dirty": False}),
                    ctx,
                )
                item.state = result.on_done_state
                continue
            if isinstance(result.job, GitJob) and result.job.op == "verify_pr_review_checkout":
                stage.on_job_done(
                    item,
                    JobResult(
                        ok=True,
                        value={"ready": True, "diff": "checkout diff", "changed_paths": []},
                    ),
                    ctx,
                )
                item.state = result.on_done_state
                continue
            if (
                fail_review_panels
                and isinstance(result.job, AgentJob)
                and result.job.descr.startswith("review_panel_")
            ):
                pool.script(JobResult(ok=False, error="reviewer crashed"))
            pool.submit(result.job, result.on_done_state)
            _handle, job_result = pool.completion_q.get_nowait()
            stage.on_job_done(item, job_result, ctx)
            item.state = result.on_done_state
            continue
        return result
    raise AssertionError("stage driver did not terminate")


def _drive_pr_review_to_agent_error(
    pr_stage: PrReviewStage, item: Any, ctx: Any, max_passes: int = 10
) -> StageOutcome:
    """Run pr_review passes with a failing reviewer until it fails back.

    Each pass's review job fails (no verdict), so EVAL RETRYs until the
    consecutive-failure cap, then fails back ``agent_error``. RETRY passes
    re-enter the stage (coordinator semantics: same stage, fresh pass).
    """
    for _ in range(max_passes):
        item.state = "ENTER"
        pool = FakeWorkerPool()
        outcome = _drive(pr_stage, item, ctx, pool, fail_review_panels=True)
        assert isinstance(outcome, StageOutcome)
        if outcome.disposition == Disposition.RETRY:
            continue
        return outcome
    raise AssertionError("pr_review never escalated past RETRY")


class TestAgentErrorPingPongTerminates:
    """pr_review agent_error -> implementation -> pr_review twice: bounded."""

    def test_composition_terminates_at_the_implement_budget(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Two fail-back round trips exhaust implement=2; no label writes.

        Trip 1: pr_review reviewer-error cap -> FAIL_BACK(agent_error) ->
        implementation GATE re-adopts the PR, consuming implement (1/2) ->
        ADVANCE back to pr_review (fresh cycle, error streak reset).
        Trip 2: same fail-back -> GATE consumption hits the budget (2/2) ->
        FINISH_FAIL(agent_error_exhausted). Nothing ever labels the PR or
        the issue along the way.
        """
        impl_stage = ImplementationStage()
        pr_stage = PrReviewStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO], open_pr=1001, pr_head_branch="1-real-branch"
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, pr=1001, state="ENTER")
        item.branch = "1-real-branch"

        # Trip 1: pr_review exhausts its reviewer-error retries.
        outcome = _drive_pr_review_to_agent_error(pr_stage, item, ctx)
        assert outcome.disposition == Disposition.FAIL_BACK
        assert outcome.note == "agent_error"
        assert item.payload["agent_error_failback"] is True

        # ROUTES: agent_error -> implementation. GATE re-adopts, consuming
        # the implement budget; the adopted worktree leg runs and ADVANCEs.
        item.state = "ENTER"
        implementation_pool = FakeWorkerPool()
        implementation_pool.queue_result(JobResult(ok=True, value=_adopted_writer_result(item)))
        outcome = _drive(impl_stage, item, ctx, implementation_pool)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert item.attempts["implement"] == 1  # the bound moved

        # Trip 2: pr_review gets a FRESH error budget (new cycle)...
        outcome = _drive_pr_review_to_agent_error(pr_stage, item, ctx)
        assert outcome.disposition == Disposition.FAIL_BACK
        assert outcome.note == "agent_error"

        # ...and the second GATE re-adoption exhausts the implement budget.
        item.state = "ENTER"
        outcome = _drive(impl_stage, item, ctx, FakeWorkerPool())
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FINISH_FAIL
        assert outcome.note == "agent_error_exhausted"
        assert item.attempts["implement"] == 2  # terminated AT the budget

        # No GitHub mutation at all along the dead cycle: the agent-error
        # path writes no label (the error verdict never labels), and the
        # exhausted re-adoption writes none either. The exact empty log is
        # the guard: any stray mutation fails this assertion.
        assert github.mutation_log == []

    def test_missing_pr_error_path_is_bounded_the_same_way(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A missing PR consumes the same budget when implementation finds it."""
        impl_stage = ImplementationStage()
        pr_stage = PrReviewStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO], open_pr=1001, pr_head_branch="1-real-branch"
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=2, pr=None, state="ENTER")
        item.branch = "1-real-branch"
        item.attempts["implement"] = 1  # one prior trip already consumed

        assert pr_stage.on_enter(item, ctx) is None
        outcome = pr_stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FAIL_BACK
        assert outcome.note == "agent_error"
        assert item.payload["agent_error_failback"] is True

        item.state = "ENTER"
        final = _drive(impl_stage, item, ctx, FakeWorkerPool())
        assert isinstance(final, StageOutcome)
        assert final.disposition == Disposition.FINISH_FAIL
        assert final.note == "agent_error_exhausted"
        assert github.mutation_log == []


class TestEmptyDiffReroutesToSubstantiveImplementation:
    """pr_review empty-diff fail-back reaches the implementation adopter."""

    def test_empty_diff_fail_back_consumes_the_marker_before_re_adopting(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An empty review diff must be handed to implementation, not re-reviewed."""
        assert ROUTES[StageName.PR_REVIEW].fail_routes["empty_pr_diff"] == StageName.IMPLEMENTATION

        impl_stage = ImplementationStage()
        item = make_work_item(issue=3, pr=1001, state="ADOPTED")
        item.branch = "3-real-branch"
        item.payload["empty_diff_reimplementation"] = True

        outcome = impl_stage.step(item, make_ctx())

        assert outcome == Continue(next_state="ADVISE_WAIT")
        assert "empty_diff_reimplementation" not in item.payload


class TestPostReviewRebaseReusesRestoredWriter:
    """pr_review cleanup -> merge_wait rebase fail-back -> implementation reuses writer."""

    def test_transition_reuses_restored_writer_without_second_worktree(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A stale reviewed head resumes the stowed writer before rebasing."""
        pr_stage = PrReviewStage()
        impl_stage = ImplementationStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO],
            open_pr=1001,
            pr_head_branch="1-real-branch",
            pr_impl_state=(True, False),
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, pr=1001, state="EVAL")
        item.branch = "1-real-branch"
        item.worktree = "/tmp/detached-review"
        item.payload.update(
            {
                "writer_worktree": "/tmp/implementation-writer",
                "review_worktree": "/tmp/detached-review",
                "review_worktree_expected_head": "a" * 40,
            }
        )

        cleanup = pr_stage._cleanup_review_worktree_then(
            item,
            StageOutcome(Disposition.ADVANCE, "review_go"),
        )
        assert cleanup == Continue(next_state="CLEANUP_REVIEW_WORKTREE_WAIT")
        item.state = cleanup.next_state

        remove = pr_stage.step(item, ctx)
        assert isinstance(remove, JobRequest)
        assert isinstance(remove.job, GitJob)
        assert remove.job.op == "remove_worktree"
        pr_stage.on_job_done(item, JobResult(ok=True, value=True), ctx)
        item.state = remove.on_done_state

        reviewed = pr_stage.step(item, ctx)
        assert reviewed == StageOutcome(Disposition.ADVANCE, "review_go")
        assert ROUTES[StageName.PR_REVIEW].next is StageName.MERGE_WAIT
        assert item.worktree == "/tmp/implementation-writer"
        assert item.payload["implementation_writer_restored"] is True
        assert "writer_worktree" not in item.payload
        assert "review_worktree" not in item.payload

        rebase_failback = MergeWaitStage._post_review_rebase(
            item,
            "merge_conflicting",
        )
        assert rebase_failback == StageOutcome(
            Disposition.FAIL_BACK,
            "merge_conflicting",
        )

        item.stage = ROUTES[StageName.MERGE_WAIT].fail_routes[rebase_failback.note]
        item.state = "ENTER"
        assert impl_stage.on_enter(item, ctx) is None

        entered = impl_stage.step(item, ctx)
        assert entered == Continue(next_state="GATE")
        item.state = entered.next_state

        gated = impl_stage.step(item, ctx)
        assert gated == Continue(next_state="WORKTREE_WAIT")
        item.state = gated.next_state

        reused = impl_stage.step(item, ctx)
        assert reused == Continue(next_state="DIRTY_DECISION_WAIT")
        assert item.worktree == "/tmp/implementation-writer"
        assert item.payload["worktree_dirty"] is False
        assert "implementation_writer_restored" not in item.payload

        item.state = reused.next_state
        dirty = impl_stage.step(item, ctx)
        assert dirty == Continue(next_state="REBASE_WAIT")
