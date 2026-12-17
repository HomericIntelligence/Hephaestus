import contextlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from hephaestus.automation.observability import (
    STAGE_PR_REVIEW,
    emit_panel_publication,
    emit_panel_round_cancel,
)
from hephaestus.automation.pipeline_github_reviews import (
    ReviewBodyOverflowError,
    render_review_body,
)
from hephaestus.automation.review_audit import parse_review_audit
from hephaestus.automation.review_contracts import ReviewCoverageSnapshot
from hephaestus.automation.review_panel import ReviewPanelError
from hephaestus.automation.review_panel_journal import (
    ReviewPanelJournalError,
    decode_pending_publication,
    encode_pending_publication,
)
from hephaestus.git.verification import (
    EMPTY_HOST_VERIFICATIONS_JSON as EMPTY_HOST_VERIFICATIONS_JSON,
)

from ...github_jobs import FrozenJson, GitHubJob, PrReviewReconciled, ReconcilePrReviewRequest
from ...stage_base import (
    records_retry_exceeded_cap,
    stage_network_deadline,
)
from ..durable_request import PENDING_GITHUB_REQUEST, pending_request
from .pr_review_panel import (
    PANEL_CANCEL_REPORTED_KEY,
    PANEL_ROUND_ID_KEY,
    PANEL_SCOPE_KEY,
    PANEL_SCOPE_VALIDATION,
    clear_panel,
    load_session,
    save_pending_publication,
    start_or_resume_panel,
)
from .pr_review_threads import (
    _COMMENT_VALIDATION_ONLY,
    EVAL,
    PANEL_WAIT,
    POST,
    POST_APPLY,
    REVIEW_ERROR_RETRY_CAP,
    REVIEW_WAIT,
    Continue,
    Disposition,
    JobRequest,
    JobResult,
    ReviewAudit,
    StageContext,
    StageOutcome,
    StepResult,
    WorkItem,
    _issue_number,
    _normalize_remediation_threads,
    _PrReviewHost,
    _remediation_review_threads,
    _thread_snapshots,
    _validation_decisions,
    _validation_findings,
    logger,
)

_PR_REVIEW_RECEIPT = "_pr_review_reconciliation_receipt"
_PR_REVIEW_RECEIPT_ERROR = "_pr_review_reconciliation_error"


def _review_summary_line(audit: ReviewAudit) -> str:
    """Return the informational verdict, grade and summary for the review body."""
    parts = [f"Verdict: {audit.verdict}"] if audit.verdict else []
    if audit.grade:
        parts.append(f"Grade: {audit.grade}")
    head = " · ".join(parts)
    text = f"{head} — {audit.summary}" if head else audit.summary
    return f"**Automated review.** {text} (informational)"


def _pre_publication_guard(item: WorkItem, ctx: StageContext) -> StepResult | None:
    """Stop before publication when there is no PR or the run was cancelled."""
    if item.pr is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no_pr")
    if ctx.cancellation.is_set():
        round_id = str(item.payload.get(PANEL_ROUND_ID_KEY) or "")
        _cancel_panel(item, ctx)
        if round_id and item.payload.get(PANEL_CANCEL_REPORTED_KEY) != round_id:
            item.payload[PANEL_CANCEL_REPORTED_KEY] = round_id
            emit_panel_round_cancel(ctx, stage=STAGE_PR_REVIEW)
        return StageOutcome(Disposition.RETRY, "review_panel_cancelled")
    return None


def _cancel_panel(item: WorkItem, ctx: StageContext) -> None:
    """Cancel the active panel and clear its round before stopping."""
    scope = str(item.payload.get(PANEL_SCOPE_KEY) or "")
    session = load_session(item, ctx, scope=scope) if scope else None
    if session is not None:
        with contextlib.suppress(ReviewPanelError):
            session.panel.cancel()
    clear_panel(item, ctx)


