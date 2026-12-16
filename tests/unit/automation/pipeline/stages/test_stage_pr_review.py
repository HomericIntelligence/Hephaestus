"""PR review: GitHub review threads decide approval."""

from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from pathlib import Path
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


def _drive_panel(
    stage: PrReviewStage,
    item: Any,
    ctx: Any,
    responder: Any,
    seen: list[Any] | None = None,
) -> Any:
    """Run the stage, answering each agent job through ``responder(job)``."""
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
        if seen is not None:
            seen.append(job)
        if isinstance(job, GitJob) and job.op == "create_worktree":
            value: Any = {"path": "/tmp/detached-review", "dirty": False}
        elif isinstance(job, GitJob) and job.op == "verify_pr_review_checkout":
            value = {"ready": True, "diff": _DIFF, "changed_paths": ["a.py"]}
        elif isinstance(job, GitJob):
            value = True
        elif isinstance(job, GitHubJob) and isinstance(job.request, ReconcilePrReviewRequest):
            value = PipelineGitHubJobRunner._reconcile_pr_review(job.request, ctx.github)
        else:
            value = responder(job)
            if value is _CRASH:
                stage.on_job_done(item, JobResult(ok=False, error="reviewer crashed"), ctx)
                item.state = result.on_done_state
                continue
        stage.on_job_done(item, JobResult(ok=True, value=value), ctx)
        item.state = result.on_done_state
    raise AssertionError("stage did not terminate")


def _drive(stage: PrReviewStage, item: Any, ctx: Any, review: str | None) -> Any:
    """Run the stage, answering every agent job with one response."""

    def responder(job: Any) -> Any:
        if review is None:
            raise AssertionError("unexpected agent job")
        if review == _CRASH:
            return _CRASH
        if getattr(job, "descr", "") in {
            "review_panel_participant",
            "review_panel_aggregate",
        }:
            return review
        return _parse_review_response(review)

    return _drive_panel(stage, item, ctx, responder)


def _state_root() -> Path:
    """Return one isolated panel-journal root for a test."""
    return Path(tempfile.mkdtemp(prefix="pr-review-panel-"))


def _setup(
    make_ctx: Any,
    make_work_item: Any,
    threads: list[tuple[int, int, int]],
    *,
    state_root: Path | None = None,
    live_pr_diff: str | None = None,
    config_overrides: dict[str, Any] | None = None,
) -> Any:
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
        live_pr_diff=live_pr_diff,
    )
    overrides: dict[str, Any] = {"repo_state_roots": {"test-repo": state_root or _state_root()}}
    overrides.update(config_overrides or {})
    ctx = make_ctx(github=github, config_overrides=overrides)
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


_MOVED_DIFF = "--- a/a.py\n+++ b/a.py\n@@ -1,1 +1,1 @@\n x = 1\n"


def _panel_jobs(seen: list[Any], descr: str) -> list[Any]:
    return [job for job in seen if getattr(job, "descr", "") == descr]


def _scripted(participant: str, aggregate: str) -> Any:
    def responder(job: Any) -> str:
        if getattr(job, "descr", "") == "review_panel_aggregate":
            return aggregate
        return participant

    return responder


def test_default_review_uses_two_participants_and_one_aggregator(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A default review runs two read-only participants and one aggregator."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    seen: list[Any] = []

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)

    assert outcome.disposition is Disposition.ADVANCE
    assert len(_panel_jobs(seen, "review_panel_participant")) == 2
    assert len(_panel_jobs(seen, "review_panel_aggregate")) == 1


def test_every_participant_receives_the_same_source_snapshot(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Every participant gets identical captured source bytes."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    seen: list[Any] = []

    _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)

    contexts = {
        job.prompt_kwargs["source_context"] for job in _panel_jobs(seen, "review_panel_participant")
    }
    assert len(contexts) == 1


def test_aggregator_starts_only_after_every_participant_succeeds(
    make_ctx: Any, make_work_item: Any
) -> None:
    """The aggregate job comes after both participant jobs."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    seen: list[Any] = []

    _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)

    descrs = [
        getattr(job, "descr", "")
        for job in seen
        if getattr(job, "descr", "").startswith("review_panel_")
    ]
    assert descrs == [
        "review_panel_participant",
        "review_panel_participant",
        "review_panel_aggregate",
    ]


def test_exactly_one_post_review_per_completed_aggregate(
    make_ctx: Any, make_work_item: Any
) -> None:
    """One completed aggregate produces one review publication."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])

    _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()))

    assert _names(github).count("post_review") == 1


