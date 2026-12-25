"""Planning stage: generate and verify issue plans (issue #1814).

The single planning control flow as a pipeline stage
(docs/architecture.md §5.2 "planning" is the binding
contract). Since ``hephaestus-plan-issues`` was re-pointed at the pipeline
(#1820) this stage — with :class:`~...plan_review.PlanReviewStage` — is the
only issue-planning implementation:

- States: ENTER -> ADVISE_WAIT -> PLAN_WAIT -> VERIFY.
- Budget: ``plan`` = 2 (max plan discovery and verification attempts per issue);
  exhaustion -> finished(fail). Planner execution failures use the separate
  ``planner_agent_error_retries`` counter and permit two retries.
- Owned label: ``state:needs-plan`` (idempotent, on entry) [durable].
- Plan comment: the PIPELINE posts it (doc section 2: "plan comment =
  durable artifact"). VERIFY upserts ``item.payload["plan_text"]`` via
  ``ctx.artifact_journal`` BEFORE the verify/ADVANCE decision
  (journal order: durable write precedes the queue push). The body is
  normalized with an opaque canonical marker by :func:`_normalize_plan_comment`.
  (The legacy content-missing banner and
  "Changes from review" enrichment were dropped with the legacy loop in
  #1820; the pipeline does not apply them.)
- Host advice runs through the typed Mnemosyne job.
- :func:`build_plan_prompt` combines ``prompts/planning.py get_plan_prompt``
  with the advice result.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import cast

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.agents.workspace import WorkspaceBinding
from hephaestus.automation.agent_config import (
    AGENT_PLAN_REVIEWER,
    AGENT_PLANNER,
    adaptive_planner_claude_timeout,
    advise_claude_timeout,
    advise_model,
    plan_reviewer_claude_timeout,
    planner_model,
    reviewer_model,
)
from hephaestus.automation.current_plan import read_current_plan
from hephaestus.automation.issue_waves import (
    WAVE_LEASE_PAYLOAD,
    WAVE_NON_CODE_INTENT_PAYLOAD,
    WAVE_NON_CODE_PAYLOAD,
    IssueWaveError,
    IssueWaveStore,
    WaveLease,
    WaveNonCodeIntent,
    non_code_intent_skip_is_applied,
)
from hephaestus.automation.pipeline.job_failures import agent_failure_diagnostic
from hephaestus.automation.pipeline.stage_executor import (
    StageExecutor,
    StagePlacement,
    StageProtocolError,
    digest_for_body,
    resolve_stage_setup,
)
from hephaestus.automation.pipeline.summary import record_summary_action
from hephaestus.automation.prompts._shared import (
    bounded_prompt_field,
    fence_content,
    is_prompt_size_failure,
)
from hephaestus.automation.prompts.planning import get_plan_prompt
from hephaestus.automation.requirements_recovery import (
    OBSOLETE_EXPLANATION_MARKER,
    RECOVERED_REQUIREMENTS_MARKER,
    RecoveredRequirements,
    RecoveryDisposition,
    RecoveryReview,
    RecoveryVerdict,
    build_recovery_prompt,
    build_recovery_review_prompt,
    has_contaminated_issue_body,
    has_finalized_plan_candidate,
    is_semantic_disposition_candidate,
    parse_recovered_requirements,
    parse_recovery_review,
    recovered_requirements,
    recovered_requirements_json,
    render_obsolete_explanation,
    render_recovered_requirements,
    select_recovery_comment,
)
from hephaestus.automation.review_journal import (
    CommentJournalReadError,
    IssueComment,
    JournalSnapshot,
    PlanDiscoveryResult,
    PlanDiscoveryStatus,
    current_revision_context,
    is_pending_review,
    journal_snapshot,
    render_current_plan,
)
from hephaestus.automation.state_labels import (
    ALL_IMPLEMENTATION_STATE_LABELS,
    ALL_STATE_LABELS,
    STATE_NEEDS_PLAN,
    STATE_PLAN_GO,
    STATE_PLAN_NO_GO,
    STATE_SKIP,
    apply_plan_state,
    enter_planning_transition,
    is_epic,
    is_exclusive_plan_state,
    is_plan_go,
    is_skipped,
)
from hephaestus.git.source_worktree import SourceWorkspacePreparationError
from hephaestus.prompts import PromptCatalog

from ...diagnostics import bounded_pipeline_diagnostic
from ...plan_journal import (
    PlanRevisionOwnershipError,
    publish_plan_revision,
    reconcile_plan_journal,
)
from ...stage_base import (
    GIT_JOB_TIMEOUT_S,
    SOURCE_WORKSPACE_PREPARATION_TIMEOUT_S,
    AgentJob,
    AthenaSkillJob,
    AthenaSkillRequest,
    AthenaSkillResult,
    Continue,
    Disposition,
    GitJob,
    JobRequest,
    JobResult,
    Stage,
    StageContext,
    StageOutcome,
    StepResult,
    WorkItem,
    _repo_state_root,
    _require_issue_labels,
    _worktree_path,
    agent_provider,
    athena_advise_failure_reason,
    planning_source_workspace_binding,
    stage_model,
    stage_timeout,
)

logger = logging.getLogger(__name__)

_CLOSED_ISSUE_DISCOVERY_RETRY_CAP = 3
_TRANSIENT_LOCK_RETRY_BUDGET = 6

PLAN_AGENT_ERROR_RETRY_CAP = 2
PROMPT_FIELD_CHAR_LIMIT = 60_000
COMPACT_PROMPT_FIELD_CHAR_LIMIT = 16_000
PRE_AGENT_FAILURE_RETRY_CAP = 2
# Terminal worker outcomes that end one immutable planning intent.
_TERMINAL_STAGE_FAILURES = frozenset(
    {"stage_failed", "stage_blocked", "stage_new_admission_required"}
)


def _closed_issue_snapshot_outcome(
    item: WorkItem,
    ctx: StageContext,
    issue_snapshot: object,
) -> StageOutcome | None:
    """Fail closed on malformed state and terminalize a fresh close/merge race."""
    if not isinstance(issue_snapshot, dict) or issue_snapshot.get("number") != item.issue:
        logger.error("planning:%d: malformed issue snapshot", item.issue)
        return StageOutcome(Disposition.FINISH_FAIL, "malformed issue snapshot")
    issue_state = issue_snapshot.get("state")
    if not isinstance(issue_state, str) or issue_state.upper() not in {"OPEN", "CLOSED"}:
        logger.error("planning:%d: malformed issue state", item.issue)
        return StageOutcome(Disposition.FINISH_FAIL, "malformed issue snapshot state")
    if issue_state.upper() == "OPEN":
        return None
    merged_pr = ctx.github.find_merged_pr_for_issue(cast(int, item.issue))
    if merged_pr is None:
        retries = int(item.payload.get("_closed_issue_discovery_retries", 0))
        if retries < _CLOSED_ISSUE_DISCOVERY_RETRY_CAP:
            item.payload["_closed_issue_discovery_retries"] = retries + 1
            item.payload["retry_delay_s"] = 5.0
            logger.info(
                "planning:%d: closed issue has no exact merged closing PR yet; "
                "retrying discovery (%d/%d)",
                item.issue,
                retries + 1,
                _CLOSED_ISSUE_DISCOVERY_RETRY_CAP,
            )
            return StageOutcome(
                Disposition.RETRY,
                "closed issue has no exact merged closing PR yet; retrying discovery",
            )
        logger.warning(
            "planning:%d: closed issue has no exact merged closing PR; treating as complete",
            item.issue,
        )
        return StageOutcome(
            Disposition.FINISH_PASS,
            "closed issue has no exact merged closing PR; treating as complete",
        )
    logger.info("planning:%d: closed by merged PR #%d; finishing", item.issue, merged_pr)
    return StageOutcome(Disposition.FINISH_PASS, f"closed by merged PR #{merged_pr}")


def _closed_issue_entry_outcome(item: WorkItem, ctx: StageContext) -> StageOutcome | None:
    """Read current issue state and classify a close/merge race."""
    snapshot = ctx.github.gh_issue_json(cast(int, item.issue))
    return _closed_issue_snapshot_outcome(item, ctx, snapshot)


def build_plan_prompt(
    issue_number: int,
    issue_title: str = "",
    issue_body: str = "",
    advise_findings: str = "",
    issue_history: str = "",
) -> str:
    """Compose the plan prompt with the issue TASK and advise-findings block.

    Module-level composed builder (NOT a closure): :class:`AgentJob` is
    frozen and prompt builders run in-worker, so the builder must be a
    top-level function receiving everything via ``prompt_kwargs``. Appends a
    "Prior Learnings from Team Knowledge Base" block when advise findings are
    available; the prompt template itself is reused verbatim via
    :func:`get_plan_prompt`.

    Args:
        issue_number: GitHub issue number to plan.
        issue_title: Source issue title.
        issue_body: Source issue body.
        advise_findings: Advise-step findings; empty string means no block.

    Returns:
        The full planner prompt, with the findings block appended when
        ``advise_findings`` is non-empty.

    """
    fenced = fence_content()
    return PromptCatalog.current().render(
        "planning/context.j2",
        untrusted_notice=fenced.untrusted_notice,
        issue_number=issue_number,
        issue_title_block=fenced.fence("ISSUE_TITLE", issue_title or f"Issue #{issue_number}"),
        issue_body_block=fenced.fence("ISSUE_BODY", issue_body),
        advise_findings_block=(
            fenced.fence("ADVISE_FINDINGS", advise_findings) if advise_findings else ""
        ),
        issue_history_block=(fenced.fence("ISSUE_HISTORY", issue_history) if issue_history else ""),
        plan_prompt=get_plan_prompt(issue_number),
    )


def _bounded_prompt_field(item: WorkItem, value: object) -> str:
    """Return one bounded planning prompt field for the current retry mode."""
    limit = (
        COMPACT_PROMPT_FIELD_CHAR_LIMIT
        if item.payload.get("planning_compact_prompt")
        else PROMPT_FIELD_CHAR_LIMIT
    )
    return bounded_prompt_field(value, limit=limit)


def _planning_history(comments: Sequence[IssueComment]) -> str:
    """Return only current rejected-revision context for a resumed planner."""
    return current_revision_context(comments)


def _refresh_requirements_recovery_context(
    item: WorkItem,
    ctx: StageContext,
) -> bool:
    """Refresh exact issue evidence and return whether semantic recovery is needed."""
    assert item.issue is not None  # noqa: S101 - planning entry validates this
    snapshot = ctx.github.gh_issue_json(item.issue)
    if snapshot.get("authoritySanitized") is True:
        raise RuntimeError("authority-bearing issue text required sanitization")
    title = snapshot.get("title")
    body = snapshot.get("body")
    body_digest = snapshot.get("bodyDigest")
    if not (
        isinstance(title, str)
        and isinstance(body, str)
        and isinstance(body_digest, str)
        and re.fullmatch(r"[0-9a-f]{64}", body_digest)
    ):
        raise RuntimeError("issue requirements snapshot is incomplete")
    contaminated = has_contaminated_issue_body(body)
    finalized = has_finalized_plan_candidate(body)
    labels = _issue_snapshot_labels(snapshot)
    recovery_comment = select_recovery_comment(
        ctx.artifact_journal.issue_comments(item.issue),
        body_of=lambda comment: comment.body,
        owned_of=lambda comment: comment.viewer_did_author,
    )
    recovered = (
        recovered_requirements(recovery_comment.body)
        if not finalized and recovery_comment is not None
        else None
    )
    item.payload["issue_source_body"] = body
    if finalized:
        item.payload["issue_body"] = body
        item.payload["athena_finalized_plan"] = True
        item.payload.pop("requirements_recovered_comment", None)
        item.payload.pop("requires_plan_revision", None)
        contaminated = False
    elif recovered is not None:
        item.payload.pop("athena_finalized_plan", None)
        item.payload["issue_body"] = recovered
        item.payload["requirements_recovered_comment"] = True
        item.payload["requires_plan_revision"] = True
        contaminated = False
    else:
        item.payload.pop("athena_finalized_plan", None)
        item.payload.pop("requirements_recovered_comment", None)
    semantic_candidate = (
        not finalized
        and recovered is None
        and (is_epic(labels, title="") or is_semantic_disposition_candidate(title, body))
    )
    semantic_already_cleared = item.payload.get("requirements_semantic_clear_digest") == body_digest
    required = contaminated or (semantic_candidate and not semantic_already_cleared)
    item.payload["issue_title"] = title
    if recovered is None:
        item.payload["issue_body"] = body
    item.payload["issue_body_digest"] = body_digest
    if required:
        item.payload["requirements_recovery_required"] = True
        item.payload["requirements_recovery_contaminated"] = contaminated
    else:
        item.payload.pop("requirements_recovery_required", None)
        item.payload.pop("requirements_recovery_contaminated", None)
    return required


def _reenter_planning(item: WorkItem) -> None:
    """Request a real stage re-entry on the coordinator's next retry."""
    item.state = "ENTER"
    item.payload["_enter_pending"] = True


