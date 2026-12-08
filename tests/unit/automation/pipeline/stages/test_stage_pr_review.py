"""PR review: GitHub review threads decide approval."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from hephaestus.automation.pipeline.github_jobs import (
    FrozenJson,
    GitHubJob,
    PrReviewReconciled,
    ReconcilePrReviewRequest,
)
from hephaestus.automation.pipeline.jobs import GitJob, JobResult
from hephaestus.automation.pipeline.routing import Disposition, StageName
from hephaestus.automation.pipeline.stages import Continue, JobRequest, StageOutcome
from hephaestus.automation.pipeline.stages.plan_review import REVIEW_ERROR_RETRY_CAP
from hephaestus.automation.pipeline.stages.pr_review import PrReviewStage, pr_review_post
from hephaestus.automation.pipeline.stages.pr_review.pr_review_threads import (
    _COMMENT_VALIDATION_ONLY,
    _parse_review_response,
)
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.automation.review_audit import ReviewAudit
from hephaestus.automation.state_labels import STATE_PLAN_GO
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

_DIFF = "--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,3 @@\n x = 1\n+y = 2\n z = 3\n"


_CRASH = "crash"


def _review(*comments: dict[str, Any], summary: str = "ok") -> str:
    """Return a reviewer response that ends in one JSON block."""
    body = json.dumps({"verdict": "GO", "summary": summary, "comments": list(comments)})
    return f"Looked at the change.\n\n```json\n{body}\n```"


def _drive(stage: PrReviewStage, item: Any, ctx: Any, review: str | None) -> Any:
    """Run the stage to its outcome, answering each job the way the worker would."""
    entry = stage.on_enter(item, ctx)
    if entry is not None:
        return entry
    for _ in range(40):
        result = stage.step(item, ctx)
        if isinstance(result, Continue):
            item.state = result.next_state
            continue
        if not isinstance(result, JobRequest):
            return result
        job = result.job
        if isinstance(job, GitJob) and job.op == "create_worktree":
            value: Any = {"path": "/tmp/detached-review", "dirty": False}
        elif isinstance(job, GitJob) and job.op == "verify_pr_review_checkout":
            value = {"ready": True, "diff": _DIFF, "changed_paths": ["a.py"]}
        elif isinstance(job, GitJob):
            value = True
        elif isinstance(job, GitHubJob) and isinstance(job.request, ReconcilePrReviewRequest):
            value = PipelineGitHubJobRunner._reconcile_pr_review(job.request, ctx.github)
        elif review == _CRASH:
            stage.on_job_done(item, JobResult(ok=False, error="reviewer crashed"), ctx)
            item.state = result.on_done_state
            continue
        else:
            assert review is not None, "unexpected agent job"
            value = _parse_review_response(review)
        stage.on_job_done(item, JobResult(ok=True, value=value), ctx)
        item.state = result.on_done_state
    raise AssertionError("stage did not terminate")


def _setup(make_ctx: Any, make_work_item: Any, threads: list[tuple[int, int, int]]) -> Any:
    github = FakeStageGitHub(
        labels=[STATE_PLAN_GO],
        open_pr=1001,
        pr_head_branch="1-branch",
        by_severity=threads,
        pr_review_context={
            "pr_head_sha": "a" * 40,
            "pr_base_sha": "b" * 40,
            "pr_base_branch": "main",
            "pr_title": "t",
            "pr_description": "d",
        },
    )
    ctx = make_ctx(github=github)
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="ENTER")
    item.branch = "1-branch"
    return github, ctx, item


def _names(github: FakeStageGitHub) -> list[str]:
    return [name for name, *_ in github.mutation_log]


def test_review_without_comments_and_no_open_thread_approves(
    make_ctx: Any, make_work_item: Any
) -> None:
    """No unresolved thread means GO, whatever the reviewer wrote."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])

    outcome = _drive(PrReviewStage(), item, ctx, _review())

    assert outcome.disposition is Disposition.ADVANCE
    assert "mark_pr_implementation_go" in _names(github)
    assert "mark_pr_implementation_no_go" not in _names(github)