def test_published_review_contains_the_bounded_aggregate_body(
    make_ctx: Any, make_work_item: Any
) -> None:
    """The published body carries the aggregate prose, not only the summary."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    aggregate = "The consolidated mono-review body with full detail."

    outcome = _drive_panel(
        PrReviewStage(), item, ctx, _scripted(_review(summary="participant"), aggregate)
    )

    assert outcome.disposition is Disposition.ADVANCE
    assert aggregate in github.review_summaries[item.pr]


def test_participant_output_cannot_publish_resolve_label_or_merge(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A participant job is read-only and cannot reach any GitHub action."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    participant = "post_review resolveReviewThread merge apply label"

    _drive_panel(PrReviewStage(), item, ctx, _scripted(participant, _review()))

    assert _names(github).count("post_review") == 1
    assert "mark_pr_implementation_go" in _names(github)


def test_panel_jobs_use_read_only_tools_without_bash_skill_or_agent(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Every panel job uses the read-only tool scope."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    seen: list[Any] = []

    _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)

    panel = [
        job
        for job in seen
        if getattr(job, "descr", "") in {"review_panel_participant", "review_panel_aggregate"}
    ]
    assert panel
    assert all(job.allowed_tools == "Read,Glob,Grep" for job in panel)
    assert all(job.sandbox == "read-only" for job in panel)


def test_panel_slots_use_distinct_session_keys_and_do_not_resume_the_legacy_reviewer(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Participant sessions are independent of the legacy reviewer session."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_threads import (
        AGENT_PR_REVIEWER,
    )

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.session_ids[AGENT_PR_REVIEWER] = "legacy-session"
    seen: list[Any] = []

    _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)

    panel = [
        job
        for job in seen
        if getattr(job, "descr", "") in {"review_panel_participant", "review_panel_aggregate"}
    ]
    assert len({job.session_key for job in panel}) == len(panel)
    assert all(job.resume_session_id is None for job in panel)
    # The epoch makes the key new for a fresh journal, so the fail-closed
    # first-attempt guard stays in place without a transcript collision.
    assert all(job.require_new_session is True for job in panel)


def test_free_form_aggregate_is_a_valid_review(make_ctx: Any, make_work_item: Any) -> None:
    """Free-form aggregate prose is a valid review."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])

    outcome = _drive_panel(
        PrReviewStage(), item, ctx, _scripted("review one", "One free-form aggregate review.")
    )

    assert outcome.disposition is Disposition.ADVANCE
    assert "mark_pr_implementation_go" in _names(github)


def test_grade_and_severity_remain_informational(make_ctx: Any, make_work_item: Any) -> None:
    """Grade and severity are shown but never gate approval."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    aggregate = _review(
        {"path": "a.py", "line": 2, "severity": "minor", "body": "nit"},
        summary="fine",
    ).replace('"summary": "fine"', '"grade": "b", "summary": "fine"')

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), aggregate))

    assert outcome.disposition is Disposition.ADVANCE
    assert "Grade: B" in github.review_summaries[item.pr]


def test_body_only_aggregate_finding_blocks_go(make_ctx: Any, make_work_item: Any) -> None:
    """An off-diff aggregate finding stays in the body and blocks GO."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    aggregate = _review({"path": "elsewhere.py", "line": 40, "body": "off-diff finding"})

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), aggregate))

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert github.body_only_findings[1001][0]["body"] == "off-diff finding"
    assert "mark_pr_implementation_go" not in _names(github)


def test_live_demoted_finding_is_reported_body_only_and_blocks_go(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A moved live anchor demotes the finding and still blocks GO."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)], live_pr_diff=_MOVED_DIFF)
    aggregate = _review({"path": "a.py", "line": 2, "body": "moved anchor"})

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), aggregate))

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert item.payload["review_body_only_findings"][0]["body"] == "moved anchor"
    assert "mark_pr_implementation_go" not in _names(github)


def test_anchor_failure_demotes_the_finding_to_the_review_body(
    make_ctx: Any, make_work_item: Any
) -> None:
    """The demoted finding keeps its body in the published review."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)], live_pr_diff=_MOVED_DIFF)
    aggregate = _review({"path": "a.py", "line": 2, "body": "keep the explanation"})

    _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), aggregate))

    assert github.body_only_findings[1001][0]["body"] == "keep the explanation"


def test_fresh_unresolved_thread_snapshot_decides_go(make_ctx: Any, make_work_item: Any) -> None:
    """The fresh thread snapshot, not the aggregate verdict, decides GO."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0), (0, 0, 0), (1, 0, 0)])

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()))

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")