def _try_rebind_finalized_authority(
    item: WorkItem,
    ctx: StageContext,
    snapshot: object,
    reason: str,
) -> tuple[bool, str]:
    """Return a fail-closed finalized-authority rebind and diagnostic."""
    return _finalized_plan_authority_is_current(item, snapshot), reason


def _retry_incomplete_requirements_snapshot(
    item: WorkItem,
    ctx: StageContext,
    reason: str,
    *,
    preserve_finalized_authority: bool = False,
) -> StageOutcome:
    """Bound incomplete entry reads and fail closed with plan-no-go."""
    assert item.issue is not None  # noqa: S101 - caller validates this
    try:
        live = ctx.github.gh_issue_json(item.issue)
    except RuntimeError as exc:
        live = None
        reason = f"{reason}; retry read failed: {exc}"
    if live is not None:
        if issue_outcome := _closed_issue_snapshot_outcome(item, ctx, live):
            return issue_outcome
        live_labels = _issue_snapshot_labels(live)
        if preserve_finalized_authority:
            finalized_authority_current, reason = _try_rebind_finalized_authority(
                item,
                ctx,
                live,
                reason,
            )
            if finalized_authority_current:
                record_summary_action(item, "finalized-plan-reused")
                return StageOutcome(
                    Disposition.ADVANCE,
                    "Athena finalized plan normalization confirmed by retry readback",
                )
        if is_skipped(live_labels):
            return StageOutcome(Disposition.SKIP, "state:skip")
    attempt = item.attempts.get("plan", 0) + 1
    item.attempts["plan"] = attempt
    if attempt < ctx.budget("plan"):
        _reenter_planning(item)
        return StageOutcome(
            Disposition.RETRY,
            f"requirements snapshot retry {attempt}/{ctx.budget('plan')}: {reason}",
        )
    if preserve_finalized_authority:
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"finalized plan normalization exhausted without revoking authority: {reason}",
        )
    try:
        no_go_confirmed = _apply_recovery_state_label(item, ctx, STATE_PLAN_NO_GO)
    except RuntimeError as exc:
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"requirements snapshot exhausted; fail-closed label unavailable: {exc}",
        )
    if not no_go_confirmed:
        return StageOutcome(
            Disposition.FINISH_FAIL,
            "requirements snapshot exhausted; plan-no-go label was not confirmed",
        )
    return StageOutcome(
        Disposition.FINISH_FAIL,
        f"requirements snapshot exhausted with plan-no-go: {reason}",
    )


def _clear_recovery_results(item: WorkItem) -> None:
    """Discard one model/reviewer attempt without dropping refreshed evidence."""
    item.payload.pop("recovered_requirements", None)
    item.payload.pop("requirements_recovery_review", None)


def _finish_recovery(item: WorkItem) -> None:
    """Clear transient recovery state after a durable disposition."""
    _clear_recovery_results(item)
    item.payload.pop("requirements_recovery_required", None)
    item.payload.pop("requirements_recovery_contaminated", None)


def _wave_non_code_binding(
    item: WorkItem,
    ctx: StageContext,
) -> tuple[IssueWaveStore, WaveLease] | None:
    """Return the current issue-wave store/lease pair, when wave-scoped."""
    lease = item.payload.get(WAVE_LEASE_PAYLOAD)
    if not isinstance(lease, WaveLease):
        return None
    return IssueWaveStore(_repo_state_root(ctx, item.repo), ctx.org, item.repo), lease


def _persist_wave_non_code_intent(
    item: WorkItem,
    ctx: StageContext,
    *,
    reason: str,
    extra_labels: tuple[str, ...],
    explanation: str = "",
) -> None:
    """Persist reviewed non-code authority before the GitHub label transition."""
    binding = _wave_non_code_binding(item, ctx)
    if binding is None:
        return
    store, lease = binding
    assert item.issue is not None  # noqa: S101 - caller validates the issue
    revision = item.payload.get("requirements_repository_revision")
    if not isinstance(revision, str):
        raise IssueWaveError("non-code intent lacks its repository revision")
    store.record_non_code_intent(
        lease,
        issue_number=item.issue,
        reason=reason,
        repository_revision=revision,
        extra_labels=extra_labels,
        explanation=explanation,
    )
    item.payload[WAVE_NON_CODE_INTENT_PAYLOAD] = {
        "reason": reason,
        "extra_labels": list(extra_labels),
        "repository_revision": revision,
        "explanation": explanation,
        "retired": False,
    }


def _complete_wave_non_code_outcome(
    item: WorkItem,
    ctx: StageContext,
    *,
    reason: str,
) -> None:
    """Record a reviewed non-code outcome after exact skip-label readback."""
    binding = _wave_non_code_binding(item, ctx)
    if binding is not None:
        store, lease = binding
        assert item.issue is not None  # noqa: S101 - caller validates the issue
        store.record_terminal_outcome(
            lease,
            issue_number=item.issue,
            passed=True,
            reason=reason,
            pr_number=None,
            non_code=True,
        )
    item.payload.pop(WAVE_NON_CODE_INTENT_PAYLOAD, None)
    item.payload[WAVE_NON_CODE_PAYLOAD] = True


def _pending_wave_non_code_intent(item: WorkItem) -> WaveNonCodeIntent | None:
    """Decode the in-memory projection of a durable non-code intent."""
    raw = item.payload.get(WAVE_NON_CODE_INTENT_PAYLOAD)
    if not isinstance(raw, dict):
        return None
    reason = raw.get("reason")
    extra_labels = raw.get("extra_labels")
    revision = raw.get("repository_revision")
    explanation = raw.get("explanation", "")
    retired = raw.get("retired", False)
    if (
        item.issue is None
        or not isinstance(reason, str)
        or not reason
        or not isinstance(extra_labels, list)
        or not isinstance(revision, str)
        or not isinstance(explanation, str)
        or not isinstance(retired, bool)
    ):
        return None
    if any(not isinstance(label, str) for label in extra_labels):
        return None
    try:
        return WaveNonCodeIntent(
            issue_number=item.issue,
            reason=reason,
            repository_revision=revision,
            extra_labels=tuple(extra_labels),
            explanation=explanation,
            retired=retired,
        )
    except IssueWaveError:
        return None


def _reset_plan_review_session(item: WorkItem, ctx: StageContext) -> None:
    """Prevent recovered requirements from resuming an obsolete review cycle."""
    reset_issues = getattr(ctx.config, "reset_plan_review_sessions", None)
    if isinstance(reset_issues, set) and item.issue is not None:
        reset_issues.add(item.issue)


def _finalized_plan_state_is_current(labels: Sequence[str]) -> bool:
    """Return whether labels are the exact durable state for a finalized plan."""
    label_set = set(labels)
    return (
        is_exclusive_plan_state(labels, STATE_PLAN_GO)
        and STATE_SKIP not in label_set
        and not label_set.intersection(ALL_IMPLEMENTATION_STATE_LABELS)
    )


def _finalized_plan_authority_is_current(
    item: WorkItem,
    snapshot: object,
    *,
    require_current_labels: bool = True,
) -> bool:
    """Return whether the issue is open, still finalized, and in the plan-go state."""
    if item.issue is None or not isinstance(snapshot, dict):
        return False
    body = snapshot.get("body")
    if not (
        snapshot.get("number") == item.issue
        and str(snapshot.get("state") or "").upper() == "OPEN"
        and isinstance(body, str)
        and has_finalized_plan_candidate(body)
    ):
        return False
    return not require_current_labels or _finalized_plan_state_is_current(
        _issue_snapshot_labels(snapshot)
    )


def _apply_recovery_state_label(
    item: WorkItem,
    ctx: StageContext,
    target: str,
    *,
    extra: Sequence[str] = (),
) -> bool:
    """Atomically write and confirm one recovery-owned issue state.

    The caller checks fresh labels immediately before this mutation. A human
    can still change labels between that read and GitHub's atomic edit; that
    unavoidable external race is accepted and the post-write readback fails
    closed when the resulting state is not exclusive.
    """
    assert item.issue is not None  # noqa: S101 - caller validates this
    if target == STATE_SKIP:
        removals = [
            STATE_NEEDS_PLAN,
            STATE_PLAN_NO_GO,
            STATE_PLAN_GO,
            *ALL_IMPLEMENTATION_STATE_LABELS,
        ]
    else:
        _add, removals = apply_plan_state(target)
        removals = [*removals, *ALL_IMPLEMENTATION_STATE_LABELS]
    ctx.github.edit_labels(
        item.issue,
        add=[target, *extra],
        remove=removals,
    )
    live_labels = _open_issue_labels_for_transition(
        item.issue,
        ctx,
        allow_skip=target == STATE_SKIP,
    )
    if live_labels is None:
        return False
    if target == STATE_SKIP:
        return (
            STATE_SKIP in live_labels
            and set(extra).issubset(live_labels)
            and not set(live_labels).intersection(ALL_STATE_LABELS)
        )
    return (
        is_exclusive_plan_state(live_labels, target)
        and set(extra).issubset(live_labels)
        and STATE_SKIP not in live_labels
        and not set(live_labels).intersection(ALL_IMPLEMENTATION_STATE_LABELS)
    )


