"""Queue-owned PR review and implementation-state admission."""

from collections.abc import Callable, Mapping
from typing import Any, cast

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
from .pr_review_jobs import PrReviewJobs, empty_diff_outcome
from .pr_review_post import PrReviewPost
from .pr_review_threads import (
    _STEP_HANDLER_NAMES,
    ADOPT_WORKTREE_WAIT,
    ENTER,
    EVAL,
    POST,
    POST_APPLY,
    REVIEW_CHECKOUT_WAIT,
    REVIEW_WAIT,
    _clear_round_review_state,
    _review_context_kind,
    logger,
    pr_reviewer_claude_timeout,
)


def _fresh_worker_review_context(item: WorkItem, ctx: StageContext) -> Mapping[str, Any] | None:
    """Read one repository-scoped PR context and its real diff through GitHub."""
    if item.pr is None:
        return None
    reader = getattr(ctx.github, "stage_pr_review_context", None)
    if not callable(reader):
        return None
    try:
        context = reader(f"{ctx.org}/{item.repo}", item.pr)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    return context if isinstance(context, Mapping) else None


def _restart_worker_review(item: WorkItem) -> Continue:
    """Discard stale review evidence and re-read the moved pull request."""
    _clear_round_review_state(item)
    return Continue(next_state=REVIEW_WAIT)


def _review_context_or_outcome(
    item: WorkItem, ctx: StageContext
) -> tuple[str, str, str, str, dict[str, Any]] | StageOutcome:
    """Validate the fresh review context for one worker-owned review command."""
    if item.issue is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
    if item.pr is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
    context = _fresh_worker_review_context(item, ctx)
    if context is None:
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_context_unavailable")
    expected_head = str(context.get("pr_head_sha") or "")
    if not is_full_commit_sha(expected_head):
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_head_unavailable")
    stored_head = str(item.payload.get("reviewed_pr_head_sha") or "")
    if is_full_commit_sha(stored_head) and stored_head != expected_head:
        _clear_round_review_state(item)
    # The PR base and head branch come from the same fresh GitHub snapshot.
    expected_base = str(context.get("pr_base_sha") or "")
    if not is_full_commit_sha(expected_base):
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_base_unavailable")
    head_branch = context.get("pr_head_branch") or context.get("headRefName")
    if not isinstance(head_branch, str) or not head_branch:
        return StageOutcome(Disposition.FINISH_FAIL, "pr_review_head_branch_unavailable")
    pr_diff = context.get("pr_diff")
    if not isinstance(pr_diff, str) or not pr_diff.strip():
        return empty_diff_outcome(item) or StageOutcome(Disposition.FAIL_BACK, "empty_pr_diff")
    return expected_head, expected_base, head_branch, pr_diff, dict(context)


def _worker_review_route(
    item: WorkItem, ctx: StageContext, executor: StageExecutor, placement: StagePlacement
) -> StepResult:
    """Run one worker-owned PR review command; control publishes the result.

    The worker runs a detached, read-only review of the reviewed head. The
    control node never posts, labels, or merge-admits anything from the
    worker: only the control publishes the review and applies the labels.
    """
    if item.issue is None or item.pr is None:
        if item.issue is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
        return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
    context_result = _review_context_or_outcome(item, ctx)
    if isinstance(context_result, StageOutcome):
        return context_result
    expected_head, expected_base, head_branch, pr_diff, context = context_result
    issue = item.issue
    item.payload.update(context)
    item.payload["reviewed_pr_head_sha"] = expected_head
    item.payload["reviewed_pr_base_sha"] = expected_base
    item.payload["pr_diff"] = pr_diff
    item.branch = head_branch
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
    # A new review episode of the same head is a new immutable intent.
    revision = item.attempts.get("pr_review_iter", 0)
    revision = revision if type(revision) is int and revision >= 0 else 0
    command_id = f"pr-review-{item.pr}-{expected_head[:16]}-{revision}"
    try:
        reference = executor.publish_prompt(prompt_body)
        command = executor.build_command(
            command_id=command_id,
            idempotency_key=command_id,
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
    current = _fresh_worker_review_context(item, ctx)
    if (
        current is None
        or current.get("pr_head_sha") != expected_head
        or current.get("pr_base_sha") != expected_base
        or current.get("pr_diff") != pr_diff
    ):
        return _restart_worker_review(item)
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
        worker_states = {
            ENTER,
            ADOPT_WORKTREE_WAIT,
            REVIEW_WAIT,
            REVIEW_CHECKOUT_WAIT,
            POST,
            POST_APPLY,
            EVAL,
        }
        setup = None
        if item.state in worker_states:
            try:
                setup = resolve_stage_setup(item, ctx)
            except StageProtocolError as exc:
                return StageOutcome(Disposition.FINISH_FAIL, str(exc))
            if setup is not None and item.state in {
                ENTER,
                ADOPT_WORKTREE_WAIT,
                REVIEW_WAIT,
                REVIEW_CHECKOUT_WAIT,
            }:
                return _worker_review_route(item, ctx, setup.executor, setup.placement)
            if setup is not None:
                expected_head = str(item.payload.get("reviewed_pr_head_sha") or "")
                expected_base = str(item.payload.get("reviewed_pr_base_sha") or "")
                expected_diff = item.payload.get("pr_diff")
                current = _fresh_worker_review_context(item, ctx)
                if (
                    not is_full_commit_sha(expected_head)
                    or current is None
                    or current.get("pr_head_sha") != expected_head
                    or current.get("pr_base_sha") != expected_base
                    or current.get("pr_diff") != expected_diff
                ):
                    return _restart_worker_review(item)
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