def test_open_human_thread_routes_to_remediation(make_ctx: Any, make_work_item: Any) -> None:
    """An unanswered open thread routes to implementation without a panel."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(1, 0, 0)])
    seen: list[Any] = []

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")
    assert not _panel_jobs(seen, "review_panel_participant")
    assert "mark_pr_implementation_no_go" in _names(github)


def test_resolved_human_thread_is_not_resurrected_by_aggregate_prose(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Aggregate prose cannot reopen a resolved thread."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    aggregate = "Thread live-thread-1001-0 is resolved. Everything else is fine."

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), aggregate))

    assert outcome.disposition is Disposition.ADVANCE
    assert "mark_pr_implementation_go" in _names(github)


def test_reviewer_failure_never_produces_a_one_reviewer_result(
    make_ctx: Any, make_work_item: Any
) -> None:
    """One failed slot retries alone and never reaches aggregation early."""
    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    calls = {"participants": 0}

    def responder(job: Any) -> Any:
        if getattr(job, "descr", "") == "review_panel_participant":
            calls["participants"] += 1
            if calls["participants"] == 1:
                return _CRASH
        return _review()

    outcome = _drive_panel(PrReviewStage(), item, ctx, responder)

    assert outcome.disposition is Disposition.ADVANCE
    assert calls["participants"] == 3


def test_aggregator_failure_writes_no_label_and_charges_no_round(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A failed aggregator retries alone and never writes a label."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    calls = {"aggregate": 0}

    def responder(job: Any) -> Any:
        if getattr(job, "descr", "") == "review_panel_aggregate":
            calls["aggregate"] += 1
            if calls["aggregate"] == 1:
                return _CRASH
        return _review()

    outcome = _drive_panel(PrReviewStage(), item, ctx, responder)

    assert outcome.disposition is Disposition.ADVANCE
    assert calls["aggregate"] == 2
    assert "mark_pr_implementation_no_go" not in _names(github)


def test_cancellation_before_publication_publishes_nothing(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Cancellation publishes nothing and changes no label."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    ctx.cancellation.set()
    stage = PrReviewStage()

    stage.on_enter(item, ctx)
    item.state = "PANEL_WAIT"
    item.payload["review_panel_scope"] = "review"
    outcome = stage.step(item, ctx)

    assert outcome == StageOutcome(Disposition.RETRY, "review_panel_cancelled")
    assert "post_review" not in _names(github)
    assert not {"mark_pr_implementation_go", "mark_pr_implementation_no_go"} & set(_names(github))


def test_go_gate_has_no_head_comparison(make_ctx: Any, make_work_item: Any) -> None:
    """A moved head does not change the GO decision."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.state = "EVAL"
    item.payload["review_audit"] = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )
    item.payload["reviewed_pr_head_sha"] = "c" * 40
    github._pr_state = {
        "state": "OPEN",
        "headRefOid": "d" * 40,
        "autoMergeRequest": None,
        "baseRefName": "main",
    }

    outcome = PrReviewStage().step(item, ctx)

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.ADVANCE


def test_panel_journal_is_stored_once_below_the_state_root(
    make_ctx: Any, make_work_item: Any, tmp_path: Path
) -> None:
    """The panel journal lives at ``<state_root>/review-panels/<round>.json``."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)], state_root=tmp_path)
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF

    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    path = tmp_path / "review-panels" / f"{session.panel.round_id}.json"
    assert path.is_file()
    assert not (tmp_path / "review-panels" / "review-panels").exists()


def test_review_panel_restores_completed_slots_from_the_journal(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A restart restores completed participant slots."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    stage = PrReviewStage()
    stage.on_enter(item, ctx)
    item.state = "REVIEW_CHECKOUT_WAIT"
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    first_slot = session.panel.policy.reviewers[0]
    session = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={
            "kind": "participant",
            "round_id": session.panel.round_id,
            "scope": pr_review_panel.PANEL_SCOPE_REVIEW,
            "slot_key": first_slot.slot_key,
        },
        ok=True,
        value=_review(),
        error=None,
        now_epoch=1_500,
    )

    restored = pr_review_panel.load_session(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)

    assert restored is not None
    assert restored.panel.progress.completed_slot_keys == (first_slot.slot_key,)
    assert restored.panel.progress.phase == "reviewing"
    assert restored.panel.attempt_count(session.panel.policy.reviewers[1].slot_key) == 1


def test_restart_with_changed_source_starts_a_fresh_panel(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A changed source digest starts a fresh panel."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    first = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    item.payload["pr_diff"] = _MOVED_DIFF

    restarted = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    assert restarted.panel.progress.completed_slot_keys == ()
    assert restarted.panel.source.content_digest != first.panel.source.content_digest


def test_restart_with_an_expired_wall_clock_deadline_starts_a_fresh_panel(
    make_ctx: Any, make_work_item: Any
) -> None:
    """An expired wall-clock deadline starts a fresh panel."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    item.payload["review_panel_now_epoch"] = 1_000
    first = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    item.payload["review_panel_now_epoch"] = first.panel.progress.deadline_epoch_seconds + 1

    restarted = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    assert restarted.panel.progress.deadline_epoch_seconds > (
        first.panel.progress.deadline_epoch_seconds
    )