def _retry_pending_non_code_intent(
    item: WorkItem,
    ctx: StageContext,
    reason: str,
) -> StageOutcome:
    """Bound recovery of a durable reviewed non-code label transition."""
    attempt = item.attempts.get("plan", 0) + 1
    item.attempts["plan"] = attempt
    if attempt < ctx.budget("plan"):
        _reenter_planning(item)
        return StageOutcome(
            Disposition.RETRY,
            f"non-code transition retry {attempt}/{ctx.budget('plan')}: {reason}",
        )
    return StageOutcome(
        Disposition.FINISH_FAIL,
        f"non-code transition exhausted: {reason}",
    )


def _resume_wave_non_code_intent(
    item: WorkItem,
    ctx: StageContext,
    intent: WaveNonCodeIntent,
) -> StageOutcome:
    """Finish a crash-interrupted reviewed non-code transition without models."""
    try:
        live = ctx.github.gh_issue_json(intent.issue_number)
    except RuntimeError as exc:
        return _retry_pending_non_code_intent(item, ctx, str(exc))
    if intent.retired:
        binding = _wave_non_code_binding(item, ctx)
        if binding is None:
            return StageOutcome(
                Disposition.FINISH_FAIL,
                "pending non-code intent lost its durable wave binding",
            )
        store, lease = binding
        retired = intent if intent.retired else replace(intent, retired=True)
        try:
            store.retire_non_code_intent(lease, intent)
            item.payload[WAVE_NON_CODE_INTENT_PAYLOAD] = {
                "reason": retired.reason,
                "extra_labels": list(retired.extra_labels),
                "repository_revision": retired.repository_revision,
                "explanation": retired.explanation,
                "retired": True,
            }
            live_labels = _issue_snapshot_labels(live)
            if non_code_intent_skip_is_applied(retired, live_labels):
                # GitHub does not expose label-writer provenance. The retired
                # intent plus its exact expected state is the strongest proof
                # that this skip belongs to the interrupted loop transition.
                # A same-label human edit between this read and the atomic edit
                # remains an accepted external race; fresh readback fails
                # closed, and unrelated skips without this proof are preserved.
                ctx.github.edit_labels(
                    intent.issue_number,
                    add=[],
                    remove=[STATE_SKIP],
                )
                confirmed_labels = _open_issue_labels_for_transition(
                    intent.issue_number,
                    ctx,
                    allow_skip=True,
                )
                if confirmed_labels is None or STATE_SKIP in confirmed_labels:
                    return _retry_pending_non_code_intent(
                        item,
                        ctx,
                        "retired non-code skip removal was not confirmed",
                    )
            store.complete_non_code_intent_retirement(lease, retired)
        except (IssueWaveError, RuntimeError) as exc:
            return _retry_pending_non_code_intent(item, ctx, str(exc))
        item.payload.pop(WAVE_NON_CODE_INTENT_PAYLOAD, None)
        _clear_recovery_results(item)
        _reenter_planning(item)
        return StageOutcome(
            Disposition.RETRY,
            "retired non-code intent cleared before finalized/semantic review",
        )
    try:
        if intent.explanation:
            ctx.artifact_journal.upsert_issue_comment(
                intent.issue_number,
                OBSOLETE_EXPLANATION_MARKER,
                render_obsolete_explanation(intent.explanation),
            )
        confirmed = _apply_recovery_state_label(
            item,
            ctx,
            STATE_SKIP,
            extra=intent.extra_labels,
        )
        if not confirmed:
            return _retry_pending_non_code_intent(
                item,
                ctx,
                "skip label was not confirmed",
            )
        _complete_wave_non_code_outcome(item, ctx, reason=intent.reason)
    except (IssueWaveError, RuntimeError) as exc:
        return _retry_pending_non_code_intent(item, ctx, str(exc))
    _finish_recovery(item)
    action = "tracker-skipped" if "epic" in intent.extra_labels else "obsolete-skipped"
    record_summary_action(item, action)
    return StageOutcome(Disposition.FINISH_PASS, intent.reason)


def _retry_semantic_transition(
    item: WorkItem,
    ctx: StageContext,
    reason: str,
) -> StageOutcome:
    """Retry through the durable intent path once a wave intent exists."""
    if _pending_wave_non_code_intent(item) is not None:
        return _retry_pending_non_code_intent(item, ctx, reason)
    return _retry_requirements_recovery(item, ctx, reason, honor_skip=False)


def _retry_requirements_recovery(
    item: WorkItem,
    ctx: StageContext,
    reason: str,
    *,
    honor_skip: bool = True,
) -> StageOutcome:
    """Retry a correctable recovery once, then preserve plan-no-go."""
    assert item.issue is not None  # noqa: S101 - caller validates this
    try:
        live = ctx.github.gh_issue_json(item.issue)
    except RuntimeError as exc:
        return _retry_incomplete_requirements_snapshot(item, ctx, f"{reason}; {exc}")
    if issue_outcome := _closed_issue_snapshot_outcome(item, ctx, live):
        return issue_outcome
    if live.get("authoritySanitized") is True:
        _clear_recovery_results(item)
        return _retry_incomplete_requirements_snapshot(
            item,
            ctx,
            "authority-bearing issue text required sanitization",
        )
    live_labels = _issue_snapshot_labels(live)
    if honor_skip and is_skipped(live_labels):
        return StageOutcome(Disposition.SKIP, "state:skip")
    attempt = item.attempts.get("plan", 0) + 1
    item.attempts["plan"] = attempt
    if attempt < ctx.budget("plan"):
        _clear_recovery_results(item)
        item.state = "REQUIREMENTS_RECOVERY_WAIT"
        return StageOutcome(
            Disposition.RETRY,
            f"requirements recovery retry {attempt}/{ctx.budget('plan')}: {reason}",
        )
    try:
        no_go_confirmed = _apply_recovery_state_label(item, ctx, STATE_PLAN_NO_GO)
    except RuntimeError as exc:
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"requirements recovery exhausted; fail-closed label unavailable: {exc}",
        )
    if not no_go_confirmed:
        return StageOutcome(
            Disposition.FINISH_FAIL,
            "requirements recovery exhausted; plan-no-go label was not confirmed",
        )
    return StageOutcome(
        Disposition.FINISH_FAIL,
        f"requirements recovery exhausted with plan-no-go: {reason}",
    )


def _apply_confirmed_semantic_skip(
    item: WorkItem,
    ctx: StageContext,
    proposal: RecoveredRequirements,
    review: RecoveryReview,
) -> StageOutcome | None:
    """Apply a tracker/obsolete skip only after matching independent GO."""
    assert item.issue is not None  # noqa: S101 - caller validates this
    if proposal.disposition is RecoveryDisposition.TRACKER:
        reason = "independently confirmed tracker"
        try:
            _persist_wave_non_code_intent(
                item,
                ctx,
                reason=reason,
                extra_labels=("epic",),
            )
            skip_confirmed = _apply_recovery_state_label(item, ctx, STATE_SKIP, extra=("epic",))
        except (IssueWaveError, RuntimeError) as exc:
            return _retry_semantic_transition(item, ctx, f"tracker skip failed: {exc}")
        if not skip_confirmed:
            return _retry_semantic_transition(item, ctx, "tracker skip was not confirmed")
        try:
            _complete_wave_non_code_outcome(item, ctx, reason=reason)
        except IssueWaveError as exc:
            return _retry_pending_non_code_intent(item, ctx, str(exc))
        record_summary_action(item, "tracker-skipped")
        _finish_recovery(item)
        return StageOutcome(Disposition.FINISH_PASS, reason)
    if proposal.disposition is RecoveryDisposition.OBSOLETE:
        reason = "independently confirmed obsolete"
        logger.info(
            "planning:%d: independently confirmed obsolete issue; applying state:skip: %s",
            item.issue,
            review.reason,
        )
        try:
            _persist_wave_non_code_intent(
                item,
                ctx,
                reason=reason,
                extra_labels=(),
                explanation=review.reason,
            )
            ctx.artifact_journal.upsert_issue_comment(
                item.issue,
                OBSOLETE_EXPLANATION_MARKER,
                render_obsolete_explanation(review.reason),
            )
            skip_confirmed = _apply_recovery_state_label(item, ctx, STATE_SKIP)
        except (IssueWaveError, RuntimeError) as exc:
            return _retry_semantic_transition(item, ctx, f"obsolete skip failed: {exc}")
        if not skip_confirmed:
            return _retry_semantic_transition(item, ctx, "obsolete skip was not confirmed")
        try:
            _complete_wave_non_code_outcome(item, ctx, reason=reason)
        except IssueWaveError as exc:
            return _retry_pending_non_code_intent(item, ctx, str(exc))
        record_summary_action(item, "obsolete-skipped")
        _finish_recovery(item)
        return StageOutcome(Disposition.FINISH_PASS, reason)
    return None


def _pending_force_after_semantic_clear(
    item: WorkItem,
    ctx: StageContext,
    source_digest: object,
) -> StageOutcome | None:
    """Return through entry when a false semantic candidate preceded force."""
    force_pending = (
        bool(getattr(ctx.config, "force", False)) or bool(item.payload.get("update_plan_required"))
    ) and not bool(item.payload.get("forced_planning_epoch_started"))
    if not force_pending:
        return None
    if isinstance(source_digest, str):
        item.payload["requirements_semantic_clear_digest"] = source_digest
    _reenter_planning(item)
    return StageOutcome(
        Disposition.RETRY,
        "semantic recovery cleared; forced planning remains pending",
    )


def _apply_confirmed_requirements(
    item: WorkItem,
    ctx: StageContext,
    proposal: RecoveredRequirements,
) -> StepResult:
    """Publish confirmed requirements or resume normal planning for a false candidate."""
    assert item.issue is not None  # noqa: S101 - caller validates this
    contaminated = bool(item.payload.get("requirements_recovery_contaminated"))
    if not contaminated:
        source_digest = item.payload.get("issue_body_digest")
        _finish_recovery(item)
        if force_outcome := _pending_force_after_semantic_clear(item, ctx, source_digest):
            return force_outcome
        try:
            labels = _require_issue_labels_for_transition(item.issue, ctx)
        except RuntimeError as exc:
            return _retry_requirements_recovery(
                item,
                ctx,
                f"semantic-clear label readback failed: {exc}",
            )
        if is_exclusive_plan_state(labels, STATE_PLAN_GO):
            return StageOutcome(Disposition.ADVANCE, "existing plan remains approved")
        return Continue(next_state="ADVISE_WAIT" if ctx.config.enable_advise else "PLAN_WAIT")

    # A recovered comment is actor-owned; the source issue body is never edited
    # because GitHub has no compare-and-swap primitive for body replacement.
    try:
        no_go_confirmed = _apply_recovery_state_label(item, ctx, STATE_PLAN_NO_GO)
    except RuntimeError as exc:
        return _retry_requirements_recovery(item, ctx, f"recovery plan-no-go failed: {exc}")
    if not no_go_confirmed:
        return _retry_requirements_recovery(item, ctx, "recovery plan-no-go was not confirmed")
    recovered_body = render_recovered_requirements(proposal.requirements)
    try:
        ctx.artifact_journal.upsert_issue_comment(
            item.issue, RECOVERED_REQUIREMENTS_MARKER, recovered_body
        )
    except RuntimeError as exc:
        return _retry_requirements_recovery(
            item,
            ctx,
            f"recovered requirements publication failed: {exc}",
        )
    item.payload["issue_body"] = proposal.requirements
    item.payload["requirements_recovered_comment"] = True
    item.payload["requires_plan_revision"] = True
    if bool(getattr(ctx.config, "force", False)):
        item.payload["forced_planning_epoch_started"] = True
    item.payload.pop("plan_text", None)
    item.payload.pop("issue_history", None)
    record_summary_action(item, "requirements-recovered")
    _reset_plan_review_session(item, ctx)
    _finish_recovery(item)
    return Continue(next_state="ADVISE_WAIT" if ctx.config.enable_advise else "PLAN_WAIT")