def test_grade_and_verdict_are_shown_in_the_review_body(make_ctx: Any, make_work_item: Any) -> None:
    """The grade is informational: it reaches the posted review and gates nothing."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    response = '```json\n{"verdict": "GO", "grade": "B", "summary": "Fine.", "comments": []}\n```'

    outcome = _drive(PrReviewStage(), item, ctx, response)

    assert outcome.disposition is Disposition.ADVANCE
    assert "Grade: B" in github.review_summaries[item.pr]


def test_free_text_review_is_read_not_rejected(make_ctx: Any, make_work_item: Any) -> None:
    """A review with no JSON block is not a failure."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])

    outcome = _drive(PrReviewStage(), item, ctx, "The change looks fine to me.")

    assert outcome.disposition is Disposition.ADVANCE
    assert "mark_pr_implementation_go" in _names(github)


def test_comment_without_severity_or_side_is_posted_and_blocks(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A posted comment becomes an open thread, and an open thread is NO-GO."""
    github, ctx, item = _setup(
        make_ctx, make_work_item, [(0, 0, 0), (0, 0, 0), (1, 0, 0), (1, 0, 0)]
    )
    review = _review({"path": "a.py", "line": 2, "body": "y is unused"})

    outcome = _drive(PrReviewStage(), item, ctx, review)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert "post_review" in _names(github)
    assert "mark_pr_implementation_no_go" in _names(github)
    assert "mark_pr_implementation_go" not in _names(github)
    assert len(item.payload["remediation_threads"]) == 1


def test_comment_the_diff_cannot_place_stays_in_the_review_body_and_blocks(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A finding that is not on the diff is posted, kept, and handed to the agent."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    review = _review({"path": "elsewhere.py", "line": 40, "body": "this module is wrong"})

    outcome = _drive(PrReviewStage(), item, ctx, review)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert github.body_only_findings[1001][0]["body"] == "this module is wrong"
    assert item.payload["unaddressed_findings"][0]["path"] == "elsewhere.py"
    assert "mark_pr_implementation_go" not in _names(github)


def test_unanswered_open_thread_goes_to_implementation_without_a_new_review(
    make_ctx: Any, make_work_item: Any
) -> None:
    """An open thread is the agent's work: no review job runs first."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(1, 0, 0)])

    outcome = _drive(PrReviewStage(), item, ctx, None)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert "mark_pr_implementation_no_go" in _names(github)
    assert "post_review" not in _names(github)


def test_unreadable_review_retries_then_fails_back_without_a_label(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A failed reviewer neither approves nor rejects the pull request."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    stage = PrReviewStage()

    outcomes = []
    for _ in range(4):
        item.state = "ENTER"
        outcomes.append(_drive(stage, item, ctx, _CRASH))

    assert [o.disposition for o in outcomes[:2]] == [Disposition.RETRY, Disposition.RETRY]
    assert outcomes[-1] == StageOutcome(Disposition.FAIL_BACK, "agent_error")
    assert not {"mark_pr_implementation_go", "mark_pr_implementation_no_go"} & set(_names(github))


def test_validation_with_only_body_findings_returns_to_implementation(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Validation cannot discard a body-only finding that still needs remediation."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.state = "POST_APPLY"
    item.payload[_COMMENT_VALIDATION_ONLY] = True
    request = ReconcilePrReviewRequest(
        pr_number=1001,
        findings=FrozenJson.snapshot([]),
        review_diff="",
        deadline_s=1.0,
        resolved_thread_ids=(),
        feedback=FrozenJson.snapshot({}),
    )
    finding = {"finding_id": "a" * 64, "path": "", "line": None, "body": "fix this"}
    item.payload[pr_review_post._PR_REVIEW_RECEIPT] = PrReviewReconciled(
        request=request,
        unresolved_threads=FrozenJson.snapshot([]),
        body_only_findings=FrozenJson.snapshot([finding]),
    )

    outcome = PrReviewStage().step(item, ctx)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert item.payload["remediation_threads"][0]["thread_id"] == "a" * 64
    assert "review_audit" not in item.payload


def test_a_retried_reconciliation_reuses_the_pending_deadline(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A retried post keeps the deadline of the live pending request."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    stage = PrReviewStage()
    stage.on_enter(item, ctx)
    item.state = "POST"
    item.payload["review_audit"] = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )

    first = stage.step(item, ctx)

    assert isinstance(first, JobRequest)
    assert isinstance(first.job, GitHubJob)
    pending = first.job.request
    assert isinstance(pending, ReconcilePrReviewRequest)

    # A later POST step must reuse the recorded deadline, not ask for a new one.
    item.state = "POST"
    retried = stage.step(item, ctx)

    assert isinstance(retried, JobRequest)
    assert isinstance(retried.job, GitHubJob)
    assert isinstance(retried.job.request, ReconcilePrReviewRequest)
    assert retried.job.request.deadline_s == pending.deadline_s


def test_a_post_without_a_pending_request_uses_the_network_deadline(
    make_ctx: Any, make_work_item: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A POST with no live pending request derives its deadline from the helper."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.state = "POST"
    item.payload["review_audit"] = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )
    monkeypatch.setattr(pr_review_post, "stage_network_deadline", lambda _ctx: 4242.0)

    requested = PrReviewStage().step(item, ctx)

    assert isinstance(requested, JobRequest)
    assert isinstance(requested.job, GitHubJob)
    request = requested.job.request
    assert isinstance(request, ReconcilePrReviewRequest)
    assert request.deadline_s == 4242.0


def test_a_reconciliation_failure_below_the_cap_retries(make_ctx: Any, make_work_item: Any) -> None:
    """A failure at or below the cap asks for another reconciliation."""
    _, _, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.state = "POST"

    stage = PrReviewStage()
    stage.on_job_done(item, JobResult(ok=False, error="boom"), make_ctx())

    assert item.payload["_pr_review_reconciliation_error"] == "retry"


def test_a_reconciliation_failure_at_the_cap_marks_failed(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A failure above the cap is terminal for this attempt."""
    _, _, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["pr_review_reconciliation_retries"] = REVIEW_ERROR_RETRY_CAP
    item.state = "POST"

    stage = PrReviewStage()
    stage.on_job_done(item, JobResult(ok=False, error="boom"), make_ctx())

    assert item.payload["_pr_review_reconciliation_error"] == "failed"


def test_gate_does_not_approve_when_the_review_store_is_unreadable(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Malformed owned content fails to the retry path, never to GO."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])

    class _UnreadableStore:
        def read_open(self, pr_number: int) -> Any:
            raise ValueError("malformed finding note metadata")

        def publish(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("unused")

        def apply_decisions(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("unused")

    ctx = replace(ctx, review_backend=_UnreadableStore())
    item.state = "EVAL"
    item.payload["review_audit"] = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )

    result = PrReviewStage().step(item, ctx)

    assert isinstance(result, StageOutcome)
    assert result.disposition is Disposition.RETRY
    assert "mark_pr_implementation_go" not in _names(github)
    assert "mark_pr_implementation_no_go" not in _names(github)


def test_all_answered_body_only_finding_takes_the_validation_path(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Body-only replies count when the route decides validation vs remediation."""
    from hephaestus.automation.artifact_store import (
        FindingHandle,
        ReviewFinding,
        ReviewReply,
        StoredFinding,
        StoredReview,
    )

    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    finding = ReviewFinding.from_payload({"body": "General finding"})
    stored = StoredReview(
        body_only=(
            StoredFinding(
                finding,
                FindingHandle(finding.finding_id, "body-handle", "filesystem"),
                replies=(ReviewReply("[Response] Working on it", "automation"),),
            ),
        )
    )

    class _Store:
        def read_open(self, pr_number: int) -> StoredReview:
            return stored

        def publish(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("unused")

        def apply_decisions(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("unused")

    ctx = replace(ctx, review_backend=_Store())

    result = PrReviewStage().step(item, ctx)

    # The route is validation-only. The stage does not hand the finding back
    # to implementation (no remediation handoff, no no-go label).
    assert isinstance(result, JobRequest)
    assert item.payload[_COMMENT_VALIDATION_ONLY] is True
    assert item.payload["existing_pr"] is True
    assert "remediation_threads" not in item.payload
    assert "mark_pr_implementation_no_go" not in _names(github)