def test_pending_publication_survives_a_restart(make_ctx: Any, make_work_item: Any) -> None:
    """A completed aggregate keeps its pending publication across a reload."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel
    from hephaestus.automation.review_panel_journal import encode_pending_publication

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    for slot in session.panel.policy.reviewers:
        session = pr_review_panel.record_job_result(
            item,
            ctx,
            session,
            pending={"kind": "participant", "scope": "review", "slot_key": slot.slot_key},
            ok=True,
            value=_review(),
            error=None,
            now_epoch=1_500,
        )
    session = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={"kind": "aggregate", "scope": "review"},
        ok=True,
        value=_review(),
        error=None,
        now_epoch=1_500,
    )
    assert session.panel.progress.phase == "complete"
    request = ReconcilePrReviewRequest(
        pr_number=1001,
        findings=FrozenJson.snapshot([]),
        review_diff=_DIFF,
        deadline_s=10_000.0,
        resolved_thread_ids=(),
        feedback=FrozenJson.snapshot({}),
        summary="pending",
    )
    audit = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )
    pr_review_panel.save_pending_publication(
        item, ctx, session, encode_pending_publication(request, audit)
    )

    reloaded = pr_review_panel.load_session(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)

    assert reloaded is not None
    assert reloaded.record.pending_publication is not None


def test_publication_failure_retries_without_rerunning_the_panel(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A publication retry reuses the saved request and runs no panel job."""
    _github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    seen: list[Any] = []
    stage = PrReviewStage()
    stage.on_enter(item, ctx)
    responder = _scripted(_review(), _review())
    for _ in range(40):
        result = stage.step(item, ctx)
        if isinstance(result, Continue):
            item.state = result.next_state
            continue
        if not isinstance(result, JobRequest):
            break
        job = result.job
        seen.append(job)
        if isinstance(job, GitJob) and job.op == "verify_pr_review_checkout":
            value: Any = {"ready": True, "diff": _DIFF, "changed_paths": ["a.py"]}
        elif isinstance(job, GitJob) and job.op == "create_worktree":
            value = {"path": "/tmp/detached-review", "dirty": False}
        elif isinstance(job, GitJob):
            value = True
        elif isinstance(job, GitHubJob) and isinstance(job.request, ReconcilePrReviewRequest):
            break
        else:
            value = responder(job)
        stage.on_job_done(item, JobResult(ok=True, value=value), ctx)
        item.state = result.on_done_state
    panel_jobs_before = len([j for j in seen if getattr(j, "descr", "").startswith("review_panel")])
    item.state = "POST"

    retried = stage.step(item, ctx)

    assert isinstance(retried, JobRequest)
    assert isinstance(retried.job, GitHubJob)
    assert isinstance(retried.job.request, ReconcilePrReviewRequest)
    assert retried.job.request.summary
    assert len([j for j in seen if getattr(j, "descr", "").startswith("review_panel")]) == (
        panel_jobs_before
    )


def test_oversized_aggregate_writes_no_label_and_charges_no_round(
    make_ctx: Any, make_work_item: Any
) -> None:
    """An aggregate above the bounded body publishes nothing and writes no label."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    comments = [{"path": "elsewhere.py", "line": 40, "body": "x" * 3_000} for _ in range(40)]
    aggregate = _review(*comments)

    outcome = _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), aggregate))

    assert outcome.disposition is Disposition.RETRY
    assert "post_review" not in _names(github)
    assert not {"mark_pr_implementation_go", "mark_pr_implementation_no_go"} & set(_names(github))


def test_legacy_inflight_reconciliation_request_still_publishes(
    make_ctx: Any, make_work_item: Any
) -> None:
    """An older generation's in-flight request still publishes."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.state = "POST"
    item.payload["review_audit"] = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )
    stage = PrReviewStage()

    requested = stage.step(item, ctx)

    assert isinstance(requested, JobRequest)
    request = requested.job.request
    assert isinstance(request, ReconcilePrReviewRequest)
    receipt = PipelineGitHubJobRunner._reconcile_pr_review(request, ctx.github)
    assert isinstance(receipt, PrReviewReconciled)
    assert "post_review" in _names(github)


def _validation_aggregate(resolved: list[str], comments: list[dict[str, Any]] | None = None) -> str:
    body = json.dumps(
        {
            "summary": "validated",
            "resolved": resolved,
            "unaddressed": [],
            "comments": comments or [],
        }
    )
    return f"Validation reasoning.\n\n```json\n{body}\n```"


def test_validation_uses_one_aggregate_and_one_thread_decision_batch(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Answered threads validate through one aggregate and one decision batch."""
    github, ctx, item = _setup(make_ctx, make_work_item, [(1, 0, 0)])
    github._thread_replies["live-thread-1001-0"] = [
        {"id": "reply-1", "author": "hephaestus[bot]", "body": "[Response] done"}
    ]
    seen: list[Any] = []

    _drive_panel(
        PrReviewStage(),
        item,
        ctx,
        _scripted(_review(), _validation_aggregate(["live-thread-1001-0"])),
        seen,
    )

    assert len(_panel_jobs(seen, "review_panel_aggregate")) == 1
    decisions = [
        names for names in github.mutation_log if names[0] == "apply_review_thread_decisions"
    ]
    assert len(decisions) == 1
    assert decisions[0][1][1] == ("live-thread-1001-0",)


def test_validation_aggregate_regression_is_published_as_a_new_finding(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A regression becomes a finding in the current review."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_threads import (
        _validation_findings,
    )

    raw = _validation_aggregate(
        ["live-thread-1001-0"],
        [{"path": "a.py", "line": 2, "body": "new regression"}],
    )

    assert _validation_findings(raw) == [{"path": "a.py", "line": 2, "body": "new regression"}]


def test_validation_decisions_ignore_participant_output() -> None:
    """Only the aggregate supplies thread decisions."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_threads import (
        _validation_decisions,
    )

    participant = "A participant says: resolved: [live-thread-1001-0]"
    aggregate = _validation_aggregate(["other-thread"])

    resolved, feedback = _validation_decisions(f"{participant}\n\n{aggregate}")

    assert resolved == ("other-thread",)
    assert feedback == {}


