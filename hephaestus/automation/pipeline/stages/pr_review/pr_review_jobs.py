import contextlib
from pathlib import Path

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.agents.workspace import SourceLane
from hephaestus.automation.artifact_store import StoredReview
from hephaestus.automation.observability import (
    STAGE_PR_REVIEW,
    emit_panel_aggregation_failure,
    emit_panel_deadline_expiry,
    emit_panel_participant_failure,
    emit_panel_round_cancel,
    emit_panel_round_complete,
)
from hephaestus.automation.review_contracts import (
    AggregationRequest,
    ParticipantReviewRequest,
    ReviewCoverageSnapshot,
)
from hephaestus.automation.review_coverage import UNCHANGED, thread_snapshot_digest
from hephaestus.automation.review_panel import ReviewPanelDeadlineError, ReviewPanelError
from hephaestus.git.source_worktree import SourceWorkspaceError
from hephaestus.git.verification import (
    EMPTY_HOST_VERIFICATION_BOOTSTRAP_JSON as EMPTY_HOST_VERIFICATION_BOOTSTRAP_JSON,
    EMPTY_HOST_VERIFICATIONS_JSON as EMPTY_HOST_VERIFICATIONS_JSON,
    HOST_VERIFICATION_WORKSPACE_KEY as HOST_VERIFICATION_WORKSPACE_KEY,
)

from ...diagnostics import redact_diagnostic_text
from ...stage_base import _terminal_pr_outcome
from ...summary import record_review_run
from .pr_review_panel import (
    PANEL_CANCEL_REPORTED_KEY,
    PANEL_COMPLETE_REPORTED_KEY,
    PANEL_PENDING_KEY,
    PANEL_ROUND_ID_KEY,
    PANEL_SCOPE_KEY,
    PANEL_SCOPE_REVIEW,
    PANEL_SCOPE_VALIDATION,
    PanelSession,
    aggregate_audit,
    build_agent_job,
    clear_panel,
    load_session,
    panel_now,
    record_job_result,
    start_or_resume_panel,
)
from .pr_review_threads import (
    _COMMENT_VALIDATION_ONLY,
    _THREAD_READ_RETRIES,
    ADOPT_WORKTREE_WAIT,
    AGENT_PR_REVIEWER,
    CLEANUP_REVIEW_WORKTREE_WAIT,
    ENTER,
    EVAL,
    GIT_JOB_TIMEOUT_S,
    PANEL_WAIT,
    POST,
    REVIEW_CHECKOUT_RETRY_CAP,
    REVIEW_CHECKOUT_WAIT,
    REVIEW_ERROR_RETRY_CAP,
    REVIEW_WAIT,
    VALIDATE_WAIT,
    CompactJob,
    Continue,
    Disposition,
    GitJob,
    ItemKind,
    JobRequest,
    JobResult,
    ReviewAudit,
    StageContext,
    StageOutcome,
    StepResult,
    WorkItem,
    _clear_round_review_state,
    _issue_number,
    _normalize_remediation_threads,
    _ParsedReviewResponse,
    _PrReviewHost,
    _remediation_review_threads,
    _scope_retraction_paths,
    _thread_snapshots,
    _worktree_path,
    agent_provider,
    is_full_commit_sha,
    logger,
    pr_reviewer_claude_timeout,
    reviewer_model,
    stage_model,
    stage_timeout,
)

# Bound the earlier-review digest so a delta scope section stays small even
# when the prior round left many open findings. The panel bounds it again.
_MAX_PRIOR_REVIEW_CHARS = 4_000


def _render_prior_review(stored: StoredReview) -> str:
    """Render earlier open findings as bounded plain text for the delta scope.

    Delta and base_interaction rounds need the prior round's open findings in
    the REVIEW SCOPE section. Body-only findings are not threads, so the
    OPEN THREADS section alone does not carry them.
    """
    lines: list[str] = []
    for finding in (*stored.findings, *stored.body_only):
        body = finding.finding.body.strip()
        first_line = body.splitlines()[0] if body else ""
        severity = finding.finding.severity or "unspecified"
        lines.append(f"- [{severity}] {finding.finding.location.path}: {first_line}")
    return "\n".join(lines)[:_MAX_PRIOR_REVIEW_CHARS]


