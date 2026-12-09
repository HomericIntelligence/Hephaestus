"""Queue-owned PR review and implementation-state admission."""

from collections.abc import Callable
from typing import cast

from hephaestus.automation.issue_waves import is_full_commit_sha
from hephaestus.automation.pipeline.stage_executor import (
    StageExecutor,
    StagePlacement,
    StageProtocolError,
    digest_for_body,
    resolve_stage_setup,
)
from hephaestus.automation.prompts.pr_review import build_bounded_pr_review_analysis_prompt
from hephaestus.automation.review_audit import parse_review_audit
from hephaestus.git.verification import (
    EMPTY_HOST_VERIFICATION_BOOTSTRAP_JSON,
    EMPTY_HOST_VERIFICATIONS_JSON,
)

from ...stage_base import (
    Continue,
    Disposition,
    Stage,
    StageContext,
    StageOutcome,
    StepResult,
    WorkItem,
    agent_provider,
    stage_timeout,
)
from .pr_review_gate import PrReviewGate
from .pr_review_jobs import PrReviewJobs
from .pr_review_post import PrReviewPost
from .pr_review_threads import (
    _STEP_HANDLER_NAMES,
    ADOPT_WORKTREE_WAIT,
    ENTER,
    POST,
    REVIEW_CHECKOUT_WAIT,
    REVIEW_WAIT,
    _review_context_kind,
    logger,
    pr_reviewer_claude_timeout,
)


def _worker_review_route(
    item: WorkItem, ctx: StageContext, executor: StageExecutor, placement: StagePlacement
) -> StepResult:
    """Run one worker-owned PR review command; control publishes the result.

    The worker runs a detached, read-only review of the reviewed head. The
    control node never posts, labels, or merge-admits anything from the
    worker: only the control publishes the review and applies the labels.
    """
    if item.issue is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
    if item.pr is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
    issue = item.issue
    context = ctx.github.pr_review_context(item.pr)
    if context is None:
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_context_unavailable")
    expected_head = str(item.payload.get("reviewed_pr_head_sha") or "")
    if not is_full_commit_sha(expected_head):
        context_head = str(context.get("pr_head_sha") or "")
        if is_full_commit_sha(context_head):
            expected_head = context_head
    if not is_full_commit_sha(expected_head):
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_head_unavailable")
    # The PR base is verified through the GitHub record, never the placement:
    # the placement's admitted base is a different fact.
    expected_base = str(context.get("pr_base_sha") or "")
    if not is_full_commit_sha(expected_base):
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_base_unavailable")
    item.payload["reviewed_pr_base_sha"] = expected_base
    try:
        budget = stage_timeout(ctx, "reviewer", pr_reviewer_claude_timeout)
    except ValueError as exc:
        return StageOutcome(Disposition.FINISH_FAIL, str(exc))
    reviewer_agent = agent_provider(ctx, "reviewer")
    prompt = build_bounded_pr_review_analysis_prompt(
        pr_number=item.pr,
        issue_number=item.issue,
        pr_diff=str(item.payload.get("pr_diff") or ""),
        issue_body=str(item.payload.get("issue_body") or ""),
        pr_description=str(item.payload.get("pr_description") or ""),
        advise_findings=str(item.payload.get("advise_findings") or ""),
        host_verifications_json=EMPTY_HOST_VERIFICATIONS_JSON,
        host_verification_bootstrap_json=EMPTY_HOST_VERIFICATION_BOOTSTRAP_JSON,
        include_nitpicks=ctx.config.nitpick,
        review_context_kind=_review_context_kind(item),
        reviewer_provider=reviewer_agent,
    )
    prompt_body = prompt.encode("utf-8")
    repository = f"{ctx.org}/{item.repo}"
    try:
        reference = executor.publish_prompt(prompt_body)
        command = executor.build_command(
            command_id=f"pr-review-{item.pr}-{expected_head[:16]}",
            idempotency_key=f"pr-review-{item.pr}-{expected_head[:16]}",
            stage="pr_review",
            repository=repository,
            issue=issue,
            placement=placement,
            prompt_reference=reference,
            prompt_sha256=digest_for_body(prompt_body),
            plan_sha256=None,
            branch=item.branch or None,
            budgets={
                "deadlineSeconds": budget,
                "testTimeoutSeconds": budget,
                "maxTurns": 1,
            },
            base_revision=expected_head,
        )
        outcome = executor.execute(
            command,
            deadline_s=executor.monotonic() + budget,
            shutdown=ctx.cancellation,
            expected_head=expected_head,
        )
    except StageProtocolError as exc:
        return StageOutcome(Disposition.FINISH_FAIL, str(exc))
    if outcome.body is None or not outcome.body:
        return StageOutcome(Disposition.FINISH_FAIL, "stage_review_body_missing")
    audit = parse_review_audit(outcome.body.decode("utf-8"))
    item.payload["review_audit"] = audit
    item.payload["review_feedback"] = audit.raw_feedback
    item.payload["review_threads"] = [dict(finding) for finding in audit.findings]
    return Continue(next_state=POST)


class PrReviewStage(PrReviewJobs, PrReviewPost, PrReviewGate, Stage):
    """Public stage façade over the review jobs and the approval gate."""

    def step(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Execute the next PR-review action for the item's current state."""
        if item.state in {
            ENTER,
            ADOPT_WORKTREE_WAIT,
            REVIEW_WAIT,
            REVIEW_CHECKOUT_WAIT,
        }:
            try:
                setup = resolve_stage_setup(item, ctx)
            except StageProtocolError as exc:
                return StageOutcome(Disposition.FINISH_FAIL, str(exc))
            if setup is not None:
                return _worker_review_route(item, ctx, setup.executor, setup.placement)
        if item.issue is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
        if item.pr is None:
            # Nothing to review: fail back to implementation, whose PR_CREATE
            # step creates the pull request.
            logger.warning("pr_review:%d: no PR on item; failing back", item.issue)
            return self._fail_back_agent_error(item)
        handler_name = _STEP_HANDLER_NAMES.get(item.state)
        if handler_name is None:
            # A durable item can hold a state that no longer exists. Review it afresh.
            logger.warning(
                "pr_review:%d: unknown state %r; reviewing afresh", item.issue, item.state
            )
            return Continue(next_state=ENTER)
        handler = cast(Callable[[WorkItem, StageContext], StepResult], getattr(self, handler_name))
        return handler(item, ctx)