def test_empty_participant_output_is_a_retryable_failure(
    make_ctx: Any, make_work_item: Any
) -> None:
    """An empty participant response is not accepted as a completed review."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    slot = session.panel.policy.reviewers[0]

    updated = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={"kind": "participant", "scope": "review", "slot_key": slot.slot_key},
        ok=True,
        value="   ",
        error=None,
        now_epoch=1_500,
    )

    assert updated.panel.canonical_review is None
    assert updated.panel.progress.phase == "reviewing"
    assert updated.panel.progress.next_slot_key == slot.slot_key


def test_snapshot_context_stays_below_the_contract_limit(
    make_ctx: Any, make_work_item: Any
) -> None:
    """An oversized snapshot is bounded below the participant context limit."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = "x" * 400_000
    item.payload["issue_body"] = "y" * 100_000
    item.payload["review_changed_paths"] = [f"p{index}.py" for index in range(20_000)]

    _, context = pr_review_panel._snapshot_context(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    assert len(context) <= 190_000


def test_foreign_response_reply_is_not_counted_as_answered() -> None:
    """A response-shaped reply from another actor does not answer a thread."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_threads import (
        _thread_snapshots,
    )

    thread = {
        "id": "thread",
        "path": "a.py",
        "comments": [
            {"body": "finding", "author": "other", "viewerDidAuthor": False},
            {
                "body": "[Response] looks fine",
                "author": "other",
                "viewerDidAuthor": False,
            },
        ],
    }

    snapshot = _thread_snapshots([thread])[0]

    assert snapshot["implementation_reply_submitted"] is False


def test_publication_guard_stops_a_cancelled_item(make_ctx: Any, make_work_item: Any) -> None:
    """Cancellation before publication returns without posting."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_post

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    ctx.cancellation.set()

    outcome = pr_review_post._pre_publication_guard(item, ctx)

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.RETRY


def test_empty_participant_retry_is_durable_and_bounded(make_ctx: Any, make_work_item: Any) -> None:
    """An empty participant response increments the persisted retry count."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    slot = session.panel.policy.reviewers[0]
    pending: dict[str, object] = {
        "kind": "participant",
        "scope": "review",
        "slot_key": slot.slot_key,
    }

    pr_review_panel.record_job_result(
        item, ctx, session, pending=pending, ok=True, value=" ", error=None, now_epoch=1_500
    )
    reloaded = pr_review_panel.load_session(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)

    assert reloaded is not None
    attempts = {
        attempt.slot_key: attempt.attempt_count for attempt in reloaded.panel.progress.slot_attempts
    }
    assert attempts[slot.slot_key] == 2

    failed = pr_review_panel.record_job_result(
        item, ctx, reloaded, pending=pending, ok=True, value=" ", error=None, now_epoch=1_500
    )

    assert failed.panel.canonical_review is None
    assert item.payload.get("review_audit_failure") is True


# -- content coverage admission -------------------------------------------


class _CoverageService:
    """Provide one scripted coverage decision to the gate."""

    def __init__(self, decision: str) -> None:
        self.decision = decision

    def read_record(self, pr_number: int) -> object | None:
        return object()

    def decide(self, snapshot: Any, *, canonical_readable: bool) -> Any:
        from hephaestus.automation.review_contracts import ReviewCoverageDecision

        return ReviewCoverageDecision(
            decision=self.decision,
            reason="scripted",
            covered_content_digest="f" * 64,
        )


def _coverage_snapshot() -> Any:
    from hephaestus.automation.review_source_capture import RawDiffEntry, build_snapshot

    return build_snapshot(
        repository="test-org/test-repo",
        pr_number=1001,
        base_object_id="a" * 40,
        head_object_id="b" * 40,
        merge_base_object_id="c" * 40,
        head_tree_object_id="d" * 40,
        entries=[RawDiffEntry(status="M", path="a.py")],
        patch_digest="0" * 64,
        base_changed_paths=(),
        open_threads_digest="e" * 64,
    )


def _coverage_context(make_ctx: Any, decision: str) -> Any:
    github = FakeStageGitHub(
        by_severity=[(0, 0, 0)],
        pr_state={
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "autoMergeRequest": None,
            "baseRefName": "main",
        },
    )
    ctx = make_ctx(github=github)
    return replace(ctx, review_coverage=_CoverageService(decision)), github


def _coverage_item(make_work_item: Any, *, snapshot: bool = True) -> Any:
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="EVAL")
    if snapshot:
        item.payload["review_coverage_snapshot"] = _coverage_snapshot()
    return item


def test_uncovered_content_prevents_go(make_ctx: Any, make_work_item: Any) -> None:
    """Uncovered content does not apply GO and returns to review."""
    ctx, github = _coverage_context(make_ctx, "delta")
    item = _coverage_item(make_work_item)

    outcome = PrReviewStage()._eval(item, ctx)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "review_coverage_uncovered")
    assert "mark_pr_implementation_go" not in _names(github)


def test_unchanged_coverage_approves_without_a_new_audit(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A readable unchanged record is the second gate entry mode."""
    ctx, github = _coverage_context(make_ctx, "unchanged")
    item = _coverage_item(make_work_item)

    outcome = PrReviewStage()._eval(item, ctx)

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.ADVANCE
    assert "mark_pr_implementation_go" in _names(github)


def test_a_missing_coverage_snapshot_prevents_go(make_ctx: Any, make_work_item: Any) -> None:
    """Without captured content the gate cannot prove coverage."""
    ctx, _github = _coverage_context(make_ctx, "unchanged")
    item = _coverage_item(make_work_item, snapshot=False)

    outcome = PrReviewStage()._eval(item, ctx)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "review_coverage_uncovered")