def _apply_requirements_recovery(
    item: WorkItem,
    ctx: StageContext,
) -> StepResult:
    """Apply only an independently confirmed recovery proposal."""
    assert item.issue is not None  # noqa: S101 - caller validates this
    proposal = item.payload.get("recovered_requirements")
    review = item.payload.get("requirements_recovery_review")
    try:
        live = ctx.github.gh_issue_json(item.issue)
    except RuntimeError as exc:
        return _retry_incomplete_requirements_snapshot(item, ctx, str(exc))
    if issue_outcome := _closed_issue_snapshot_outcome(item, ctx, live):
        return issue_outcome
    if live.get("authoritySanitized") is True:
        _clear_recovery_results(item)
        return _retry_incomplete_requirements_snapshot(
            item,
            ctx,
            "authority-bearing issue text required sanitization",
        )
    live_labels = _issue_snapshot_labels(live)
    if pending_intent := _pending_wave_non_code_intent(item):
        return _resume_wave_non_code_intent(item, ctx, pending_intent)
    if is_skipped(live_labels):
        return StageOutcome(Disposition.SKIP, "state:skip")
    if not isinstance(proposal, RecoveredRequirements) or not isinstance(review, RecoveryReview):
        return _retry_requirements_recovery(item, ctx, "missing typed recovery result")
    if review.verdict is not RecoveryVerdict.GO or review.disposition is not proposal.disposition:
        return _retry_requirements_recovery(item, ctx, review.reason)
    if skip_outcome := _apply_confirmed_semantic_skip(item, ctx, proposal, review):
        return skip_outcome
    return _apply_confirmed_requirements(item, ctx, proposal)


def _source_workspace_preparation_failure(
    item: WorkItem,
    ctx: StageContext,
    error: SourceWorkspacePreparationError,
) -> StageOutcome:
    """Return a bounded, observable outcome for unavailable source preparation."""
    assert item.issue is not None  # noqa: S101 - caller validates this
    attempt = item.attempts.get("source_workspace", 0) + 1
    item.attempts["source_workspace"] = attempt
    cause = error.cause.value
    # The transient Git metadata lock is held only for a short time by a
    # sibling worker. A short 1-2 s backoff against a two-attempt budget fails
    # the item even when the contention is brief, so give this cause more
    # attempts and longer exponential backoff (bounded at 32 s).
    transient_lock = cause == "git_metadata_lock_unavailable"
    budget = (
        max(ctx.budget("source_workspace"), _TRANSIENT_LOCK_RETRY_BUDGET)
        if transient_lock
        else ctx.budget("source_workspace")
    )
    reason = f"source workspace preparation failed: {cause}"
    logger.warning(
        "planning:%d: %s (attempt %d/%d)",
        item.issue,
        reason,
        attempt,
        budget,
    )
    if attempt < budget:
        backoff = min(2**attempt, 32.0) if transient_lock else float(2 ** (attempt - 1))
        item.payload["retry_delay_s"] = backoff
        return StageOutcome(
            Disposition.RETRY,
            f"{reason}; retry {attempt}/{budget}",
        )
    logger.error("planning:%d: %s; budget exhausted", item.issue, reason)
    return StageOutcome(
        Disposition.FINISH_FAIL,
        f"{reason}; exhausted after {budget} attempts",
    )


def _sealed_plan_body(item: WorkItem, ctx: StageContext) -> str | None:
    """Read the sealed plan body from GitHub when GitHub carries one."""
    if item.issue is None:
        return None
    try:
        sealed = read_current_plan(item.issue, ctx.github)
    except Exception:
        return None
    body = sealed.plan.plan_text
    if (
        not sealed.finalized_body
        or sealed.plan.status is not PlanDiscoveryStatus.FOUND
        or not isinstance(body, str)
        or not body
    ):
        return None
    return body


def _worker_plan_step(
    item: WorkItem, ctx: StageContext, executor: StageExecutor, placement: StagePlacement
) -> StepResult:
    """Run the planning command through the control-side worker route.

    With a sealed plan on GitHub the body is sealed and verified against
    that hash before it is recorded. Without one (fresh planning), the
    control accepts the verified body only after the result document and
    the body digest check passes. Prompt bodies never enter GitHub or
    Keystone; only references travel to the controller.
    """
    issue = item.issue
    if issue is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
    sealed_body = _sealed_plan_body(item, ctx)
    issue_body = item.payload.get("issue_body")
    recorded_plan = item.payload.get("plan_text")
    if (
        sealed_body is not None
        and isinstance(recorded_plan, str)
        and recorded_plan
        and sealed_body != recorded_plan
    ):
        return StageOutcome(Disposition.FINISH_FAIL, "fleet_finalized_plan_changed")
    plan_sha256 = (
        hashlib.sha256(sealed_body.encode()).hexdigest() if sealed_body is not None else None
    )
    repository = f"{ctx.org}/{item.repo}"
    prompt = build_plan_prompt(
        issue,
        issue_title=item.payload.get("issue_title", ""),
        issue_body=_bounded_prompt_field(
            item, sealed_body if sealed_body is not None else str(issue_body or "")
        ),
        advise_findings=_bounded_prompt_field(item, item.payload.get("advise_findings", "")),
        issue_history=_bounded_prompt_field(item, item.payload.get("issue_history", "")),
    )
    try:
        budget = stage_timeout(
            ctx,
            "planner",
            lambda: adaptive_planner_claude_timeout(item.attempts.get("plan", 0)),
        )
    except ValueError as exc:
        return StageOutcome(Disposition.FINISH_FAIL, str(exc))
    prompt_body = prompt.encode("utf-8")
    nonce = plan_sha256[:16] if plan_sha256 is not None else "fresh"
    # A new planning attempt is a new immutable intent; a replay of the same
    # attempt keeps its recorded command identifier.
    revision = item.attempts.get("plan", 0)
    revision = revision if type(revision) is int and revision >= 0 else 0
    command_id = f"planning-{issue}-{nonce}-{revision}"
    try:
        reference = executor.publish_prompt(prompt_body)
        command = executor.build_command(
            command_id=command_id,
            idempotency_key=command_id,
            stage="planning",
            repository=repository,
            issue=issue,
            placement=placement,
            prompt_reference=reference,
            prompt_sha256=digest_for_body(prompt_body),
            plan_sha256=plan_sha256,
            branch=None,
            budgets={
                "deadlineSeconds": budget,
                "testTimeoutSeconds": budget,
                "maxTurns": 1,
            },
        )
        deadline_s = executor.monotonic() + budget
        outcome = executor.execute(
            command,
            deadline_s=deadline_s,
            shutdown=ctx.cancellation,
        )
    except StageProtocolError as exc:
        # A failed or blocked worker receipt ends this immutable intent. Advance
        # the episode so a re-seeded item gets a new command ID, while a replay
        # of the recorded intent still reads the ID it was built with.
        if str(exc) in _TERMINAL_STAGE_FAILURES:
            item.attempts["plan"] = revision + 1
        return StageOutcome(Disposition.FINISH_FAIL, str(exc))
    if outcome.body is None or not outcome.body:
        return StageOutcome(Disposition.FINISH_FAIL, "stage_plan_body_missing")
    recorded = outcome.body.decode("utf-8")
    recorded_digest = hashlib.sha256(recorded.encode()).hexdigest()
    result_reference = (
        outcome.result.get("resultRef") if isinstance(outcome.result, Mapping) else None
    )
    item.payload["plan_text"] = recorded
    item.payload["_fleet_plan_sha256"] = recorded_digest
    if isinstance(result_reference, str) and result_reference:
        item.payload["_fleet_plan_result_ref"] = result_reference
    item.payload["_fleet_plan_result_digest"] = (
        outcome.result.get("sha256") if isinstance(outcome.result, Mapping) else None
    )
    item.payload["_stage_plan_recorded"] = True
    # The plan body never enters GitHub; only its reference travels.
    receipt = {
        "resultRef": item.payload.get("_fleet_plan_result_ref"),
        "digest": recorded_digest,
        "bindingDigest": item.payload.get("_fleet_attempt_digest"),
    }
    marker = "<!-- hephaestus-private-plan-result -->"
    ctx.artifact_journal.upsert_issue_comment(
        issue,
        marker,
        f"{marker}\n{json.dumps(receipt, sort_keys=True)}",
    )
    # The plan-review stage owns the plan labels; this route records the plan
    # and advances. See the design record for the deliberate gate decision.
    logger.info("planning:%d: sealed worker plan through its private channel", issue)
    return StageOutcome(Disposition.ADVANCE, "plan generated and verified")


def _prepare_planning_workspace(
    item: WorkItem,
    ctx: StageContext,
) -> WorkspaceBinding | StageOutcome | None:
    """Prepare a planning source lane and classify bounded preparation failures."""
    try:
        return planning_source_workspace_binding(
            item,
            ctx,
            preparation_timeout_s=SOURCE_WORKSPACE_PREPARATION_TIMEOUT_S,
        )
    except SourceWorkspacePreparationError as exc:
        return _source_workspace_preparation_failure(item, ctx, exc)


def _planning_job_cwd(
    item: WorkItem,
    ctx: StageContext,
    workspace: WorkspaceBinding | None,
) -> Path:
    """Return the prepared lane, or the configured checkout for a preview."""
    return workspace.cwd if workspace is not None else _worktree_path(item, ctx)


def _pre_agent_failure_cause(item: WorkItem, key: str) -> str:
    """Return the bounded cause retained for a pre-agent worker failure."""
    return str(item.payload.get(key) or "source workspace operation failed")


def _advise_wait_failure_outcome(item: WorkItem) -> StageOutcome | None:
    """Return the pre-agent retry or the terminal Athena advise failure."""
    if outcome := _advise_pre_agent_failure_outcome(item):
        return outcome
    if item.payload.get("athena_advise_error"):
        return StageOutcome(
            Disposition.FINISH_FAIL,
            athena_advise_failure_reason(item),
        )
    return None