def empty_diff_outcome(item: WorkItem) -> StageOutcome | None:
    """Fail a review back to implementation when the pull request diff is empty."""
    if str(item.payload.get("pr_diff") or "").strip():
        return None
    _clear_round_review_state(item)
    item.payload["empty_diff_reimplementation"] = True
    logger.warning(
        "pr_review:%d: empty cumulative diff; failing back to implementation",
        _issue_number(item),
    )
    return StageOutcome(Disposition.FAIL_BACK, "empty_pr_diff")


class PrReviewJobs(_PrReviewHost):
    """Own the review checkout, the review job, and the hand-off to implementation."""

    @staticmethod
    def _fail_back_implementation_remediation(item: WorkItem) -> StageOutcome:
        """Route unresolved review work back to implementation."""
        item.payload["implementation_remediation"] = True
        return StageOutcome(Disposition.FAIL_BACK, "implementation_remediation")

    def on_enter(self, item: WorkItem, ctx: StageContext) -> StageOutcome | None:
        """Reset the round state when a new implementation pass starts."""
        for key in (HOST_VERIFICATION_WORKSPACE_KEY,):
            item.payload.pop(key, None)
        if item.pr is not None:
            item.payload.pop("reviewed_pr_head_sha", None)
            item.payload.pop("reviewed_pr_node_id", None)
        cycle = item.attempts.get("implement", 0)
        if item.payload.get("pr_review_cycle") != cycle:
            item.payload["pr_review_cycle"] = cycle
            item.payload["pr_review_round"] = 0
            item.payload.pop("review_error_retries", None)
        return None

    def _enter(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Send unanswered threads to implementation, then check out the PR for review."""
        if item.pr is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
        _clear_round_review_state(item)
        state = ctx.github.gh_pr_state(item.pr)
        if state is not None and (terminal := _terminal_pr_outcome(state, item.pr)):
            return terminal
        if item.payload.get("explicit_pr_review"):
            item.payload["existing_pr"] = True
        else:
            routed = self._route_existing_threads(item, ctx, after_checkout=False)
            if routed is not None:
                return routed
        if item.worktree and not item.payload.get("direct_pr_worktree"):
            # The reviewer gets its own detached checkout. The writer's checkout
            # stays recorded so implementation can resume on it.
            item.payload["writer_worktree"] = item.worktree
            item.payload["reviewer_checkout_needed"] = True
            item.worktree = ""
        if not item.worktree and (
            item.kind is ItemKind.PR
            or item.payload.get("existing_pr")
            or item.payload.get("reviewer_checkout_needed")
        ):
            return self._adopt_direct_pr_worktree(item, ctx)
        return Continue(next_state=REVIEW_WAIT)

    def _route_existing_threads(
        self, item: WorkItem, ctx: StageContext, *, after_checkout: bool
    ) -> StepResult | None:
        """Route the pull request's open threads before a new review.

        An open thread that the implementation agent has not answered goes back
        to implementation. When every open thread is answered, the reviewer
        validates the answers instead of reviewing the whole pull request again.
        Returns None when the review should go on.
        """
        if item.pr is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
        try:
            stored_review = ctx.reviews.read_open(item.pr)
            live_threads = _remediation_review_threads(
                list(stored_review.unresolved_threads), list(stored_review.body_only_findings)
            )
        except Exception as error:
            retries = item.payload.get(_THREAD_READ_RETRIES, 0) + 1
            item.payload[_THREAD_READ_RETRIES] = retries
            logger.warning(
                "pr_review:%s: could not read the review threads (%s); attempt %d",
                item.issue,
                type(error).__name__,
                retries,
            )
            outcome = StageOutcome(
                Disposition.FINISH_FAIL if retries > REVIEW_ERROR_RETRY_CAP else Disposition.RETRY,
                "review_threads_unavailable",
            )
            return self._cleanup_review_worktree_then(item, outcome)
        item.payload.pop(_THREAD_READ_RETRIES, None)
        if not live_threads:
            item.payload.pop(_COMMENT_VALIDATION_ONLY, None)
            return None
        if item.payload.get("explicit_pr_review"):
            return None
        remediation = _normalize_remediation_threads(live_threads)
        retraction = _scope_retraction_paths(remediation)
        if retraction and not after_checkout:
            # A scope retraction needs the base of the review checkout.
            return None
        item.payload["existing_pr"] = True
        if all(
            snapshot["implementation_reply_submitted"]
            for snapshot in _thread_snapshots(live_threads)
        ):
            item.payload[_COMMENT_VALIDATION_ONLY] = True
            return None
        item.payload.pop(_COMMENT_VALIDATION_ONLY, None)
        item.payload["unresolved_threads"] = [dict(thread) for thread in live_threads]
        item.payload["remediation_threads"] = remediation
        item.payload["remediation_thread_snapshots"] = [dict(thread) for thread in live_threads]
        item.payload["unresolved_threads_before_address"] = len(remediation)
        if not after_checkout:
            state = ctx.github.gh_pr_state(item.pr)
            head = str(state.get("headRefOid") or "") if isinstance(state, dict) else ""
            if head:
                item.payload["reviewed_pr_head_sha"] = head
        return self._handoff_implementation(item, ctx)

    def _adopt_direct_pr_worktree(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Create an isolated checkout of the pull request for the review."""
        if item.pr is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
        branch = ctx.github.get_pr_head_branch(item.pr) or item.branch
        if not branch:
            logger.error("pr_review:%s: no head branch for direct PR #%d", item.issue, item.pr)
            return StageOutcome(Disposition.FINISH_FAIL, "direct_pr_no_head_branch")
        item.branch = branch
        item.payload["existing_pr"] = True
        generation = item.payload.get("direct_pr_worktree_generation", 0)
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            generation = 0
        logger.info(
            "pr_review:%d: adopting direct PR #%d (branch %r) for review",
            _issue_number(item),
            item.pr,
            branch,
        )
        kwargs: dict[str, object] = {
            "issue_number": _issue_number(item),
            "branch_name": branch,
            "refresh_base": False,
            "isolated": True,
            "source_lane": "review",
            "sync_to_remote": False,
            "pr_number": item.pr,
            "repo_root": str(ctx.paths.repo_root),
        }
        if generation:
            kwargs["isolated_generation"] = generation
        job = GitJob(
            repo=item.repo,
            op="create_worktree",
            timeout_s=stage_timeout(ctx, "network", GIT_JOB_TIMEOUT_S),
            expected_repository=f"{ctx.org}/{item.repo}",
            kwargs=kwargs,
            descr="direct_pr_review_worktree",
        )
        item.payload["direct_pr_worktree_pending"] = True
        return JobRequest(job, on_done_state=ADOPT_WORKTREE_WAIT)

    def _adopt_worktree_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Continue to the review once the detached checkout exists."""
        del ctx
        if item.payload.pop("direct_pr_worktree_error", None):
            self._restore_writer_worktree(item)
            return StageOutcome(Disposition.FINISH_FAIL, "direct_pr_worktree_failed")
        if not item.worktree:
            self._restore_writer_worktree(item)
            return StageOutcome(Disposition.FINISH_FAIL, "direct_pr_worktree_unfinished")
        if item.payload.get("direct_pr_worktree_dirty"):
            self._restore_writer_worktree(item)
            return StageOutcome(Disposition.FINISH_FAIL, "direct_pr_worktree_dirty")
        return Continue(next_state=REVIEW_WAIT)

    def _review_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Read the pull request as it is now and sync the checkout to it."""
        _clear_round_review_state(item)
        if item.pr is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
        review_context = ctx.github.pr_review_context(item.pr)
        if review_context is None:
            return StageOutcome(Disposition.FINISH_FAIL, "pr_review_context_unavailable")
        expected_head = str(review_context.get("pr_head_sha") or "")
        expected_base = str(review_context.get("pr_base_sha") or "")
        if not expected_head:
            return StageOutcome(Disposition.FINISH_FAIL, "pr_review_head_unavailable")
        base_branch = str(review_context.get("pr_base_branch") or "main")
        item.payload.update(review_context)
        item.payload["review_checkout_expected_head"] = expected_head
        item.payload["review_worktree_expected_head"] = expected_head
        item.payload["review_checkout_pending"] = True
        job = GitJob(
            repo=item.repo,
            op="verify_pr_review_checkout",
            timeout_s=stage_timeout(ctx, "diff_collect", GIT_JOB_TIMEOUT_S),
            expected_repository=f"{ctx.org}/{item.repo}",
            kwargs={
                "worktree_path": str(_worktree_path(item, ctx)),
                "branch": item.branch,
                "expected_head_sha": expected_head,
                "expected_base_sha": expected_base,
                "base_branch": base_branch,
                "pr_number": item.pr,
            },
            descr="verify_pr_review_checkout",
        )
        return JobRequest(job, on_done_state=REVIEW_CHECKOUT_WAIT)

    def _review_checkout_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Start the review once the checkout holds the pull request."""
        expected_head = str(item.payload.pop("review_checkout_expected_head", "") or "")
        error = str(item.payload.pop("review_checkout_error", "") or "")
        ready = bool(item.payload.pop("review_checkout_ready", False))
        if error or not ready:
            retries = item.payload.get("review_checkout_retries", 0) + 1
            item.payload["review_checkout_retries"] = retries
            logger.warning(
                "pr_review:%s: review checkout not ready (%s); attempt %d",
                item.issue,
                error or "the pull request moved",
                retries,
            )
            if retries <= REVIEW_CHECKOUT_RETRY_CAP:
                return Continue(next_state=REVIEW_WAIT)
            item.payload.pop("review_checkout_retries", None)
            return self._cleanup_review_worktree_then(
                item, StageOutcome(Disposition.FINISH_FAIL, "review_checkout_unavailable")
            )
        item.payload.pop("review_checkout_retries", None)
        item.payload["reviewed_pr_head_sha"] = expected_head
        item.payload["reviewed_pr_node_id"] = item.payload.get("pr_node_id")
        self._capture_review_coverage(item, ctx)
        routed = self._route_existing_threads(item, ctx, after_checkout=True)
        if routed is not None:
            return routed
        if item.payload.get(_COMMENT_VALIDATION_ONLY):
            return Continue(next_state=VALIDATE_WAIT)
        if self._classify_review_coverage(item, ctx) == UNCHANGED:
            # The current content is already covered. Reuse the earlier
            # canonical review, run no model calls, and let the gate re-read
            # the live threads and body-only findings.
            logger.info(
                "pr_review:%d: content is covered; reusing the earlier review",
                _issue_number(item),
            )
            return Continue(next_state=EVAL)
        empty_diff = empty_diff_outcome(item)
        if empty_diff:
            return self._cleanup_review_worktree_then(item, empty_diff)
        logger.info(
            "pr_review:%d: starting review panel (round %d, PR #%s)",
            _issue_number(item),
            item.payload.get("pr_review_round", 0),
            item.pr,
        )
        try:
            start_or_resume_panel(item, ctx, scope=PANEL_SCOPE_REVIEW)
        except (ReviewPanelError, RuntimeError, SourceWorkspaceError) as error:
            logger.warning("pr_review:%d: review panel start failed: %s", item.issue, error)
            return self._cleanup_review_worktree_then(
                item, StageOutcome(Disposition.FINISH_FAIL, "review_panel_start_failed")
            )
        return Continue(next_state=PANEL_WAIT)

    @staticmethod
    def _classify_review_coverage(item: WorkItem, ctx: StageContext) -> str:
        """Classify the captured content and store the result on the item."""
        service = getattr(ctx, "review_coverage", None)
        snapshot = item.payload.get("review_coverage_snapshot")
        if service is None or item.pr is None or not isinstance(snapshot, ReviewCoverageSnapshot):
            return "full"
        try:
            # Readability parity with the merge worker: an unreadable review
            # store classifies as full through the exception path below.
            # decide() re-reads the coverage record internally.
            ctx.reviews.read_open(item.pr)
            decision = service.decide(snapshot, canonical_readable=True)
        except Exception as error:
            logger.warning(
                "pr_review:%s: coverage classification failed (%s)",
                item.issue,
                type(error).__name__,
            )
            return "full"
        item.payload["review_coverage_decision"] = decision.decision
        return str(decision.decision)

    @staticmethod
    def _capture_review_coverage(item: WorkItem, ctx: StageContext) -> None:
        """Capture the current review content for the pre-GO coverage gate."""
        service = getattr(ctx, "review_coverage", None)
        if service is None or item.pr is None:
            return
        worktree = item.payload.get("review_worktree") or item.worktree
        base = str(item.payload.get("pr_base_sha") or "")
        head = str(item.payload.get("reviewed_pr_head_sha") or "")
        base_branch = str(item.payload.get("pr_base_branch") or "main")
        if not worktree or not base or not head:
            item.payload.pop("review_coverage_snapshot", None)
            return
        try:
            stored = ctx.reviews.read_open(item.pr)
            threads = [
                *stored.unresolved_threads,
                *stored.body_only_findings,
            ]
            digest = thread_snapshot_digest(threads)
            snapshot = service.capture(
                pr_number=item.pr,
                worktree=Path(str(worktree)),
                base_object_id=base,
                head_object_id=head,
                base_branch=base_branch,
                open_threads_digest=digest,
            )
        except Exception as error:
            logger.warning(
                "pr_review:%s: could not capture coverage content (%s)",
                item.issue,
                type(error).__name__,
            )
            item.payload.pop("review_coverage_snapshot", None)
            return
        item.payload["review_coverage_snapshot"] = snapshot
        prior = _render_prior_review(stored)
        if prior:
            item.payload["review_coverage_prior_review"] = prior
        else:
            item.payload.pop("review_coverage_prior_review", None)

    @staticmethod
    def _cancel_active_panel(item: WorkItem, ctx: StageContext, scope: str) -> None:
        """Cancel the loaded round, then forget its journal and payload markers."""
        session = load_session(item, ctx, scope=scope) if scope else None
        if session is not None:
            with contextlib.suppress(ReviewPanelError):
                session.panel.cancel()
        clear_panel(item, ctx)

    def _panel_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Submit the next panel job, or move on when the round completes."""
        scope = str(item.payload.get(PANEL_SCOPE_KEY) or "")
        if item.payload.get("review_panel_cancelled") or ctx.cancellation.is_set():
            return self._cancel_wait(item, ctx, scope)
        if scope not in {
            PANEL_SCOPE_REVIEW,
            PANEL_SCOPE_VALIDATION,
        }:
            item.payload["review_audit_failure"] = True
            return Continue(next_state=EVAL)
        session = load_session(item, ctx, scope=scope)
        if session is None:
            try:
                session = start_or_resume_panel(item, ctx, scope=scope)
            except (ReviewPanelError, RuntimeError) as error:
                logger.warning("pr_review:%d: panel recovery failed: %s", item.issue, error)
                item.payload["review_audit_failure"] = True
                return Continue(next_state=EVAL)
        phase = session.panel.progress.phase
        if (
            scope == PANEL_SCOPE_REVIEW
            and phase != "complete"
            and session.record.pending_publication is not None
        ):
            # The journal was replaced and kept a recorded publication. Publish
            # it instead of reviewing again; a new panel would discard its own
            # output at _post, which reuses the recorded request.
            logger.warning(
                "pr_review:%d: publishing the recorded pending review without re-running the panel",
                item.issue,
            )
            return Continue(next_state=POST)
        if phase == "complete":
            return self._complete_panel(item, ctx, session, scope)
        if phase in {"failed", "cancelled"}:
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return Continue(next_state=EVAL)
        now = panel_now(item, ctx)
        try:
            job = session.panel.next_job(now_epoch_seconds=now)
        except ReviewPanelDeadlineError:
            self._emit_panel_deadline(ctx, session)
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return Continue(next_state=EVAL)
        if job is None:
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return Continue(next_state=EVAL)
        request = job.request
        pending: dict[str, object] = {
            "kind": "aggregate" if isinstance(request, AggregationRequest) else "participant",
            "round_id": session.panel.round_id,
            "scope": scope,
        }
        if isinstance(request, ParticipantReviewRequest):
            pending["slot_key"] = request.slot.slot_key
        try:
            agent_job = build_agent_job(item, ctx, session, job)
        except (RuntimeError, SourceWorkspaceError) as error:
            logger.warning("pr_review:%d: panel source binding failed: %s", item.issue, error)
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return Continue(next_state=EVAL)
        item.payload[PANEL_PENDING_KEY] = pending
        return JobRequest(agent_job, on_done_state=PANEL_WAIT)

    @staticmethod
    def _emit_panel_deadline(ctx: StageContext, session: PanelSession) -> None:
        """Record one deadline expiry and its matching failure class."""
        emit_panel_deadline_expiry(ctx, stage=STAGE_PR_REVIEW)
        if session.panel.progress.phase == "reviewing":
            slot_key = session.panel.progress.next_slot_key
            if slot_key is not None:
                emit_panel_participant_failure(
                    ctx,
                    stage=STAGE_PR_REVIEW,
                    slot=slot_key,
                    failure_class="deadline_exceeded",
                )
        else:
            emit_panel_aggregation_failure(
                ctx,
                stage=STAGE_PR_REVIEW,
                failure_class="deadline_exceeded",
            )

    def _cancel_wait(self, item: WorkItem, ctx: StageContext, scope: str) -> StageOutcome:
        """Cancel the round, and count the cancellation once per round."""
        round_id = str(item.payload.get(PANEL_ROUND_ID_KEY) or "")
        self._cancel_active_panel(item, ctx, scope)
        if round_id and item.payload.get(PANEL_CANCEL_REPORTED_KEY) != round_id:
            item.payload[PANEL_CANCEL_REPORTED_KEY] = round_id
            emit_panel_round_cancel(ctx, stage=STAGE_PR_REVIEW)
        return StageOutcome(Disposition.RETRY, "review_panel_cancelled")

    def _complete_panel(
        self,
        item: WorkItem,
        ctx: StageContext,
        session: PanelSession,
        scope: str,
    ) -> StepResult:
        """Move a completed panel to publication or validation."""
        review = session.panel.completed_round
        if review is None:
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return Continue(next_state=EVAL)
        round_id = session.panel.round_id
        if round_id and item.payload.get(PANEL_COMPLETE_REPORTED_KEY) != round_id:
            item.payload[PANEL_COMPLETE_REPORTED_KEY] = round_id
            emit_panel_round_complete(ctx, stage=STAGE_PR_REVIEW)
        item.payload.pop(PANEL_PENDING_KEY, None)
        if scope == PANEL_SCOPE_VALIDATION:
            item.payload["validation_result"] = review.body
            return Continue(next_state=POST)
        audit = aggregate_audit(session)
        if audit is None or not audit.valid:
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return Continue(next_state=EVAL)
        item.payload["review_audit"] = audit
        item.payload["review_feedback"] = audit.raw_feedback
        item.payload["review_threads"] = [dict(comment) for comment in audit.findings]
        item.payload["review_panel_aggregate_ready"] = True
        return Continue(next_state=POST)

    def _compact_reviewer_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Compact the reviewer before the next retry continues its session."""
        if not item.worktree:
            return Continue(next_state=REVIEW_WAIT)
        job = CompactJob(
            repo=item.repo,
            issue=_issue_number(item),
            agent=agent_provider(ctx, "implementation-reviewer"),
            session_agent=AGENT_PR_REVIEWER,
            model=stage_model(ctx, "implementation-reviewer", reviewer_model),
            cwd=_worktree_path(item, ctx),
            timeout_s=stage_timeout(ctx, "reviewer", pr_reviewer_claude_timeout()),
            session_id=item.session_ids.get(AGENT_PR_REVIEWER),
            sandbox="read-only",
            execution_request=ExecutionRequest(
                AgentRole.PR_REVIEWER,
                AgentOperation.COMPACT,
                SessionLifecycle.RESUME_REQUIRED,
            ),
            session_binding=item.session_bindings.get(AGENT_PR_REVIEWER),
        )
        return JobRequest(job, on_done_state=REVIEW_WAIT)

    @staticmethod
    def _restore_writer_worktree(item: WorkItem) -> None:
        """Give the item back the writer checkout that the review set aside."""
        writer_worktree = item.payload.pop("writer_worktree", None)
        if isinstance(writer_worktree, str) and writer_worktree:
            item.worktree = writer_worktree
            item.payload["implementation_writer_restored"] = True
        elif item.payload.get("review_worktree") == item.worktree:
            item.worktree = ""

    def _cleanup_review_worktree_then(
        self,
        item: WorkItem,
        outcome: StageOutcome,
    ) -> StepResult:
        """Remove the detached review checkout, then finish with *outcome*."""
        review_worktree = item.payload.get("review_worktree")
        if not isinstance(review_worktree, str) or not review_worktree:
            self._restore_writer_worktree(item)
            return outcome
        item.payload["review_worktree_cleanup_outcome"] = outcome.disposition.value
        item.payload["review_worktree_cleanup_note"] = outcome.note
        item.payload["review_worktree_cleanup_done"] = "pending"
        return Continue(next_state=CLEANUP_REVIEW_WORKTREE_WAIT)

    def _cleanup_review_worktree_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Remove the detached reviewer checkout and continue the saved outcome."""
        review_worktree = item.payload.get("review_worktree")
        if not isinstance(review_worktree, str) or not review_worktree:
            return StageOutcome(Disposition.FINISH_FAIL, "review_worktree_cleanup_invalid")
        cleanup_error = item.payload.pop("review_worktree_cleanup_error", None)
        if cleanup_error:
            item.worktree = review_worktree
            return StageOutcome(
                Disposition.FINISH_FAIL,
                f"review_worktree_cleanup_failed: "
                f"{redact_diagnostic_text(str(cleanup_error))[:500]}",
            )
        cleanup_state = item.payload.get("review_worktree_cleanup_done")
        if cleanup_state == "pending":
            job = GitJob(
                repo=item.repo,
                op="remove_worktree",
                timeout_s=stage_timeout(ctx, "metadata", GIT_JOB_TIMEOUT_S),
                expected_repository=f"{ctx.org}/{item.repo}",
                kwargs={
                    "worktree_path": review_worktree,
                    "repo_root": str(ctx.paths.repo_root),
                    "issue_number": item.issue or item.pr or 0,
                    "expected_head": item.payload.get("review_worktree_expected_head"),
                    "expected_detached": True,
                    "source_lane": SourceLane.REVIEW.value,
                    "force": False,
                },
                descr="remove_read_only_review_worktree",
            )
            return JobRequest(job, on_done_state=CLEANUP_REVIEW_WORKTREE_WAIT)
        if cleanup_state is not True:
            return StageOutcome(Disposition.FINISH_FAIL, "review_worktree_cleanup_state_invalid")
        outcome_value = item.payload.pop("review_worktree_cleanup_outcome", None)
        note = str(item.payload.pop("review_worktree_cleanup_note", "") or "")
        try:
            disposition = Disposition(str(outcome_value))
        except ValueError:
            return StageOutcome(Disposition.FINISH_FAIL, "review_worktree_cleanup_outcome_invalid")
        if disposition is Disposition.RETRY:
            item.worktree = ""
            if item.payload.get("writer_worktree"):
                item.payload["reviewer_checkout_needed"] = True
            item.state = ENTER
        else:
            self._restore_writer_worktree(item)
        item.payload.pop("review_worktree", None)
        for key in ("direct_pr_worktree", "direct_pr_worktree_dirty"):
            item.payload.pop(key, None)
        item.payload.pop("review_worktree_cleanup_done", None)
        item.payload.pop("review_worktree_expected_head", None)
        return StageOutcome(disposition, note)

    def on_job_done(self, item: WorkItem, result: JobResult, ctx: StageContext) -> None:
        """Store one completed job result for the state that submitted it."""
        if self._consume_review_worktree_cleanup_result(item, result):
            return
        pending = item.payload.pop(PANEL_PENDING_KEY, None)
        if isinstance(pending, dict):
            self._on_panel_job_done(item, result, ctx, pending)
            return
        if item.state == POST:
            self._on_reconciliation_done(item, result, ctx)
            return
        if self._consume_direct_worktree_result(item, result):
            return
        if self._consume_review_checkout_result(item, result):
            return
        review_job_pending = bool(item.payload.pop("review_job_pending", None))
        if not result.ok:
            logger.warning("pr_review:%s: job failed: %s", item.issue, result.error)
            if review_job_pending or item.state == REVIEW_WAIT:
                item.payload["review_failed"] = True
            return
        if review_job_pending and result.value is not None:
            valid = self._store_review_result(item, result.value)
            if valid and item.payload.get("explicit_pr_review"):
                reviewed_head = item.payload.get("reviewed_pr_head_sha")
                if isinstance(reviewed_head, str) and is_full_commit_sha(reviewed_head):
                    record_review_run(item, reason="explicit-review", head_sha=reviewed_head)
        elif item.state == VALIDATE_WAIT and result.value is not None:
            item.payload["validation_result"] = result.value

    def _on_panel_job_done(
        self,
        item: WorkItem,
        result: JobResult,
        ctx: StageContext,
        pending: dict[str, object],
    ) -> None:
        """Record one panel job result in the durable controller state."""
        scope = str(pending.get("scope") or "")
        session = load_session(item, ctx, scope=scope)
        if session is None:
            logger.warning("pr_review:%s: panel result has no recorded round", item.issue)
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return
        if not result.ok:
            logger.warning("pr_review:%s: panel job failed: %s", item.issue, result.error)
        record_job_result(
            item,
            ctx,
            session,
            pending=pending,
            ok=result.ok,
            value=result.value,
            error=result.error,
            now_epoch=panel_now(item, ctx),
        )

    @staticmethod
    def _consume_direct_worktree_result(item: WorkItem, result: JobResult) -> bool:
        """Store a direct-worktree completion when one is pending."""
        if not item.payload.pop("direct_pr_worktree_pending", None):
            return False
        if not result.ok:
            logger.warning("pr_review:%s: direct PR worktree failed: %s", item.issue, result.error)
            item.worktree = ""
            item.payload["direct_pr_worktree_error"] = result.error or "worktree job failed"
            return True
        value = result.value
        if isinstance(value, dict):
            item.worktree = str(value.get("path", ""))
            item.payload["direct_pr_worktree_dirty"] = bool(value.get("dirty"))
            if item.worktree and not item.payload["direct_pr_worktree_dirty"]:
                item.payload["direct_pr_worktree"] = item.worktree
                item.payload["review_worktree"] = item.worktree
        else:
            item.payload["direct_pr_worktree_error"] = "worktree job returned no path"
        return True

    @staticmethod
    def _consume_review_worktree_cleanup_result(item: WorkItem, result: JobResult) -> bool:
        """Store one disposable-review-worktree cleanup result."""
        if item.payload.get("review_worktree_cleanup_done") != "pending":
            return False
        if result.ok:
            item.payload["review_worktree_cleanup_done"] = True
        else:
            item.payload["review_worktree_cleanup_error"] = result.error or "remove worktree failed"
        return True

    @staticmethod
    def _consume_review_checkout_result(item: WorkItem, result: JobResult) -> bool:
        """Store the review checkout result when one is pending."""
        if not item.payload.pop("review_checkout_pending", None):
            return False
        item.payload["review_checkout_ready"] = False
        if not result.ok:
            item.payload["review_checkout_error"] = result.error or "checkout job failed"
            return True
        value = result.value if isinstance(result.value, dict) else {}
        diff = value.get("diff")
        if value.get("ready") and isinstance(diff, str):
            item.payload["pr_diff"] = diff
            base = value.get("base")
            if isinstance(base, str) and is_full_commit_sha(base):
                item.payload["reviewed_pr_base_sha"] = base
            changed = value.get("changed_paths")
            if isinstance(changed, list):
                item.payload["review_changed_paths"] = [
                    path for path in changed if isinstance(path, str)
                ]
            item.payload["review_checkout_ready"] = True
        return True

    @staticmethod
    def _store_review_result(item: WorkItem, value: object) -> bool:
        """Store the review and report whether the host could read it."""
        audit = (
            value.audit
            if isinstance(value, _ParsedReviewResponse)
            else value
            if isinstance(value, ReviewAudit)
            else None
        )
        if audit is None:
            item.payload["review_audit_failure"] = True
            return False
        item.payload["review_audit"] = audit
        item.payload["review_feedback"] = audit.raw_feedback
        item.payload["review_threads"] = [dict(comment) for comment in audit.findings]
        return audit.valid

    def _handoff_implementation(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Mark the pull request no-go and hand its open threads to the implementation agent.

        The implementation agent addresses each thread and returns one decision
        with a reply. The host applies the replies and resolves the threads. The
        review stage never writes source.
        """
        if item.pr is None:
            return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
        no_go_outcome = self._write_no_go(item, ctx)
        if isinstance(no_go_outcome, StageOutcome):
            return self._cleanup_review_worktree_then(item, no_go_outcome)
        return self._cleanup_review_worktree_then(
            item,
            self._fail_back_implementation_remediation(item),
        )