class _UnchangedCoverage:
    """Capture one snapshot and report it as already covered."""

    def capture(self, **kwargs: Any) -> Any:
        from hephaestus.automation.review_source_capture import RawDiffEntry, build_snapshot

        return build_snapshot(
            repository="test-org/test-repo",
            pr_number=1001,
            base_object_id="b" * 40,
            head_object_id="a" * 40,
            merge_base_object_id="c" * 40,
            head_tree_object_id="d" * 40,
            entries=[RawDiffEntry(status="M", path="a.py")],
            patch_digest="0" * 64,
            base_changed_paths=(),
            open_threads_digest="e" * 64,
        )

    def read_record(self, pr_number: int) -> object | None:
        return object()

    def decide(self, snapshot: Any, *, canonical_readable: bool) -> Any:
        from hephaestus.automation.review_contracts import ReviewCoverageDecision

        return ReviewCoverageDecision(
            decision="unchanged",
            reason="covered",
            covered_content_digest="f" * 64,
        )


def test_unchanged_content_reuses_the_review_with_no_agent_job(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A metadata-only commit runs no reviewer or aggregator model call."""
    _github, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)])
    ctx = replace(ctx, review_coverage=_UnchangedCoverage())
    item.payload["review_worktree"] = "/tmp/detached-review"
    seen: list[Any] = []

    def responder(job: Any) -> Any:
        raise AssertionError("an unchanged review must not submit an agent job")

    outcome = _drive_panel(PrReviewStage(), item, ctx, responder, seen)

    assert outcome.disposition is Disposition.ADVANCE
    assert [job for job in seen if getattr(job, "descr", "").startswith("review_panel")] == []


class _AdvanceCoverage:
    """Record coverage advances made after publication."""

    def __init__(self) -> None:
        self.advanced: list[dict[str, Any]] = []

    def read_record(self, pr_number: int) -> object | None:
        return object()

    def decide(self, snapshot: Any, *, canonical_readable: bool) -> Any:
        from hephaestus.automation.review_contracts import ReviewCoverageDecision

        return ReviewCoverageDecision(
            decision="unchanged", reason="covered", covered_content_digest="f" * 64
        )

    def advance(self, snapshot: Any, **kwargs: Any) -> object:
        self.advanced.append(kwargs)
        return object()


def _post_apply_item(make_work_item: Any) -> Any:
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="POST_APPLY")
    item.payload["review_coverage_snapshot"] = _coverage_snapshot()
    item.payload["review_coverage_decision"] = "delta"
    item.payload["review_panel_round_id"] = "round-1"
    return item


def _reconciled(request: Any) -> Any:
    return PrReviewReconciled(
        request=request,
        unresolved_threads=FrozenJson.snapshot([]),
        body_only_findings=FrozenJson.snapshot([]),
        publication_id="native:1001",
    )


def test_coverage_advances_only_after_a_readable_publication(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A readable canonical receipt advances the coverage record."""
    service = _AdvanceCoverage()
    ctx = replace(make_ctx(), review_coverage=service)
    item = _post_apply_item(make_work_item)
    request = ReconcilePrReviewRequest(
        issue_number=1,
        pr_number=1001,
        findings=FrozenJson.snapshot([]),
        review_diff=_DIFF,
        deadline_s=60.0,
        resolved_thread_ids=(),
        feedback=FrozenJson.snapshot({}),
        summary="ok",
    )
    item.payload[pr_review_post._PR_REVIEW_RECEIPT] = _reconciled(request)

    PrReviewStage()._post_apply(item, ctx)

    assert len(service.advanced) == 1


def test_a_publication_failure_does_not_advance_coverage(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A retryable publication failure leaves coverage unchanged."""
    service = _AdvanceCoverage()
    ctx = replace(make_ctx(), review_coverage=service)
    item = _post_apply_item(make_work_item)
    item.payload[pr_review_post._PR_REVIEW_RECEIPT_ERROR] = "retry"

    PrReviewStage()._post_apply(item, ctx)

    assert service.advanced == []


def test_base_interaction_decision_is_recorded_verbatim(make_ctx: Any, make_work_item: Any) -> None:
    """The journal records the actual coverage decision, not a delta alias."""
    service = _AdvanceCoverage()
    ctx = replace(make_ctx(), review_coverage=service)
    item = _post_apply_item(make_work_item)
    item.payload["review_coverage_decision"] = "base_interaction"
    request = ReconcilePrReviewRequest(
        issue_number=1,
        pr_number=1001,
        findings=FrozenJson.snapshot([]),
        review_diff=_DIFF,
        deadline_s=60.0,
        resolved_thread_ids=(),
        feedback=FrozenJson.snapshot({}),
        summary="ok",
    )
    item.payload[pr_review_post._PR_REVIEW_RECEIPT] = _reconciled(request)

    PrReviewStage()._post_apply(item, ctx)

    assert len(service.advanced) == 1
    assert service.advanced[0]["decision"] == "base_interaction"


def test_delta_review_context_carries_scope_and_change_set(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A delta round tells participants to review only the change set."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_panel import (
        PANEL_SCOPE_REVIEW,
        _snapshot_context,
    )

    ctx = make_ctx()
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="ENTER")
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["review_coverage_decision"] = "delta"
    item.payload["review_coverage_snapshot"] = _coverage_snapshot()

    _snapshot, context = _snapshot_context(item, ctx, scope=PANEL_SCOPE_REVIEW)

    assert "REVIEW SCOPE" in context
    assert "Decision: delta" in context
    assert "DELTA CHANGE SET" in context
    assert "a.py" in context


class _UnreadableReviewStore:
    """A review store whose read_open always fails."""

    def read_open(self, pr_number: int) -> Any:
        raise OSError("review store unavailable")


class _FixedReviewStore:
    """Return one fixed StoredReview from read_open()."""

    def __init__(self, stored: Any) -> None:
        self._stored = stored

    def read_open(self, pr_number: int) -> Any:
        return self._stored


class _CapturingCoverageService:
    """Return one fixed snapshot from capture()."""

    def capture(self, **kwargs: Any) -> Any:
        return _coverage_snapshot()


def test_unreadable_canonical_store_prevents_go(make_ctx: Any, make_work_item: Any) -> None:
    """An unreadable review store fails the unchanged-coverage gate closed."""
    ctx, github = _coverage_context(make_ctx, "unchanged")
    ctx = replace(ctx, review_backend=_UnreadableReviewStore())
    item = _coverage_item(make_work_item)

    outcome = PrReviewStage()._eval(item, ctx)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "review_coverage_uncovered")
    assert "mark_pr_implementation_go" not in _names(github)


def test_classify_marks_full_when_canonical_store_unreadable(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Coverage classification fails closed when the review store is unreadable."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_jobs import PrReviewJobs

    ctx, _github = _coverage_context(make_ctx, "unchanged")
    ctx = replace(ctx, review_backend=_UnreadableReviewStore())
    item = _coverage_item(make_work_item)

    decision = PrReviewJobs._classify_review_coverage(item, ctx)

    assert decision == "full"


def _prior_review_fixture() -> Any:
    from hephaestus.automation.artifact_store import (
        FindingHandle,
        FindingId,
        Location,
        ReviewFinding,
        StoredFinding,
        StoredReview,
    )

    finding = ReviewFinding(
        body="earlier open finding\nsecond line",
        location=Location(path="a.py", line=3),
        severity="major",
    )
    stored = StoredReview(
        findings=(
            StoredFinding(
                finding=finding,
                handle=FindingHandle(
                    finding_id=FindingId.from_finding("a.py", finding.body),
                    thread_ref="PRRT_test",
                    backend="github",
                ),
            ),
        )
    )
    return stored, StoredReview


def test_capture_records_prior_review_text(make_ctx: Any, make_work_item: Any) -> None:
    """Capture renders earlier open findings for the delta scope."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_jobs import PrReviewJobs

    stored, _stored_review = _prior_review_fixture()
    ctx = replace(
        make_ctx(),
        review_backend=_FixedReviewStore(stored),
        review_coverage=_CapturingCoverageService(),
    )
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="ENTER")
    item.payload["review_worktree"] = "repo"
    item.payload["pr_base_sha"] = "a" * 40
    item.payload["reviewed_pr_head_sha"] = "b" * 40

    PrReviewJobs._capture_review_coverage(item, ctx)

    prior = str(item.payload["review_coverage_prior_review"])
    assert "[major] a.py: earlier open finding" in prior
    assert "second line" not in prior


def test_capture_clears_prior_review_when_no_open_findings(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A prior-round digest never survives a capture with no open findings."""
    from hephaestus.automation.artifact_store import StoredReview
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_jobs import PrReviewJobs

    ctx = replace(
        make_ctx(),
        review_backend=_FixedReviewStore(StoredReview()),
        review_coverage=_CapturingCoverageService(),
    )
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="ENTER")
    item.payload["review_worktree"] = "repo"
    item.payload["pr_base_sha"] = "a" * 40
    item.payload["reviewed_pr_head_sha"] = "b" * 40
    item.payload["review_coverage_prior_review"] = "stale text"

    PrReviewJobs._capture_review_coverage(item, ctx)

    assert "review_coverage_prior_review" not in item.payload


def test_delta_context_includes_earlier_canonical_review(
    make_ctx: Any, make_work_item: Any
) -> None:
    """The delta scope carries the earlier open findings into the round context."""
    from hephaestus.automation.pipeline.stages.pr_review.pr_review_panel import (
        PANEL_SCOPE_REVIEW,
        _snapshot_context,
    )

    ctx = make_ctx()
    item = make_work_item(issue=1, pr=1001, stage=StageName.PR_REVIEW, state="ENTER")
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["review_coverage_decision"] = "delta"
    item.payload["review_coverage_snapshot"] = _coverage_snapshot()
    item.payload["review_coverage_prior_review"] = "- [major] a.py: earlier open finding"

    _snapshot, context = _snapshot_context(item, ctx, scope=PANEL_SCOPE_REVIEW)

    assert "EARLIER CANONICAL REVIEW" in context
    assert "earlier open finding" in context


def test_journal_clear_re_run_uses_new_provider_sessions(
    make_ctx: Any, make_work_item: Any, tmp_path: Path
) -> None:
    """A cleared panel journal never reuses the earlier provider sessions."""
    panel_descriptors = {"review_panel_participant", "review_panel_aggregate"}

    def _keys() -> set[str]:
        _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)], state_root=tmp_path)
        seen: list[Any] = []
        _drive_panel(PrReviewStage(), item, ctx, _scripted(_review(), _review()), seen)
        return {job.session_key for job in seen if getattr(job, "descr", "") in panel_descriptors}

    first = _keys()
    second = _keys()

    assert first
    assert second
    assert first.isdisjoint(second)


def test_unreadable_journal_is_replaced_and_keeps_its_pending_publication(
    make_ctx: Any, make_work_item: Any, tmp_path: Path
) -> None:
    """An old-schema journal keeps its publication and never re-reviews."""
    from hephaestus.automation.pipeline.stages.pr_review import pr_review_panel
    from hephaestus.automation.review_panel_journal import (
        encode_pending_publication,
        journal_path,
        load_journal,
    )

    _, ctx, item = _setup(make_ctx, make_work_item, [(0, 0, 0)], state_root=tmp_path)
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.payload["pr_base_sha"] = "b" * 40
    item.payload["pr_diff"] = _DIFF
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    for slot in session.panel.policy.reviewers:
        session = pr_review_panel.record_job_result(
            item,
            ctx,
            session,
            pending={"kind": "participant", "scope": "review", "slot_key": slot.slot_key},
            ok=True,
            value=_review(),
            error=None,
            now_epoch=1_500,
        )
    session = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={"kind": "aggregate", "scope": "review"},
        ok=True,
        value=_review(),
        error=None,
        now_epoch=1_500,
    )
    request = ReconcilePrReviewRequest(
        pr_number=1001,
        findings=FrozenJson.snapshot([]),
        review_diff=_DIFF,
        deadline_s=10_000.0,
        resolved_thread_ids=(),
        feedback=FrozenJson.snapshot({}),
        summary="pending",
    )
    audit = ReviewAudit(
        grade=None, summary="ok", findings=(), raw_feedback="", valid=True, verdict="GO"
    )
    pending = encode_pending_publication(request, audit)
    pr_review_panel.save_pending_publication(item, ctx, session, pending)

    path = journal_path(tmp_path, session.record.round_id)
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["panel"]["schema_version"] = 1
    payload["panel"].pop("session_epoch", None)
    path.write_text(json.dumps(payload), encoding="utf-8")

    replaced = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    record = load_journal(tmp_path, replaced.record.round_id)

    assert record is not None
    assert record.pending_publication == pending

    # The panel wait publishes the recorded request instead of reviewing again.
    item.state = "PANEL_WAIT"
    assert PrReviewStage().step(item, ctx) == Continue(next_state="POST")
    item.state = "POST"
    publication = PrReviewStage().step(item, ctx)

    assert isinstance(publication, JobRequest)
    assert isinstance(publication.job, GitHubJob)
    assert isinstance(publication.job.request, ReconcilePrReviewRequest)
    assert publication.job.request.summary == "pending"