def _record_planning_wait_failure(item: WorkItem, result: JobResult) -> None:
    """Record a failed advise or requirements-recovery wait result."""
    if result.pre_agent_failure:
        prefix = "athena_advise" if item.state == "ADVISE_WAIT" else "requirements_recovery"
        item.payload[f"{prefix}_pre_agent_failure_pending"] = True
        item.payload[f"{prefix}_pre_agent_failure_kind"] = result.pre_agent_failure
        item.payload[f"{prefix}_pre_agent_failure_error"] = bounded_pipeline_diagnostic(
            result.error or "source workspace operation failed",
            limit=500,
        )
        logger.warning(
            "planning:%s: %s pre-agent failure: %s",
            item.issue,
            prefix.replace("_", " "),
            result.error,
        )
        return
    if item.state == "ADVISE_WAIT":
        item.payload["athena_advise_error"] = result.error or "advise failed"
        logger.warning("planning:%s: advise failed: %s", item.issue, result.error)
        return
    _record_planning_job_failure(item, result)


def _requirements_recovery_pre_agent_failure_outcome(item: WorkItem) -> StageOutcome | None:
    """Consume a workspace failure or a prompt contract failure before the agent starts."""
    if not item.payload.pop("requirements_recovery_pre_agent_failure_pending", False):
        return None
    cause = _pre_agent_failure_cause(item, "requirements_recovery_pre_agent_failure_error")
    kind = item.payload.pop("requirements_recovery_pre_agent_failure_kind", None)
    item.payload.pop("requirements_recovery_pre_agent_failure_error", None)
    if kind == "source_workspace_ownership":
        reason = f"requirements recovery source workspace ownership unavailable: {cause}"
        logger.error("planning:%s: %s", item.issue, reason)
        return StageOutcome(Disposition.FINISH_FAIL, reason)
    if kind == "prompt_contract":
        reason = f"requirements recovery prompt contract mismatch: {cause}"
        logger.error("planning:%s: %s", item.issue, reason)
        return StageOutcome(Disposition.FINISH_FAIL, reason)
    retries = int(item.payload.get("requirements_recovery_pre_agent_failure_retries", 0)) + 1
    item.payload["requirements_recovery_pre_agent_failure_retries"] = retries
    reason = f"requirements recovery source workspace preparation failed: {cause}"
    if retries > PRE_AGENT_FAILURE_RETRY_CAP:
        logger.error(
            "planning:%s: %s; exhausted after %d retries",
            item.issue,
            reason,
            PRE_AGENT_FAILURE_RETRY_CAP,
        )
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"{reason}; exhausted after {PRE_AGENT_FAILURE_RETRY_CAP} retries",
        )
    logger.warning(
        "planning:%s: %s; retry %d/%d",
        item.issue,
        reason,
        retries,
        PRE_AGENT_FAILURE_RETRY_CAP,
    )
    return StageOutcome(
        Disposition.RETRY,
        f"{reason}; retry {retries}/{PRE_AGENT_FAILURE_RETRY_CAP}",
    )


def _advise_pre_agent_failure_outcome(item: WorkItem) -> StageOutcome | None:
    """Consume an Athena workspace failure before the terminal generic failure."""
    if not item.payload.pop("athena_advise_pre_agent_failure_pending", False):
        return None
    cause = _pre_agent_failure_cause(item, "athena_advise_pre_agent_failure_error")
    kind = item.payload.pop("athena_advise_pre_agent_failure_kind", None)
    item.payload.pop("athena_advise_pre_agent_failure_error", None)
    if kind == "source_workspace_ownership":
        reason = f"athena advise source workspace ownership unavailable: {cause}"
        logger.error("planning:%s: %s", item.issue, reason)
        return StageOutcome(Disposition.FINISH_FAIL, reason)
    retries = int(item.payload.get("athena_advise_pre_agent_failure_retries", 0)) + 1
    item.payload["athena_advise_pre_agent_failure_retries"] = retries
    reason = f"athena advise source workspace preparation failed: {cause}"
    if retries > PRE_AGENT_FAILURE_RETRY_CAP:
        logger.error(
            "planning:%s: %s; exhausted after %d retries",
            item.issue,
            reason,
            PRE_AGENT_FAILURE_RETRY_CAP,
        )
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"{reason}; exhausted after {PRE_AGENT_FAILURE_RETRY_CAP} retries",
        )
    logger.warning(
        "planning:%s: %s; retry %d/%d",
        item.issue,
        reason,
        retries,
        PRE_AGENT_FAILURE_RETRY_CAP,
    )
    item.state = "ADVISE_WAIT"
    return StageOutcome(
        Disposition.RETRY,
        f"{reason}; retry {retries}/{PRE_AGENT_FAILURE_RETRY_CAP}",
    )


def _requirements_recovery_step(item: WorkItem, ctx: StageContext) -> StepResult | None:
    """Build or apply one requirements-recovery substate action."""
    assert item.issue is not None  # noqa: S101 - PlanningStage.step validates this
    if outcome := _requirements_recovery_pre_agent_failure_outcome(item):
        return outcome
    if item.state == "REQUIREMENTS_RECOVERY_WAIT":
        workspace = _prepare_planning_workspace(item, ctx)
        if isinstance(workspace, StageOutcome):
            return workspace
        revision = workspace.revision if workspace is not None else None
        if revision is not None:
            item.payload["requirements_repository_revision"] = revision
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=agent_provider(ctx, "planner"),
            model=stage_model(ctx, "planner", planner_model),
            prompt_builder=build_recovery_prompt,
            cwd=_planning_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(
                ctx,
                "planner",
                lambda: adaptive_planner_claude_timeout(item.attempts.get("plan", 0)),
            ),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLANNER,
            session_key=f"requirements-recovery:{item.issue}:{revision or 'preview'}",
            execution_request=ExecutionRequest(
                AgentRole.PLANNER,
                AgentOperation.PLAN,
                SessionLifecycle.START_NEW,
            ),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _bounded_prompt_field(item, item.payload.get("issue_body", "")),
                "repository": item.repo,
                "repository_revision": revision,
            },
            parse=parse_recovered_requirements,
            descr="recover_requirements",
        )
        return JobRequest(job, on_done_state="REQUIREMENTS_RECOVERY_REVIEW_WAIT")

    if item.state == "REQUIREMENTS_RECOVERY_REVIEW_WAIT":
        proposal = item.payload.get("recovered_requirements")
        if not isinstance(proposal, RecoveredRequirements):
            return _retry_requirements_recovery(
                item,
                ctx,
                "requirements planner returned no valid proposal",
            )
        workspace = _prepare_planning_workspace(item, ctx)
        if isinstance(workspace, StageOutcome):
            return workspace
        revision = workspace.revision if workspace is not None else None
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=agent_provider(ctx, "plan-reviewer"),
            model=stage_model(ctx, "plan-reviewer", reviewer_model),
            prompt_builder=build_recovery_review_prompt,
            cwd=_planning_job_cwd(item, ctx, workspace),
            timeout_s=plan_reviewer_claude_timeout(),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLAN_REVIEWER,
            session_key=f"requirements-recovery-review:{item.issue}:{revision or 'preview'}",
            execution_request=ExecutionRequest(
                AgentRole.PLAN_REVIEWER,
                AgentOperation.PLAN_REVIEW,
                SessionLifecycle.START_NEW,
            ),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _bounded_prompt_field(item, item.payload.get("issue_body", "")),
                "proposal_json": recovered_requirements_json(proposal),
                "repository": item.repo,
                "repository_revision": revision or "",
            },
            parse=parse_recovery_review,
            descr="review_recovered_requirements",
        )
        return JobRequest(job, on_done_state="REQUIREMENTS_RECOVERY_APPLY")

    if item.state == "REQUIREMENTS_RECOVERY_APPLY":
        return _apply_requirements_recovery(item, ctx)
    return None


def _normalize_plan_comment(plan: str, *, revision: int | None = None) -> str:
    """Render the canonical plan comment with its opaque ownership marker."""
    return render_current_plan(plan, revision=revision or 1)


def _is_replan_entry(
    labels: Sequence[str],
    *,
    revision_already_published: bool,
) -> bool:
    """Read replan authorization from labels, never from review prose."""
    return STATE_PLAN_NO_GO in labels and not revision_already_published


def _load_planning_journal(
    item: WorkItem,
    ctx: StageContext,
    labels: Sequence[str],
) -> tuple[list[IssueComment], JournalSnapshot, bool, bool]:
    """Reconcile GitHub, hydrate the work item, and recover replan intent."""
    assert item.issue is not None  # noqa: S101 - on_enter validates the work item first
    comments = reconcile_plan_journal(item.issue, ctx.artifact_journal)
    snapshot = journal_snapshot(comments)
    if snapshot.current_plan:
        item.payload["plan_text"] = snapshot.current_plan
        item.payload["plan_revision"] = snapshot.revision
    revision_already_published = bool(
        snapshot.current_plan
        and snapshot.current_review_revision == snapshot.revision
        and is_pending_review(snapshot.current_review, revision=snapshot.revision)
    )
    is_replan_entry = _is_replan_entry(
        labels,
        revision_already_published=revision_already_published,
    )
    return (
        comments,
        snapshot,
        is_replan_entry,
        revision_already_published,
    )


def _plan_is_ready_for_verify(
    snapshot: JournalSnapshot,
    *,
    is_replan_entry: bool,
) -> bool:
    """Return whether restart may verify the canonical plan without another agent."""
    if is_replan_entry:
        return False
    return bool(snapshot.current_plan)


def _write_planning_entry_labels(
    issue_number: int,
    ctx: StageContext,
    labels: Sequence[str],
    *,
    is_replan_entry: bool,
    revision_already_published: bool,
    force_replan: bool = False,
) -> bool:
    """Durably establish the mutually-exclusive planning entry label."""
    expected_state = STATE_NEEDS_PLAN
    if force_replan and is_replan_entry:
        target, remove = apply_plan_state(STATE_PLAN_NO_GO)
        add = [target]
        expected_state = STATE_PLAN_NO_GO
        logger.info(
            "planning:%d: forced revision entry; add %s, remove %s",
            issue_number,
            add,
            remove,
        )
        ctx.github.edit_labels(
            issue_number,
            add=add,
            remove=remove,
        )
    elif force_replan:
        add, remove = enter_planning_transition()
        logger.info("planning:%d: forced entry swap; add %s, remove %s", issue_number, add, remove)
        ctx.github.edit_labels(
            issue_number,
            add=add,
            remove=remove,
        )
    elif STATE_PLAN_NO_GO in labels and revision_already_published:
        add, remove = enter_planning_transition()
        logger.info("planning:%d: entry swap; add %s, remove %s", issue_number, add, remove)
        ctx.github.edit_labels(
            issue_number,
            add=add,
            remove=remove,
        )
    elif is_replan_entry:
        # Keep state:plan-no-go authoritative until a revised canonical plan
        # has actually been published. This removes the crash window where a
        # needs-plan label plus stale rejected plan could be mistaken for a
        # fresh initial planning entry.
        live_labels = _open_issue_labels_for_transition(issue_number, ctx)
        return live_labels is not None and is_exclusive_plan_state(live_labels, STATE_PLAN_NO_GO)
    elif STATE_NEEDS_PLAN not in labels or set(labels).intersection(
        ALL_IMPLEMENTATION_STATE_LABELS
    ):
        add, remove = enter_planning_transition()
        logger.info(
            "planning:%d: entering initial planning; add %s, remove legacy states %s",
            issue_number,
            add,
            remove,
        )
        ctx.github.edit_labels(
            issue_number,
            add=add,
            remove=remove,
        )
    if ctx.dry_run:
        return True
    live_labels = _open_issue_labels_for_transition(issue_number, ctx)
    return live_labels is not None and is_exclusive_plan_state(live_labels, expected_state)