class PrReviewPost(_PrReviewHost):
    """Validate answered threads, post the review, and read GitHub back."""

    def _validate_wait(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Run the remediation panel against the same fresh thread snapshot."""
        issue = _issue_number(item)
        guard = _pre_publication_guard(item, ctx)
        if guard is not None:
            return guard
        pr_number = cast(int, item.pr)
        try:
            stored_review = ctx.reviews.read_open(pr_number)
            live_threads = [
                *stored_review.unresolved_threads,
                *stored_review.body_only_findings,
            ]
            pr_context = ctx.github.pr_review_context(pr_number)
        except Exception as error:
            logger.warning(
                "pr_review:%s: could not read the threads to validate (%s)",
                item.issue,
                type(error).__name__,
            )
            item.payload["review_audit_failure"] = True
            return Continue(next_state=EVAL)
        if not live_threads or pr_context is None:
            return Continue(next_state=POST)
        item.payload["prior_comments_json"] = json.dumps(
            _thread_snapshots(live_threads), ensure_ascii=False, sort_keys=True
        )
        logger.info("pr_review:%d: starting validation panel", issue)
        try:
            start_or_resume_panel(item, ctx, scope=PANEL_SCOPE_VALIDATION)
        except (ReviewPanelError, RuntimeError) as error:
            logger.warning("pr_review:%d: validation panel start failed: %s", issue, error)
            item.payload["review_audit_failure"] = True
            return Continue(next_state=EVAL)
        return Continue(next_state=PANEL_WAIT)

    def _post(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Post the review's comments and apply the reviewer's decisions on the open threads."""
        guard = _pre_publication_guard(item, ctx)
        if guard is not None:
            return guard
        pr_number = cast(int, item.pr)
        panel_scope = str(item.payload.get(PANEL_SCOPE_KEY) or "")
        panel_session = load_session(item, ctx, scope=panel_scope) if panel_scope else None
        if panel_session is not None and panel_session.record.pending_publication is not None:
            try:
                reused, _ = decode_pending_publication(
                    panel_session.record.pending_publication,
                    base_deadline_s=stage_network_deadline(ctx),
                )
            except (ReviewPanelJournalError, TypeError, ValueError):
                reused = None
            if reused is not None:
                item.payload[PENDING_GITHUB_REQUEST] = reused
                return JobRequest(
                    GitHubJob(
                        repo=item.repo,
                        repo_root=Path(str(ctx.paths.repo_root)).resolve(),
                        request=reused,
                        descr="reconcile_pr_review",
                    ),
                    on_done_state=POST_APPLY,
                )
        validation_only = bool(item.payload.get(_COMMENT_VALIDATION_ONLY))
        audit = item.payload.get("review_audit")
        if not validation_only and (
            item.payload.pop("review_failed", None)
            or not isinstance(audit, ReviewAudit)
            or not audit.valid
        ):
            item.payload["review_audit_failure"] = True
            return Continue(next_state=EVAL)
        validation_result = item.payload.get("validation_result")
        if validation_only:
            findings = _validation_findings(validation_result)
            validation_audit = parse_review_audit(validation_result) if validation_result else None
            body = validation_audit.body if validation_audit is not None else ""
            summary = body
        else:
            findings = (
                []
                if not isinstance(audit, ReviewAudit)
                else [dict(finding) for finding in audit.findings]
            )
            summary = _review_summary_line(audit) if isinstance(audit, ReviewAudit) else ""
            if isinstance(audit, ReviewAudit) and audit.body.strip():
                summary = f"{summary}\n\n{audit.body.strip()}"
        if not validation_only or summary:
            try:
                render_review_body(summary, findings)
            except ReviewBodyOverflowError:
                logger.warning(
                    "pr_review:%d: the aggregate exceeds the bounded review body; "
                    "publishing nothing",
                    _issue_number(item),
                )
                item.payload["review_audit_failure"] = True
                return Continue(next_state=EVAL)
        resolved_ids, feedback = _validation_decisions(validation_result)
        pending = pending_request(item)
        deadline_s = (
            pending.deadline_s
            if isinstance(pending, ReconcilePrReviewRequest)
            else stage_network_deadline(ctx)
        )
        live_diff = ctx.github.pr_diff(pr_number)
        review_diff = live_diff if isinstance(live_diff, str) and live_diff.strip() else ""
        if not review_diff:
            review_diff = str(item.payload.get("pr_diff") or "")
        request = ReconcilePrReviewRequest(
            issue_number=item.issue,
            pr_number=pr_number,
            findings=FrozenJson.snapshot(findings),
            review_diff=review_diff,
            deadline_s=deadline_s,
            resolved_thread_ids=resolved_ids,
            feedback=FrozenJson.snapshot(feedback),
            summary=summary,
        )
        audit_for_pending = (
            parse_review_audit(validation_result)
            if validation_only and validation_result
            else audit
            if isinstance(audit, ReviewAudit)
            else None
        )
        if panel_session is not None and audit_for_pending is not None:
            save_pending_publication(
                item,
                ctx,
                panel_session,
                encode_pending_publication(request, audit_for_pending),
            )
        item.payload[PENDING_GITHUB_REQUEST] = request
        return JobRequest(
            GitHubJob(
                repo=item.repo,
                repo_root=Path(str(ctx.paths.repo_root)).resolve(),
                request=request,
                descr="reconcile_pr_review",
            ),
            on_done_state=POST_APPLY,
        )

    @staticmethod
    def _advance_review_coverage(
        item: WorkItem,
        ctx: StageContext,
        receipt: PrReviewReconciled,
        unresolved: list[dict[str, object]],
        body_only: object,
    ) -> None:
        """Advance coverage only after a readable canonical review exists.

        The canonical review was published and read back before this method
        runs. A validation-only round does not review content and must not
        advance coverage.
        """
        service = getattr(ctx, "review_coverage", None)
        snapshot = item.payload.get("review_coverage_snapshot")
        if service is None or item.pr is None:
            return
        if item.payload.get(_COMMENT_VALIDATION_ONLY):
            return
        if not isinstance(snapshot, ReviewCoverageSnapshot):
            return
        body_findings = body_only if isinstance(body_only, list) else []
        open_ids = [
            str(value)
            for finding in (*unresolved, *body_findings)
            if isinstance(finding, dict)
            for key in ("finding_id", "thread_id", "id")
            if isinstance((value := finding.get(key)), str) and value
        ]
        previous_decision = str(item.payload.get("review_coverage_decision") or "full")
        # Record the actual coverage decision; the journal field is descriptive.
        decision = (
            previous_decision
            if previous_decision in {"unchanged", "delta", "base_interaction"}
            else "full"
        )
        round_id = str(item.payload.get("review_panel_round_id") or snapshot.source.snapshot_id)
        now_iso = datetime.fromtimestamp(ctx.now(), tz=UTC).isoformat()
        try:
            service.advance(
                snapshot,
                decision=decision,
                reason="the canonical review covers the current content",
                canonical_publication_id=receipt.publication_id or f"pr-{item.pr}",
                canonical_round_id=round_id,
                canonical_source_digest=snapshot.source.content_digest,
                open_finding_ids=open_ids,
                now_iso=now_iso,
            )
        except Exception as error:
            logger.warning(
                "pr_review:%s: could not advance coverage (%s)",
                item.issue,
                type(error).__name__,
            )
            item.payload["review_coverage_advance_failed"] = True

    @staticmethod
    def _on_reconciliation_done(item: WorkItem, result: JobResult, ctx: StageContext) -> None:
        """Store the reconciliation receipt, or count the failure."""
        if not result.ok:
            exceeded = records_retry_exceeded_cap(
                item.payload, "pr_review_reconciliation_retries", REVIEW_ERROR_RETRY_CAP
            )
            logger.warning("pr_review:%s: posting the review failed: %s", item.issue, result.error)
            item.payload[_PR_REVIEW_RECEIPT_ERROR] = "failed" if exceeded else "retry"
            if exceeded:
                emit_panel_publication(ctx, stage=STAGE_PR_REVIEW, result="failed")
            return
        if isinstance(result.value, PrReviewReconciled):
            item.payload[_PR_REVIEW_RECEIPT] = result.value
            emit_panel_publication(ctx, stage=STAGE_PR_REVIEW, result="ok")
        else:
            exceeded = records_retry_exceeded_cap(
                item.payload, "pr_review_reconciliation_retries", REVIEW_ERROR_RETRY_CAP
            )
            logger.warning("pr_review:%s: reconciliation returned no receipt", item.issue)
            item.payload[_PR_REVIEW_RECEIPT_ERROR] = "failed" if exceeded else "retry"
            if exceeded:
                emit_panel_publication(ctx, stage=STAGE_PR_REVIEW, result="failed")

    def _post_apply(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Route on what GitHub lists after the review was posted."""
        error = item.payload.pop(_PR_REVIEW_RECEIPT_ERROR, None)
        item.payload.pop(PENDING_GITHUB_REQUEST, None)
        if error == "retry":
            item.state = POST
            return StageOutcome(Disposition.RETRY, "pr_review_reconciliation_retry")
        clear_panel(item, ctx)
        receipt = item.payload.pop(_PR_REVIEW_RECEIPT, None)
        if error or not isinstance(receipt, PrReviewReconciled):
            item.payload["review_audit_failure"] = True
            return Continue(next_state=EVAL)
        item.payload.pop("pr_review_reconciliation_retries", None)
        threads = receipt.unresolved_threads.thaw()
        unresolved = (
            [dict(thread) for thread in threads if isinstance(thread, dict)]
            if isinstance(threads, list)
            else []
        )
        body_only = receipt.body_only_findings.thaw()
        item.payload["unresolved_threads"] = unresolved
        item.payload["review_body_only_findings"] = body_only if isinstance(body_only, list) else []
        self._advance_review_coverage(item, ctx, receipt, unresolved, body_only)
        if item.payload.pop(_COMMENT_VALIDATION_ONLY, None):
            # Validating answers settles threads. It does not approve the pull request.
            item.payload.pop("review_audit", None)
            if unresolved or body_only:
                remediation = _normalize_remediation_threads(
                    _remediation_review_threads(unresolved, body_only)
                )
                item.payload["remediation_threads"] = remediation
                item.payload["remediation_thread_snapshots"] = [dict(t) for t in unresolved]
                item.payload["unresolved_threads_before_address"] = len(remediation)
                return self._handoff_implementation(item, ctx)
            return Continue(next_state=REVIEW_WAIT)
        if unresolved:
            remediation = _normalize_remediation_threads(
                _remediation_review_threads(unresolved, body_only)
            )
            item.payload["remediation_threads"] = remediation
            item.payload["remediation_thread_snapshots"] = [dict(t) for t in unresolved]
            item.payload["unresolved_threads_before_address"] = len(remediation)
        return Continue(next_state=EVAL)
