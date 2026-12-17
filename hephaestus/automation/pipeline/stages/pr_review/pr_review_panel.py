"""Stage adapter for the sequential PR-review panel.

The adapter captures one source snapshot for a logical review round, runs two
or more read-only participant sessions, and starts one aggregator only after
every participant completes. It publishes nothing and changes no label. The
host publication path owns the review and the thread decisions.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
)
from hephaestus.agents.model_selection import normalize_model_reference
from hephaestus.agents.selection import AgentSpec
from hephaestus.agents.workspace import SourceLane
from hephaestus.automation.observability import (
    STAGE_PR_REVIEW,
    emit_panel_aggregation_failure,
    emit_panel_aggregation_success,
    emit_panel_participant_failure,
    emit_panel_participant_retry,
    emit_panel_participant_success,
    emit_panel_recovery,
    emit_panel_round_start,
)
from hephaestus.automation.panels import default_panel
from hephaestus.automation.prompts.pr_review import (
    _truncate_review_text,
    build_bounded_pr_review_aggregation_prompt,
    build_bounded_pr_review_participant_prompt,
    build_bounded_pr_review_validation_aggregation_prompt,
    build_bounded_pr_review_validation_participant_prompt,
)
from hephaestus.automation.review_audit import parse_review_audit
from hephaestus.automation.review_contracts import (
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewResult,
    ReviewCoverageSnapshot,
    ReviewPanelPolicy,
    ReviewSourceSnapshot,
)
from hephaestus.automation.review_panel import (
    ReviewPanel,
    ReviewPanelError,
    ReviewPanelJob,
)
from hephaestus.automation.review_panel_journal import (
    ReviewPanelJournalRecord,
    delete_journal,
    is_expired,
    load_journal,
    restore_panel,
    save_journal,
    wall_clock_seconds,
)

from ...coordinator_sessions import agent_session_lifecycle
from ...stage_base import (
    AgentJob,
    StageContext,
    WorkItem,
    _repo_state_root,
    _spec_for_slot,
    agent_provider,
    source_workspace_binding,
    stage_model,
)
from .pr_review_threads import (
    AGENT_PR_REVIEWER,
    _review_context_kind,
    _thread_snapshots,
    logger,
    pr_reviewer_claude_timeout,
    reviewer_model,
    stage_timeout,
)

PANEL_SCOPE_REVIEW = "review"
PANEL_SCOPE_VALIDATION = "validation"
PANEL_ROUND_ID_KEY = "review_panel_round_id"
PANEL_SCOPE_KEY = "review_panel_scope"
PANEL_PENDING_KEY = "review_panel_job_pending"
# Last round whose start and recovery were counted. The dedup key stays when
# the review round markers clear, so a journal resume never double counts.
PANEL_ROUND_REPORTED_KEY = "review_panel_round_reported"
# Last round whose cancellation was counted, so a latched cancel counts once.
PANEL_CANCEL_REPORTED_KEY = "review_panel_cancel_reported"
# Last round whose completion was counted, so re-entry counts once.
PANEL_COMPLETE_REPORTED_KEY = "review_panel_complete_reported"
# Last incompatible recovery cause counted, so a repeated mismatch counts once.
PANEL_INCOMPATIBLE_REPORTED_KEY = "review_panel_incompatible_reported"

_MAX_DIFF_CHARS = 120_000
_MAX_THREADS_CHARS = 40_000
_MAX_METADATA_CHARS = 20_000
_MAX_ISSUE_BODY_CHARS = 8_000
_MAX_CONTEXT_CHARS = 190_000


@dataclass(frozen=True)
class PanelSession:
    """Hold one loaded panel round and its durable identity."""

    panel: ReviewPanel
    scope: str
    record: ReviewPanelJournalRecord


def _wall_clock_seconds() -> int:
    """Return the wall-clock epoch used for the panel recovery deadline."""
    return wall_clock_seconds()


def panel_round_id(pr_number: int, head_object_id: str, scope: str) -> str:
    """Return the deterministic round identity for one logical review scope.

    The identity omits a numeric round suffix. Reusing an identity is safe
    because the journal record is deleted after publication or a terminal
    failure, so a new round never inherits a completed record.
    """
    return f"pr-{pr_number}-{head_object_id[:12]}-{scope}"


def _emit_incompatible_once(
    item: WorkItem,
    ctx: StageContext,
    *,
    round_id: str,
    policy: ReviewPanelPolicy,
    snapshot: ReviewSourceSnapshot,
    cause: str,
) -> None:
    """Emit an incompatible recovery once per round, source, policy, and cause."""
    encoded = json.dumps(
        {
            "round_id": round_id,
            "source_digest": snapshot.content_digest,
            "policy": policy.to_dict(),
            "cause": cause,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    marker = hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:32]
    seen = item.payload.get(PANEL_INCOMPATIBLE_REPORTED_KEY)
    if not isinstance(seen, set):
        seen = set()
        item.payload[PANEL_INCOMPATIBLE_REPORTED_KEY] = seen
    if marker in seen:
        return
    seen.add(marker)
    emit_panel_recovery(ctx, stage=STAGE_PR_REVIEW, outcome="incompatible")


def panel_policy(ctx: StageContext) -> ReviewPanelPolicy:
    """Return the configured panel or the default two-reviewer panel."""
    configured = getattr(ctx.config, "pr_review_panel", None)
    if isinstance(configured, ReviewPanelPolicy):
        return configured
    spec = _spec_for_slot(ctx.config, "implementation-reviewer")
    if spec.is_unset:
        spec = AgentSpec(agent=agent_provider(ctx, "implementation-reviewer"))
    return default_panel(spec)


def _bounded(value: str, *, max_chars: int, label: str) -> str:
    """Bound one snapshot component with a clear marker."""
    return _truncate_review_text(value, max_chars=max_chars, label=label)


def _review_scope_sections(item: WorkItem, threads: list[dict[str, object]]) -> tuple[str, ...]:
    """Return the delta-review direction for a classifiable change.

    A delta or base-interaction review keeps the earlier work and reviews only
    the changed content and its interactions. The section carries the explicit
    change set and the applicable earlier findings so participants do not
    repeat a full review of unchanged content.
    """
    decision = str(item.payload.get("review_coverage_decision") or "")
    if decision not in {"delta", "base_interaction"}:
        return ()
    coverage = item.payload.get("review_coverage_snapshot")
    entries: list[dict[str, object]] = []
    if isinstance(coverage, ReviewCoverageSnapshot):
        entries = [
            {
                "path": change.path,
                "status": change.status,
                "old_mode": change.old_mode,
                "new_mode": change.new_mode,
                "old_object_id": change.old_object_id,
                "new_object_id": change.new_object_id,
                "previous_path": change.previous_path,
                "binary": change.binary,
                "submodule": change.submodule,
            }
            for change in coverage.changes.changes
        ]
    earlier = str(item.payload.get("review_coverage_prior_review") or "").strip()
    direction = (
        f"REVIEW SCOPE\nDecision: {decision}. Review only the changed content and "
        "its interactions. Do not repeat a full review of unchanged content. "
        f"{len(threads)} earlier open finding(s) appear under OPEN THREADS. "
        "Address each applicable finding explicitly. A clean verdict does not "
        "resolve an earlier finding."
    )
    sections: list[str] = [
        direction,
        "DELTA CHANGE SET\n"
        + _bounded(
            json.dumps(entries, ensure_ascii=False, sort_keys=True),
            max_chars=_MAX_METADATA_CHARS,
            label="delta change set",
        ),
    ]
    if earlier:
        sections.append(
            "EARLIER CANONICAL REVIEW\n"
            + _bounded(
                earlier,
                max_chars=_MAX_METADATA_CHARS,
                label="earlier canonical review",
            )
        )
    return tuple(sections)


def _snapshot_context(
    item: WorkItem, ctx: StageContext, *, scope: str
) -> tuple[ReviewSourceSnapshot, str]:
    """Capture one bounded source context for every participant."""
    pr_number = item.pr
    if pr_number is None:
        raise ReviewPanelError("The review panel needs a pull request.")
    head = str(item.payload.get("reviewed_pr_head_sha") or item.payload.get("pr_head_sha") or "")
    base = str(
        item.payload.get("reviewed_pr_base_sha")
        or item.payload.get("pr_base_sha")
        or item.payload.get("_synced_default_branch_sha")
        or ""
    )
    if len(head) != 40:
        raise ReviewPanelError("The review panel needs a captured base and head.")
    if len(base) != 40 or base == head:
        # The snapshot identity is internal coordination data, not a reviewed-SHA
        # proof. A host that cannot name the base still gets one stable identity.
        suffix = "0" * 12 if head[-12:] != "0" * 12 else "1" * 12
        base = f"{head[:-12]}{suffix}"
    if scope == PANEL_SCOPE_VALIDATION:
        opened = ctx.reviews.read_open(pr_number)
        threads = _thread_snapshots([*opened.unresolved_threads, *opened.body_only_findings])
    else:
        try:
            live = ctx.github.list_unresolved_review_threads(pr_number)
        except Exception as error:
            logger.warning("pr_review:%s: panel thread read failed: %s", item.issue, error)
            live = []
        threads = _thread_snapshots([dict(thread) for thread in live])
    metadata = json.dumps(
        {
            "pr_number": pr_number,
            "title": str(item.payload.get("pr_title") or ""),
            "description": str(item.payload.get("pr_description") or ""),
            "base_branch": str(item.payload.get("pr_base_branch") or ""),
            "base_object_id": base,
            "head_object_id": head,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    changed_paths = item.payload.get("review_changed_paths")
    scope_sections = _review_scope_sections(item, threads)
    context = "\n\n".join(
        (
            "SOURCE METADATA\n"
            + _bounded(metadata, max_chars=_MAX_METADATA_CHARS, label="metadata"),
            "CHANGED PATHS\n"
            + _bounded(
                json.dumps(changed_paths if isinstance(changed_paths, list) else []),
                max_chars=_MAX_METADATA_CHARS,
                label="changed paths",
            ),
            *scope_sections,
            "OPEN THREADS\n"
            + _bounded(
                json.dumps(threads, ensure_ascii=False, sort_keys=True),
                max_chars=_MAX_THREADS_CHARS,
                label="open threads",
            ),
            "ISSUE BODY\n"
            + _bounded(
                str(item.payload.get("issue_body") or ""),
                max_chars=_MAX_ISSUE_BODY_CHARS,
                label="issue body",
            ),
            "DIFF\n"
            + _bounded(
                str(item.payload.get("pr_diff") or ""),
                max_chars=_MAX_DIFF_CHARS,
                label="PR diff",
            ),
        )
    )
    if len(context) > _MAX_CONTEXT_CHARS:
        context = context[:_MAX_CONTEXT_CHARS]
    digest = hashlib.sha256(context.encode("utf-8")).hexdigest()
    round_id = panel_round_id(pr_number, head, scope)
    snapshot = ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id=round_id,
        content_digest=digest,
        base_object_id=base,
        head_object_id=head,
    )
    return snapshot, context


def _record_for(
    *,
    panel: ReviewPanel,
    pr_number: int,
    scope: str,
    deadline_epoch_seconds: int,
    pending: dict[str, object] | None = None,
) -> ReviewPanelJournalRecord:
    """Build one journal record from the live controller state."""
    return ReviewPanelJournalRecord(
        round_id=panel.round_id,
        pr_number=pr_number,
        scope=scope,
        head_object_id=str(panel.source.head_object_id or ""),
        source_digest=panel.source.content_digest,
        panel=panel.to_dict(),
        deadline_epoch_seconds=deadline_epoch_seconds,
        pending_publication=pending,
    )


def _state_root(ctx: StageContext, item: WorkItem) -> Path:
    """Return the repository state root that holds the panel journal."""
    return _repo_state_root(ctx, item.repo)


def panel_now(item: WorkItem, ctx: StageContext) -> int:
    """Return the injectable wall clock for tests, else the wall clock."""
    del ctx
    injected = item.payload.get("review_panel_now_epoch")
    if isinstance(injected, int) and not isinstance(injected, bool):
        return injected
    return _wall_clock_seconds()


_now = panel_now


def start_or_resume_panel(
    item: WorkItem,
    ctx: StageContext,
    *,
    scope: str,
    now_epoch: int | None = None,
) -> PanelSession:
    """Resume a compatible recorded round, or start a fresh one.

    A changed head, digest, policy, or expired deadline starts a fresh panel.
    A missing or malformed record starts a fresh panel. Neither case approves.
    """
    policy = panel_policy(ctx)
    snapshot, context = _snapshot_context(item, ctx, scope=scope)
    round_id = panel_round_id(int(item.pr or 0), str(snapshot.head_object_id), scope)
    now = _now(item, ctx) if now_epoch is None else now_epoch
    record = load_journal(_state_root(ctx, item), round_id)
    pending: dict[str, object] | None = None
    if record is not None and record.source_digest == snapshot.content_digest:
        panel = restore_panel(record)
        if panel is not None and not is_expired(record, now):
            try:
                resumed = ReviewPanel.resume(record.panel, policy=policy, source=snapshot)
            except ReviewPanelError:
                resumed = None
            if resumed is not None:
                item.payload[PANEL_ROUND_ID_KEY] = round_id
                item.payload[PANEL_SCOPE_KEY] = scope
                if item.payload.get(PANEL_ROUND_REPORTED_KEY) != round_id:
                    emit_panel_round_start(ctx, stage=STAGE_PR_REVIEW, source="resume")
                    emit_panel_recovery(ctx, stage=STAGE_PR_REVIEW, outcome="compatible")
                    item.payload[PANEL_ROUND_REPORTED_KEY] = round_id
                return PanelSession(panel=resumed, scope=scope, record=record)
        # The recorded round cannot continue. Keep its pending publication:
        # the panel wait publishes it without running the reviewers again.
        pending = record.pending_publication
        if panel is None:
            reason = "unreadable state"
        elif is_expired(record, now):
            reason = "expired deadline"
        else:
            reason = "recorded round does not match the current policy"
        logger.warning(
            "pr_review:%s: replacing panel journal round %s (%s)%s",
            item.pr,
            round_id,
            reason,
            "; keeping the pending publication" if pending is not None else "",
        )
        _emit_incompatible_once(
            item,
            ctx,
            round_id=round_id,
            policy=policy,
            snapshot=snapshot,
            cause=f"{reason}:{record.source_digest}",
        )
    elif record is not None:
        logger.warning(
            "pr_review:%s: replacing panel journal round %s (source digest mismatch)%s",
            item.pr,
            round_id,
            (
                "; dropping the old pending publication"
                if record.pending_publication is not None
                else ""
            ),
        )
        _emit_incompatible_once(
            item,
            ctx,
            round_id=round_id,
            policy=policy,
            snapshot=snapshot,
            cause=f"source_digest_mismatch:{record.source_digest}",
        )
    panel = ReviewPanel.start(
        round_id=round_id,
        policy=policy,
        source=snapshot,
        context=context,
        now_epoch_seconds=now,
    )
    updated = _record_for(
        panel=panel,
        pr_number=int(item.pr or 0),
        scope=scope,
        deadline_epoch_seconds=panel.progress.deadline_epoch_seconds,
        pending=pending,
    )
    save_journal(updated, _state_root(ctx, item))
    item.payload[PANEL_ROUND_ID_KEY] = round_id
    item.payload[PANEL_SCOPE_KEY] = scope
    if item.payload.get(PANEL_ROUND_REPORTED_KEY) != round_id:
        emit_panel_round_start(ctx, stage=STAGE_PR_REVIEW, source="fresh")
    item.payload[PANEL_ROUND_REPORTED_KEY] = round_id
    return PanelSession(panel=panel, scope=scope, record=updated)


def load_session(item: WorkItem, ctx: StageContext, *, scope: str) -> PanelSession | None:
    """Load the active journal round for this item, if one exists."""
    round_id = item.payload.get(PANEL_ROUND_ID_KEY)
    if not isinstance(round_id, str) or not round_id:
        return None
    record = load_journal(_state_root(ctx, item), round_id)
    if record is None or record.scope != scope:
        return None
    panel = restore_panel(record)
    if panel is None:
        return None
    return PanelSession(panel=panel, scope=scope, record=record)


def save_session(item: WorkItem, ctx: StageContext, session: PanelSession) -> None:
    """Save one controller transition, keeping any pending publication."""
    record = _record_for(
        panel=session.panel,
        pr_number=int(item.pr or 0),
        scope=session.scope,
        deadline_epoch_seconds=session.panel.progress.deadline_epoch_seconds,
        pending=session.record.pending_publication,
    )
    save_journal(record, _state_root(ctx, item))


def save_pending_publication(
    item: WorkItem,
    ctx: StageContext,
    session: PanelSession,
    pending: dict[str, object],
) -> None:
    """Record a pending publication before the publication job starts."""
    record = _record_for(
        panel=session.panel,
        pr_number=int(item.pr or 0),
        scope=session.scope,
        deadline_epoch_seconds=session.panel.progress.deadline_epoch_seconds,
        pending=pending,
    )
    save_journal(record, _state_root(ctx, item))


def clear_panel(item: WorkItem, ctx: StageContext) -> None:
    """Delete the active panel journal and its payload markers."""
    round_id = item.payload.pop(PANEL_ROUND_ID_KEY, None)
    item.payload.pop(PANEL_SCOPE_KEY, None)
    item.payload.pop(PANEL_PENDING_KEY, None)
    if isinstance(round_id, str) and round_id:
        delete_journal(_state_root(ctx, item), round_id)


def next_job(session: PanelSession, *, now_epoch: int) -> ReviewPanelJob | None:
    """Return the next controller job, or ``None`` when the round is terminal."""
    return session.panel.next_job(now_epoch_seconds=now_epoch)


def _role_agent(ctx: StageContext, selection: AgentSpec) -> str:
    if selection.agent:
        return selection.agent
    return agent_provider(ctx, "implementation-reviewer")


def _role_model(ctx: StageContext, selection: AgentSpec) -> str:
    if selection.model or selection.thinking:
        return normalize_model_reference(selection.model_reference())
    return stage_model(ctx, "implementation-reviewer", reviewer_model)


def _prompt_builder(scope: str, *, aggregate: bool) -> Any:
    if scope == PANEL_SCOPE_VALIDATION:
        return (
            build_bounded_pr_review_validation_aggregation_prompt
            if aggregate
            else build_bounded_pr_review_validation_participant_prompt
        )
    return (
        build_bounded_pr_review_aggregation_prompt
        if aggregate
        else build_bounded_pr_review_participant_prompt
    )


def build_agent_job(
    item: WorkItem,
    ctx: StageContext,
    session: PanelSession,
    job: ReviewPanelJob,
) -> AgentJob:
    """Build one read-only participant or aggregator job."""
    request = job.request
    aggregate = isinstance(request, AggregationRequest)
    selection = (
        session.panel.policy.aggregator
        if aggregate
        else session.panel.policy.reviewers[
            [slot.slot_key for slot in session.panel.policy.reviewers].index(
                request.slot.slot_key  # type: ignore[union-attr]
            )
        ].selection
    )
    attempt_count = (
        session.panel.aggregator_attempt_count
        if aggregate
        else session.panel.attempt_count(request.slot.slot_key)  # type: ignore[union-attr]
    )
    workspace = source_workspace_binding(
        item,
        ctx,
        SourceLane.REVIEW,
        revision=str(session.panel.source.head_object_id or ""),
    )
    participants = (
        [
            {"slot_key": result.slot_key, "text": result.raw_text}
            for result in request.participants  # type: ignore[union-attr]
        ]
        if aggregate
        else []
    )
    prompt_kwargs: dict[str, Any] = {
        "pr_number": item.pr,
        "issue_number": item.issue,
        "source_context": session.panel.context,
        "review_context_kind": _review_context_kind(item),
    }
    if aggregate:
        prompt_kwargs["participants"] = participants
    return AgentJob(
        repo=item.repo,
        issue=item.issue or item.pr or 0,
        agent=_role_agent(ctx, selection),
        model=_role_model(ctx, selection),
        prompt_builder=_prompt_builder(session.scope, aggregate=aggregate),
        cwd=workspace.cwd,
        timeout_s=stage_timeout(ctx, "reviewer", pr_reviewer_claude_timeout),
        workspace=workspace,
        session_agent=AGENT_PR_REVIEWER,
        session_key=job.session_key,
        # A first attempt must not adopt an existing transcript. The session
        # epoch in the key makes a fresh panel's identity new, so this guard
        # stays fail-closed without a collision after a journal clear (#3948).
        require_new_session=(attempt_count == 1),
        resume_session_id=item.session_ids.get(job.session_key),
        resume_binding=item.session_bindings.get(job.session_key),
        execution_request=ExecutionRequest(
            AgentRole.PR_REVIEWER,
            AgentOperation.PR_REVIEW,
            agent_session_lifecycle(item, job.session_key),
        ),
        sandbox="read-only",
        allowed_tools="Read,Glob,Grep",
        prompt_kwargs=prompt_kwargs,
        parse=None,
        descr=("review_panel_aggregate" if aggregate else "review_panel_participant"),
    )


def _bounded_failure_class(error: str | None) -> str:
    """Return one bounded failure class for a failed panel job."""
    text = (error or "").casefold()
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if "provider" in text or "unavailable" in text:
        return "provider_unavailable"
    if "session" in text:
        return "agent_job_failed"
    return "agent_error"


def record_job_result(  # noqa: C901 - participant and aggregate branches share bounds
    item: WorkItem,
    ctx: StageContext,
    session: PanelSession,
    *,
    pending: dict[str, object],
    ok: bool,
    value: object,
    error: str | None,
    now_epoch: int,
) -> PanelSession:
    """Advance the controller from one completed or failed panel job."""
    kind = str(pending.get("kind") or "")
    panel = session.panel
    if not ok:
        failure = _bounded_failure_class(error)
        try:
            if kind == "participant":
                slot_key = str(pending.get("slot_key") or "")
                panel = panel.record_reviewer_failure(
                    slot_key=slot_key,
                    failure_class=failure,
                    retryable=True,
                    now_epoch_seconds=now_epoch,
                )
                emit_panel_participant_failure(
                    ctx,
                    stage=STAGE_PR_REVIEW,
                    slot=slot_key,
                    failure_class=failure,
                )
                if panel.progress.phase == "reviewing":
                    emit_panel_participant_retry(ctx, stage=STAGE_PR_REVIEW, slot=slot_key)
            else:
                panel = panel.record_aggregator_failure(
                    failure_class=failure,
                    retryable=True,
                    now_epoch_seconds=now_epoch,
                )
                emit_panel_aggregation_failure(ctx, stage=STAGE_PR_REVIEW, failure_class=failure)
        except ReviewPanelError:
            updated = PanelSession(panel=panel, scope=session.scope, record=session.record)
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return updated
    elif kind == "participant":
        slot_key = str(pending.get("slot_key") or "")
        text = value if isinstance(value, str) else ""
        if not text.strip():
            try:
                panel = panel.record_reviewer_failure(
                    slot_key=slot_key,
                    failure_class="empty_output",
                    retryable=True,
                    now_epoch_seconds=now_epoch,
                )
                emit_panel_participant_failure(
                    ctx,
                    stage=STAGE_PR_REVIEW,
                    slot=slot_key,
                    failure_class="empty_output",
                )
                if panel.progress.phase == "reviewing":
                    emit_panel_participant_retry(ctx, stage=STAGE_PR_REVIEW, slot=slot_key)
            except ReviewPanelError:
                item.payload["review_audit_failure"] = True
                clear_panel(item, ctx)
                return PanelSession(panel=panel, scope=session.scope, record=session.record)
        else:
            try:
                result = ParticipantReviewResult(
                    round_id=panel.round_id,
                    slot_key=slot_key,
                    session_id=panel.reviewer_session_key(slot_key),
                    source_digest=panel.source.content_digest,
                    raw_text=text,
                    completion_state="completed",
                )
                panel = panel.accept_participant(result)
                emit_panel_participant_success(ctx, stage=STAGE_PR_REVIEW, slot=slot_key)
            except (ReviewPanelError, ValueError):
                item.payload["review_audit_failure"] = True
                clear_panel(item, ctx)
                return PanelSession(panel=panel, scope=session.scope, record=session.record)
    else:
        text = value if isinstance(value, str) else ""
        try:
            if not text.strip():
                panel = panel.record_aggregator_failure(
                    failure_class="empty_aggregate",
                    retryable=True,
                    now_epoch_seconds=now_epoch,
                )
                emit_panel_aggregation_failure(
                    ctx, stage=STAGE_PR_REVIEW, failure_class="empty_aggregate"
                )
            else:
                review = CanonicalReview(
                    stage="pr_review",
                    round_id=panel.round_id,
                    source_digest=panel.source.content_digest,
                    aggregator_session_id=panel.aggregator_session_key(),
                    body=text,
                )
                panel = panel.accept_aggregate(review)
                emit_panel_aggregation_success(ctx, stage=STAGE_PR_REVIEW)
        except (ReviewPanelError, ValueError):
            item.payload["review_audit_failure"] = True
            clear_panel(item, ctx)
            return PanelSession(panel=panel, scope=session.scope, record=session.record)
    updated = PanelSession(panel=panel, scope=session.scope, record=session.record)
    if panel.progress.phase in {"failed", "cancelled"}:
        item.payload["review_audit_failure"] = True
        clear_panel(item, ctx)
        return updated
    save_session(item, ctx, updated)
    return updated


def aggregate_audit(session: PanelSession) -> Any:
    """Return the parsed canonical aggregate for the review scope."""
    review = session.panel.completed_round
    if review is None:
        return None
    return parse_review_audit(review.body)


def panel_context_digest(session: PanelSession) -> str:
    """Return the recorded snapshot digest for the loaded round."""
    return session.panel.source.content_digest


__all__ = [
    "PANEL_CANCEL_REPORTED_KEY",
    "PANEL_COMPLETE_REPORTED_KEY",
    "PANEL_INCOMPATIBLE_REPORTED_KEY",
    "PANEL_PENDING_KEY",
    "PANEL_ROUND_ID_KEY",
    "PANEL_ROUND_REPORTED_KEY",
    "PANEL_SCOPE_KEY",
    "PANEL_SCOPE_REVIEW",
    "PANEL_SCOPE_VALIDATION",
    "PanelSession",
    "aggregate_audit",
    "build_agent_job",
    "clear_panel",
    "load_session",
    "next_job",
    "panel_context_digest",
    "panel_now",
    "panel_policy",
    "panel_round_id",
    "record_job_result",
    "save_pending_publication",
    "save_session",
    "start_or_resume_panel",
]