def _issue_snapshot_labels(data: object) -> list[str]:
    """Return normalized label names from one validated-enough issue snapshot."""
    if not isinstance(data, dict):
        return []
    return [
        str(label.get("name")) if isinstance(label, dict) else str(label)
        for label in data.get("labels", [])
        if isinstance(label, (dict, str))
    ]


def _require_issue_labels_for_transition(issue_number: int, ctx: StageContext) -> list[str]:
    """Read fresh label names when confirming a durable state transition."""
    return _issue_snapshot_labels(ctx.github.gh_issue_json(issue_number))


def _open_issue_labels_for_transition(
    issue_number: int,
    ctx: StageContext,
    *,
    allow_skip: bool = False,
) -> list[str] | None:
    """Return labels only while a transition readback remains non-terminal."""
    snapshot = ctx.github.gh_issue_json(issue_number)
    if not isinstance(snapshot, dict) or snapshot.get("number") != issue_number:
        return None
    state = snapshot.get("state")
    if not isinstance(state, str) or state.upper() != "OPEN":
        return None
    labels = _issue_snapshot_labels(snapshot)
    if not allow_skip and is_skipped(labels):
        return None
    return labels


def _mark_published_plan_pending_review(
    issue_number: int,
    ctx: StageContext,
    *,
    was_revision: bool,
) -> bool:
    """Transition a rejected plan only after its replacement is durable."""
    if was_revision:
        # A resumed follow-up may only write the label after a fresh shared
        # planning identity check. The preceding publication can be stale.
        journal_snapshot(ctx.artifact_journal.issue_comments(issue_number))
        add, remove = enter_planning_transition()
        ctx.github.edit_labels(
            issue_number,
            add=add,
            remove=remove,
        )
    live_labels = _open_issue_labels_for_transition(issue_number, ctx)
    return live_labels is not None and is_exclusive_plan_state(live_labels, STATE_NEEDS_PLAN)


def _no_progress_outcome(
    item: WorkItem,
    ctx: StageContext,
    *,
    reason: str,
    revision: int,
) -> StageOutcome:
    """Stop the item when planning produced no new plan."""
    logger.warning(
        "planning:%s: planning made no progress at revision %d: %s", item.issue, revision, reason
    )
    return StageOutcome(Disposition.FINISH_FAIL, "planning made no progress")


def _publish_candidate_plan(
    item: WorkItem,
    ctx: StageContext,
    *,
    requires_revision: bool,
) -> StageOutcome | None:
    """Publish one plan transaction and confirm its pending-review label state."""
    assert item.issue is not None  # noqa: S101 - caller validates the issue
    live = ctx.github.gh_issue_json(item.issue)
    if issue_outcome := _closed_issue_snapshot_outcome(item, ctx, live):
        return issue_outcome
    live_labels = _issue_snapshot_labels(live)
    if is_skipped(live_labels):
        return StageOutcome(Disposition.SKIP, "state:skip")
    try:
        publication = publish_plan_revision(
            item.issue,
            str(item.payload["plan_text"]),
            ctx.artifact_journal,
            require_change=requires_revision,
            forced_planning_epoch=bool(item.payload.get("forced_planning_epoch_started")),
        )
    except PlanRevisionOwnershipError:
        note = "plan is being worked by another pipeline item; ejected from queue"
        logger.info("planning:%d: %s", item.issue, note)
        return StageOutcome(Disposition.FINISH_PASS, note)
    item.payload["plan_text"] = publication.plan
    item.payload["plan_revision"] = publication.revision
    if publication.is_stuck:
        return _no_progress_outcome(
            item,
            ctx,
            reason=publication.no_progress_reason,
            revision=publication.revision,
        )
    item.payload["published_plan_pending_followup"] = {
        "plan": publication.plan,
        "revision": publication.revision,
        "was_revision": requires_revision,
    }
    item.payload.pop("requires_plan_revision", None)
    if not _mark_published_plan_pending_review(
        item.issue,
        ctx,
        was_revision=requires_revision,
    ):
        return StageOutcome(
            Disposition.RETRY,
            "exclusive needs-plan label was not confirmed",
        )
    item.payload.pop("published_plan_pending_followup", None)
    return None


def _resume_published_plan_followup(
    item: WorkItem,
    ctx: StageContext,
) -> StageOutcome | None:
    """Finish idempotent post-publication writes without republishing a plan."""
    assert item.issue is not None  # noqa: S101 - stage validates the issue
    pending_followup = item.payload.get("published_plan_pending_followup")
    if pending_followup is None:
        return None
    if not isinstance(pending_followup, dict):
        return StageOutcome(Disposition.FINISH_FAIL, "invalid plan publication receipt")
    plan = pending_followup.get("plan")
    revision = pending_followup.get("revision")
    was_revision = pending_followup.get("was_revision")
    if not (isinstance(plan, str) and isinstance(revision, int) and isinstance(was_revision, bool)):
        return StageOutcome(Disposition.FINISH_FAIL, "invalid plan publication receipt")
    if not _mark_published_plan_pending_review(
        item.issue,
        ctx,
        was_revision=was_revision,
    ):
        return StageOutcome(
            Disposition.RETRY,
            "exclusive needs-plan label was not confirmed",
        )
    item.payload.pop("published_plan_pending_followup", None)
    return None


def _verify_published_plan_state(item: WorkItem, ctx: StageContext) -> StageOutcome:
    """Confirm the issue remains eligible after its durable plan publication."""
    assert item.issue is not None  # noqa: S101 - stage validates the issue
    live = ctx.github.gh_issue_json(item.issue)
    if issue_outcome := _closed_issue_snapshot_outcome(item, ctx, live):
        return issue_outcome
    labels = _issue_snapshot_labels(live)
    if is_skipped(labels):
        return StageOutcome(Disposition.SKIP, "state:skip")
    if not is_exclusive_plan_state(labels, STATE_NEEDS_PLAN):
        return StageOutcome(
            Disposition.RETRY,
            "exclusive needs-plan label was not confirmed",
        )
    item.payload.pop("planning_main_refresh_complete", None)
    logger.info("planning:%d: plan verified; advancing", item.issue)
    return StageOutcome(Disposition.ADVANCE, "plan generated and verified")


def _plan_discovery_stop_outcome(
    item: WorkItem,
    ctx: StageContext,
    lookup: PlanDiscoveryResult,
) -> StageOutcome | None:
    """Convert a failed plan lookup into the stage outcome that preserves state."""
    if lookup.status is PlanDiscoveryStatus.READ_ERROR:
        reason = f"plan discovery read failed: {lookup.error}"
        issue_number = cast(int, item.issue)
        try:
            live = ctx.github.gh_issue_json(issue_number)
        except RuntimeError as exc:
            live = None
            reason = f"{reason}; terminal-state read failed: {exc}"
        if live is not None:
            if issue_outcome := _closed_issue_snapshot_outcome(item, ctx, live):
                return issue_outcome
            if is_skipped(_issue_snapshot_labels(live)):
                return StageOutcome(Disposition.SKIP, "state:skip")
        attempt = item.attempts.get("plan", 0) + 1
        item.attempts["plan"] = attempt
        budget = ctx.budget("plan")
        item.state = "VERIFY"
        item.payload["retry_delay_s"] = float(2 ** (attempt - 1))
        if attempt < budget:
            logger.warning(
                "planning:%d: %s; retry %d/%d",
                item.issue,
                reason,
                attempt,
                budget,
            )
            return StageOutcome(Disposition.RETRY, f"{reason}; retry {attempt}/{budget}")
        logger.warning(
            "planning:%d: %s; holding without changing the plan-review verdict after %d attempts",
            item.issue,
            reason,
            budget,
        )
        return StageOutcome(
            Disposition.BLOCKED,
            f"{reason}; holding without changing the plan-review verdict",
        )
    if lookup.status is PlanDiscoveryStatus.IDENTITY_CONFLICT:
        return StageOutcome(
            Disposition.BLOCKED,
            f"plan marker identity conflict: {lookup.error}",
        )
    return None


def _resume_published_plan_or_retry(
    item: WorkItem,
    ctx: StageContext,
) -> StageOutcome | None:
    """Resume a published plan and use the retry limit for successor conflicts."""
    try:
        return _resume_published_plan_followup(item, ctx)
    except CommentJournalReadError as exc:
        return _retry_incomplete_requirements_snapshot(
            item,
            ctx,
            f"plan publication follow-up had an error: {exc}",
        )


def _publish_candidate_plan_or_retry(
    item: WorkItem,
    ctx: StageContext,
    *,
    requires_revision: bool,
) -> StageOutcome | None:
    """Publish a candidate plan and use the retry limit for recovery conflicts."""
    try:
        return _publish_candidate_plan(item, ctx, requires_revision=requires_revision)
    except CommentJournalReadError as exc:
        return _retry_incomplete_requirements_snapshot(
            item,
            ctx,
            f"plan journal read had an error: {exc}",
        )


def _planner_agent_failure_outcome(item: WorkItem) -> StageOutcome | None:
    """Consume one planner execution failure without using discovery retries."""
    if not item.payload.pop("planner_agent_error_pending", False):
        return None
    retries = int(item.payload.get("planner_agent_error_retries", 0)) + 1
    item.payload["planner_agent_error_retries"] = retries
    cause = str(item.payload.get("planner_agent_error") or "unknown planner agent failure")
    reason = f"planner agent execution failed: {cause}"
    if retries > PLAN_AGENT_ERROR_RETRY_CAP:
        logger.error(
            "planning:%s: %s; exhausted after %d retries",
            item.issue,
            reason,
            PLAN_AGENT_ERROR_RETRY_CAP,
        )
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"{reason}; exhausted after {PLAN_AGENT_ERROR_RETRY_CAP} retries",
        )
    if is_prompt_size_failure(cause):
        item.session_ids.pop(AGENT_PLANNER, None)
        item.session_bindings.pop(AGENT_PLANNER, None)
        item.payload["planning_compact_prompt"] = True
    logger.warning(
        "planning:%s: %s; retry %d/%d",
        item.issue,
        reason,
        retries,
        PLAN_AGENT_ERROR_RETRY_CAP,
    )
    item.state = "PLAN_WAIT"
    return StageOutcome(
        Disposition.RETRY, f"{reason}; retry {retries}/{PLAN_AGENT_ERROR_RETRY_CAP}"
    )


