"""Plan-review stage: review, amend, and approve issue plans (issue #1814).

The single plan-review control flow as a pipeline stage
(docs/architecture.md §5.3 "plan_review" is the
binding contract). It fully owns the review/amend/learn loop that the legacy
planner review loop used to run before ``hephaestus-plan-issues`` was
re-pointed at the pipeline (#1820):

- States: ENTER -> REVIEW_WAIT -> EVAL -> AMEND_WAIT -> (loop) -> ADVANCE.
- Budgets: ``plan_review_iter`` = 3 (max review rounds per cycle),
  ``plan_cycles`` = 2 (max plan->review->amend cycles before giving up).
- Counter accounting: ``item.attempts["plan_review_iter"]`` is the
  PER-LIFETIME audit count (routing.py contract: attempts are never reset).
  The cycle-control counters are the CYCLE-RELATIVE
  ``item.payload["review_round"]`` and ``item.attempts["plan_cycles"]``.
  ``on_enter`` resets ``review_round`` whenever the item enters a new plan
  cycle (keyed on ``attempts["plan_cycles"]``). Cycle 2 therefore gets its
  full ``plan_review_iter`` reviews/amends and
  ``get_plan_loop_review_prompt`` always sees a 0-based iteration in
  ``0..plan_review_iter-1``; ``plan_cycles`` bounds the number of cycles.
- A real ordinary verdict (GO/NOGO) advances the cycle-relative
  ``payload["review_round"]`` in EVAL. ``attempts["plan_cycles"]`` advances
  only when a cycle's review rounds are exhausted. ERROR, unsupported, and
  missing verdicts never burn an iteration
  (the shared ``review_types.ReviewVerdict`` doctrine: "the reviewer never ran" must
  not be mistaken for a judgement, #911/#1554/#1794); they RETRY with
  labels untouched, bounded in-stage by
  ``item.payload["review_error_retries"]`` (cap
  ``REVIEW_ERROR_RETRY_CAP`` consecutive failures, reset on any real
  verdict or on entry into a new plan cycle, #1869). At the cap the item
  FINISH_FAILs — a reviewer-infrastructure
  failure is not fixed by replanning, so failing back to planning would
  only spend ``plan_cycles`` on more doomed reviews; labels stay untouched
  on the whole ERROR path. Invalid output keeps a bounded redacted diagnostic
  through its retry or terminal reason.
- An armed ``payload["stale_plan_recheck"]`` runs one out-of-cycle review
  when its ``plan_sha256`` matches the reviewed plan. A marker for a
  different plan is cleared before the ordinary review. The recheck verdict
  increments the lifetime ``plan_review_iter`` audit count one time. It does
  not increment ``payload["review_round"]`` or ``attempts["plan_cycles"]``.
  A recheck NOGO resets ``review_round`` to zero before ``AMEND_WAIT``, so
  the amended plan receives the full ordinary review cycle. A recheck GO
  keeps the current cycle counters and the handoff marker. Only ordinary
  review exhaustion produces ``plan_cycles_exhausted``.
- A configured reviewer provider or model change starts a fresh cycle from the
  durable plan and direct critique. It does not resume the old session or use a
  reviewer error retry. Genuine session loss keeps the bounded recovery path.
- Owned labels: ``state:plan-go`` (GO) and ``state:plan-no-go`` (NOGO)
  [durable]. GO/NOGO are
  computed by the shared pure ``state_labels.apply_plan_verdict`` and applied
  through one fail-closed, mutually-exclusive label transition.
- Verdict parsed IN-WORKER by :func:`parse_plan_review_verdict` from one exact
  final JSON verdict field
  (carried as the review job's ``parse`` callable). REVIEW_WAIT clears any
  stale ``payload["review_verdict"]`` at submission so a failed later round
  can never replay an earlier round's verdict.
- Prompt functions (imported, never re-authored):
  ``prompts/planning.py get_plan_loop_review_prompt``,
  ``prompts/planning.py get_plan_prompt`` (composed with the reviewer
  feedback block by :func:`build_amend_prompt` for amends, then
  upserted as the durable plan comment before the next review).
- Current plan and review comments are actor-owned canonical records. Restart
  repairs a missing pending review from the current plan before another job.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from subprocess import SubprocessError
from typing import Any, Final

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.agents.model_selection import AgentModelSelection, parse_model_selection
from hephaestus.agents.pi_session import AgentSessionBinding
from hephaestus.agents.runtime import agent_uses_configured_model_default
from hephaestus.agents.session_errors import AgentSessionLostError
from hephaestus.agents.workspace import WorkspaceBinding
from hephaestus.automation.agent_config import (
    AGENT_PLAN_REVIEWER,
    AGENT_PLANNER,
    plan_review_clarification_timeout,
    plan_reviewer_claude_timeout,
    planner_claude_timeout,
    planner_model,
    reviewer_model,
)
from hephaestus.automation.comment_identity import (
    CommentAliasConflictError,
)
from hephaestus.automation.current_plan import read_current_plan
from hephaestus.automation.observability import (
    STAGE_PLAN_REVIEW,
    emit_panel_aggregation_failure,
    emit_panel_aggregation_success,
    emit_panel_deadline_expiry,
    emit_panel_participant_failure,
    emit_panel_participant_retry,
    emit_panel_participant_success,
    emit_panel_publication,
    emit_panel_recovery,
    emit_panel_round_cancel,
    emit_panel_round_complete,
    emit_panel_round_start,
    normalize_failure_class,
)
from hephaestus.automation.pipeline.job_failures import (
    agent_failure_diagnostic,
    agent_failure_reason,
)
from hephaestus.automation.plan_decomposition import (
    WorkUnit,
    normalize_work_tree,
    topological_layers,
    tree_digest,
    work_tree_errors,
)
from hephaestus.automation.plan_review_session import (
    PlanReviewSessionLostError,
    PlanReviewStream,
    decomposition_generation_session_key,
    decomposition_review_session_key,
)
from hephaestus.automation.prompts._shared import (
    bounded_prompt_field as _bounded_prompt_field,
    fence_content,
    is_prompt_size_failure,
)
from hephaestus.automation.prompts.planning import (
    get_plan_decomposition_prompt,
    get_plan_decomposition_review_prompt,
    get_plan_loop_review_prompt,
    get_plan_review_aggregate_prompt,
)
from hephaestus.automation.protocol import (
    PLAN_REVIEW_CANONICAL_MARKER,
)
from hephaestus.automation.review_contracts import (
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewRequest,
    ParticipantReviewResult,
    ReviewSourceSnapshot,
)
from hephaestus.automation.review_journal import (
    MAX_CURRENT_REVISION_CONTEXT_CHARS,
    CommentJournalReadError,
    IssueComment,
    JournalSnapshot,
    PlanDiscoveryStatus,
    complete_current_plan_context,
    current_plan_context,
    is_pending_review,
    journal_snapshot,
    parse_plan_review_state,
    plan_fingerprint,
    render_current_review,
)
from hephaestus.automation.review_panel import (
    ReviewPanel,
    ReviewPanelDeadlineError,
    ReviewPanelError,
)
from hephaestus.automation.review_types import ReviewVerdict
from hephaestus.automation.state_labels import (
    STATE_NEEDS_PLAN,
    STATE_PLAN_GO,
    STATE_PLAN_NO_GO,
    STATE_SKIP,
    apply_plan_verdict,
    enter_planning_transition,
    is_exclusive_plan_state,
)
from hephaestus.git.source_worktree import SourceWorkspacePreparationError
from hephaestus.prompts import PromptCatalog

from ...coordinator_sessions import agent_session_lifecycle
from ...diagnostics import bounded_pipeline_diagnostic, redact_diagnostic_text
from ...github_jobs import (
    DecompositionChildLabelsApplied,
    DecompositionChildLabelsRequest,
    DecompositionChildrenCreated,
    DecompositionChildrenRequest,
    DecompositionParentTransitioned,
    DecompositionParentTransitionRequest,
    FrozenJson,
)
from ...panel_recovery import emit_panel_incompatible_once
from ...plan_journal import (
    DecompositionBindings,
    DecompositionIntent,
    DecompositionReviewReceipt,
    DecompositionSeal,
    DecompositionTransitionReceipt,
    plan_nogo_count,
    plan_nogo_records,
    publish_decomposition_bindings,
    publish_decomposition_draft,
    publish_decomposition_intent,
    publish_decomposition_review_receipt,
    publish_decomposition_seal,
    publish_decomposition_transition,
    publish_plan_revision,
    reconcile_plan_journal,
    recover_decomposition_bindings,
    recover_decomposition_draft,
    recover_decomposition_intent,
    recover_decomposition_seal,
    recover_decomposition_transition,
    render_decomposition_summary_body,
    requirements_epoch,
)
from ...stage_base import (
    AgentJob,
    Continue,
    Disposition,
    GitHubJob,
    JobRequest,
    JobResult,
    Stage,
    StageContext,
    StageOutcome,
    StepResult,
    WorkItem,
    _require_issue_labels,
    _worktree_path,
    agent_provider,
    planning_source_workspace_binding,
    records_retry_exceeded_cap,
    stage_model,
    stage_network_deadline,
    stage_timeout,
)
from ..planning import (
    _finalized_plan_authority_is_current,
    _finalized_plan_state_is_current,
    build_plan_prompt,
)


def _review_job_cwd(
    item: WorkItem,
    ctx: StageContext,
    workspace: WorkspaceBinding | None,
) -> Path:
    """Return the prepared lane, or the configured checkout for a preview."""
    return workspace.cwd if workspace is not None else _worktree_path(item, ctx)


_TRANSIENT_LOCK_RETRY_BUDGET = 6


_MODEL_SELECTION_FORMAT = 1


def _durable_reviewer_selection(provider: str, model: str) -> tuple[str, dict[str, object]]:
    """Split a direct-provider selection into JSON-safe journal fields."""
    if agent_uses_configured_model_default(provider):
        selection = parse_model_selection(model)
        return selection.model, {
            "model_selection_format": _MODEL_SELECTION_FORMAT,
            "reasoning_effort": selection.reasoning_effort,
        }
    return model, {}


def _panel_stream_config(policy: Any, role: str) -> dict[str, object]:
    """Return the durable stream fingerprint for one panel role.

    Provider and model alone cannot express a roster change, so every stream
    records the full participant roster. The aggregate stream also records the
    aggregator selection so an aggregator change starts a fresh aggregate.
    """
    config: dict[str, object] = {
        "panel_roster": [
            {
                "slot_key": slot.slot_key,
                "agent": slot.selection.agent,
                "model": slot.selection.model,
                "thinking": slot.selection.thinking,
            }
            for slot in policy.reviewers
        ]
    }
    if role == "aggregate":
        config["panel_aggregator"] = {
            "agent": policy.aggregator.agent,
            "model": policy.aggregator.model,
            "thinking": policy.aggregator.thinking,
        }
    return config


def _restore_reviewer_selection(
    provider: str,
    model: str,
    reviewer_config: dict[str, object],
) -> str:
    """Restore structured direct-provider model metadata from the journal."""
    if agent_uses_configured_model_default(provider):
        if reviewer_config.get("model_selection_format") != _MODEL_SELECTION_FORMAT:
            raise PlanReviewSessionLostError("reviewer model selection format is invalid")
        effort = reviewer_config.get("reasoning_effort", "")
        if not isinstance(effort, str):
            raise PlanReviewSessionLostError("reviewer reasoning effort is invalid")
        return AgentModelSelection(model, effort)
    return model


logger = logging.getLogger(__name__)

# In-memory mini-states (stage-local strings, never GitHub labels).
ENTER = "ENTER"
REVIEW_WAIT = "REVIEW_WAIT"
EVAL = "EVAL"
AMEND_WAIT = "AMEND_WAIT"
FEEDBACK_WAIT = "FEEDBACK_WAIT"

#: Non-blocking severity findings inside one GO review (comet#5394 shape:
#: "Verdict: GO (with the two medium changes above)"). The review rubric
#: forces state:plan-no-go for critical/major findings, so severity-tagged
#: findings under a GO are exactly the accepted-with-feedback signal that
#: drives the one bounded final planner integration pass (#3643).
_GO_FEEDBACK_RE = re.compile(r"(?im)^(?:[-*]\s*)?(?:critical|major|medium|low|minor):\s")

#: Payload key that records the accepted review's findings for the
#: implementation prompt (non-blocking block) and the integration pass.
_PLAN_REVIEW_FINDINGS = "plan_review_findings"

#: Payload guard: the final planner integration pass runs at most once per
#: item lifetime. Set before the pass is requested so a restart cannot
#: mint a second pass.
_PLAN_FEEDBACK_INTEGRATED = "plan_feedback_integrated"

#: Max CONSECUTIVE reviewer-infrastructure failures (ERROR verdicts or
#: failed/valueless review jobs) tolerated before the item FINISH_FAILs.
#: Bounds the in-stage ERROR retry loop without burning ``plan_review_iter``
#: or stamping labels (#911). Reset whenever a real verdict arrives.
REVIEW_ERROR_RETRY_CAP = 2

#: Payload key: an amend job that failed and needs a bounded retry instead of
#: re-entering the review panel with the previous completed verdict.
_AMEND_JOB_INFLIGHT = "_amend_job_inflight"
_AMEND_JOB_ERROR = "amend_job_error"
_AMEND_COMPACT_PROMPT = "amend_compact_prompt"
_REVIEW_COMPACT_PROMPT = "review_compact_prompt"
_AMEND_PUBLICATION_APPLIED = "_amend_publication_applied"
_AMEND_PUBLICATION_PENDING = "_amend_publication_pending"
_PROMPT_FIELD_CHAR_LIMIT = 60_000
_COMPACT_PROMPT_FIELD_CHAR_LIMIT = 16_000

#: Max bounded verdict-clarification re-asks for one reviewer response that
#: carries review text but no final verdict field (#3823). Each re-ask
#: states the exact required format and shows the invalid text as an example
#: of what not to return. After the last re-ask the item fails as malformed
#: reviewer output, never as ``plan_no_go``.
REVIEW_VERDICT_CLARIFICATION_ATTEMPTS = 3

#: Payload key: count of verdict-clarification re-asks already requested for
#: the current reviewer response. Reset on any real verdict or new plan cycle.
_REVIEW_VERDICT_CLARIFICATION_KEY = "review_verdict_followup_attempt"

#: Payload key: the first malformed reviewer response that carried prose.
#: Later clarification responses are short classifications, so the accepted
#: review keeps this body (#3823).
_ORIGINAL_REVIEW_TEXT_KEY = "plan_review_original_text"

#: Prefix for a terminal plan-review failure caused by reviewer output that
#: never carried a final verdict field. Operators can tell it from ``plan_no_go``.
MALFORMED_REVIEWER_OUTPUT_PREFIX = "reviewer_output_malformed"

#: Max CONSECUTIVE source-workspace preparation failures before an agent runs.
#: These failures are infrastructure, so they use this budget instead of the
#: review verdict, model fallback, or decomposition generation-round budgets.
PRE_AGENT_FAILURE_RETRY_CAP = 2

#: The convergence trigger: decomposition starts after this many confirmed
#: real NOGO records in one requirements epoch (issue #2982).
NOGO_DECOMPOSITION_THRESHOLD: Final[int] = 5

# --- Decomposition state machine (issue #2982) -----------------------------
# Stage-local mini-states, never GitHub labels. The decomposition flow runs
# inside the plan-review stage: generation -> independent review -> sealed
# tree -> host-owned GitHub mutations -> coordinator admission.
DECOMP_GEN_WAIT = "DECOMP_GEN_WAIT"
DECOMP_GEN_EVAL = "DECOMP_GEN_EVAL"
DECOMP_REVIEW_WAIT = "DECOMP_REVIEW_WAIT"
DECOMP_REVIEW_EVAL = "DECOMP_REVIEW_EVAL"
DECOMP_CHILDREN_WAIT = "DECOMP_CHILDREN_WAIT"
DECOMP_CHILDREN_EVAL = "DECOMP_CHILDREN_EVAL"
DECOMP_PARENT_WAIT = "DECOMP_PARENT_WAIT"
DECOMP_PARENT_EVAL = "DECOMP_PARENT_EVAL"
DECOMP_LABELS_WAIT = "DECOMP_LABELS_WAIT"
DECOMP_LABELS_EVAL = "DECOMP_LABELS_EVAL"

#: Bounded model rounds (generation or independent review) before the stage
#: gives up and applies the operator-owned blocked path (#2982).
DECOMPOSITION_MODEL_ROUNDS: Final[int] = 3

#: Bounded retries for a failed decomposition GitHub job before fail closed.
DECOMPOSITION_GITHUB_RETRIES: Final[int] = 2

#: The generated-child same-run deferral reason (issue #2982).
GENERATED_CHILD_DEFERRAL: Final[str] = "generated-child decomposition deferred to a later run"

_DECOMP_TRIGGER_KEY = "decomposition_trigger"
_DECOMP_INTENT_KEY = "decomposition_intent"
_DECOMP_OUTPUT_KEY = "decomposition_output"
_DECOMP_DRAFT_KEY = "decomposition_draft"
_DECOMP_DRAFT_DIGEST_KEY = "decomposition_draft_digest"
_DECOMP_REJECTED_KEY = "decomposition_rejected_draft"
_DECOMP_ERRORS_KEY = "decomposition_validation_errors"
_DECOMP_GEN_ROUNDS_KEY = "decomposition_generation_rounds"
_DECOMP_REVIEW_OUTPUT_KEY = "decomposition_review_output"
_DECOMP_REVIEW_ROUNDS_KEY = "decomposition_review_rounds"
_DECOMP_FINDINGS_KEY = "decomposition_review_findings"
_DECOMP_CHILDREN_JOB_KEY = "decomposition_children_created"
_DECOMP_CHILDREN_RETRIES_KEY = "decomposition_children_retries"
_DECOMP_PARENT_JOB_KEY = "decomposition_parent_transition"
_DECOMP_PARENT_RETRIES_KEY = "decomposition_parent_retries"
_DECOMP_LABELS_JOB_KEY = "decomposition_child_labels"
_DECOMP_LABELS_RETRIES_KEY = "decomposition_labels_retries"
_DECOMP_CHILDREN_KEY = "decomposition_children"
_DECOMP_EPOCH_KEY = "decomposition_requirements_epoch"

_DECOMPOSITION_REVIEW_GO_PREFIX = "decomposition-review: GO"

_REVIEWED_PLAN_COMMENT_BODY = "reviewed_plan_comment_body"

#: Panel-mode payload keys. A configured ``plan_review_panel`` runs one
#: sequential independent-review round through the shared panel controller.
_PANEL_STATE_KEY = "plan_review_panel_state"
_PANEL_ROUND_ID_KEY = "plan_review_panel_round_id"
_PANEL_ROUND_REPORTED_KEY = "plan_review_panel_round_reported"
_PANEL_CANCEL_REPORTED_KEY = "plan_review_panel_cancel_reported"
_PANEL_COMPLETE_REPORTED_KEY = "plan_review_panel_complete_reported"
_PANEL_INCOMPATIBLE_REPORTED_KEY = "plan_review_panel_incompatible_reported"
_PANEL_CURRENT_KEY = "plan_review_panel_current"
_PANEL_RAW_KEY = "plan_review_panel_raw"
_PANEL_FAILURE_KEY = "plan_review_panel_failure"
_PANEL_CLARIFICATION_KEY = "plan_review_panel_clarification"
_PANEL_CONTEXT_LIMIT: Final[int] = 180_000


def _fleet_sealed_plan_outcome(item: WorkItem, ctx: StageContext) -> StageOutcome:
    """Accept a recorded worker-sealed plan without a raw body re-read."""
    if item.issue is None:
        return StageOutcome(Disposition.BLOCKED, "fleet_finalized_plan_changed")
    if not item.payload.get("_stage_plan_recorded"):
        return _fleet_finalized_plan_outcome(item, ctx)
    digest = item.payload.get("_fleet_plan_sha256")
    result_ref = item.payload.get("_fleet_plan_result_ref")
    result_digest = item.payload.get("_fleet_plan_result_digest")
    if (
        not isinstance(digest, str)
        or not digest
        or not isinstance(result_ref, str)
        or not result_ref
        or not isinstance(result_digest, str)
        or not result_digest
    ):
        return StageOutcome(Disposition.BLOCKED, "fleet_finalized_plan_changed")
    # The plan-review stage owns the plan labels. A worker-sealed plan is
    # admitted by reference and deliberately bypasses the reviewer turn; the
    # design record documents that decision. The label write stays here.
    ctx.github.edit_labels(
        item.issue,
        add=[STATE_PLAN_GO],
        remove=[STATE_NEEDS_PLAN, STATE_PLAN_NO_GO],
    )
    if not is_exclusive_plan_state(_require_issue_labels(item, ctx), STATE_PLAN_GO):
        return StageOutcome(Disposition.RETRY, "plan-go label was not confirmed")
    logger.info("plan_review:%d: accepted the sealed worker plan result; advancing", item.issue)
    return StageOutcome(Disposition.ADVANCE, "Admitted worker plan result remains sealed")


def _fleet_finalized_plan_outcome(item: WorkItem, ctx: StageContext) -> StageOutcome:
    """Check the admitted sealed plan through its existing authenticated reader."""
    if item.issue is None:
        return StageOutcome(Disposition.BLOCKED, "fleet_finalized_plan_changed")
    current = read_current_plan(item.issue, ctx.artifact_journal)
    body = current.plan.plan_text
    expected_body = item.payload.get("plan_text") or item.payload.get("issue_body")
    if (
        not current.finalized_body
        or current.plan.status is not PlanDiscoveryStatus.FOUND
        or not isinstance(body, str)
        or body != expected_body
        or hashlib.sha256(body.encode()).hexdigest() != item.payload.get("_fleet_plan_sha256")
    ):
        return StageOutcome(Disposition.BLOCKED, "fleet_finalized_plan_changed")
    return StageOutcome(Disposition.ADVANCE, "Admitted finalized plan remains approved")


@dataclass(frozen=True)
class _AcceptedPlanReview:
    """Keep one review identity and its publication progress."""

    verdict: ReviewVerdict
    revision: int
    plan_comment_body: str
    charged_round: int | None = None
    comment_published: bool = False
    label_proposed: bool = False


def _stale_plan_recheck_armed_for(item: WorkItem, plan_comment_body: str) -> bool:
    """Return whether the stale-plan marker targets this exact plan.

    Clear a marker that names a different plan, so an old marker cannot
    classify one ordinary review round of the next plan as a recheck.
    """
    marker = item.payload.get("stale_plan_recheck")
    if marker is None:
        return False
    plan_sha256 = marker.get("plan_sha256") if isinstance(marker, dict) else None
    if (
        isinstance(plan_sha256, str)
        and plan_sha256
        and plan_sha256 == plan_fingerprint(plan_comment_body)
    ):
        return True
    item.payload.pop("stale_plan_recheck", None)
    if item.issue is not None:
        logger.info(
            "plan_review:%d: cleared stale-plan recheck marker for a different plan",
            item.issue,
        )
    return False


def _record_pre_agent_failure(item: WorkItem, prefix: str, result: JobResult) -> None:
    """Record one workspace failure that happened before an agent session."""
    item.payload[f"{prefix}_pre_agent_failure_pending"] = True
    item.payload[f"{prefix}_pre_agent_failure_kind"] = result.pre_agent_failure
    item.payload[f"{prefix}_pre_agent_failure_error"] = bounded_pipeline_diagnostic(
        result.error or "source workspace operation failed",
        limit=500,
    )
    logger.warning(
        "plan_review:%s: %s pre-agent failure: %s",
        item.issue,
        prefix.replace("_", " "),
        result.error,
    )


def _pre_agent_failure_parts(item: WorkItem, prefix: str) -> tuple[str, str]:
    """Pop and return the bounded kind and cause of a recorded pre-agent failure."""
    item.payload.pop(f"{prefix}_pre_agent_failure_pending", None)
    kind = str(item.payload.pop(f"{prefix}_pre_agent_failure_kind", "") or "")
    cause = str(
        item.payload.pop(f"{prefix}_pre_agent_failure_error", "")
        or "source workspace operation failed"
    )
    return kind, cause


def _review_pre_agent_failure_outcome(item: WorkItem) -> StageOutcome | None:
    """Consume a review job that failed before any reviewer session existed."""
    if not item.payload.get("review_pre_agent_failure_pending"):
        return None
    kind, cause = _pre_agent_failure_parts(item, "review")
    if kind == "source_workspace_ownership":
        reason = f"review source workspace ownership unavailable: {cause}"
        logger.error("plan_review:%s: %s", item.issue, reason)
        return StageOutcome(Disposition.FINISH_FAIL, reason)
    retries = int(item.payload.get("review_pre_agent_failure_retries", 0)) + 1
    item.payload["review_pre_agent_failure_retries"] = retries
    reason = f"review source workspace preparation failed: {cause}"
    if retries > PRE_AGENT_FAILURE_RETRY_CAP:
        logger.error(
            "plan_review:%s: %s; exhausted after %d retries",
            item.issue,
            reason,
            PRE_AGENT_FAILURE_RETRY_CAP,
        )
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"{reason}; exhausted after {PRE_AGENT_FAILURE_RETRY_CAP} retries",
        )
    logger.warning(
        "plan_review:%s: %s; retry %d/%d",
        item.issue,
        reason,
        retries,
        PRE_AGENT_FAILURE_RETRY_CAP,
    )
    item.state = REVIEW_WAIT
    return StageOutcome(
        Disposition.RETRY,
        f"{reason}; retry {retries}/{PRE_AGENT_FAILURE_RETRY_CAP}",
    )


def _decomposition_pre_agent_failure_outcome(item: WorkItem) -> StageOutcome | Continue | None:
    """Consume a generation job that never reached the agent."""
    if not item.payload.get("decomposition_pre_agent_failure_pending"):
        return None
    kind, cause = _pre_agent_failure_parts(item, "decomposition")
    rounds = int(item.payload.get(_DECOMP_GEN_ROUNDS_KEY, 0))
    item.payload[_DECOMP_GEN_ROUNDS_KEY] = max(0, rounds - 1)
    if kind == "source_workspace_ownership":
        reason = f"decomposition source workspace ownership unavailable: {cause}"
        logger.error("plan_review:%s: %s", item.issue, reason)
        return StageOutcome(Disposition.FINISH_FAIL, reason)
    retries = int(item.payload.get("decomposition_pre_agent_failure_retries", 0)) + 1
    item.payload["decomposition_pre_agent_failure_retries"] = retries
    reason = f"decomposition source workspace preparation failed: {cause}"
    if retries > PRE_AGENT_FAILURE_RETRY_CAP:
        logger.error(
            "plan_review:%s: %s; exhausted after %d retries",
            item.issue,
            reason,
            PRE_AGENT_FAILURE_RETRY_CAP,
        )
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"{reason}; exhausted after {PRE_AGENT_FAILURE_RETRY_CAP} retries",
        )
    logger.warning(
        "plan_review:%s: %s; retry %d/%d",
        item.issue,
        reason,
        retries,
        PRE_AGENT_FAILURE_RETRY_CAP,
    )
    item.payload["retry_delay_s"] = 2.0
    return Continue(next_state=DECOMP_GEN_WAIT)


def _reviewer_failure(item: WorkItem, reason: str) -> StageOutcome:
    """Bound consecutive reviewer failures without charging a plan revision."""
    retries = int(item.payload.get("review_error_retries", 0)) + 1
    item.payload["review_error_retries"] = retries
    cause = item.payload.get("review_provider_error")
    detail = f"{reason}: {cause}" if cause and cause != reason else reason
    if retries > REVIEW_ERROR_RETRY_CAP:
        logger.error("plan_review:%s: reviewer failures exhausted: %s", item.issue, detail)
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"reviewer error retries exhausted ({detail})",
        )
    logger.warning(
        "plan_review:%s: %s; retry %d/%d",
        item.issue,
        detail,
        retries,
        REVIEW_ERROR_RETRY_CAP,
    )
    item.state = REVIEW_WAIT
    return StageOutcome(Disposition.RETRY, detail)


def _selected_reviewer_model(item: WorkItem, ctx: StageContext) -> str:
    """Return the active override or the configured reviewer model."""
    if "review_model_override" in item.payload:
        return str(item.payload["review_model_override"])
    return stage_model(ctx, "plan-reviewer", reviewer_model)


def _provider_failure_outcome(item: WorkItem, ctx: StageContext) -> StageOutcome:
    """Try each remaining reviewer model, then hold without a verdict label."""
    cause = str(item.payload.get("review_provider_error") or "unknown provider error")
    if "review_fallback_models" in item.payload:
        remaining = [str(model) for model in item.payload["review_fallback_models"]]
    else:
        primary = _selected_reviewer_model(item, ctx)
        seen = {parse_model_selection(primary)}
        remaining = []
        for candidate in ("",):
            selection = parse_model_selection(candidate)
            if selection not in seen:
                seen.add(selection)
                remaining.append(candidate)
    if not remaining:
        logger.error(
            "plan_review:%s: reviewer provider unavailable after the provider default; "
            "holding for operator recovery: %s",
            item.issue,
            cause,
        )
        return StageOutcome(
            Disposition.BLOCKED,
            f"review provider unavailable after provider default: {cause}",
        )

    selected = remaining.pop(0)
    item.payload["review_model_override"] = selected
    item.payload["review_fallback_models"] = remaining
    if item.issue is not None:
        ctx.plan_review_session_resets.add(item.issue)
    item.state = REVIEW_WAIT
    logger.warning(
        "plan_review:%s: reviewer provider failed: %s; retrying with %s",
        item.issue,
        cause,
        selected or "the provider default model",
    )
    return StageOutcome(
        Disposition.RETRY,
        f"review provider unavailable; retrying with {selected or 'provider default'}: {cause}",
    )


def _missing_plan_admission_outcome(
    item: WorkItem,
    labels: Sequence[str],
) -> StageOutcome:
    """Route a missing canonical plan without changing stale GO authority."""
    assert item.issue is not None  # noqa: S101 - admission validates the issue
    if is_exclusive_plan_state(labels, STATE_PLAN_GO):
        logger.warning(
            "plan_review:%d: approved canonical plan missing at admission; "
            "forcing a new planning epoch",
            item.issue,
        )
        return _clear_stale_failback_marker(
            item, StageOutcome(Disposition.FAIL_BACK, "plan_changed")
        )
    item.payload.pop("plan_text", None)
    item.payload.pop("plan_revision", None)
    item.payload.pop(_REVIEWED_PLAN_COMMENT_BODY, None)
    item.payload.pop("prior_review", None)
    logger.warning(
        "plan_review:%d: canonical plan missing at admission; replanning",
        item.issue,
    )
    return _clear_stale_failback_marker(item, StageOutcome(Disposition.FAIL_BACK, "plan_missing"))


def _finalized_plan_admission_outcome(
    item: WorkItem,
    ctx: StageContext,
    labels: Sequence[str],
) -> StageOutcome | None:
    """Admit a durable Athena finalized plan whose plan comments are gone (#3665).

    Planning seals one accepted GO planning epoch into the issue body, and
    that finalize record is durable planning authority even after the
    intermediate plan/review comments are deleted. When this stage re-enters
    (for example after a loop restart re-seeds the item) and the comment
    journal no longer carries the plan, the finalized authority must advance
    instead of forcing a new planning epoch. Otherwise planning fast-forwards
    on the same seal, this stage fails back again, and the two stages
    ping-pong while every restart re-seed resets the fail-back counter.

    Fail-closed: a missing finalize marker, a non-current label state (an
    operator ``state:skip`` always wins), or any live body or label drift
    falls through to the ordinary missing-plan admission.
    """
    if not item.payload.get("athena_finalized_plan"):
        return None
    if not _finalized_plan_state_is_current(labels):
        return None
    assert item.issue is not None  # noqa: S101 - on_enter validates the issue
    try:
        authority_current = _finalized_plan_authority_is_current(
            item,
            ctx.github.gh_issue_json(item.issue),
            require_current_labels=not ctx.dry_run,
        )
    except RuntimeError as exc:
        logger.warning(
            "plan_review:%d: finalized authority rebind failed: %s",
            item.issue,
            exc,
        )
        return None
    if not authority_current:
        logger.warning(
            "plan_review:%d: finalized plan authority drifted; replanning",
            item.issue,
        )
        return None
    item.payload.pop("plan_text", None)
    item.payload.pop("plan_revision", None)
    item.payload.pop(_REVIEWED_PLAN_COMMENT_BODY, None)
    item.payload.pop("prior_review", None)
    logger.info(
        "plan_review:%d: Athena finalized plan remains approved; advancing",
        item.issue,
    )
    return StageOutcome(Disposition.ADVANCE, "Athena finalized plan remains approved")


_PLAN_REVIEW_LABELS = {
    STATE_PLAN_GO: "GO",
    STATE_PLAN_NO_GO: "NOGO",
}


def _plan_is_oversized(comments: Sequence[IssueComment]) -> bool:
    """Return whether the complete current plan cannot fit the amendment budget.

    The lossless-size trigger renders the complete normalized plan without the
    amendment truncation and compares it with
    ``MAX_CURRENT_REVISION_CONTEXT_CHARS`` (issue #2982).
    """
    return len(complete_current_plan_context(comments)) > MAX_CURRENT_REVISION_CONTEXT_CHARS


def _issue_body(item: WorkItem) -> str:
    """Return the authoritative issue body carried by the work item."""
    body = item.payload.get("issue_body")
    return body if isinstance(body, str) else ""


def _nogo_findings(item: WorkItem) -> tuple[str, ...]:
    """Return the bounded unresolved findings carried by the prior review."""
    review = item.payload.get("prior_review")
    if not isinstance(review, str) or not review.strip():
        return ()
    return (review.strip()[:500],)


def recorded_at() -> str:
    """Return the durable record timestamp for one publication."""
    return datetime.now(UTC).isoformat()


def decomposition_required(
    item: WorkItem,
    comments: Sequence[IssueComment],
    *,
    epoch: str | None = None,
) -> str | None:
    """Return the decomposition trigger name, or None when the plan still amends.

    Triggers (issue #2982):

    - ``lossless-size``: the complete plan cannot fit the amendment context
      budget and at least one real NOGO is confirmed for the epoch (a first
      review can still approve the large plan).
    - ``convergence``: five confirmed real NOGO records exist for the epoch.

    Infrastructure failures never persist a record, so they never count.
    """
    epoch = epoch or requirements_epoch(_issue_body(item))
    count = plan_nogo_count(comments, epoch)
    if count >= NOGO_DECOMPOSITION_THRESHOLD:
        return "convergence"
    if count >= 1 and _plan_is_oversized(comments):
        return "lossless-size"
    return None


def parent_requirement_texts(issue_body: str) -> tuple[str, ...]:
    """Return the deterministic parent requirement texts for one issue body.

    Every non-empty bullet line of the authoritative issue body is one parent
    requirement. The intent manifest freezes their stable identifiers at the
    first trigger, so later body edits cannot silently change one open tree.
    """
    texts: list[str] = []
    seen: set[str] = set()
    for line in issue_body.splitlines():
        stripped = line.strip()
        if not stripped.startswith(("-", "*")):
            continue
        text = stripped.lstrip("-*").strip()
        if not text or text in seen:
            continue
        seen.add(text)
        texts.append(text)
    return tuple(texts)


def _finding_texts(comments: Sequence[IssueComment], epoch: str) -> tuple[str, ...]:
    """Return the deduplicated findings of one epoch's confirmed NOGO records."""
    texts: list[str] = []
    seen: set[str] = set()
    for record in plan_nogo_records(comments):
        if record.requirements_epoch != epoch:
            continue
        for finding in record.findings:
            if finding not in seen:
                seen.add(finding)
                texts.append(finding)
    return tuple(texts)


def parse_decomposition_tree_output(text: str) -> tuple[WorkUnit, ...] | None:
    """Parse one model-supplied generation output into a normalized tree.

    The output must carry exactly one fenced ```` ```json ```` block holding a
    JSON array (or ``{"nodes": [...]}``). Anything else is untrusted invalid
    data and returns ``None``.
    """
    marker = "```json"
    start = text.find(marker)
    if start == -1:
        return None
    payload_start = text.index("\n", start) + 1
    payload_end = text.find("```", payload_start)
    if payload_end == -1:
        return None
    try:
        value = json.loads(text[payload_start:payload_end].strip())
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if isinstance(value, dict):
        value = value.get("nodes")
    return normalize_work_tree(value)


def parse_decomposition_review_receipt(text: str, draft_digest: str) -> str | None:
    """Return the accepted receipt verdict, or None for an invalid receipt.

    Only ``decomposition-review: GO <draft_digest>`` as the final receipt line
    accepts the exact draft digest. A NOGO line or any other text returns
    ``None`` (an infrastructure-style invalid result that burns no record).
    """
    lines = [line.strip() for line in text.strip().splitlines() if line.strip()]
    for line in reversed(lines):
        if line.startswith("decomposition-review: NOGO"):
            return None
        if line.startswith(_DECOMPOSITION_REVIEW_GO_PREFIX):
            digest = line[len(_DECOMPOSITION_REVIEW_GO_PREFIX) :].strip()
            return "GO" if digest == draft_digest else None
    return None


def build_decomposition_intent(
    item: WorkItem,
    comments: Sequence[IssueComment],
    epoch: str,
    trigger: str,
) -> DecompositionIntent:
    """Build the immutable intent for one parent, epoch, and first trigger."""
    from hephaestus.automation.plan_decomposition import (
        build_finding_manifest,
        build_requirement_manifest,
    )

    requirements = build_requirement_manifest(parent_requirement_texts(_issue_body(item)))
    findings = build_finding_manifest(_finding_texts(comments, epoch))
    return DecompositionIntent(
        repository=item.repo,
        parent=item.issue or 0,
        requirements_epoch=epoch,
        trigger=trigger,
        source_plan_revision=int(item.payload.get("plan_revision") or 1),
        source_plan_fingerprint=plan_fingerprint(str(item.payload.get("plan_text") or "")),
        requirement_manifest=tuple(ref.as_dict() for ref in requirements),
        finding_manifest=tuple(ref.as_dict() for ref in findings),
        created_at=recorded_at(),
    )


def _tree_json(units: Sequence[WorkUnit]) -> str:
    """Return the canonical JSON of one normalized tree."""
    return json.dumps(
        sorted((unit.as_dict() for unit in units), key=lambda unit: str(unit["node_id"])),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _decomposition_retry(
    item: WorkItem,
    key: str,
    *,
    wait_state: str,
    cap: int,
    reason: str,
) -> StepResult:
    """Bounded retry for one failed decomposition job, fail closed at the cap."""
    if records_retry_exceeded_cap(item.payload, key, cap):
        logger.error("plan_review:%d: %s retries exhausted", item.issue, reason)
        return StageOutcome(Disposition.BLOCKED, f"plan_decomposition_{reason}_unavailable")
    item.payload["retry_delay_s"] = 2.0
    return Continue(next_state=wait_state)


def _safe_agent_failure_diagnostic(stderr_tail: str) -> str | None:
    """Classify agent stderr for logs without exposing subprocess output."""
    return agent_failure_diagnostic(stderr_tail)


def _safe_agent_failure_reason(error: str | None) -> str:
    """Render an agent failure reason for logs without exposing error text."""
    return agent_failure_reason(error)


def parse_plan_review_verdict(text: str) -> ReviewVerdict:
    """Parse the one exact final verdict field that terminates a plan review."""
    state = parse_plan_review_state(text)
    if state is None:
        return ReviewVerdict(grade=None, verdict="ERROR", raw=text)
    return ReviewVerdict(grade=None, verdict=_PLAN_REVIEW_LABELS[state], raw=text)


def _normalize_review_comment(review: str, *, revision: int | None = None) -> str:
    """Normalize reviewer output for the canonical issue comment."""
    return render_current_review(review, revision=revision or 1)


def _current_revision(comments: Sequence[IssueComment]) -> int:
    """Recover the current plan revision from durable issue comments."""
    return journal_snapshot(comments).revision


def _plan_history(comments: Sequence[IssueComment]) -> str:
    """Return a bounded prior-plan excerpt for a resumed planner amendment."""
    return current_plan_context(comments)


def _confirm_pending_amendment_transition(
    item: WorkItem,
    ctx: StageContext,
) -> StageOutcome | None:
    """Confirm a revised plan's exclusive NEEDS_PLAN state before review."""
    if not item.payload.get("needs_plan_transition_pending"):
        return None
    assert item.issue is not None  # noqa: S101 - stage validates the issue
    # A resumed transition can write a label without re-running the review.
    # Validate both shared roles before it changes that durable state.
    journal_snapshot(ctx.artifact_journal.issue_comments(item.issue))
    labels = _require_issue_labels(item, ctx)
    if not is_exclusive_plan_state(labels, STATE_NEEDS_PLAN):
        add, remove = enter_planning_transition()
        ctx.github.edit_labels(item.issue, add=add, remove=remove)
        labels = _require_issue_labels(item, ctx)
        if not is_exclusive_plan_state(labels, STATE_NEEDS_PLAN):
            return StageOutcome(
                Disposition.RETRY,
                "exclusive needs-plan label was not confirmed",
            )
    item.payload.pop("needs_plan_transition_pending", None)
    return None


def _restore_review_conversation(
    item: WorkItem,
    ctx: StageContext,
    *,
    plan_text: str,
    revision: int,
    has_prior_review: bool,
) -> StageOutcome | None:
    """Recover or create the cycle-scoped reviewer conversation."""
    store = ctx.plan_review_sessions
    if store is None or item.issue is None or not plan_text:
        return None
    reset = item.issue in ctx.plan_review_session_resets
    if reset:
        ctx.plan_review_session_resets.discard(item.issue)
    try:
        try:
            active = None if reset else store.recover_active(repo=item.repo, issue=item.issue)
        except PlanReviewSessionLostError as exc:
            # The GitHub journal is the canonical plan/review record.  A local
            # provider conversation can be replaced after that record was
            # freshly reconciled; it never authorizes a prior verdict.
            logger.warning(
                "plan_review:%d: replacing unusable local review session: %s",
                item.issue,
                exc,
            )
            active = None
            reset = True
        cycle_number = item.attempts.get("plan_cycles", 0)
        if active is None and has_prior_review and not reset:
            logger.info(
                "plan_review:%d: starting a fresh review cycle after local session loss",
                item.issue,
            )
            reset = True
        selected_provider = agent_provider(ctx, "plan-reviewer")
        selected_model = _selected_reviewer_model(item, ctx)
        if active is not None and not reset:
            previous_model = _restore_reviewer_selection(
                active.provider, active.reviewer_model, active.reviewer_config
            )
            if active.provider != selected_provider or parse_model_selection(
                previous_model
            ) != parse_model_selection(selected_model):
                logger.info(
                    "plan_review:%d: reviewer selection changed; reconstructing a fresh cycle",
                    item.issue,
                )
                active = None
                reset = True
        if active is not None and active.canonical_cwd != str(Path(ctx.paths.worktree).resolve()):
            raise PlanReviewSessionLostError("reviewer checkout identity changed")
        if active is not None and active.plan_fingerprint != plan_fingerprint(plan_text):
            active = store.append_artifact(
                active.cycle_id,
                kind="amendment",
                content=plan_text,
                round_index=active.round_index,
                plan_revision=revision,
                plan_fingerprint=plan_fingerprint(plan_text),
            )
        if active is None or reset:
            stored_model, selection_config = _durable_reviewer_selection(
                selected_provider, selected_model
            )
            active = store.start_cycle(
                repo=item.repo,
                issue=item.issue,
                provider=selected_provider,
                model=stored_model,
                reviewer_config=selection_config,
                cwd=ctx.paths.worktree,
                plan_revision=revision,
                plan_fingerprint=plan_fingerprint(plan_text),
                reset=reset,
            )
        item.payload.update(
            plan_review_cycle_id=active.cycle_id,
            plan_review_session_id=active.session_id,
            plan_review_cycle_number=cycle_number,
        )
    except PlanReviewSessionLostError as exc:
        logger.error("plan_review:%d: review-session-lost: %s", item.issue, exc)
        item.payload["review_session_error"] = "review-session-lost"
        return _reviewer_failure(item, "review-session-lost")
    return None


def _panel_review_context(item: WorkItem) -> str:
    """Return the bounded review context shared by every panel session."""
    iteration = int(item.payload.get("review_round") or 0)
    parts = [
        f"iteration={iteration}",
        "learnings:\n" + str(item.payload.get("learnings") or ""),
        "advise_findings:\n" + str(item.payload.get("advise_findings") or ""),
        "prior_review:\n" + str(item.payload.get("prior_review") or ""),
    ]
    return "\n\n".join(parts)[:_PANEL_CONTEXT_LIMIT]


def _panel_source(item: WorkItem) -> ReviewSourceSnapshot:
    """Return the exact canonical plan identity for one panel round."""
    plan_text = str(item.payload.get("plan_text") or "")
    revision = int(item.payload.get("plan_revision") or 1)
    digest = plan_fingerprint(plan_text)
    return ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id=f"plan-{revision}-{digest[:16]}",
        content_digest=digest,
        plan_revision=revision,
    )


def _panel_current_source(item: WorkItem, ctx: StageContext) -> ReviewSourceSnapshot:
    """Return the current canonical plan identity, preferring the journal."""
    if item.issue is not None:
        snapshot = journal_snapshot(ctx.artifact_journal.issue_comments(item.issue))
        if snapshot.current_plan:
            body = snapshot.current_plan
            digest = plan_fingerprint(body)
            return ReviewSourceSnapshot(
                source_kind="plan",
                snapshot_id=f"plan-{snapshot.revision}-{digest[:16]}",
                content_digest=digest,
                plan_revision=snapshot.revision,
            )
    return _panel_source(item)


def _panel_round_id(item: WorkItem, ctx: StageContext, source: ReviewSourceSnapshot) -> str:
    """Return a stable panel round identity for one canonical plan."""
    cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
    prefix = cycle_id or source.content_digest[:16]
    return f"{prefix}-r{source.plan_revision}"


def _clear_panel_round(item: WorkItem) -> None:
    """Discard panel state so the next plan starts a complete new panel."""
    for key in (
        _PANEL_STATE_KEY,
        _PANEL_ROUND_ID_KEY,
        _PANEL_CURRENT_KEY,
        _PANEL_RAW_KEY,
        _PANEL_FAILURE_KEY,
        _PANEL_CLARIFICATION_KEY,
    ):
        item.payload.pop(key, None)


def _panel_job_session_key(stream: PlanReviewStream | None, stream_key: str) -> str:
    """Return the provider session identity for one panel job.

    A reset stream carries a new generation-scoped session key. The job must
    use that key, because the derived provider session id must not collide
    with the previous round's transcript (#3948).
    """
    return stream.provider_session_key if stream is not None else stream_key


def _panel_failure_class(error: str | None) -> str:
    """Return a bounded failure identifier for the panel controller."""
    text = (error or "").casefold()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "provider" in text or "unavailable" in text:
        return "provider_unavailable"
    return "agent_job_failed"


def _retry_after_provider_unavailable(item: WorkItem) -> None:
    """Clear a recorded provider failure so the cycle is retried in place.

    A provider outage before any reviewer session was bound leaves nothing to
    recover, so the same cycle is retried instead of starting a new
    conversation that would fail the same way (#3578).
    """
    if item.payload.pop("review_session_error", None) != "review-provider-unavailable":
        return
    logger.warning(
        "plan_review:%s: retrying the bound review cycle after a provider failure: %s",
        item.issue,
        item.payload.pop("review_provider_error", "unknown provider error"),
    )


def _restart_review_conversation(item: WorkItem, ctx: StageContext) -> StageOutcome | None:
    """Replace a lost session within the current review failure budget."""
    if item.issue is None:
        return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
    failure = _reviewer_failure(item, "review-session-lost")
    if failure.disposition is Disposition.FINISH_FAIL:
        return _clear_stale_failback_marker(item, failure)
    snapshot = journal_snapshot(reconcile_plan_journal(item.issue, ctx.artifact_journal))
    if not snapshot.current_plan:
        return _clear_stale_failback_marker(
            item, StageOutcome(Disposition.FAIL_BACK, "plan_missing")
        )
    item.payload["plan_text"] = snapshot.current_plan
    item.payload["plan_revision"] = snapshot.revision
    item.payload[_REVIEWED_PLAN_COMMENT_BODY] = snapshot.current_plan_body
    item.payload.pop("prior_review", None)
    if snapshot.current_review_revision == snapshot.revision:
        item.payload["prior_review"] = snapshot.current_review
    ctx.plan_review_session_resets.add(item.issue)
    outcome = _restore_review_conversation(
        item,
        ctx,
        plan_text=snapshot.current_plan,
        revision=snapshot.revision,
        has_prior_review=True,
    )
    if outcome is not None:
        return _clear_stale_failback_marker(item, outcome)
    item.payload.pop("review_session_error", None)
    item.payload.pop("review_verdict", None)
    item.payload.pop("accepted_plan_review", None)
    return None


def _complete_review_cycle(item: WorkItem, ctx: StageContext) -> None:
    """Close the active durable cycle when the logical review conversation ends."""
    cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
    if ctx.plan_review_sessions is not None and cycle_id:
        ctx.plan_review_sessions.complete(cycle_id)


def _checkpoint_review_identity(item: WorkItem, result: JobResult, ctx: StageContext) -> bool:
    """Persist provider identity and return whether recovery is now required."""
    cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
    store = ctx.plan_review_sessions
    if store is not None and cycle_id and result.session_id and item.state == "REVIEW_WAIT":
        try:
            bound = store.bind_session(cycle_id, result.session_id, result.session_binding)
            item.payload["plan_review_session_id"] = bound.session_id
        except PlanReviewSessionLostError:
            store.mark_recovery_required(cycle_id)
            item.payload["review_session_error"] = "review-session-lost"
            return True
    if result.session_lost:
        if item.state == AMEND_WAIT:
            # The lost conversation is the planner amendment, not the reviewer.
            # The reviewer session stays bound to this cycle so the stage can
            # recover the amendment from durable plan and review artifacts
            # instead of re-reviewing the unchanged plan on a new round.
            item.payload["planner_amendment_session_error"] = "planner-amendment-session-lost"
            logger.warning(
                "plan_review:%s: planner amendment session lost; the reviewer session "
                "remains bound to this cycle",
                item.issue,
            )
            return True
        if store is not None and cycle_id:
            store.mark_recovery_required(cycle_id)
        item.payload["review_session_error"] = "review-session-lost"
        return True
    if (
        not result.ok
        and store is not None
        and cycle_id
        and item.state == "REVIEW_WAIT"
        and store.load(cycle_id).session_id is None
    ):
        # No provider session was ever bound, so there is no conversation to
        # lose. The job failed for another reason, such as a provider outage.
        # Keep the cycle resumable and report the cause the worker reported;
        # marking it recovery-required would destroy a healthy cycle for a
        # transient fault (#3578).
        reason = redact_diagnostic_text((result.error or "reviewer-failed").strip())
        reason = reason or "reviewer-failed"
        logger.warning(
            "plan_review:%s: reviewer unavailable before a session was bound: %s",
            item.issue,
            reason,
        )
        item.payload["review_session_error"] = "review-provider-unavailable"
        item.payload["review_provider_error"] = reason[:500]
        # EVAL owns the single recovery decision for this failed job. Charging
        # here as well consumed two retry units and hid the provider cause.
        return False
    return False


def _review_session_checkpoint(
    ctx: StageContext,
    cycle_id: str,
) -> Callable[[str, AgentSessionBinding | None], None]:
    """Build the worker-side durable identity checkpoint for one cycle."""

    def checkpoint(session_id: str, binding: AgentSessionBinding | None) -> None:
        store = ctx.plan_review_sessions
        if store is None:
            return
        try:
            store.bind_session(cycle_id, session_id, binding)
        except PlanReviewSessionLostError as exc:
            store.mark_recovery_required(cycle_id)
            raise AgentSessionLostError("reviewer identity checkpoint failed") from exc

    return checkpoint


def _panel_stream_checkpoint(
    ctx: StageContext,
    stream_key: str,
) -> Callable[[str, AgentSessionBinding | None], None]:
    """Build the worker-side durable identity checkpoint for one panel stream."""

    def checkpoint(session_id: str, binding: AgentSessionBinding | None) -> None:
        store = ctx.plan_review_sessions
        if store is None:
            return
        try:
            store.bind_stream_session(stream_key, session_id, binding)
        except PlanReviewSessionLostError as exc:
            store.mark_stream_recovery_required(stream_key)
            raise AgentSessionLostError("panel stream identity checkpoint failed") from exc

    return checkpoint


def _record_review_value(item: WorkItem, value: object, ctx: StageContext) -> None:
    """Record a parsed review and its immutable transcript artifact."""
    item.payload["review_verdict"] = value
    raw_review = getattr(value, "raw", "")
    if isinstance(raw_review, str) and raw_review.strip():
        # Operator forensics for a malformed verdict (#3823).
        logger.debug("plan_review:%s: raw reviewer output:\n%s", item.issue, raw_review)
    if getattr(value, "verdict", None) == "ERROR" and isinstance(raw_review, str):
        text = raw_review.strip()
        # The latest response is the invalid example for the next
        # clarification prompt.
        item.payload["unclassified_review_text"] = text
        if text:
            # Only the first malformed response is a review body. A later
            # clarification response classifies that body, so keep the
            # first body for the accepted review (#3823).
            item.payload.setdefault(_ORIGINAL_REVIEW_TEXT_KEY, text)
    cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
    if ctx.plan_review_sessions is not None and cycle_id:
        ctx.plan_review_sessions.append_artifact(
            cycle_id,
            kind="review",
            content=str(getattr(value, "raw", "")),
            round_index=int(item.payload.get("review_round") or 0),
            plan_revision=int(item.payload.get("plan_revision") or 1),
            plan_fingerprint=plan_fingerprint(str(item.payload.get("plan_text") or "")),
        )
    if getattr(value, "verdict", None) == "NOGO":
        raw_review = getattr(value, "raw", None)
        assert isinstance(raw_review, str), (  # noqa: S101 - explicit worker contract
            "plan_review REVIEW_WAIT NOGO verdict must expose raw review text"
        )
        item.payload["prior_review"] = raw_review


def _record_amendment_value(item: WorkItem, plan_text: str, ctx: StageContext) -> None:
    """Publish an amended plan and append its durable handoff artifact."""
    assert item.issue is not None  # noqa: S101 - caller validates issue
    if not item.payload.get(_AMEND_PUBLICATION_APPLIED):
        candidate_fingerprint = plan_fingerprint(plan_text)
        pending = item.payload.get(_AMEND_PUBLICATION_PENDING)
        resume_publication = (
            isinstance(pending, dict) and pending.get("fingerprint") == candidate_fingerprint
        )
        item.payload[_AMEND_PUBLICATION_PENDING] = {"fingerprint": candidate_fingerprint}
        publication = publish_plan_revision(
            item.issue,
            plan_text,
            ctx.artifact_journal,
            require_change=True,
            resume_publication=resume_publication,
        )
        item.payload["plan_text"] = publication.plan
        item.payload["plan_revision"] = publication.revision
        item.payload.pop("amend_error_retries", None)
        item.payload.pop(_AMEND_COMPACT_PROMPT, None)
        item.payload.pop(_REVIEW_COMPACT_PROMPT, None)
        # A new canonical plan starts a complete new review panel.
        _clear_panel_round(item)
        if publication.canonical_body:
            item.payload[_REVIEWED_PLAN_COMMENT_BODY] = publication.canonical_body
        cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
        if ctx.plan_review_sessions is not None and cycle_id:
            ctx.plan_review_sessions.append_artifact(
                cycle_id,
                kind="amendment",
                content=publication.plan,
                round_index=int(item.payload.get("review_round") or 0),
                plan_revision=publication.revision,
                plan_fingerprint=plan_fingerprint(publication.plan),
            )
        if publication.is_stuck:
            logger.warning(
                "plan_review:%s: planning made no progress: %s",
                item.issue,
                publication.no_progress_reason,
            )
            item.payload["no_progress_reason"] = publication.no_progress_reason
            item.payload.pop(_AMEND_PUBLICATION_PENDING, None)
            return
        item.payload[_AMEND_PUBLICATION_APPLIED] = True
    add, remove = enter_planning_transition()
    ctx.github.edit_labels(item.issue, add=add, remove=remove)
    item.payload["needs_plan_transition_pending"] = True
    item.payload.pop(_AMEND_PUBLICATION_APPLIED, None)
    item.payload.pop(_AMEND_PUBLICATION_PENDING, None)
    item.payload.pop("no_progress_reason", None)


def _record_feedback_value(item: WorkItem, plan_text: str, ctx: StageContext) -> None:
    """Keep the planner's final integration output for the implementer.

    The final planner pass is advisory and non-blocking (#3643). The plan
    journal supersedes a revision only under an authoritative exclusive
    ``state:plan-no-go`` label, so the GO-approved plan artifact stays
    exactly as reviewed: the integration output travels in the payload to
    the implementation prompt beside the review findings. A planner that
    kept the plan (fingerprint unchanged) adds nothing and is skipped.

    Args:
        item: The work item carrying the accepted plan identity.
        plan_text: The planner's candidate plan text.
        ctx: The stage context.

    """
    assert item.issue is not None  # noqa: S101 - the stage validates the issue
    current = str(item.payload.get("plan_text") or "")
    if plan_fingerprint(plan_text) == plan_fingerprint(current):
        logger.info(
            "plan_review:%d: planner kept the plan (no feedback integration needed)",
            item.issue,
        )
        return
    item.payload["plan_feedback_integration"] = plan_text
    logger.info(
        "plan_review:%d: captured the final feedback integration for the implementer",
        item.issue,
    )
    cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
    if ctx.plan_review_sessions is not None and cycle_id:
        ctx.plan_review_sessions.append_artifact(
            cycle_id,
            kind="feedback-integration",
            content=plan_text,
            round_index=int(item.payload.get("review_round") or 0),
            plan_revision=int(item.payload.get("plan_revision") or 1),
            plan_fingerprint=plan_fingerprint(plan_text),
        )


def _prompt_field(item: WorkItem, value: object) -> str:
    """Bound one untrusted prompt field using the item's compact retry mode."""
    limit = (
        _COMPACT_PROMPT_FIELD_CHAR_LIMIT
        if item.payload.get(_AMEND_COMPACT_PROMPT)
        else _PROMPT_FIELD_CHAR_LIMIT
    )
    return _bounded_prompt_field(value, limit=limit)


def _review_prompt_field(item: WorkItem, value: object) -> str:
    """Bound one reviewer prompt field with the review compact retry limit."""
    limit = (
        _COMPACT_PROMPT_FIELD_CHAR_LIMIT
        if item.payload.get(_REVIEW_COMPACT_PROMPT)
        else _PROMPT_FIELD_CHAR_LIMIT
    )
    return _bounded_prompt_field(value, limit=limit)


def _clear_stale_failback_marker(item: WorkItem, outcome: StageOutcome) -> StageOutcome:
    """Drop a stale-plan marker only when the item leaves this review cycle."""
    if outcome.disposition is not Disposition.RETRY:
        item.payload.pop("stale_plan_recheck", None)
    return outcome


def _bounded_decomposition_sequence(item: WorkItem, value: object) -> object:
    """Bound one decomposition manifest or layer sequence for prompts."""
    if not isinstance(value, (list, tuple)):
        return value
    limit = (
        _COMPACT_PROMPT_FIELD_CHAR_LIMIT
        if item.payload.get(_REVIEW_COMPACT_PROMPT)
        else _PROMPT_FIELD_CHAR_LIMIT
    )
    max_items = 200
    result: list[object] = []
    for entry in value[:max_items]:
        if isinstance(entry, str):
            result.append(_bounded_prompt_field(entry, limit=min(limit, 4_000)))
        elif isinstance(entry, dict):
            result.append(
                {
                    key: (
                        _bounded_prompt_field(entry_value, limit=min(limit, 4_000))
                        if isinstance(entry_value, str)
                        else entry_value
                    )
                    for key, entry_value in entry.items()
                }
            )
        elif isinstance(entry, (list, tuple)):
            result.append(
                [
                    (
                        _bounded_prompt_field(nested, limit=min(limit, 4_000))
                        if isinstance(nested, str)
                        else nested
                    )
                    for nested in entry[:max_items]
                ]
            )
        else:
            result.append(entry)
    return result


def _reset_planner_amend_session(item: WorkItem) -> None:
    """Forget the planner conversation after an amend failure.

    The amended plan is restored from the journal on the next turn, while a
    prior provider transcript may carry the overflowing context that caused
    the failure.
    """
    item.session_ids.pop(AGENT_PLANNER, None)
    item.session_bindings.pop(AGENT_PLANNER, None)


def _amend_failure_outcome(item: WorkItem) -> StageOutcome:
    """Retry a failed amend job without charging a review round."""
    detail = str(item.payload.pop(_AMEND_JOB_ERROR, "") or "amend agent failed")
    retries = int(item.payload.get("amend_error_retries", 0)) + 1
    item.payload["amend_error_retries"] = retries
    if retries > REVIEW_ERROR_RETRY_CAP:
        logger.error(
            "plan_review:%s: amend failures exhausted: %s",
            item.issue,
            detail,
        )
        return StageOutcome(
            Disposition.FINISH_FAIL,
            f"amend error retries exhausted ({detail[:400]})",
        )
    logger.warning(
        "plan_review:%s: amend failed: %s; retry %d/%d",
        item.issue,
        detail,
        retries,
        REVIEW_ERROR_RETRY_CAP,
    )
    item.state = "AMEND_WAIT"
    item.payload["retry_delay_s"] = float(2 ** (retries - 1))
    return StageOutcome(
        Disposition.RETRY,
        f"amend failed: {detail[:400]}; retry {retries}/{REVIEW_ERROR_RETRY_CAP}",
    )


def build_amend_prompt(
    issue_number: int,
    prior_review: str,
    issue_title: str = "",
    issue_body: str = "",
    advise_findings: str = "",
    plan_history: str = "",
) -> str:
    """Compose the amend prompt: task-aware plan prompt + reviewer feedback block.

    Module-level composed builder (NOT a closure): :class:`AgentJob` is
    frozen and prompt builders run in-worker, so the builder must be a
    top-level function receiving everything via ``prompt_kwargs``. The
    feedback block appends the prior reviewer critique to the same
    task-aware plan prompt used by initial planning (doc section 3 step 3:
    "resume planner session with feedback block").

    Args:
        issue_number: GitHub issue number being re-planned.
        prior_review: The previous review round's NOGO critique text.
        issue_title: Source issue title.
        issue_body: Source issue body.
        advise_findings: Advise-step findings; empty string means no block.

    Returns:
        The full amend prompt with the feedback block appended.

    """
    prompt = build_plan_prompt(issue_number, issue_title, issue_body, advise_findings)
    fenced = fence_content()
    feedback = PromptCatalog.current().render(
        "planning/amend_feedback.j2",
        untrusted_notice=fenced.untrusted_notice,
        prior_review_block=fenced.fence("PRIOR_REVIEW", prior_review),
        plan_history_block=(
            fenced.fence("PLAN_HISTORY", plan_history) if plan_history else "_(first revision)_"
        ),
    )
    return prompt + feedback


def build_feedback_integrate_prompt(
    issue_number: int,
    prior_review: str,
    issue_title: str = "",
    issue_body: str = "",
    advise_findings: str = "",
    plan_history: str = "",
) -> str:
    """Compose the GO-feedback prompt: plan prompt + accepted-review findings.

    Module-level composed builder (NOT a closure): :class:`AgentJob` is
    frozen and prompt builders run in-worker, so the builder must be a
    top-level function receiving everything via ``prompt_kwargs``.

    The reviewer accepted the plan (GO) and added non-blocking findings.
    The planner integrates each finding that improves the plan and keeps
    the plan unchanged otherwise; the stage tolerates either outcome.

    Args:
        issue_number: GitHub issue number being refined.
        prior_review: The accepted review's findings text.
        issue_title: Source issue title.
        issue_body: Source issue body.
        advise_findings: Advise-step findings; empty string means no block.
        plan_history: Bounded current-plan context; empty string means none.

    Returns:
        The full plan prompt with the accepted-review findings block.

    """
    prompt = build_plan_prompt(issue_number, issue_title, issue_body, advise_findings)
    fenced = fence_content()
    findings = PromptCatalog.current().render(
        "planning/feedback_integrate.j2",
        untrusted_notice=fenced.untrusted_notice,
        findings_block=fenced.fence("REVIEW_FINDINGS", prior_review),
    )
    return prompt + findings


class PlanReviewStage(Stage):
    """Stage for reviewing and iterating on a plan.

    State machine (doc section "3. plan_review"):

    - ENTER: fast-forward at-or-past ``state:plan-go`` -> ADVANCE (mirrors
      planning's on_enter guard, defends against a restart re-seeding the
      item directly into plan_review); otherwise reset the cycle-relative
      review counter when a new plan cycle begins, then route to
      REVIEW_WAIT.
    - REVIEW_WAIT: clear any stale verdict, then submit the reviewer job;
      the verdict is parsed in-worker by ``parse_plan_review_verdict`` and lands
      in ``item.payload["review_verdict"]``.
    - EVAL [M]: a real ordinary verdict (GO/NOGO) advances the
      cycle-relative ``review_round``; ERROR/missing verdicts never advance
      it. ``plan_cycles`` advances only when a cycle's rounds are
      exhausted. An armed stale-plan recheck runs one
      out-of-cycle review: its verdict increments the lifetime
      ``plan_review_iter`` audit count only, and a recheck NOGO resets
      ``review_round`` to zero before AMEND_WAIT. GO with
      non-blocking severity findings -> one bounded final planner integration pass
      (FEEDBACK_WAIT, #3643); clean GO -> durably apply
      ``state:plan-go`` (write BEFORE the advancing outcome), emit an immutable
      learning intent, then ADVANCE; NOGO within the cycle-relative iteration budget ->
      durably apply ``state:plan-no-go`` and enter AMEND_WAIT within budget,
      or FAIL_BACK("nogo") while plan cycles remain;
      or FAIL_BACK("plan_cycles_exhausted") once exhausted; ERROR/missing
      verdict -> labels untouched, RETRY (bounded by
      ``REVIEW_ERROR_RETRY_CAP`` consecutive failures, then FINISH_FAIL).
    - AMEND_WAIT: submit the planner amend job (:func:`build_amend_prompt`
      carries the reviewer feedback block), loop to REVIEW_WAIT.
    - FEEDBACK_WAIT: submit the one final planner integration job
      (:func:`build_feedback_integrate_prompt` carries the accepted
      review's findings). Non-blocking: the integrated output is captured
      for the implementer and EVAL re-runs, whose guard routes straight to
      the GO completion. The plan journal artifact stays exactly as
      reviewed (#3643).
    Fail routes (ROUTES): "nogo" -> planning, "plan_cycles_exhausted" ->
    finished(fail).
    """

    def on_enter(self, item: WorkItem, ctx: StageContext) -> StageOutcome | None:
        """Fast-forward at-or-past state:plan-go, else reset the cycle-relative review counter.

        A restart can re-seed an item directly into plan_review carrying
        state:plan-go (product_to_work_item classifies issues into arbitrary
        entry stages), bypassing planning's on_enter guard entirely. Without
        this check the item would run a full reviewer job again instead of
        fast-forwarding, wasting an invocation and risking a spurious
        re-verdict (#1870).

        ``attempts["plan_review_iter"]`` is per-lifetime (routing.py:
        attempts are never reset), so the per-cycle review budget is
        tracked in ``payload["review_round"]``. The reset keys on
        ``attempts["plan_cycles"]`` (recorded in ``payload["review_cycle"]``)
        so it fires exactly once per fail-back cycle: a same-cycle re-entry
        (e.g. the ERROR-path RETRY) matches the recorded cycle and keeps its
        round count. A fresh cycle also restarts the consecutive
        reviewer-failure streak (``payload["review_error_retries"]``,
        #1869) — otherwise a leftover count from a prior transient failure
        could let the first ERROR of the new cycle immediately exceed
        ``REVIEW_ERROR_RETRY_CAP``. Idempotent — a literal double on_enter
        is a no-op.

        Args:
            item: The work item being processed.
            ctx: The stage context.

        Returns:
            A StageOutcome to fast-forward past review, or None to proceed
            to step().

        """
        if item.payload.get("_fleet_attempt_digest"):
            return _fleet_sealed_plan_outcome(item, ctx)
        if item.issue is not None:
            labels = _require_issue_labels(item, ctx)
            try:
                comments = reconcile_plan_journal(item.issue, ctx.artifact_journal)
            except CommentJournalReadError as exc:
                logger.warning(
                    "plan_review:%d: plan journal reconciliation read failed: %s",
                    item.issue,
                    exc,
                )
                return StageOutcome(
                    Disposition.RETRY,
                    f"plan journal read failed: {exc}",
                )
            snapshot = journal_snapshot(comments)
            if not snapshot.current_plan:
                finalized_outcome = _finalized_plan_admission_outcome(item, ctx, labels)
                if finalized_outcome is not None:
                    return finalized_outcome
                return _missing_plan_admission_outcome(item, labels)

            recheck_armed = _stale_plan_recheck_armed_for(item, snapshot.current_plan_body)
            if is_exclusive_plan_state(labels, STATE_PLAN_GO):
                item.payload["plan_text"] = snapshot.current_plan
                item.payload["plan_revision"] = snapshot.revision
                item.payload[_REVIEWED_PLAN_COMMENT_BODY] = snapshot.current_plan_body
                if recheck_armed:
                    # An armed stale-plan recheck runs one out-of-cycle
                    # review: a GO keeps the accepted plan, a NO-GO re-plans
                    # against the current tree instead of blocking for a
                    # human.
                    logger.info(
                        "plan_review:%d: stale-plan recheck armed; running the "
                        "recheck round against the current tree",
                        item.issue,
                    )
                else:
                    logger.info("plan_review:%d: already plan-go; advancing", item.issue)
                    return StageOutcome(Disposition.ADVANCE, "plan already approved")

            item.payload["plan_text"] = snapshot.current_plan
            item.payload["plan_revision"] = snapshot.revision
            item.payload[_REVIEWED_PLAN_COMMENT_BODY] = snapshot.current_plan_body
            if snapshot.current_review and snapshot.current_review_revision == snapshot.revision:
                item.payload["prior_review"] = snapshot.current_review

            session_outcome = _restore_review_conversation(
                item,
                ctx,
                plan_text=snapshot.current_plan,
                revision=snapshot.revision,
                has_prior_review=(
                    bool(snapshot.current_review)
                    and not is_pending_review(
                        snapshot.current_review,
                        revision=snapshot.current_review_revision or snapshot.revision,
                    )
                ),
            )
            if session_outcome is not None:
                return session_outcome

        cycle = item.attempts.get("plan_cycles", 0)
        if item.payload.get("review_cycle") != cycle:
            item.payload["review_cycle"] = cycle
            item.payload["review_round"] = 0
            _clear_panel_round(item)
            # Fresh plan cycle: the consecutive reviewer-failure streak
            # restarts too (#1869) — a leftover count from a prior
            # transient reviewer failure must not let the first ERROR of
            # a new cycle immediately exceed REVIEW_ERROR_RETRY_CAP.
            item.payload.pop("review_error_retries", None)
            item.payload.pop("review_pre_agent_failure_retries", None)
            item.payload.pop("review_pre_agent_failure_pending", None)
            item.payload.pop("review_pre_agent_failure_kind", None)
            item.payload.pop("review_pre_agent_failure_error", None)
            item.payload.pop("unclassified_review_text", None)
            item.payload.pop(_ORIGINAL_REVIEW_TEXT_KEY, None)
            item.payload.pop("review_verdict_followup_pending", None)
            item.payload.pop(_REVIEW_VERDICT_CLARIFICATION_KEY, None)
        return None

    def step(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Execute the next plan-review action for the item's current state.

        Args:
            item: The work item with current state.
            ctx: Stage context.

        Returns:
            Continue, JobRequest, or StageOutcome.

        """
        if not item.issue:
            return StageOutcome(Disposition.FINISH_FAIL, "no issue number")

        if _AMEND_JOB_ERROR in item.payload:
            return _amend_failure_outcome(item)
        if item.payload.get("review_session_error") == "review-session-lost":
            recovery_outcome = _restart_review_conversation(item, ctx)
            if recovery_outcome is not None:
                return recovery_outcome
            return Continue(next_state="REVIEW_WAIT")

        # A provider outage before any session was bound leaves nothing to
        # recover, so the same cycle is retried in place (#3578). Clear the
        # marker only on the submit path, so an item that resumes in ENTER
        # keeps the recorded provider cause.
        if item.state == "ENTER":
            return Continue(next_state="REVIEW_WAIT")

        if item.state == "REVIEW_WAIT":
            panel_step = self._panel_review_step(item, ctx)
            if panel_step is not None:
                return panel_step
            return self._review_wait_step(item, ctx)

        if item.state == "EVAL":
            return self._publish_accepted_review(item, ctx)

        if item.state == "AMEND_WAIT":
            return self._submit_amend_job(item, ctx)

        if item.state == FEEDBACK_WAIT:
            return self._submit_feedback_integrate_job(item, ctx)

        logger.warning("plan_review:%d: unknown state %r", item.issue, item.state)
        return StageOutcome(Disposition.FINISH_FAIL, f"unknown state: {item.state}")

    def _panel_review_step(  # noqa: C901 - panel phases are checked in one fail-closed order
        self, item: WorkItem, ctx: StageContext
    ) -> StepResult | None:
        """Run one panel round when the stage has a configured review panel."""
        policy = ctx.config.plan_review_panel
        if policy is None:
            return None
        if ctx.cancellation.is_set():
            return StageOutcome(Disposition.BLOCKED, "plan review cancelled")
        plan_text = str(item.payload.get("plan_text") or "")
        if not plan_text:
            return None
        source = _panel_current_source(item, ctx)
        raw_state = item.payload.get(_PANEL_STATE_KEY)
        if isinstance(raw_state, dict):
            stored_source = raw_state.get("source")
            stored_digest = (
                stored_source.get("content_digest") if isinstance(stored_source, dict) else None
            )
            if stored_digest != source.content_digest:
                logger.warning(
                    "plan_review:%s: canonical plan changed during the review panel; "
                    "rejecting the round",
                    item.issue,
                )
                stored_round_id = str(raw_state.get("round_id") or "") or _panel_round_id(
                    item, ctx, source
                )
                emit_panel_incompatible_once(
                    item,
                    ctx,
                    stage=STAGE_PLAN_REVIEW,
                    marker_key=_PANEL_INCOMPATIBLE_REPORTED_KEY,
                    round_id=stored_round_id,
                    source_digest=source.content_digest,
                    policy=policy,
                    cause="canonical_plan_changed",
                )
                _clear_panel_round(item)
                return _clear_stale_failback_marker(
                    item, StageOutcome(Disposition.FAIL_BACK, "plan_changed")
                )
        try:
            if isinstance(raw_state, dict):
                panel = ReviewPanel.resume(raw_state, policy=policy, source=source)
                if item.payload.get(_PANEL_ROUND_REPORTED_KEY) != panel.round_id:
                    emit_panel_round_start(ctx, stage=STAGE_PLAN_REVIEW, source="resume")
                    emit_panel_recovery(ctx, stage=STAGE_PLAN_REVIEW, outcome="compatible")
                    item.payload[_PANEL_ROUND_REPORTED_KEY] = panel.round_id
            else:
                panel = self._start_panel(item, ctx, policy, source)
        except ReviewPanelError as exc:
            logger.warning(
                "plan_review:%s: panel policy or source changed; starting a fresh panel: %s",
                item.issue,
                exc,
            )
            stored_round_id = (
                str(raw_state.get("round_id") or "") if isinstance(raw_state, dict) else ""
            ) or _panel_round_id(item, ctx, source)
            emit_panel_incompatible_once(
                item,
                ctx,
                stage=STAGE_PLAN_REVIEW,
                marker_key=_PANEL_INCOMPATIBLE_REPORTED_KEY,
                round_id=stored_round_id,
                source_digest=source.content_digest,
                policy=policy,
                cause="resume_rejected",
            )
            panel = self._start_panel(item, ctx, policy, source)
        item.payload[_PANEL_STATE_KEY] = panel.to_dict()
        panel = self._panel_apply_result(item, ctx, panel, policy)
        item.payload[_PANEL_STATE_KEY] = panel.to_dict()

        if panel.progress.phase == "complete":
            return self._panel_accept_completed_round(item, ctx, panel)
        if panel.progress.phase == "cancelled":
            round_id = panel.round_id
            _clear_panel_round(item)
            if round_id and item.payload.get(_PANEL_CANCEL_REPORTED_KEY) != round_id:
                item.payload[_PANEL_CANCEL_REPORTED_KEY] = round_id
                emit_panel_round_cancel(ctx, stage=STAGE_PLAN_REVIEW)
            return StageOutcome(Disposition.BLOCKED, "plan review panel cancelled")
        if panel.progress.phase == "failed":
            failure = panel.progress.failure_class or "failed"
            _clear_panel_round(item)
            return _reviewer_failure(item, f"review panel failed: {failure}")

        panel = self._panel_recover_completed_streams(item, ctx, policy, panel)
        item.payload[_PANEL_STATE_KEY] = panel.to_dict()
        if panel.progress.phase == "complete":
            return self._panel_accept_completed_round(item, ctx, panel)
        if panel.progress.phase == "failed":
            failure = panel.progress.failure_class or "failed"
            _clear_panel_round(item)
            return _reviewer_failure(item, f"review panel failed: {failure}")

        try:
            job = panel.next_job(now_epoch_seconds=int(ctx.now()))
        except ReviewPanelDeadlineError:
            emit_panel_deadline_expiry(ctx, stage=STAGE_PLAN_REVIEW)
            if panel.progress.phase == "reviewing":
                slot_key = panel.progress.next_slot_key or ""
                if slot_key:
                    emit_panel_participant_failure(
                        ctx,
                        stage=STAGE_PLAN_REVIEW,
                        slot=slot_key,
                        failure_class="deadline_exceeded",
                    )
                    panel = panel.record_reviewer_failure(
                        slot_key=slot_key,
                        failure_class="deadline_exceeded",
                        retryable=False,
                        now_epoch_seconds=int(ctx.now()),
                    )
            else:
                emit_panel_aggregation_failure(
                    ctx,
                    stage=STAGE_PLAN_REVIEW,
                    failure_class="deadline_exceeded",
                )
                panel = panel.record_aggregator_failure(
                    failure_class="deadline_exceeded",
                    retryable=False,
                    now_epoch_seconds=int(ctx.now()),
                )
            item.payload[_PANEL_STATE_KEY] = panel.to_dict()
            _clear_panel_round(item)
            return _reviewer_failure(item, "review panel deadline exceeded")
        except ReviewPanelError as exc:
            logger.warning("plan_review:%s: review panel request rejected: %s", item.issue, exc)
            if panel.progress.phase == "reviewing":
                slot_key = panel.progress.next_slot_key or ""
                panel = panel.record_reviewer_failure(
                    slot_key=slot_key,
                    failure_class="invalid_request",
                    retryable=True,
                    now_epoch_seconds=int(ctx.now()),
                )
                failure_class = "invalid_request"
                emit_panel_participant_failure(
                    ctx,
                    stage=STAGE_PLAN_REVIEW,
                    slot=slot_key,
                    failure_class=failure_class,
                )
                if panel.progress.phase == "reviewing":
                    emit_panel_participant_retry(ctx, stage=STAGE_PLAN_REVIEW, slot=slot_key)
            else:
                panel = panel.record_aggregator_failure(
                    failure_class="aggregate_input_exceeded",
                    retryable=True,
                    now_epoch_seconds=int(ctx.now()),
                )
                failure_class = "aggregate_input_exceeded"
                emit_panel_aggregation_failure(
                    ctx, stage=STAGE_PLAN_REVIEW, failure_class=failure_class
                )
            item.payload[_PANEL_STATE_KEY] = panel.to_dict()
            if panel.progress.phase == "failed":
                _clear_panel_round(item)
                return _reviewer_failure(item, f"review panel failed: {failure_class}")
            return StageOutcome(Disposition.BLOCKED, "review panel retry required")
        if job is None:
            return StageOutcome(Disposition.BLOCKED, "plan review panel has no pending job")

        request = job.request
        if isinstance(request, ParticipantReviewRequest):
            return self._panel_participant_job(item, ctx, policy, request)
        if not isinstance(request, AggregationRequest):
            raise RuntimeError("review panel returned an unsupported job request")
        current_source = _panel_current_source(item, ctx)
        if current_source.content_digest != source.content_digest:
            _clear_panel_round(item)
            return _clear_stale_failback_marker(
                item, StageOutcome(Disposition.FAIL_BACK, "plan_changed")
            )
        return self._panel_aggregate_job(item, ctx, policy, request)

    def _panel_apply_result(  # noqa: C901 - participant and aggregate results share bounds
        self,
        item: WorkItem,
        ctx: StageContext,
        panel: ReviewPanel,
        policy: Any,
    ) -> ReviewPanel:
        """Apply one recorded panel job result to the controller state."""
        current = item.payload.pop(_PANEL_CURRENT_KEY, None)
        raw = item.payload.pop(_PANEL_RAW_KEY, None)
        failure = item.payload.pop(_PANEL_FAILURE_KEY, None)
        if not isinstance(current, dict):
            return panel
        kind = str(current.get("kind") or "")
        stream_key = str(current.get("stream_key") or "")
        store = ctx.plan_review_sessions
        if failure is not None:
            failure_error = failure.get("error") if isinstance(failure, dict) else failure
            if is_prompt_size_failure(failure_error):
                item.payload[_REVIEW_COMPACT_PROMPT] = True
                if store is not None and stream_key:
                    try:
                        store.mark_stream_recovery_required(stream_key)
                    except (KeyError, ValueError, PlanReviewSessionLostError) as exc:
                        logger.warning(
                            "plan_review:%s: could not reset oversized panel stream: %s",
                            item.issue,
                            type(exc).__name__,
                        )
            failure_class = (
                str(failure.get("class") or "agent_job_failed")
                if isinstance(failure, dict)
                else "agent_job_failed"
            )
            bounded_failure = normalize_failure_class(failure_class)
            if kind == "participant":
                slot_key = str(current.get("slot_key") or "")
                panel = panel.record_reviewer_failure(
                    slot_key=slot_key,
                    failure_class=bounded_failure,
                    retryable=True,
                    now_epoch_seconds=int(ctx.now()),
                )
                emit_panel_participant_failure(
                    ctx,
                    stage=STAGE_PLAN_REVIEW,
                    slot=slot_key,
                    failure_class=bounded_failure,
                )
                if panel.progress.phase == "reviewing":
                    emit_panel_participant_retry(ctx, stage=STAGE_PLAN_REVIEW, slot=slot_key)
                return panel
            panel = panel.record_aggregator_failure(
                failure_class=bounded_failure,
                retryable=True,
                now_epoch_seconds=int(ctx.now()),
            )
            emit_panel_aggregation_failure(
                ctx, stage=STAGE_PLAN_REVIEW, failure_class=bounded_failure
            )
            return panel
        if raw is None:
            return panel
        text = str(raw)
        if kind == "participant" and not text.strip():
            slot_key = str(current.get("slot_key") or "")
            panel = panel.record_reviewer_failure(
                slot_key=slot_key,
                failure_class="empty_output",
                retryable=True,
                now_epoch_seconds=int(ctx.now()),
            )
            emit_panel_participant_failure(
                ctx,
                stage=STAGE_PLAN_REVIEW,
                slot=slot_key,
                failure_class="empty_output",
            )
            if panel.progress.phase == "reviewing":
                emit_panel_participant_retry(ctx, stage=STAGE_PLAN_REVIEW, slot=slot_key)
            return panel
        if kind != "participant" and len(text) > policy.aggregate_output_max_chars:
            panel = panel.record_aggregator_failure(
                failure_class="aggregate_output_too_large",
                retryable=True,
                now_epoch_seconds=int(ctx.now()),
            )
            emit_panel_aggregation_failure(
                ctx,
                stage=STAGE_PLAN_REVIEW,
                failure_class="aggregate_output_too_large",
            )
            return panel
        plan_revision = int(item.payload.get("plan_revision") or 1)
        fingerprint = plan_fingerprint(str(item.payload.get("plan_text") or ""))
        round_index = int(item.payload.get("review_round") or 0)
        if store is not None and stream_key:
            try:
                store.append_stream_artifact(
                    stream_key,
                    kind="review",
                    content=text,
                    round_index=round_index,
                    plan_revision=plan_revision,
                    plan_fingerprint=fingerprint,
                )
            except PlanReviewSessionLostError as exc:
                logger.warning("plan_review:%s: panel stream write failed: %s", item.issue, exc)
        if kind == "participant":
            slot_key = str(current.get("slot_key") or "")
            result = ParticipantReviewResult(
                round_id=panel.round_id,
                slot_key=slot_key,
                session_id=panel.reviewer_session_key(slot_key),
                source_digest=panel.source.content_digest,
                raw_text=text[: policy.participant_output_max_chars],
                completion_state="completed",
            )
            panel = panel.accept_participant(result)
            emit_panel_participant_success(ctx, stage=STAGE_PLAN_REVIEW, slot=slot_key)
            if store is not None and stream_key:
                store.complete_stream(stream_key)
            return panel

        parsed = parse_plan_review_verdict(text)
        if parsed.is_error:
            attempt = int(item.payload.get(_PANEL_CLARIFICATION_KEY, 0) or 0)
            stripped = text.strip()
            if stripped and attempt < REVIEW_VERDICT_CLARIFICATION_ATTEMPTS:
                attempt += 1
                item.payload[_PANEL_CLARIFICATION_KEY] = attempt
                item.payload[_REVIEW_VERDICT_CLARIFICATION_KEY] = attempt
                item.payload["unclassified_review_text"] = stripped
                item.payload.setdefault(_ORIGINAL_REVIEW_TEXT_KEY, stripped)
                logger.warning(
                    "plan_review:%s: invalid aggregate plan review verdict; "
                    "clarification attempt %d/%d requested",
                    item.issue,
                    attempt,
                    REVIEW_VERDICT_CLARIFICATION_ATTEMPTS,
                )
                return panel
            panel = panel.record_aggregator_failure(
                failure_class="invalid_verdict",
                retryable=False,
                now_epoch_seconds=int(ctx.now()),
            )
            emit_panel_aggregation_failure(
                ctx, stage=STAGE_PLAN_REVIEW, failure_class="invalid_verdict"
            )
            return panel
        panel = self._panel_accept_aggregate_text(item, ctx, panel, text)
        if panel.progress.phase == "complete":
            if parsed.verdict == "NOGO":
                item.payload["prior_review"] = text
            if store is not None and stream_key:
                store.complete_stream(stream_key)
        return panel

    def _start_panel(
        self,
        item: WorkItem,
        ctx: StageContext,
        policy: Any,
        source: ReviewSourceSnapshot,
    ) -> ReviewPanel:
        """Start one fresh panel round at the captured canonical plan."""
        if item.issue is None:
            raise RuntimeError("plan review panel requires an issue")
        round_id = _panel_round_id(item, ctx, source)
        panel = ReviewPanel.start(
            round_id=round_id,
            policy=policy,
            source=source,
            context=_panel_review_context(item),
            now_epoch_seconds=int(ctx.now()),
        )
        item.payload[_PANEL_ROUND_ID_KEY] = round_id
        item.payload[_PANEL_STATE_KEY] = panel.to_dict()
        item.payload.pop(_PANEL_CURRENT_KEY, None)
        item.payload.pop(_PANEL_RAW_KEY, None)
        item.payload.pop(_PANEL_FAILURE_KEY, None)
        if item.payload.get(_PANEL_ROUND_REPORTED_KEY) != round_id:
            emit_panel_round_start(ctx, stage=STAGE_PLAN_REVIEW, source="fresh")
        item.payload[_PANEL_ROUND_REPORTED_KEY] = round_id
        logger.info(
            "plan_review:%s: starting review panel round=%s reviewers=%d",
            item.issue,
            round_id,
            len(policy.reviewers),
        )
        return panel

    def _panel_stream_key(self, item: WorkItem, *, role: str, slot_key: str = "") -> str:
        """Return the durable stream key for one panel participant or aggregate."""
        cycle_id = str(item.payload.get("plan_review_cycle_id") or "cycle")
        if role == "participant":
            return f"plan-review:{cycle_id}:participant:{slot_key}"
        round_index = int(item.payload.get("review_round") or 0) + 1
        return f"plan-review:{cycle_id}:round:{round_index}:aggregate"

    def _panel_stream(
        self,
        item: WorkItem,
        ctx: StageContext,
        *,
        stream_key: str,
        role: str,
        provider: str,
        model: str,
        roster_config: dict[str, object] | None = None,
    ) -> Any:
        """Return the started or recovered durable stream for one panel job."""
        store = ctx.plan_review_sessions
        if store is None:
            return None
        stored_model, selection_config = _durable_reviewer_selection(provider, model)
        if roster_config:
            selection_config = {**selection_config, **roster_config}
        try:
            return store.start_stream(
                stream_key=stream_key,
                role=role,
                provider=provider,
                model=stored_model,
                reviewer_config=selection_config,
                plan_revision=int(item.payload.get("plan_revision") or 1),
                plan_fingerprint=plan_fingerprint(str(item.payload.get("plan_text") or "")),
                round_index=int(item.payload.get("review_round") or 0),
            )
        except PlanReviewSessionLostError as exc:
            # Fail closed. A new cycle (--reset-plan-review-session) gives new
            # stream keys; this record never authorizes a prior verdict.
            logger.warning(
                "plan_review:%s: panel stream %s cannot be recovered: %s",
                item.issue,
                stream_key,
                exc,
            )
            raise

    def _panel_participant_job(
        self,
        item: WorkItem,
        ctx: StageContext,
        policy: Any,
        request: ParticipantReviewRequest,
    ) -> StepResult:
        """Build one independent participant review job."""
        if item.issue is None:
            raise RuntimeError("plan review panel requires an issue")
        selection = request.slot.selection
        provider = selection.agent or agent_provider(ctx, "plan-reviewer")
        model = selection.model_reference() or _selected_reviewer_model(item, ctx)
        stream_key = self._panel_stream_key(
            item, role="participant", slot_key=request.slot.slot_key
        )
        stream = self._panel_stream(
            item,
            ctx,
            stream_key=stream_key,
            role="participant",
            provider=provider,
            model=model,
            roster_config=_panel_stream_config(policy, "participant"),
        )
        workspace = planning_source_workspace_binding(item, ctx)
        session_id = getattr(stream, "session_id", None)
        binding_json = getattr(stream, "session_binding", None)
        resume_binding = AgentSessionBinding.from_json(binding_json) if binding_json else None
        transcript = ""
        if stream is not None:
            try:
                transcript = ctx.plan_review_sessions.stream_transcript(stream_key)
            except PlanReviewSessionLostError:
                transcript = ""
        item.payload[_PANEL_CURRENT_KEY] = {
            "kind": "participant",
            "slot_key": request.slot.slot_key,
            "stream_key": stream_key,
        }
        logger.info(
            "plan_review:%d: requesting panel participant %s session=%s",
            item.issue,
            request.slot.slot_key,
            session_id or "pending",
        )
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=provider,
            model=model,
            prompt_builder=get_plan_loop_review_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(ctx, "reviewer", plan_reviewer_claude_timeout),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLAN_REVIEWER,
            session_key=_panel_job_session_key(stream, stream_key),
            # The key is generation-scoped, so any transcript under it is this
            # stream's own conversation. A retry after a crash resumes it.
            require_new_session=False,
            resume_session_id=session_id,
            resume_binding=resume_binding,
            resume_selection=((provider, str(model)) if stream is not None else None),
            session_checkpoint=_panel_stream_checkpoint(ctx, stream_key),
            execution_request=ExecutionRequest(
                AgentRole.PLAN_REVIEWER,
                AgentOperation.PLAN_REVIEW,
                (SessionLifecycle.RESUME_REQUIRED if session_id else SessionLifecycle.START_NEW),
            ),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _review_prompt_field(item, item.payload.get("issue_body", "")),
                "plan_text": _review_prompt_field(item, item.payload.get("plan_text", "")),
                "learnings": _review_prompt_field(item, item.payload.get("learnings", "")),
                "iteration": int(item.payload.get("review_round") or 0),
                "prior_review": (
                    _review_prompt_field(item, item.payload.get("prior_review"))
                    if item.payload.get("prior_review")
                    else None
                ),
                "advise_findings": _review_prompt_field(
                    item, item.payload.get("advise_findings", "")
                ),
                "plan_history": "",
                "planning_cycle_id": str(item.payload.get("plan_review_cycle_id") or ""),
                "reviewer_session_id": session_id or "pending",
                "plan_revision": int(item.payload.get("plan_revision") or 1),
                "plan_fingerprint": plan_fingerprint(str(item.payload.get("plan_text") or "")),
                "review_transcript": _review_prompt_field(item, transcript),
            },
            descr=f"panel-participant-{request.slot.slot_key}",
        )
        return JobRequest(job, on_done_state="REVIEW_WAIT")

    def _panel_aggregate_job(
        self,
        item: WorkItem,
        ctx: StageContext,
        policy: Any,
        request: AggregationRequest,
    ) -> StepResult:
        """Build the one aggregation job after every participant succeeds."""
        if item.issue is None:
            raise RuntimeError("plan review panel requires an issue")
        selection = policy.aggregator
        provider = selection.agent or agent_provider(ctx, "plan-reviewer")
        model = selection.model_reference() or _selected_reviewer_model(item, ctx)
        stream_key = self._panel_stream_key(item, role="aggregate")
        stream = self._panel_stream(
            item,
            ctx,
            stream_key=stream_key,
            role="aggregate",
            provider=provider,
            model=model,
            roster_config=_panel_stream_config(policy, "aggregate"),
        )
        workspace = planning_source_workspace_binding(item, ctx)
        session_id = getattr(stream, "session_id", None)
        binding_json = getattr(stream, "session_binding", None)
        resume_binding = AgentSessionBinding.from_json(binding_json) if binding_json else None
        clarification = int(item.payload.get(_PANEL_CLARIFICATION_KEY, 0) or 0)
        item.payload[_PANEL_CURRENT_KEY] = {
            "kind": "aggregate",
            "stream_key": stream_key,
        }
        logger.info(
            "plan_review:%d: requesting panel aggregate session=%s participants=%d",
            item.issue,
            session_id or "pending",
            len(request.participants),
        )
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=provider,
            model=model,
            prompt_builder=get_plan_review_aggregate_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(ctx, "reviewer", plan_reviewer_claude_timeout),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLAN_REVIEWER,
            session_key=_panel_job_session_key(stream, stream_key),
            require_new_session=False,
            resume_session_id=session_id,
            resume_binding=resume_binding,
            resume_selection=((provider, str(model)) if stream is not None else None),
            session_checkpoint=_panel_stream_checkpoint(ctx, stream_key),
            execution_request=ExecutionRequest(
                AgentRole.PLAN_REVIEWER,
                AgentOperation.PLAN_REVIEW,
                (SessionLifecycle.RESUME_REQUIRED if session_id else SessionLifecycle.START_NEW),
            ),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _review_prompt_field(item, item.payload.get("issue_body", "")),
                "plan_text": _review_prompt_field(item, item.payload.get("plan_text", "")),
                "learnings": _review_prompt_field(item, item.payload.get("learnings", "")),
                "iteration": int(item.payload.get("review_round") or 0),
                "prior_review": (
                    _review_prompt_field(item, item.payload.get("prior_review"))
                    if item.payload.get("prior_review")
                    else None
                ),
                "participant_reviews": [
                    _review_prompt_field(item, result.raw_text) for result in request.participants
                ],
                "advise_findings": _review_prompt_field(
                    item, item.payload.get("advise_findings", "")
                ),
                "plan_history": "",
                "context": request.context,
                "plan_revision": int(item.payload.get("plan_revision") or 1),
                "plan_fingerprint": plan_fingerprint(str(item.payload.get("plan_text") or "")),
                "verdict_followup": clarification > 0,
                "verdict_followup_attempt": clarification,
                "verdict_followup_attempts": REVIEW_VERDICT_CLARIFICATION_ATTEMPTS,
                "invalid_review": _review_prompt_field(
                    item, str(item.payload.get("unclassified_review_text") or "")
                ),
            },
            descr="panel-aggregate",
        )
        return JobRequest(job, on_done_state="REVIEW_WAIT")

    @staticmethod
    def _panel_stream_matches_policy(
        stream: Any,
        policy: Any,
        role: str,
        *,
        item: WorkItem,
        ctx: StageContext,
        slot_key: str = "",
    ) -> bool:
        """Return whether a stored stream matches the effective panel policy."""
        expected = _panel_stream_config(policy, role)
        if not all(stream.reviewer_config.get(key) == value for key, value in expected.items()):
            return False
        if role == "participant":
            slot = next((slot for slot in policy.reviewers if slot.slot_key == slot_key), None)
            if slot is None:
                return False
            selection = slot.selection
        else:
            selection = policy.aggregator
        provider = selection.agent or agent_provider(ctx, "plan-reviewer")
        model = selection.model_reference() or _selected_reviewer_model(item, ctx)
        stored_model, _ = _durable_reviewer_selection(provider, model)
        if stream.provider != provider or stream.model != stored_model:
            return False
        plan_revision = int(item.payload.get("plan_revision") or 1)
        current_fingerprint = plan_fingerprint(str(item.payload.get("plan_text") or ""))
        return bool(
            stream.plan_revision == plan_revision and stream.plan_fingerprint == current_fingerprint
        )

    def _panel_recover_completed_streams(
        self,
        item: WorkItem,
        ctx: StageContext,
        policy: Any,
        panel: ReviewPanel,
    ) -> ReviewPanel:
        """Accept a stream that completed before its panel state was recorded."""
        store = ctx.plan_review_sessions
        if store is None:
            return panel
        while True:
            if panel.progress.phase == "reviewing":
                role = "participant"
                slot_key = panel.progress.next_slot_key or ""
                stream_key = self._panel_stream_key(item, role="participant", slot_key=slot_key)
            elif panel.progress.phase == "aggregating":
                role = "aggregate"
                slot_key = ""
                stream_key = self._panel_stream_key(item, role="aggregate")
            else:
                return panel
            try:
                stream = store.recover_stream(stream_key)
            except PlanReviewSessionLostError:
                return panel
            # A completed stream from a different roster must not be accepted.
            # The panel state restart does not itself reset the stored stream.
            if (
                stream is None
                or not self._panel_stream_matches_policy(
                    stream, policy, role, item=item, ctx=ctx, slot_key=slot_key
                )
                or stream.state != "completed"
                or not stream.session_id
            ):
                return panel
            try:
                text = store.stream_transcript(stream_key).strip()
            except PlanReviewSessionLostError:
                return panel
            if not text:
                return panel
            if panel.progress.phase == "reviewing":
                result = ParticipantReviewResult(
                    round_id=panel.round_id,
                    slot_key=slot_key,
                    session_id=panel.reviewer_session_key(slot_key),
                    source_digest=panel.source.content_digest,
                    raw_text=text[: policy.participant_output_max_chars],
                    completion_state="completed",
                )
                panel = panel.accept_participant(result)
                emit_panel_participant_success(ctx, stage=STAGE_PLAN_REVIEW, slot=slot_key)
            else:
                if len(text) > policy.aggregate_output_max_chars:
                    panel = panel.record_aggregator_failure(
                        failure_class="aggregate_output_too_large",
                        retryable=True,
                        now_epoch_seconds=int(ctx.now()),
                    )
                    emit_panel_aggregation_failure(
                        ctx,
                        stage=STAGE_PLAN_REVIEW,
                        failure_class="aggregate_output_too_large",
                    )
                    return panel
                panel = self._panel_accept_aggregate_text(item, ctx, panel, text)
                if panel.progress.phase == "aggregating":
                    return panel
            item.payload[_PANEL_STATE_KEY] = panel.to_dict()

    def _panel_accept_aggregate_text(
        self,
        item: WorkItem,
        ctx: StageContext,
        panel: ReviewPanel,
        text: str,
    ) -> ReviewPanel:
        """Parse one aggregate body and accept it when it carries a verdict."""
        parsed = parse_plan_review_verdict(text)
        if parsed.is_error or len(text) > panel.policy.aggregate_output_max_chars:
            return panel
        canonical = CanonicalReview(
            stage="plan_review",
            round_id=panel.round_id,
            source_digest=panel.source.content_digest,
            aggregator_session_id=panel.aggregator_session_key(),
            body=text,
            plan_verdict=parsed.verdict,
        )
        accepted = panel.accept_aggregate(canonical)
        emit_panel_aggregation_success(ctx, stage=STAGE_PLAN_REVIEW)
        return accepted

    def _panel_accept_completed_round(
        self, item: WorkItem, ctx: StageContext, panel: ReviewPanel
    ) -> StepResult:
        """Bind a completed aggregate to the existing EVAL publication path."""
        canonical = panel.completed_round
        if canonical is None:
            return StageOutcome(Disposition.BLOCKED, "plan review panel has no aggregate")
        round_id = panel.round_id
        if round_id and item.payload.get(_PANEL_COMPLETE_REPORTED_KEY) != round_id:
            item.payload[_PANEL_COMPLETE_REPORTED_KEY] = round_id
            emit_panel_round_complete(ctx, stage=STAGE_PLAN_REVIEW)
        parsed = parse_plan_review_verdict(canonical.body)
        if parsed.is_error:
            return _reviewer_failure(item, "invalid aggregate plan review verdict")
        if parsed.verdict == "NOGO":
            item.payload["prior_review"] = canonical.body
        item.payload["review_verdict"] = parsed
        logger.info(
            "plan_review:%s: accepted panel aggregate verdict=%s",
            item.issue,
            parsed.verdict,
        )
        return Continue(next_state="EVAL")

    def _review_workspace_wait(
        self, item: WorkItem, ctx: StageContext
    ) -> WorkspaceBinding | StageOutcome | None:
        """Prepare the review workspace with a bounded, observable retry.

        Returns the WorkspaceBinding, or a StageOutcome (RETRY/FINISH_FAIL).
        Mirrors the planning stage's bounded source-workspace retry so a
        transient Git metadata lock no longer poisons the item.
        """
        try:
            return planning_source_workspace_binding(item, ctx)
        except SourceWorkspacePreparationError as exc:
            cause = exc.cause.value
            transient_lock = cause == "git_metadata_lock_unavailable"
            attempt = item.attempts.get("source_workspace", 0) + 1
            item.attempts["source_workspace"] = attempt
            budget = (
                max(ctx.budget("source_workspace"), _TRANSIENT_LOCK_RETRY_BUDGET)
                if transient_lock
                else ctx.budget("source_workspace")
            )
            reason = f"review source workspace preparation failed: {cause}"
            logger.warning(
                "plan_review:%d: %s (attempt %d/%d)",
                item.issue,
                reason,
                attempt,
                budget,
            )
            if attempt < budget:
                backoff = min(2**attempt, 32.0) if transient_lock else float(2 ** (attempt - 1))
                item.payload["retry_delay_s"] = backoff
                return StageOutcome(Disposition.RETRY, f"{reason}; retry {attempt}/{budget}")
            return StageOutcome(
                Disposition.FINISH_FAIL,
                f"{reason}; exhausted after {budget} attempts",
            )

    def _review_wait_step(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Own the REVIEW_WAIT submission path and its restart reconciliation."""
        if (
            item.payload.get("review_session_error") == "review-provider-unavailable"
            and "review_model_override" in item.payload
        ):
            session_outcome = _restore_review_conversation(
                item,
                ctx,
                plan_text=str(item.payload.get("plan_text") or ""),
                revision=int(item.payload.get("plan_revision") or 1),
                has_prior_review=bool(item.payload.get("prior_review")),
            )
            if session_outcome is not None:
                return session_outcome
        _retry_after_provider_unavailable(item)
        transition_outcome = _confirm_pending_amendment_transition(item, ctx)
        if transition_outcome is not None:
            return transition_outcome

        no_progress_reason = str(item.payload.get("no_progress_reason") or "")
        if no_progress_reason:
            return StageOutcome(
                Disposition.FINISH_FAIL,
                "planning made no progress; the plan did not change",
            )

        # Counters advance in EVAL, and only for real verdicts — a
        # submission is not an iteration (#1554/#1794). The 0-based
        # prompt iteration is the cycle-relative round count.
        round_index = item.payload.get("review_round", 0)
        store = ctx.plan_review_sessions
        cycle_id = str(item.payload.get("plan_review_cycle_id") or "")
        try:
            review_session = store.load(cycle_id) if store is not None and cycle_id else None
            transcript = store.transcript(cycle_id) if review_session is not None else ""
        except PlanReviewSessionLostError as exc:
            logger.error("plan_review:%d: review-session-lost: %s", item.issue, exc)
            assert store is not None and cycle_id  # noqa: S101 - guarded store access above
            store.mark_recovery_required(cycle_id)
            item.payload["review_session_error"] = "review-session-lost"
            recovery_outcome = _restart_review_conversation(item, ctx)
            if recovery_outcome is not None:
                return recovery_outcome
            return Continue(next_state="REVIEW_WAIT")
        # Clear any stale verdict at submission so a failed later round
        # can never replay an earlier round's verdict in EVAL.
        item.payload.pop("review_verdict", None)
        item.payload.pop("accepted_plan_review", None)
        logger.info(
            "plan_review:%d: requesting review job cycle=%s session=%s round=%d revision=%s",
            item.issue,
            cycle_id or "legacy",
            (review_session.session_id if review_session is not None else None) or "pending",
            round_index,
            item.payload.get("plan_revision", 1),
        )
        prepared = self._review_workspace_wait(item, ctx)
        if isinstance(prepared, StageOutcome):
            return prepared
        workspace = prepared
        verdict_followup = bool(item.payload.pop("review_verdict_followup_pending", False))
        clarification_attempt = (
            int(item.payload.get(_REVIEW_VERDICT_CLARIFICATION_KEY, 0) or 0)
            if verdict_followup
            else 0
        )
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=(
                review_session.provider
                if review_session is not None
                else agent_provider(ctx, "plan-reviewer")
            ),
            model=(
                _restore_reviewer_selection(
                    review_session.provider,
                    review_session.reviewer_model,
                    review_session.reviewer_config,
                )
                if review_session is not None
                else _selected_reviewer_model(item, ctx)
            ),
            prompt_builder=get_plan_loop_review_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            # A clarification classifies an existing review, so it gets a
            # small bounded timeout instead of the primary reviewer budget.
            timeout_s=(
                stage_timeout(ctx, "clarification", plan_review_clarification_timeout)
                if verdict_followup
                else stage_timeout(ctx, "reviewer", plan_reviewer_claude_timeout)
            ),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLAN_REVIEWER,
            session_key=review_session.session_key if review_session is not None else "",
            require_new_session=review_session is not None,
            resume_session_id=(review_session.session_id if review_session is not None else None),
            resume_binding=(
                AgentSessionBinding.from_json(review_session.session_binding)
                if review_session is not None and review_session.session_binding
                else None
            ),
            resume_selection=(
                (
                    review_session.provider,
                    str(
                        _restore_reviewer_selection(
                            review_session.provider,
                            review_session.reviewer_model,
                            review_session.reviewer_config,
                        )
                    ),
                )
                if review_session is not None
                else None
            ),
            session_checkpoint=_review_session_checkpoint(ctx, cycle_id),
            execution_request=ExecutionRequest(
                AgentRole.PLAN_REVIEWER,
                AgentOperation.PLAN_REVIEW,
                (
                    SessionLifecycle.RESUME_REQUIRED
                    if review_session is not None and review_session.session_id
                    else SessionLifecycle.START_NEW
                ),
            ),
            # get_plan_loop_review_prompt takes a 0-based iteration index
            # (full-sweep suffix on the final iteration). Issue title/body
            # are seeded into item.payload by the coordinator (#1817).
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _review_prompt_field(item, item.payload.get("issue_body", "")),
                "plan_text": _review_prompt_field(item, item.payload.get("plan_text", "")),
                # Populated from the payload when present; wiring the
                # legacy capture_planner_learnings step into the pipeline
                # is deferred to the coordinator slice (#1817).
                "learnings": _review_prompt_field(item, item.payload.get("learnings", "")),
                "iteration": round_index,
                "prior_review": (
                    _review_prompt_field(item, item.payload.get("prior_review"))
                    if item.payload.get("prior_review")
                    else None
                ),
                "advise_findings": _review_prompt_field(
                    item, item.payload.get("advise_findings", "")
                ),
                # The reviewer already receives the complete current plan
                # and direct prior critique; superseded journal entries
                # would only duplicate stale feedback.
                "plan_history": "",
                "planning_cycle_id": cycle_id,
                "reviewer_session_id": (
                    review_session.session_id or "pending" if review_session is not None else ""
                ),
                "plan_revision": int(item.payload.get("plan_revision") or 1),
                "plan_fingerprint": plan_fingerprint(str(item.payload.get("plan_text") or "")),
                "review_transcript": _review_prompt_field(
                    item,
                    (
                        str(item.payload.get("unclassified_review_text") or "")
                        if verdict_followup
                        else transcript
                    ),
                ),
                "verdict_followup": verdict_followup,
                "verdict_followup_attempt": clarification_attempt,
                "verdict_followup_attempts": REVIEW_VERDICT_CLARIFICATION_ATTEMPTS,
            },
            parse=parse_plan_review_verdict,  # verdict parsed in-worker
            descr="review",
        )
        return JobRequest(job, on_done_state="EVAL")

    def _publish_accepted_review(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Retry bounded publication failures with the same accepted verdict."""
        try:
            outcome = self._eval(item, ctx)
        except CommentAliasConflictError:
            raise
        except (RuntimeError, OSError, SubprocessError) as exc:
            if not isinstance(item.payload.get("accepted_plan_review"), _AcceptedPlanReview):
                raise
            logger.warning("plan_review:%s: publication failed: %s", item.issue, exc)
            outcome = StageOutcome(Disposition.RETRY, "review publication failed")
        if (
            isinstance(outcome, StageOutcome)
            and outcome.disposition is Disposition.RETRY
            and item.state == EVAL
            and isinstance(item.payload.get("accepted_plan_review"), _AcceptedPlanReview)
        ):
            retries = int(item.payload.get("review_publication_retries", 0)) + 1
            item.payload["review_publication_retries"] = retries
            if retries > REVIEW_ERROR_RETRY_CAP:
                emit_panel_publication(ctx, stage=STAGE_PLAN_REVIEW, result="failed")
                return StageOutcome(Disposition.FINISH_FAIL, "review publication retries exhausted")
            item.payload["retry_delay_s"] = float(2 ** (retries - 1))
        return outcome

    def _capture_accepted_review(
        self, item: WorkItem, ctx: StageContext, issue_number: int
    ) -> _AcceptedPlanReview | StageOutcome | None:
        """Bind one new verdict to its exact reviewed plan comment."""
        verdict = item.payload.pop("review_verdict", None)
        if verdict is None:
            return None
        if not isinstance(verdict, ReviewVerdict) or verdict.verdict not in {"GO", "NOGO"}:
            item.payload.pop("accepted_plan_review", None)
            raw_output = verdict.raw if isinstance(verdict, ReviewVerdict) else ""
            diagnostic = bounded_pipeline_diagnostic(raw_output, limit=500).strip()
            invalid_reason = diagnostic or "empty reviewer output"
            raw_review = str(item.payload.get("unclassified_review_text") or "").strip()
            clarification_attempt = int(item.payload.get(_REVIEW_VERDICT_CLARIFICATION_KEY, 0) or 0)
            if raw_review and clarification_attempt < REVIEW_VERDICT_CLARIFICATION_ATTEMPTS:
                # One reviewer response with prose but no final verdict field
                # is not a NOGO. Re-ask with the exact required format and the
                # invalid text as an example of what not to return (#3823).
                clarification_attempt += 1
                item.payload[_REVIEW_VERDICT_CLARIFICATION_KEY] = clarification_attempt
                item.payload["review_verdict_followup_pending"] = True
                item.state = REVIEW_WAIT
                logger.warning(
                    "plan_review:%s: invalid review verdict: %s; clarification "
                    "attempt %d/%d requested",
                    item.issue,
                    invalid_reason,
                    clarification_attempt,
                    REVIEW_VERDICT_CLARIFICATION_ATTEMPTS,
                )
                return StageOutcome(Disposition.RETRY, "review verdict clarification requested")
            if raw_review and clarification_attempt >= REVIEW_VERDICT_CLARIFICATION_ATTEMPTS:
                # Clarification exhausted: the reviewer produced review text
                # but never a final verdict field. This is malformed reviewer
                # output, not a plan decision. Report the response that just
                # failed, not an earlier attempt.
                logger.error(
                    "plan_review:%s: %s after %d clarification attempts: %s",
                    item.issue,
                    MALFORMED_REVIEWER_OUTPUT_PREFIX,
                    REVIEW_VERDICT_CLARIFICATION_ATTEMPTS,
                    invalid_reason,
                )
                return StageOutcome(
                    Disposition.FINISH_FAIL,
                    f"{MALFORMED_REVIEWER_OUTPUT_PREFIX}: {invalid_reason}",
                )
            return _reviewer_failure(item, f"invalid review verdict: {invalid_reason}")
        original_review = str(
            item.payload.get(_ORIGINAL_REVIEW_TEXT_KEY)
            or item.payload.get("unclassified_review_text")
            or ""
        ).strip()
        clarification_attempt = int(item.payload.get(_REVIEW_VERDICT_CLARIFICATION_KEY, 0) or 0)
        if clarification_attempt and original_review:
            # A clarification response only classifies the earlier review.
            # Keep the full review body as the accepted review, and append the
            # resolved verdict field (#3823).
            merged_raw = f"{original_review}\n\n{verdict.raw}".strip()
            verdict = ReviewVerdict(grade=verdict.grade, verdict=verdict.verdict, raw=merged_raw)
            if verdict.verdict == "NOGO":
                item.payload["prior_review"] = merged_raw
        item.payload.pop("unclassified_review_text", None)
        item.payload.pop(_ORIGINAL_REVIEW_TEXT_KEY, None)
        item.payload.pop(_REVIEW_VERDICT_CLARIFICATION_KEY, None)
        item.payload.pop("review_verdict_followup_pending", None)
        revision = int(item.payload.get("plan_revision") or 0)
        plan_comment_body = item.payload.get(_REVIEWED_PLAN_COMMENT_BODY)
        if not isinstance(plan_comment_body, str) or not plan_comment_body:
            # Preserve marker-conflict detection for a legacy in-flight item
            # that predates the exact-body binding.
            journal_snapshot(ctx.artifact_journal.issue_comments(issue_number))
            item.payload.pop("accepted_plan_review", None)
            return _reviewer_failure(item, "reviewed plan identity is unavailable")
        review = _AcceptedPlanReview(verdict, revision, plan_comment_body)
        item.payload["accepted_plan_review"] = review
        item.payload.pop("review_publication_retries", None)
        return review

    def _eval(self, item: WorkItem, ctx: StageContext) -> StepResult:  # noqa: C901
        """Publish one accepted review without charging its retries again."""
        if item.issue is None:  # guarded by step(); kept for type narrowing
            return StageOutcome(Disposition.FINISH_FAIL, "no issue number")
        if ctx.cancellation.is_set():
            return StageOutcome(Disposition.BLOCKED, "plan review cancelled")
        if pre_agent_failure := _review_pre_agent_failure_outcome(item):
            return pre_agent_failure
        issue_number = item.issue
        review = self._capture_accepted_review(item, ctx, issue_number)
        if isinstance(review, StageOutcome):
            return review
        if review is None:
            review = item.payload.get("accepted_plan_review")
        if not isinstance(review, _AcceptedPlanReview):
            if item.payload.get("review_session_error") == "review-provider-unavailable":
                return _provider_failure_outcome(item, ctx)
            return _reviewer_failure(item, "no verdict found")
        verdict = review.verdict

        if identity_outcome := self._review_identity_outcome(item, ctx, review):
            return _clear_stale_failback_marker(item, identity_outcome)
        if review.charged_round is None:
            # A stale-plan recheck is out-of-cycle only when its marker names
            # the reviewed plan: it binds to the current cycle round without
            # incrementing it. Every real verdict, including a recheck,
            # charges the lifetime audit count once.
            recheck_armed = _stale_plan_recheck_armed_for(item, review.plan_comment_body)
            round_done = int(item.payload.get("review_round", 0))
            if not recheck_armed:
                round_done += 1
                item.payload["review_round"] = round_done
            review = replace(review, charged_round=round_done)
            item.payload["accepted_plan_review"] = review
            item.attempts["plan_review_iter"] = item.attempts.get("plan_review_iter", 0) + 1
            item.payload["review_error_retries"] = 0
            item.payload.pop("review_pre_agent_failure_retries", None)
        # GO/NOGO audit text is durable before its proposed label. Regardless
        # of prose, only the confirmed exclusive label below can route.
        if not review.comment_published:
            ctx.artifact_journal.upsert_issue_comment(
                issue_number,
                PLAN_REVIEW_CANONICAL_MARKER,
                _normalize_review_comment(verdict.raw, revision=review.revision),
            )
            review = replace(review, comment_published=True)
            item.payload["accepted_plan_review"] = review
            emit_panel_publication(ctx, stage=STAGE_PLAN_REVIEW, result="ok")
        if identity_outcome := self._review_identity_outcome(item, ctx, review):
            return _clear_stale_failback_marker(item, identity_outcome)

        if verdict.is_go:
            return self._complete_go_with_feedback(item, ctx, review, issue_number)
        return self._complete_nogo(item, ctx, review)

    def _complete_go_with_feedback(
        self, item: WorkItem, ctx: StageContext, review: _AcceptedPlanReview, issue_number: int
    ) -> StepResult:
        """Run one bounded feedback integration before completing an accepted GO."""
        verdict = review.verdict
        # One bounded final planner pass integrates the accepted review's
        # findings when they can improve the plan (#3643). Either outcome
        # (changed plan, kept plan, failed pass) completes the GO below;
        # the guard keys the pass to at most one attempt per lifetime.
        if not item.payload.get(_PLAN_FEEDBACK_INTEGRATED) and _GO_FEEDBACK_RE.search(verdict.raw):
            item.payload[_PLAN_FEEDBACK_INTEGRATED] = True
            item.payload[_PLAN_REVIEW_FINDINGS] = verdict.raw
            logger.info(
                "plan_review:%d: GO with findings; requesting one final planner integration pass",
                issue_number,
            )
            return Continue(next_state=FEEDBACK_WAIT)
        return self._complete_go(item, ctx, review)

    def _submit_amend_job(self, item: WorkItem, ctx: StageContext) -> JobRequest:
        """Submit the planner amend job with the reviewer feedback block.

        Mirrors the AMEND_WAIT contract: build_amend_prompt composes
        get_plan_prompt with the reviewer feedback block in-worker, and the
        worker resumes the planner session (#1817 wires that setup).
        """
        assert item.issue is not None  # noqa: S101 - the stage validates the issue
        logger.info("plan_review:%d: requesting amend job", item.issue)
        workspace = planning_source_workspace_binding(item, ctx)
        _clear_panel_round(item)
        item.payload.pop("accepted_plan_review", None)
        item.payload.pop("review_verdict", None)
        item.payload[_AMEND_JOB_INFLIGHT] = True
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=agent_provider(ctx, "planner"),
            model=stage_model(ctx, "planner", planner_model),
            prompt_builder=build_amend_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(
                ctx,
                "planner",
                planner_claude_timeout,
                provider=agent_provider(ctx, "plan-reviewer"),
            ),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLANNER,
            execution_request=ExecutionRequest(
                AgentRole.PLANNER,
                (
                    AgentOperation.AMEND
                    if AGENT_PLANNER in item.session_bindings or AGENT_PLANNER in item.session_ids
                    else AgentOperation.PLAN
                ),
                agent_session_lifecycle(item, AGENT_PLANNER),
            ),
            resume_session_id=item.session_ids.get(AGENT_PLANNER),
            resume_binding=item.session_bindings.get(AGENT_PLANNER),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _prompt_field(item, item.payload.get("issue_body", "")),
                "advise_findings": _prompt_field(item, item.payload.get("advise_findings", "")),
                "prior_review": _prompt_field(item, item.payload.get("prior_review", "")),
                "plan_history": _prompt_field(
                    item, _plan_history(ctx.artifact_journal.issue_comments(item.issue))
                ),
            },
            descr="amend",
        )
        return JobRequest(job, on_done_state="REVIEW_WAIT")

    def _submit_feedback_integrate_job(self, item: WorkItem, ctx: StageContext) -> JobRequest:
        """Submit the one bounded final planner integration job (#3643).

        The pass resumes the planner session with the accepted review's
        findings. The stage tolerates either outcome: the integrated plan
        text is captured for the implementer, and EVAL's guard routes a
        second GO straight to the GO completion.
        """
        assert item.issue is not None  # noqa: S101 - the stage validates the issue
        logger.info("plan_review:%d: requesting feedback-integrate job", item.issue)
        workspace = planning_source_workspace_binding(item, ctx)
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=agent_provider(ctx, "planner"),
            model=stage_model(ctx, "planner", planner_model),
            prompt_builder=build_feedback_integrate_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(
                ctx,
                "planner",
                planner_claude_timeout,
                provider=agent_provider(ctx, "plan-reviewer"),
            ),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLANNER,
            execution_request=ExecutionRequest(
                AgentRole.PLANNER,
                (
                    AgentOperation.AMEND
                    if AGENT_PLANNER in item.session_bindings or AGENT_PLANNER in item.session_ids
                    else AgentOperation.PLAN
                ),
                agent_session_lifecycle(item, AGENT_PLANNER),
            ),
            resume_session_id=item.session_ids.get(AGENT_PLANNER),
            resume_binding=item.session_bindings.get(AGENT_PLANNER),
            # build_feedback_integrate_prompt composes the plan prompt with
            # the accepted-review findings block in-worker. The pass is
            # non-blocking: either outcome re-enters EVAL, whose guard
            # routes straight to the GO completion.
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _prompt_field(item, item.payload.get("issue_body", "")),
                "advise_findings": _prompt_field(item, item.payload.get("advise_findings", "")),
                "prior_review": _prompt_field(item, item.payload.get(_PLAN_REVIEW_FINDINGS, "")),
                "plan_history": _prompt_field(
                    item, _plan_history(ctx.artifact_journal.issue_comments(item.issue))
                ),
            },
            descr="feedback-integrate",
        )
        return JobRequest(job, on_done_state="EVAL")

    def _complete_nogo(
        self, item: WorkItem, ctx: StageContext, review: _AcceptedPlanReview
    ) -> StepResult:
        """Confirm NOGO and apply the remaining review and plan budgets."""
        assert item.issue is not None  # noqa: S101 - EVAL validates the issue
        round_done = review.charged_round
        assert round_done is not None  # noqa: S101 - EVAL charges the review
        verdict = review.verdict

        # Every NOGO is durable control state, including rounds that can still
        # amend. The replacement plan publication transitions back to
        # state:needs-plan only after both canonical comments are updated.
        review = replace(review, label_proposed=True)
        item.payload["accepted_plan_review"] = review
        self._write_verdict_labels(item.issue, ctx, is_go=False)
        if not is_exclusive_plan_state(
            _require_issue_labels(item, ctx),
            STATE_PLAN_NO_GO,
        ):
            return StageOutcome(Disposition.RETRY, "plan-no-go label was not confirmed")
        if identity_outcome := self._review_identity_outcome(item, ctx, review):
            return _clear_stale_failback_marker(item, identity_outcome)

        # A stale-plan recheck NO-GO means the accepted plan no longer
        # applies to the current tree. Consume a marker that names the
        # reviewed plan only after label confirmation and plan-identity
        # checks, so a retry keeps the out-of-cycle policy. Reset the
        # cycle-relative counter so the amended plan receives the full
        # ordinary review cycle.
        if _stale_plan_recheck_armed_for(item, review.plan_comment_body):
            item.payload.pop("stale_plan_recheck", None)
            item.payload["review_round"] = 0
            logger.warning(
                "plan_review:%d: stale-plan recheck failed (%s); re-planning "
                "the accepted plan against the current tree",
                item.issue,
                verdict.verdict,
            )
            return Continue(next_state="AMEND_WAIT")

        # NOGO: amend within the cycle-relative budget.
        budget_iter = ctx.budget("plan_review_iter")
        if round_done < budget_iter:
            logger.info(
                "plan_review:%d: %s verdict (round %d/%d); amending plan",
                item.issue,
                verdict.verdict,
                round_done,
                budget_iter,
            )
            return Continue(next_state="AMEND_WAIT")

        # Iteration cap: fail back with state:plan-no-go already durable —
        # "nogo" while plan_cycles remain, "plan_cycles_exhausted" once the
        # cycle budget is consumed (routes to finished(fail) via ROUTES).
        logger.warning(
            "plan_review:%d: %s exhausted (round %d/%d); applying no-go label",
            item.issue,
            verdict.verdict,
            round_done,
            budget_iter,
        )
        cycles = item.attempts.get("plan_cycles", 0) + 1
        item.attempts["plan_cycles"] = cycles
        if cycles >= ctx.budget("plan_cycles"):
            _complete_review_cycle(item, ctx)
            logger.error(
                "plan_review:%d: plan_cycles exhausted (%d/%d)",
                item.issue,
                cycles,
                ctx.budget("plan_cycles"),
            )
            return StageOutcome(Disposition.FAIL_BACK, "plan_cycles_exhausted")
        return StageOutcome(Disposition.FAIL_BACK, "nogo")

    # --- Decomposition transaction (issue #2982) ---------------------------

    def _decomposition_step(self, item: WorkItem, ctx: StageContext) -> StepResult | None:
        """Dispatch one decomposition state, or None for an unknown state."""
        handlers: dict[str, Callable[[WorkItem, StageContext], StepResult]] = {
            DECOMP_GEN_WAIT: self._submit_decomposition_generation,
            DECOMP_GEN_EVAL: self._eval_decomposition_generation,
            DECOMP_REVIEW_WAIT: self._submit_decomposition_review,
            DECOMP_REVIEW_EVAL: self._eval_decomposition_review,
            DECOMP_CHILDREN_WAIT: self._submit_decomposition_children,
            DECOMP_CHILDREN_EVAL: self._eval_decomposition_children,
            DECOMP_PARENT_WAIT: self._submit_parent_transition,
            DECOMP_PARENT_EVAL: self._eval_parent_transition,
            DECOMP_LABELS_WAIT: self._submit_child_labels,
            DECOMP_LABELS_EVAL: self._eval_child_labels,
        }
        handler = handlers.get(item.state)
        if handler is None:
            return None
        return handler(item, ctx)

    def _start_or_resume_decomposition(
        self, item: WorkItem, ctx: StageContext, trigger: str
    ) -> StepResult:
        """Publish the intent, then resume at the exact durable record point.

        The intent is immutable per parent and requirements epoch. A later
        plan fingerprint in the same epoch recovers the intent and can never
        create a second tree. Partial records from a restart reconcile in the
        published order without redoing a confirmed step.
        """
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        if ctx.dry_run:
            preview = self._decomposition_dry_run_preview(item, ctx, trigger)
            logger.warning(
                "plan_review:%d: decomposition dry-run preview: %s",
                item.issue,
                preview,
            )
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_dry_run_preview")
        epoch = requirements_epoch(_issue_body(item))
        item.payload[_DECOMP_EPOCH_KEY] = epoch
        item.payload[_DECOMP_TRIGGER_KEY] = trigger
        comments = ctx.artifact_journal.issue_comments(item.issue)
        intent = recover_decomposition_intent(comments, epoch)
        if intent is None:
            intent = publish_decomposition_intent(
                item.issue,
                build_decomposition_intent(item, comments, epoch, trigger),
                ctx.artifact_journal,
            )
        item.payload[_DECOMP_INTENT_KEY] = intent
        comments = ctx.artifact_journal.issue_comments(item.issue)
        # Fast-forward through durable records, newest first.
        transition = recover_decomposition_transition(comments, epoch)
        bindings = recover_decomposition_bindings(comments, epoch)
        if transition is not None and bindings is not None:
            seal = recover_decomposition_seal(comments, epoch)
            if seal is not None and bindings.seal_digest == seal.seal_digest:
                return self._resume_bound_children(item, ctx, seal, bindings)
        seal = recover_decomposition_seal(comments, epoch)
        if seal is not None:
            return Continue(next_state=DECOMP_CHILDREN_WAIT)
        draft_nodes = recover_decomposition_draft(comments, epoch)
        if draft_nodes is not None:
            units = normalize_work_tree(draft_nodes)
            if units is None:
                logger.error(
                    "plan_review:%d: durable draft record is unreadable; fail closed",
                    item.issue,
                )
                return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
            item.payload[_DECOMP_DRAFT_KEY] = [unit.as_dict() for unit in units]
            item.payload[_DECOMP_DRAFT_DIGEST_KEY] = tree_digest(units)
            return Continue(next_state=DECOMP_REVIEW_WAIT)
        return Continue(next_state=DECOMP_GEN_WAIT)

    def _decomposition_dry_run_preview(
        self, item: WorkItem, ctx: StageContext, trigger: str
    ) -> dict[str, object]:
        """Build the read-only preview of the complete decomposition transition."""
        from hephaestus.automation.plan_decomposition import build_requirement_manifest

        assert item.issue is not None  # noqa: S101 - step() validates the issue
        epoch = requirements_epoch(_issue_body(item))
        comments = ctx.artifact_journal.issue_comments(item.issue)
        intent = recover_decomposition_intent(comments, epoch)
        requirement_ids = (
            [ref["identifier"] for ref in intent.requirement_manifest]
            if intent is not None
            else [
                ref.identifier
                for ref in build_requirement_manifest(parent_requirement_texts(_issue_body(item)))
            ]
        )
        finding_ids = (
            [ref["identifier"] for ref in intent.finding_manifest] if intent is not None else []
        )
        return {
            "trigger": trigger,
            "requirements_epoch": epoch,
            "source_plan_revision": int(item.payload.get("plan_revision") or 1),
            "requirement_identifiers": requirement_ids,
            "finding_identifiers": finding_ids,
            "generation_job": "one-shot decomposition generation session",
            "review_job": "one-shot independent review bound to the draft digest",
            "child_labels": [STATE_NEEDS_PLAN],
            "parent_transition": {
                "labels_added": ["epic", STATE_SKIP],
                "labels_removed": [STATE_NEEDS_PLAN, STATE_PLAN_NO_GO, STATE_PLAN_GO],
                "title_and_body": "preserved",
            },
        }

    def _submit_decomposition_generation(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Submit the one-shot decomposition generation session."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        intent = item.payload.get(_DECOMP_INTENT_KEY)
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        if not isinstance(intent, DecompositionIntent) or not epoch:
            return StageOutcome(Disposition.FINISH_FAIL, "decomposition intent is unavailable")
        rounds = int(item.payload.get(_DECOMP_GEN_ROUNDS_KEY, 0))
        if rounds >= DECOMPOSITION_MODEL_ROUNDS:
            logger.error("plan_review:%d: generation rounds exhausted", item.issue)
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_generation_exhausted")
        item.payload[_DECOMP_GEN_ROUNDS_KEY] = rounds + 1
        comments = ctx.artifact_journal.issue_comments(item.issue)
        plan_text = complete_current_plan_context(comments)
        logger.info(
            "plan_review:%d: requesting decomposition generation job epoch=%s round=%d",
            item.issue,
            epoch,
            rounds + 1,
        )
        workspace = planning_source_workspace_binding(item, ctx)
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=agent_provider(ctx, "planner"),
            model=stage_model(ctx, "planner", planner_model),
            prompt_builder=get_plan_decomposition_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(
                ctx,
                "planner",
                planner_claude_timeout,
                provider=agent_provider(ctx, "plan-reviewer"),
            ),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLANNER,
            session_key=decomposition_generation_session_key(epoch),
            require_new_session=True,
            execution_request=ExecutionRequest(
                AgentRole.PLANNER,
                AgentOperation.PLAN,
                SessionLifecycle.START_NEW,
            ),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "issue_body": _review_prompt_field(item, item.payload.get("issue_body", "")),
                "plan_text": _review_prompt_field(item, plan_text),
                "requirement_manifest": _bounded_decomposition_sequence(
                    item, intent.requirement_manifest
                ),
                "finding_manifest": _bounded_decomposition_sequence(item, intent.finding_manifest),
                "requirements_epoch": epoch,
                "source_plan_revision": intent.source_plan_revision,
                "source_plan_fingerprint": intent.source_plan_fingerprint,
                "rejected_draft_digest": str(item.payload.get(_DECOMP_REJECTED_KEY) or ""),
                "validation_errors": _bounded_decomposition_sequence(
                    item, item.payload.get(_DECOMP_ERRORS_KEY, ())
                ),
                "review_findings": _review_prompt_field(
                    item, str(item.payload.get(_DECOMP_FINDINGS_KEY) or "")
                ),
            },
            descr="decompose",
        )
        return JobRequest(job, on_done_state=DECOMP_GEN_EVAL)

    def _eval_decomposition_generation(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Validate one generation output, publish the draft, or re-request."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        if pre_agent_failure := _decomposition_pre_agent_failure_outcome(item):
            return pre_agent_failure
        output = item.payload.pop(_DECOMP_OUTPUT_KEY, None)
        item.payload.pop(_DECOMP_ERRORS_KEY, None)
        if not isinstance(output, str) or not output.strip():
            return _decomposition_retry(
                item,
                "decomposition_generation_retries",
                wait_state=DECOMP_GEN_WAIT,
                cap=DECOMPOSITION_GITHUB_RETRIES,
                reason="generation_output",
            )
        units = parse_decomposition_tree_output(output)
        if units is None:
            errors: list[str] = ["output did not contain one valid complete work-unit JSON array"]
        else:
            intent = item.payload.get(_DECOMP_INTENT_KEY)
            requirement_ids = (
                [ref["identifier"] for ref in intent.requirement_manifest]
                if isinstance(intent, DecompositionIntent)
                else []
            )
            finding_ids = (
                [ref["identifier"] for ref in intent.finding_manifest]
                if isinstance(intent, DecompositionIntent)
                else []
            )
            errors = work_tree_errors(
                units,
                requirement_ids=requirement_ids,
                finding_ids=finding_ids,
            )
        if errors:
            if int(item.payload.get(_DECOMP_GEN_ROUNDS_KEY, 0)) >= DECOMPOSITION_MODEL_ROUNDS:
                logger.error(
                    "plan_review:%d: generation validation failed %d times; fail closed",
                    item.issue,
                    int(item.payload.get(_DECOMP_GEN_ROUNDS_KEY, 0)),
                )
                return StageOutcome(Disposition.BLOCKED, "plan_decomposition_generation_exhausted")
            item.payload[_DECOMP_REJECTED_KEY] = hashlib.sha256(output.encode("utf-8")).hexdigest()
            item.payload[_DECOMP_ERRORS_KEY] = tuple(errors[:16])
            logger.warning(
                "plan_review:%d: draft rejected with %d validation errors",
                item.issue,
                len(errors),
            )
            return Continue(next_state=DECOMP_GEN_WAIT)
        if units is None:  # pragma: no cover - errors is empty only after a parse
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_generation_invalid")
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        draft_digest = tree_digest(units)
        publish_decomposition_draft(
            item.issue,
            epoch,
            draft_digest,
            [unit.as_dict() for unit in units],
            ctx.artifact_journal,
        )
        item.payload[_DECOMP_DRAFT_KEY] = [unit.as_dict() for unit in units]
        item.payload[_DECOMP_DRAFT_DIGEST_KEY] = draft_digest
        item.payload.pop(_DECOMP_REJECTED_KEY, None)
        item.payload.pop("decomposition_pre_agent_failure_retries", None)
        logger.info(
            "plan_review:%d: validated draft %s with %d work units",
            item.issue,
            draft_digest[:12],
            len(units),
        )
        return Continue(next_state=DECOMP_REVIEW_WAIT)

    def _submit_decomposition_review(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Submit the one-shot independent review bound to the draft digest."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        draft = item.payload.get(_DECOMP_DRAFT_KEY)
        digest = str(item.payload.get(_DECOMP_DRAFT_DIGEST_KEY) or "")
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        if not isinstance(draft, list) or not draft or not digest or not epoch:
            return StageOutcome(Disposition.FINISH_FAIL, "decomposition draft is unavailable")
        rounds = int(item.payload.get(_DECOMP_REVIEW_ROUNDS_KEY, 0))
        if rounds >= DECOMPOSITION_MODEL_ROUNDS:
            logger.error("plan_review:%d: review rounds exhausted", item.issue)
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_review_exhausted")
        item.payload[_DECOMP_REVIEW_ROUNDS_KEY] = rounds + 1
        units = normalize_work_tree(draft)
        if units is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        layers = topological_layers(units)
        if layers is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        intent = item.payload.get(_DECOMP_INTENT_KEY)
        comments = ctx.artifact_journal.issue_comments(item.issue)
        logger.info(
            "plan_review:%d: requesting independent decomposition review job draft=%s",
            item.issue,
            digest[:12],
        )
        workspace = planning_source_workspace_binding(item, ctx)
        job = AgentJob(
            repo=item.repo,
            issue=item.issue,
            agent=agent_provider(ctx, "plan-reviewer"),
            model=stage_model(ctx, "plan-reviewer", reviewer_model),
            prompt_builder=get_plan_decomposition_review_prompt,
            cwd=_review_job_cwd(item, ctx, workspace),
            timeout_s=stage_timeout(ctx, "reviewer", plan_reviewer_claude_timeout),
            workspace=workspace,
            sandbox="read-only",
            allowed_tools="Read,Glob,Grep",
            session_agent=AGENT_PLAN_REVIEWER,
            session_key=decomposition_review_session_key(epoch, digest),
            require_new_session=True,
            execution_request=ExecutionRequest(
                AgentRole.PLAN_REVIEWER,
                AgentOperation.PLAN_REVIEW,
                SessionLifecycle.START_NEW,
            ),
            prompt_kwargs={
                "issue_number": item.issue,
                "issue_title": item.payload.get("issue_title", ""),
                "plan_text": _review_prompt_field(item, complete_current_plan_context(comments)),
                "draft_digest": digest,
                "tree_json": _review_prompt_field(item, _tree_json(units)),
                "requirement_manifest": _bounded_decomposition_sequence(
                    item,
                    intent.requirement_manifest if isinstance(intent, DecompositionIntent) else [],
                ),
                "finding_manifest": _bounded_decomposition_sequence(
                    item,
                    intent.finding_manifest if isinstance(intent, DecompositionIntent) else [],
                ),
                "layers": _bounded_decomposition_sequence(item, layers),
            },
            descr="decomposition review",
        )
        return JobRequest(job, on_done_state=DECOMP_REVIEW_EVAL)

    def _eval_decomposition_review(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Accept only a valid GO receipt for the exact draft digest."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        output = item.payload.pop(_DECOMP_REVIEW_OUTPUT_KEY, None)
        digest = str(item.payload.get(_DECOMP_DRAFT_DIGEST_KEY) or "")
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        if not isinstance(output, str) or not output.strip():
            return _decomposition_retry(
                item,
                "decomposition_review_retries",
                wait_state=DECOMP_REVIEW_WAIT,
                cap=DECOMPOSITION_GITHUB_RETRIES,
                reason="review_output",
            )
        verdict = parse_decomposition_review_receipt(output, digest)
        if verdict != "GO":
            if int(item.payload.get(_DECOMP_REVIEW_ROUNDS_KEY, 0)) >= DECOMPOSITION_MODEL_ROUNDS:
                return StageOutcome(Disposition.BLOCKED, "plan_decomposition_review_exhausted")
            item.payload[_DECOMP_FINDINGS_KEY] = output.strip()[:2000]
            logger.warning("plan_review:%d: independent review did not approve", item.issue)
            return Continue(next_state=DECOMP_GEN_WAIT)
        publish_decomposition_review_receipt(
            item.issue,
            DecompositionReviewReceipt(
                requirements_epoch=epoch,
                draft_digest=digest,
                verdict="GO",
                recorded_at=recorded_at(),
            ),
            ctx.artifact_journal,
        )
        draft = item.payload.get(_DECOMP_DRAFT_KEY)
        units = normalize_work_tree(draft) if isinstance(draft, list) else None
        if units is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        publish_decomposition_seal(
            item.issue,
            DecompositionSeal(
                requirements_epoch=epoch,
                draft_digest=digest,
                nodes=tuple(unit.as_dict() for unit in units),
            ),
            ctx.artifact_journal,
        )
        logger.info("plan_review:%d: sealed approved tree %s", item.issue, digest[:12])
        return Continue(next_state=DECOMP_CHILDREN_WAIT)

    def _submit_decomposition_children(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Submit the host-owned child creation and exact-readback job."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        draft = item.payload.get(_DECOMP_DRAFT_KEY)
        units = normalize_work_tree(draft) if isinstance(draft, list) else None
        if units is None or not epoch:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        layers = topological_layers(units)
        if layers is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        request = DecompositionChildrenRequest(
            repository=f"{ctx.org}/{item.repo}".casefold(),
            issue_number=item.issue,
            deadline_s=stage_network_deadline(ctx),
            tree=FrozenJson.snapshot([unit.as_dict() for unit in units]),
            requirements_epoch=epoch,
            layers=FrozenJson.snapshot([list(layer) for layer in layers]),
        )
        return JobRequest(
            GitHubJob(
                repo=item.repo,
                repo_root=Path(str(ctx.paths.repo_root)),
                request=request,
                descr="decomposition_children",
            ),
            on_done_state=DECOMP_CHILDREN_EVAL,
        )

    def _eval_decomposition_children(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Publish the bindings after the host verified every child readback."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        receipt = item.payload.get(_DECOMP_CHILDREN_JOB_KEY)
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        if not isinstance(receipt, DecompositionChildrenCreated):
            return _decomposition_retry(
                item,
                _DECOMP_CHILDREN_RETRIES_KEY,
                wait_state=DECOMP_CHILDREN_WAIT,
                cap=DECOMPOSITION_GITHUB_RETRIES,
                reason="children_job",
            )
        if receipt.failures:
            logger.error(
                "plan_review:%d: child creation failed closed: %s",
                item.issue,
                "; ".join(receipt.failures),
            )
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_children_failed")
        children = receipt.children.thaw()
        if not isinstance(children, list):  # pragma: no cover - receipt validation
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_children_failed")
        publish_decomposition_bindings(
            item.issue,
            DecompositionBindings(
                requirements_epoch=epoch,
                seal_digest=receipt.seal_digest,
                bindings=tuple((str(entry["node_id"]), int(entry["issue"])) for entry in children),
            ),
            ctx.artifact_journal,
        )
        item.payload[_DECOMP_CHILDREN_KEY] = [
            {
                "node_id": str(entry["node_id"]),
                "issue": int(entry["issue"]),
                "layer": int(entry["layer"]),
            }
            for entry in children
        ]
        return Continue(next_state=DECOMP_PARENT_WAIT)

    def _submit_parent_transition(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Submit the ordered parent summary and exclusive epic transition."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        children = item.payload.get(_DECOMP_CHILDREN_KEY)
        if not epoch or not isinstance(children, list) or not children:
            return StageOutcome(Disposition.FINISH_FAIL, "decomposition bindings unavailable")
        ordered = [(str(entry["node_id"]), int(entry["issue"])) for entry in children]
        draft = item.payload.get(_DECOMP_DRAFT_KEY)
        units = normalize_work_tree(draft) if isinstance(draft, list) else None
        if units is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        layers = topological_layers(units)
        if layers is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        summary_marker = f"<!-- hephaestus-plan-decomposition-summary:v1:{epoch} -->"
        summary_body = render_decomposition_summary_body(
            parent_issue=item.issue,
            epoch=epoch,
            ordered_issues=ordered,
            layers=layers,
            bindings=dict(ordered),
        )
        request = DecompositionParentTransitionRequest(
            repository=f"{ctx.org}/{item.repo}".casefold(),
            issue_number=item.issue,
            deadline_s=stage_network_deadline(ctx),
            summary_marker=summary_marker,
            summary_body=summary_body,
            labels_to_add=("epic", STATE_SKIP),
            labels_to_remove=(STATE_NEEDS_PLAN, STATE_PLAN_NO_GO, STATE_PLAN_GO),
        )
        return JobRequest(
            GitHubJob(
                repo=item.repo,
                repo_root=Path(str(ctx.paths.repo_root)),
                request=request,
                descr="decomposition_parent_transition",
            ),
            on_done_state=DECOMP_PARENT_EVAL,
        )

    def _eval_parent_transition(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Confirm the exclusive parent state before any child label write."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        receipt = item.payload.get(_DECOMP_PARENT_JOB_KEY)
        if not isinstance(receipt, DecompositionParentTransitioned):
            return _decomposition_retry(
                item,
                _DECOMP_PARENT_RETRIES_KEY,
                wait_state=DECOMP_PARENT_WAIT,
                cap=DECOMPOSITION_GITHUB_RETRIES,
                reason="parent_transition",
            )
        if receipt.failures:
            logger.error(
                "plan_review:%d: parent transition failed closed: %s",
                item.issue,
                "; ".join(receipt.failures),
            )
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_parent_failed")
        return Continue(next_state=DECOMP_LABELS_WAIT)

    def _submit_child_labels(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Add and confirm state:needs-plan on every child after the parent."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        children = item.payload.get(_DECOMP_CHILDREN_KEY)
        if not epoch or not isinstance(children, list) or not children:
            return StageOutcome(Disposition.FINISH_FAIL, "decomposition bindings unavailable")
        labels = ctx.github.gh_issue_json(item.issue).get("labels", [])
        names = [
            entry["name"] if isinstance(entry, dict) else str(entry)
            for entry in (labels if isinstance(labels, list) else [])
        ]
        severity = next(
            (name for name in names if isinstance(name, str) and name.startswith("severity:")),
            None,
        )
        request = DecompositionChildLabelsRequest(
            repository=f"{ctx.org}/{item.repo}".casefold(),
            issue_number=item.issue,
            deadline_s=stage_network_deadline(ctx),
            children=FrozenJson.snapshot(children),
            labels_to_add=((STATE_NEEDS_PLAN, severity) if severity else (STATE_NEEDS_PLAN,)),
        )
        return JobRequest(
            GitHubJob(
                repo=item.repo,
                repo_root=Path(str(ctx.paths.repo_root)),
                request=request,
                descr="decomposition_child_labels",
            ),
            on_done_state=DECOMP_LABELS_EVAL,
        )

    def _eval_child_labels(self, item: WorkItem, ctx: StageContext) -> StepResult:
        """Publish the complete transition receipt and release the children."""
        assert item.issue is not None  # noqa: S101 - step() validates the issue
        receipt = item.payload.get(_DECOMP_LABELS_JOB_KEY)
        epoch = str(item.payload.get(_DECOMP_EPOCH_KEY) or "")
        if not isinstance(receipt, DecompositionChildLabelsApplied):
            return _decomposition_retry(
                item,
                _DECOMP_LABELS_RETRIES_KEY,
                wait_state=DECOMP_LABELS_WAIT,
                cap=DECOMPOSITION_GITHUB_RETRIES,
                reason="child_labels",
            )
        if receipt.failures:
            logger.error(
                "plan_review:%d: child labels failed closed: %s",
                item.issue,
                "; ".join(receipt.failures),
            )
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_labels_failed")
        confirmed = receipt.confirmed.thaw()
        confirmed_nodes = (
            [str(entry.get("node_id") or "") for entry in confirmed]
            if isinstance(confirmed, list)
            else []
        )
        publish_decomposition_transition(
            item.issue,
            DecompositionTransitionReceipt(
                requirements_epoch=epoch,
                labels_added=("epic", STATE_SKIP),
                labels_removed=(STATE_NEEDS_PLAN, STATE_PLAN_NO_GO, STATE_PLAN_GO),
                needs_plan_confirmed=tuple(confirmed_nodes),
                summary_confirmed=True,
            ),
            ctx.artifact_journal,
        )
        children = item.payload.get(_DECOMP_CHILDREN_KEY)
        count = len(children) if isinstance(children, list) else 0
        logger.info(
            "plan_review:%d: decomposition complete; %d single-pull-request children",
            item.issue,
            count,
        )
        return StageOutcome(
            Disposition.FINISH_PASS,
            f"plan decomposed into {count} single-pull-request issues",
        )

    def _resume_bound_children(
        self,
        item: WorkItem,
        ctx: StageContext,
        seal: DecompositionSeal,
        bindings: DecompositionBindings,
    ) -> StepResult:
        """Complete a restart whose records already bind children to issues."""
        units = normalize_work_tree(seal.nodes)
        if units is None:
            return StageOutcome(Disposition.BLOCKED, "plan_decomposition_draft_unreadable")
        item.payload[_DECOMP_DRAFT_KEY] = [unit.as_dict() for unit in units]
        item.payload[_DECOMP_DRAFT_DIGEST_KEY] = seal.draft_digest
        item.payload[_DECOMP_CHILDREN_KEY] = [
            {"node_id": node_id, "issue": issue, "layer": 0} for node_id, issue in bindings.bindings
        ]
        return Continue(next_state=DECOMP_PARENT_WAIT)

    @staticmethod
    def _review_identity_outcome(
        item: WorkItem,
        ctx: StageContext,
        review: _AcceptedPlanReview,
        *,
        snapshot: JournalSnapshot | None = None,
    ) -> StageOutcome | None:
        """Reject a changed plan and remove any label this result proposed."""
        assert item.issue is not None  # noqa: S101 - EVAL validates the issue
        if snapshot is None:
            snapshot = journal_snapshot(ctx.artifact_journal.issue_comments(item.issue))
        if (
            snapshot.current_plan
            and snapshot.revision == review.revision
            and snapshot.current_plan_body == review.plan_comment_body
        ):
            return None
        if review.label_proposed:
            add, remove = enter_planning_transition()
            ctx.github.edit_labels(item.issue, add=add, remove=remove)
            labels = _require_issue_labels(item, ctx)
            if not is_exclusive_plan_state(labels, STATE_NEEDS_PLAN):
                return StageOutcome(Disposition.RETRY, "changed plan state was not confirmed")
        # A plan change ends the armed recheck for the old accepted plan.
        # Clear the marker so it cannot classify one round of the next plan.
        item.payload.pop("stale_plan_recheck", None)
        return StageOutcome(
            Disposition.FAIL_BACK, "plan_changed" if snapshot.current_plan else "plan_missing"
        )

    def _complete_go(
        self, item: WorkItem, ctx: StageContext, review: _AcceptedPlanReview
    ) -> StepResult:
        """Apply GO and release the main stage."""
        assert item.issue is not None  # noqa: S101 - _eval narrows the issue
        logger.info("plan_review:%d: GO verdict; applying label and advancing", item.issue)
        review = replace(review, label_proposed=True)
        item.payload["accepted_plan_review"] = review
        self._write_verdict_labels(item.issue, ctx, is_go=True)
        if not is_exclusive_plan_state(
            _require_issue_labels(item, ctx),
            STATE_PLAN_GO,
        ):
            return StageOutcome(Disposition.RETRY, "plan-go label was not confirmed")
        if identity_outcome := self._review_identity_outcome(item, ctx, review):
            return _clear_stale_failback_marker(item, identity_outcome)
        _complete_review_cycle(item, ctx)
        # Keep the recheck marker for the GO-to-implementation handoff. It is
        # the within-run, plan-identity-keyed suppression that prevents the
        # stale gate from re-arming on the unchanged plan.
        return StageOutcome(Disposition.ADVANCE, "plan approved")

    @staticmethod
    def _write_verdict_labels(issue_number: int, ctx: StageContext, *, is_go: bool) -> None:
        """Write a verdict label.

        The caller must re-read and confirm an exclusive state before using
        this write to route the item.

        Args:
            issue_number: GitHub issue number.
            ctx: Stage context carrying the GitHub accessor.
            is_go: True for a GO verdict, False for NOGO-exhausted.

        """
        label_to_add, labels_to_remove = apply_plan_verdict(is_go=is_go)
        ctx.github.edit_labels(
            issue_number,
            add=[label_to_add],
            remove=labels_to_remove,
        )

    def on_job_done(  # noqa: C901 - panel and legacy result paths share one entry
        self, item: WorkItem, result: JobResult, ctx: StageContext
    ) -> None:
        """Store job results on the item payload (state is still the WAIT state).

        Args:
            item: The work item to update.
            result: The job result from the worker pool.
            ctx: Stage context.

        """
        panel_current = item.payload.get(_PANEL_CURRENT_KEY)
        if item.state == REVIEW_WAIT and isinstance(panel_current, dict):
            stream_key = str(panel_current.get("stream_key") or "")
            store = ctx.plan_review_sessions
            if result.session_lost:
                if store is not None and stream_key:
                    store.mark_stream_recovery_required(stream_key)
                item.payload[_PANEL_FAILURE_KEY] = {
                    "class": "agent_job_failed",
                    "error": "panel session lost",
                }
                return
            if result.session_id and store is not None and stream_key:
                try:
                    store.bind_stream_session(stream_key, result.session_id, result.session_binding)
                except PlanReviewSessionLostError:
                    store.mark_stream_recovery_required(stream_key)
                    item.payload[_PANEL_FAILURE_KEY] = {
                        "class": "agent_job_failed",
                        "error": "panel session identity changed",
                    }
                    return
            if not result.ok:
                item.payload[_PANEL_FAILURE_KEY] = {
                    "class": (
                        "pre_agent_failure"
                        if result.pre_agent_failure
                        else _panel_failure_class(result.error)
                    ),
                    "error": result.error or "agent job failed",
                }
                return
            item.payload[_PANEL_RAW_KEY] = result.value if isinstance(result.value, str) else ""
            return
        amend_job = bool(item.payload.pop(_AMEND_JOB_INFLIGHT, False))
        if amend_job and not result.ok:
            reason = _safe_agent_failure_reason(result.error)
            cause = bounded_pipeline_diagnostic(result.error or "", limit=500)
            detail = cause if reason == "agent job failed" and cause else reason
            if cause and cause != detail:
                detail = f"{detail} ({cause})"
            logger.error(
                "plan_review:%s: amend agent failed due to %s; retrying amend",
                item.issue,
                detail,
            )
            if is_prompt_size_failure(result.error):
                item.payload[_AMEND_COMPACT_PROMPT] = True
            _reset_planner_amend_session(item)
            item.payload[_AMEND_JOB_ERROR] = bounded_pipeline_diagnostic(detail, limit=500)
            return
        if (
            not result.ok
            and result.pre_agent_failure
            and item.state in {REVIEW_WAIT, DECOMP_GEN_WAIT}
        ):
            _record_pre_agent_failure(
                item,
                "review" if item.state == REVIEW_WAIT else "decomposition",
                result,
            )
            return
        if _checkpoint_review_identity(item, result, ctx):
            return
        if not result.ok:
            if is_prompt_size_failure(result.error):
                item.payload[_REVIEW_COMPACT_PROMPT] = True
                if item.state == REVIEW_WAIT:
                    item.payload["review_session_error"] = "review-session-lost"
            reason = _safe_agent_failure_reason(result.error)
            cause = bounded_pipeline_diagnostic(result.error or "", limit=500)
            if reason == "agent job failed" and cause:
                detail = cause
            elif cause and cause != reason:
                detail = f"{reason} ({cause})"
            else:
                detail = reason
            diagnostic = _safe_agent_failure_diagnostic(result.stderr_tail)
            if diagnostic:
                logger.error(
                    "plan_review:%s: agent failed due to %s; diagnostic: %s; retrying review loop",
                    item.issue,
                    detail,
                    diagnostic,
                )
            else:
                logger.error(
                    "plan_review:%s: agent failed due to %s; retrying review loop",
                    item.issue,
                    detail,
                )
            return

        if result.value is not None:
            self._record_job_value(item, result.value, ctx)

    def _record_job_value(self, item: WorkItem, value: object, ctx: StageContext) -> None:
        """Route one successful job value to its WAIT-state recorder."""
        if item.state == "REVIEW_WAIT":
            _record_review_value(item, value, ctx)
        elif item.state == "AMEND_WAIT" and isinstance(value, str):
            _record_amendment_value(item, value, ctx)
        elif item.state == DECOMP_GEN_WAIT and isinstance(value, str):
            item.payload[_DECOMP_OUTPUT_KEY] = value
        elif item.state == DECOMP_REVIEW_WAIT and isinstance(value, str):
            item.payload[_DECOMP_REVIEW_OUTPUT_KEY] = value
        elif item.state == DECOMP_CHILDREN_WAIT and isinstance(value, DecompositionChildrenCreated):
            item.payload[_DECOMP_CHILDREN_JOB_KEY] = value
        elif item.state == DECOMP_PARENT_WAIT and isinstance(
            value, DecompositionParentTransitioned
        ):
            item.payload[_DECOMP_PARENT_JOB_KEY] = value
        elif item.state == DECOMP_LABELS_WAIT and isinstance(
            value, DecompositionChildLabelsApplied
        ):
            item.payload[_DECOMP_LABELS_JOB_KEY] = value
        elif item.state == FEEDBACK_WAIT and isinstance(value, str):
            _record_feedback_value(item, value, ctx)