def _record_planning_job_failure(item: WorkItem, result: JobResult) -> None:
    """Record a safe planner cause and log other job failures in place."""
    diagnostic = agent_failure_diagnostic(result.stderr_tail)
    if item.state == "PLAN_WAIT":
        detail = result.error or "planner agent execution failed"
        if diagnostic:
            detail = f"{detail}; diagnostic: {diagnostic}"
        cause = bounded_pipeline_diagnostic(detail, limit=500)
        item.payload["planner_agent_error"] = cause
        item.payload["planner_agent_error_pending"] = True
        logger.warning("planning:%s: job failed: %s", item.issue, cause)
        return
    if diagnostic:
        logger.warning(
            "planning:%s: job failed: %s; diagnostic: %s",
            item.issue,
            result.error,
            diagnostic,
        )
        return
    logger.warning("planning:%s: job failed: %s", item.issue, result.error)


def _clear_planner_agent_failure_state(item: WorkItem) -> None:
    """Clear planner execution failure state after a successful planner job."""
    if item.state != "PLAN_WAIT":
        return
    item.payload.pop("planner_agent_error_pending", None)
    item.payload.pop("planner_agent_error", None)
    item.payload.pop("planner_agent_error_retries", None)
    item.payload.pop("planning_compact_prompt", None)


def _verify_plan(item: WorkItem, ctx: StageContext) -> StageOutcome:
    """Publish or recover the candidate, then confirm the current plan and labels."""
    if failure_outcome := _planner_agent_failure_outcome(item):
        return failure_outcome
    assert item.issue is not None  # noqa: S101 - stage validates the issue
    followup_outcome = _resume_published_plan_or_retry(item, ctx)
    if followup_outcome:
        return followup_outcome

    lookup = ctx.artifact_journal.discover_plan(item.issue)
    if stop_outcome := _plan_discovery_stop_outcome(item, ctx, lookup):
        return stop_outcome

    initial_plan_found = lookup.status is PlanDiscoveryStatus.FOUND
    plan_text = item.payload.get("plan_text")
    requires_revision = bool(item.payload.get("requires_plan_revision"))
    awaiting_revision_candidate = requires_revision and plan_text is None
    posted_plan = False
    if plan_text is not None and (requires_revision or lookup.status is PlanDiscoveryStatus.ABSENT):
        logger.info("planning:%d: publishing plan revision", item.issue)
        publication_outcome = _publish_candidate_plan_or_retry(
            item,
            ctx,
            requires_revision=requires_revision,
        )
        if publication_outcome is not None:
            return publication_outcome
        posted_plan = True

    # The initial lookup only decides whether publication is necessary.  Do
    # not authorize the handoff from that stale snapshot: another actor can
    # create or delete the canonical comment while VERIFY is running.
    verified_lookup = ctx.artifact_journal.discover_plan(item.issue)
    if stop_outcome := _plan_discovery_stop_outcome(item, ctx, verified_lookup):
        return stop_outcome

    if not awaiting_revision_candidate and verified_lookup.status is PlanDiscoveryStatus.FOUND:
        return _verify_published_plan_state(item, ctx)

    plan_disappeared = posted_plan or (initial_plan_found and not awaiting_revision_candidate)
    if plan_disappeared:
        reason = "plan disappeared before verification"
    elif plan_text is None:
        reason = "planner produced no candidate plan text; no canonical plan was found"
    else:
        reason = "candidate plan publication did not produce a discoverable canonical plan"
    attempt = item.attempts.get("plan", 0) + 1
    item.attempts["plan"] = attempt
    budget = ctx.budget("plan")
    if attempt < budget:
        logger.warning(
            "planning:%d: %s; retry %d/%d",
            item.issue,
            reason,
            attempt,
            budget,
        )
        if plan_disappeared:
            item.payload["retry_delay_s"] = float(2 ** (attempt - 1))
        else:
            item.state = "PLAN_WAIT"
        return StageOutcome(Disposition.RETRY, f"{reason}; retry {attempt}/{budget}")
    logger.error("planning:%d: %s; exhausted after %d attempts", item.issue, reason, budget)
    return StageOutcome(Disposition.FINISH_FAIL, f"{reason}; exhausted after {budget} attempts")


def _planning_main_refresh_step(item: WorkItem, ctx: StageContext) -> StepResult | None:
    """Check the issue and fetch the latest origin main before source work."""
    if not item.issue:
        return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
    if item.payload.get("planning_main_refresh_error"):
        return StageOutcome(Disposition.FINISH_FAIL, "planning main fetch failed")
    if item.state == "ENTER" and item.payload.get("planning_main_refresh_pending"):
        return Continue(next_state="FETCH_MAIN_WAIT")
    if item.state == "FETCH_MAIN_WAIT":
        return JobRequest(
            GitJob(
                repo=item.repo,
                op="fetch_main",
                timeout_s=GIT_JOB_TIMEOUT_S,
                expected_repository=f"{ctx.org}/{item.repo}",
                kwargs={"cwd": ctx.paths.repo_root},
                descr="fetch main for plan update",
            ),
            on_done_state="ENTER",
        )
    return None


def _plan_wait_step(item: WorkItem, ctx: StageContext) -> StepResult:
    """Route to the worker-owned planning command or to the local plan job."""
    if advise_failure := _advise_wait_failure_outcome(item):
        return advise_failure
    try:
        setup = resolve_stage_setup(item, ctx)
    except StageProtocolError as exc:
        return StageOutcome(Disposition.FINISH_FAIL, str(exc))
    if setup is not None:
        return _worker_plan_step(item, ctx, setup.executor, setup.placement)
    if item.issue is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
    workspace = _prepare_planning_workspace(item, ctx)
    if isinstance(workspace, StageOutcome):
        return workspace
    logger.info("planning:%d: requesting plan job", item.issue)
    job = AgentJob(
        repo=item.repo,
        issue=item.issue,
        agent=agent_provider(ctx, "planner"),
        model=stage_model(ctx, "planner", planner_model),
        prompt_builder=build_plan_prompt,
        cwd=_planning_job_cwd(item, ctx, workspace),
        timeout_s=stage_timeout(
            ctx,
            "planner",
            lambda: adaptive_planner_claude_timeout(item.attempts.get("plan", 0)),
        ),
        workspace=workspace,
        sandbox="read-only",
        allowed_tools="Read,Glob,Grep",
        session_agent=AGENT_PLANNER,
        execution_request=ExecutionRequest(
            AgentRole.PLANNER, AgentOperation.PLAN, SessionLifecycle.START_NEW
        ),
        prompt_kwargs={
            "issue_number": item.issue,
            "issue_title": item.payload.get("issue_title", ""),
            "issue_body": _bounded_prompt_field(item, item.payload.get("issue_body", "")),
            "advise_findings": _bounded_prompt_field(item, item.payload.get("advise_findings", "")),
            "issue_history": _bounded_prompt_field(item, item.payload.get("issue_history", "")),
        },
        descr="plan",
    )
    return JobRequest(job, on_done_state="VERIFY")


class PlanningStage(Stage):
    """Stage for planning an issue: advise -> plan -> verify.

    State machine (doc section "2. planning"):

    - ENTER: route to ADVISE_WAIT (or PLAN_WAIT when advise is disabled).
    - ADVISE_WAIT: submit the advise agent job; findings land in
      ``item.payload["advise_findings"]``.
    - PLAN_WAIT: submit the plan agent job (planner session); plan text
      lands in ``item.payload["plan_text"]``; the plan comment posted by the
      pipeline is the durable artifact. Source-workspace preparation is
      bounded and timer-retried before either agent job is built.
    - VERIFY: confirm the current plan before ADVANCE. If a plan disappears,
      use timer retries to confirm it. If no plan was found or published,
      return to ``PLAN_WAIT``. Both retries use the ``plan`` budget and
      produce FINISH_FAIL at its limit.

    on_enter idempotency guards (re-housed from ``Planner._pr_coverage_skip``
    and the planner's tri-state plan discovery, all ordered at-or-past checks):

    - ``state:skip`` -> SKIP (checked BEFORE plan-go; skip wins over
      everything, even a contradictory plan-go, logging a WARNing — #1835)
    - already at-or-past ``state:plan-go`` -> ADVANCE (zero jobs)
    - freshly closed issue + exact merged closing PR -> FINISH_PASS
    - open issue + historic merged closing PR -> continue planning
    - open PR without plan-GO -> continue planning; the PR is not plan approval
    - unlabeled entry -> idempotent bare add of ``state:needs-plan``; entry
      carrying ``state:plan-no-go`` (or a stale ``state:plan-go``) after a
      plan_review fail-back -> ONE atomic ``edit_labels`` swap adding
      ``state:needs-plan`` and removing both siblings, so the labels-first
      plan-discovery gate can pass once a fresh plan comment is posted
      and the mutually-exclusive-label invariant holds (#1857)
    - plan comment already exists (``ctx.artifact_journal.discover_plan`` returns FOUND) ->
      fast-forward ``item.state`` to VERIFY so a restart mid-stage never
      redoes advise + plan (the base-protocol idempotency promise); the
      ``is_plan_review_go`` label check above stays the primary gate.
    """

    def on_enter(self, item: WorkItem, ctx: StageContext) -> StageOutcome | None:  # noqa: C901
        """Refresh labels and perform idempotent fast-forward checks.

        Args:
            item: The work item (must have an issue number).
            ctx: Stage context with the GitHub accessor.

        Returns:
            None to proceed with step(), or a StageOutcome to skip/finish.

        """
        if not item.issue:
            logger.warning("planning: work item has no issue number")
            return StageOutcome(Disposition.FINISH_FAIL, "no issue number")

        try:
            if issue_outcome := _closed_issue_entry_outcome(item, ctx):
                return issue_outcome
            labels = _require_issue_labels(item, ctx)
        except RuntimeError as exc:
            return _retry_incomplete_requirements_snapshot(item, ctx, str(exc))
        force_replan = (
            bool(getattr(ctx.config, "force", False))
            or bool(item.payload.get("update_plan_required"))
        ) and not bool(item.payload.get("forced_planning_epoch_started"))

        if pending_intent := _pending_wave_non_code_intent(item):
            return _resume_wave_non_code_intent(item, ctx, pending_intent)

        # A skip with no pending wave intent is operator-owned and absolute.
        # Check it before recovery evidence reads so an unavailable comment
        # journal cannot delay or defeat the operator's terminal decision. A
        # drifted loop-owned skip is removed only by the provenance-bound
        # retirement path above.
        if is_skipped(labels):
            if is_plan_go(labels):
                logger.warning(
                    "planning:%d: state:skip AND state:plan-go both present — "
                    "skip wins; see docs/runbooks/state-skip-revival.md if "
                    "this issue should be revived",
                    item.issue,
                )
            logger.info("planning:%d: state:skip; skipping", item.issue)
            return StageOutcome(Disposition.SKIP, "state:skip")

        # Derived automation artifacts in the issue body are not requirements.
        # Semantic tracker/obsolete candidates use the same two-model gate.
        # This check precedes plan-GO so stale approval cannot authorize a body
        # that is itself a copied plan or review.
        try:
            recovery_required = _refresh_requirements_recovery_context(item, ctx)
        except CommentJournalReadError as exc:
            return _retry_incomplete_requirements_snapshot(item, ctx, str(exc))
        except RuntimeError as exc:
            return _retry_incomplete_requirements_snapshot(item, ctx, str(exc))

        # Athena finalization seals one exact GO-reviewed planning epoch into
        # the issue body. Its self-verifying F digest is durable planning
        # authority even after the intermediate plan/review comments are
        # deleted, and --force must not reopen that completed epoch. Normalize
        # the loop-owned label so downstream restart routing remains ordinary.
        if item.payload.get("athena_finalized_plan"):
            finalized_state_current = _finalized_plan_state_is_current(labels)
            if not finalized_state_current:
                try:
                    finalized_state_confirmed = ctx.dry_run or _apply_recovery_state_label(
                        item,
                        ctx,
                        STATE_PLAN_GO,
                    )
                except RuntimeError as exc:
                    return _retry_incomplete_requirements_snapshot(
                        item,
                        ctx,
                        f"finalized plan-go normalization failed: {exc}",
                        preserve_finalized_authority=True,
                    )
                if not finalized_state_confirmed:
                    return _retry_incomplete_requirements_snapshot(
                        item,
                        ctx,
                        "finalized plan-go label was not confirmed",
                        preserve_finalized_authority=True,
                    )
            try:
                finalized_authority_current = _finalized_plan_authority_is_current(
                    item,
                    ctx.github.gh_issue_json(item.issue),
                    require_current_labels=not ctx.dry_run,
                )
            except RuntimeError as exc:
                return _retry_incomplete_requirements_snapshot(
                    item,
                    ctx,
                    f"finalized authority rebind failed: {exc}",
                    preserve_finalized_authority=True,
                )
            if not finalized_authority_current:
                return _retry_incomplete_requirements_snapshot(
                    item,
                    ctx,
                    "finalized body or labels changed during normalization",
                    preserve_finalized_authority=True,
                )
            record_summary_action(item, "finalized-plan-reused")
            logger.info("planning:%d: verified Athena finalized plan; advancing", item.issue)
            return StageOutcome(Disposition.ADVANCE, "Athena finalized plan already approved")

        if recovery_required:
            logger.info("planning:%d: requirements recovery required", item.issue)
            if item.state == "ENTER" and not item.payload.get("planning_main_refresh_complete"):
                item.payload["planning_main_refresh_pending"] = True
            return None

        # Fast-forward only from the sole confirmed plan state. A stale sibling
        # makes the label set contradictory and must never authorize work.
        if is_exclusive_plan_state(labels, STATE_PLAN_GO) and not force_replan:
            logger.info("planning:%d: already plan-go; advancing", item.issue)
            return StageOutcome(Disposition.ADVANCE, "plan already approved")

        # Entry label normalization. On the plan_review "nogo" fail-back the
        # issue carries state:plan-no-go and NEITHER sibling (apply_plan_verdict
        # ADDS no-go, removing needs-plan/plan-go). A bare add of needs-plan
        # would leave state:plan-no-go in place — violating the
        # mutually-exclusive invariant AND keeping the labels-first
        # plan-discovery gate stuck-False so VERIFY can never ADVANCE
        # (#1857). Swap atomically: add needs-plan, remove both siblings, in
        # ONE gh issue edit. Restores state:plan-no-go ──re-plan──▶ needs-plan.
        try:
            (
                comments,
                snapshot,
                is_replan_entry,
                revision_already_published,
            ) = _load_planning_journal(item, ctx, labels)
        except CommentJournalReadError as exc:
            logger.warning(
                "planning:%d: plan journal reconciliation read failed: %s",
                item.issue,
                exc,
            )
            return _retry_incomplete_requirements_snapshot(item, ctx, str(exc))
        if item.payload.get("requirements_recovered_comment") and STATE_PLAN_NO_GO in labels:
            # Recovery sets plan-no-go before it publishes its comment, so a plan
            # found now may predate the recovered requirements. Plan again.
            item.payload.pop("plan_text", None)
            item.payload.pop("plan_revision", None)
            item.payload.pop("issue_history", None)
            is_replan_entry = True
            revision_already_published = False
        if force_replan:
            if snapshot.forced_planning_epoch and not is_exclusive_plan_state(
                labels, STATE_PLAN_GO
            ):
                force_replan = False
                item.payload["forced_planning_epoch_started"] = True
                item.payload.pop("update_plan_required", None)
            else:
                # The journal remains durable history, but none of its current
                # epoch may fast-forward or seed the forced planner invocation.
                item.payload.pop("plan_text", None)
                item.payload.pop("plan_revision", None)
                item.payload.pop("issue_history", None)
                is_replan_entry = bool(snapshot.current_plan)
        if is_replan_entry:
            item.payload["requires_plan_revision"] = True
        if not _write_planning_entry_labels(
            item.issue,
            ctx,
            labels,
            is_replan_entry=is_replan_entry,
            revision_already_published=revision_already_published,
            force_replan=force_replan,
        ):
            return StageOutcome(
                Disposition.RETRY,
                "exclusive planning entry label was not confirmed",
            )
        if force_replan:
            item.payload.pop("planning_main_refresh_complete", None)
            item.payload["planning_main_refresh_pending"] = True
            item.payload["forced_planning_epoch_started"] = True
            item.payload.pop("update_plan_required", None)
            item.payload.pop("requirements_semantic_clear_digest", None)

        history = _planning_history(comments)
        if history and not force_replan:
            item.payload["issue_history"] = history

        # Restart fast-forward: journal reconciliation already found a current
        # plan, so re-entry must not redo advise + plan.
        # Jump straight to VERIFY; idempotent on repeated on_enter calls.
        if _plan_is_ready_for_verify(snapshot, is_replan_entry=is_replan_entry):
            logger.info(
                "planning:%d: plan comment already exists; fast-forward to VERIFY", item.issue
            )
            item.state = "VERIFY"
        elif (
            item.state == "ENTER"
            and not item.payload.get("planning_main_refresh_complete")
            # Placement route: the worker owns the checkouts and the refresh is
            # not a host-A requirement for the worker-owned planning command.
            and item.payload.get("_stage_placement") is None
        ):
            # Capture origin once before this planning epoch starts source work.
            item.payload["planning_main_refresh_pending"] = True

        return None  # proceed to step()

    def step(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Execute the next planning action for the item's current state.

        Args:
            item: The work item with current state.
            ctx: Stage context.

        Returns:
            Continue, JobRequest, or StageOutcome.

        """
        if refresh_step := _planning_main_refresh_step(item, ctx):
            return refresh_step
        assert item.issue is not None  # noqa: S101 - the refresh helper rejects a missing issue

        if item.state == "ENTER":
            if item.payload.get("requirements_recovery_required"):
                return Continue(next_state="REQUIREMENTS_RECOVERY_WAIT")
            if ctx.config.enable_advise:
                return Continue(next_state="ADVISE_WAIT")
            logger.info("planning:%d: advise disabled; skipping to plan", item.issue)
            return Continue(next_state="PLAN_WAIT")

        recovery_step = _requirements_recovery_step(item, ctx)
        if recovery_step is not None:
            return recovery_step

        if item.state == "ADVISE_WAIT":
            workspace = _prepare_planning_workspace(item, ctx)
            if isinstance(workspace, StageOutcome):
                return workspace
            logger.info("planning:%d: requesting advise job", item.issue)
            advise_job = AthenaSkillJob(
                request=AthenaSkillRequest(
                    kind="advise",
                    repo=item.repo,
                    issue=item.issue,
                    agent=agent_provider(ctx),
                    model=stage_model(ctx, "advise", advise_model),
                    cwd=_planning_job_cwd(item, ctx, workspace),
                    timeout_s=stage_timeout(ctx, "advise", advise_claude_timeout),
                    workspace=workspace,
                    payload={
                        "issue_number": item.issue,
                        "issue_title": item.payload.get("issue_title", ""),
                        "issue_body": item.payload.get("issue_body", ""),
                    },
                ),
                descr="advise",
            )
            return JobRequest(advise_job, on_done_state="PLAN_WAIT")

        if item.state == "PLAN_WAIT":
            return _plan_wait_step(item, ctx)

        if item.state == "VERIFY":
            return _verify_plan(item, ctx)

        logger.warning("planning:%d: unknown state %r", item.issue, item.state)
        return StageOutcome(Disposition.FINISH_FAIL, f"unknown state: {item.state}")

    def on_job_done(self, item: WorkItem, result: JobResult, ctx: StageContext) -> None:
        """Store job results on the item payload (state is still the WAIT state).

        Args:
            item: The work item to update.
            result: The job result from the worker pool.
            ctx: Stage context.

        """
        if item.state == "FETCH_MAIN_WAIT":
            revision = result.value.get("head_sha") if isinstance(result.value, dict) else None
            if (
                not result.ok
                or not isinstance(revision, str)
                or not re.fullmatch(r"[0-9a-f]{40}", revision)
            ):
                item.payload["planning_main_refresh_error"] = True
                return
            item.payload["_synced_default_branch_sha"] = revision
            item.payload.pop("planning_main_refresh_pending", None)
            item.payload["planning_main_refresh_complete"] = True
            return

        if not result.ok and (
            item.state == "ADVISE_WAIT"
            or item.state in {"REQUIREMENTS_RECOVERY_WAIT", "REQUIREMENTS_RECOVERY_REVIEW_WAIT"}
        ):
            _record_planning_wait_failure(item, result)
            return

        if not result.ok:
            _record_planning_job_failure(item, result)
            return

        _clear_planner_agent_failure_state(item)

        if result.value is not None:
            if item.state == "ADVISE_WAIT":
                if not isinstance(result.value, AthenaSkillResult) or not result.value.ok:
                    item.payload["athena_advise_error"] = "invalid Athena advise result"
                    return
                item.payload["advise_findings"] = result.value.context
                item.payload["athena_advise_receipt"] = result.value.receipt
                item.payload.pop("athena_advise_pre_agent_failure_retries", None)
            elif item.state == "PLAN_WAIT":
                item.payload["plan_text"] = result.value
            elif item.state == "REQUIREMENTS_RECOVERY_WAIT" and isinstance(
                result.value, RecoveredRequirements
            ):
                item.payload["recovered_requirements"] = result.value
                item.payload.pop("requirements_recovery_pre_agent_failure_retries", None)
            elif item.state == "REQUIREMENTS_RECOVERY_REVIEW_WAIT" and isinstance(
                result.value, RecoveryReview
            ):
                item.payload["requirements_recovery_review"] = result.value
                item.payload.pop("requirements_recovery_pre_agent_failure_retries", None)
