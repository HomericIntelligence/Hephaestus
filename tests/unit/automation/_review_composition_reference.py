"""Production-backed reference transcript for review composition conformance.

This module is test-only. It is the reference path the external driver must
match. It runs the production :class:`ReviewPanel` controller and, for plan
review, the production plan-review panel acceptance helpers. Those helpers
parse the aggregate verdict and build the canonical review. The external
driver fixture does not import this module.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from hephaestus.automation.pipeline.stages.plan_review.plan_review import (
    PlanReviewStage,
    _panel_round_id,
    parse_plan_review_verdict,
)
from hephaestus.automation.review_contracts import (
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewRequest,
    ReviewPanelPolicy,
    ReviewSourceSnapshot,
    StageResult,
)
from hephaestus.automation.review_panel import ReviewPanel
from hephaestus.automation.review_types import ReviewVerdict
from tests.unit.automation._review_composition_fixture import (
    CONFORMANCE_SESSION_EPOCH,
    FakeAgentExecutor,
    FakeClock,
    Transcript,
)

_PANEL_CURRENT_KEY = "plan_review_panel_current"
_PANEL_RAW_KEY = "plan_review_panel_raw"


def production_round_id(source: ReviewSourceSnapshot) -> str:
    """Return the production panel round identity for one source.

    The production plan-review stage uses
    ``{cycle_id or content_digest[:16]}-r{plan_revision}``. A pull-request
    panel has no plan revision, so it uses the same production format with
    round 1.
    """
    item = SimpleNamespace(payload={})
    if source.source_kind == "plan":
        return _panel_round_id(cast(Any, item), cast(Any, None), source)
    plan_shaped = SimpleNamespace(
        content_digest=source.content_digest,
        plan_revision=1,
    )
    return _panel_round_id(cast(Any, item), cast(Any, None), cast(Any, plan_shaped))


def parse_plan_verdict(text: str) -> ReviewVerdict:
    """Return the production plan-review verdict for one aggregate body."""
    return parse_plan_review_verdict(text)


def _stage_context(clock: FakeClock) -> SimpleNamespace:
    """Return the minimal production stage context for the panel helpers."""
    return SimpleNamespace(
        now=clock.now_epoch_seconds,
        plan_review_sessions=None,
    )


def _apply_plan_participant(
    stage: PlanReviewStage,
    item: SimpleNamespace,
    ctx: SimpleNamespace,
    panel: ReviewPanel,
    policy: ReviewPanelPolicy,
    request: ParticipantReviewRequest,
    executor: FakeAgentExecutor,
    deadline_epoch_seconds: int,
) -> ReviewPanel:
    """Accept one plan participant through the production stage helper."""
    result = executor.run_participant(
        request,
        deadline_epoch_seconds=deadline_epoch_seconds,
    )
    item.payload[_PANEL_CURRENT_KEY] = {
        "kind": "participant",
        "slot_key": request.slot.slot_key,
        "stream_key": "",
    }
    item.payload[_PANEL_RAW_KEY] = result.raw_text
    return stage._panel_apply_result(
        cast(Any, item),
        cast(Any, ctx),
        panel,
        policy,
    )


def _apply_plan_aggregate(
    stage: PlanReviewStage,
    item: SimpleNamespace,
    ctx: SimpleNamespace,
    panel: ReviewPanel,
    policy: ReviewPanelPolicy,
    executor: FakeAgentExecutor,
    request: AggregationRequest,
    deadline_epoch_seconds: int,
) -> ReviewPanel:
    """Accept one plan aggregate through the production stage helper."""
    body = executor.run_aggregation(
        request,
        deadline_epoch_seconds=deadline_epoch_seconds,
    )
    item.payload[_PANEL_CURRENT_KEY] = {
        "kind": "aggregate",
        "slot_key": "",
        "stream_key": "",
    }
    item.payload[_PANEL_RAW_KEY] = body
    return stage._panel_apply_result(
        cast(Any, item),
        cast(Any, ctx),
        panel,
        policy,
    )


def reference_transcript(
    *,
    policy: ReviewPanelPolicy,
    source: ReviewSourceSnapshot,
    context: str,
    executor: FakeAgentExecutor,
    clock: FakeClock,
) -> Transcript:
    """Return the transcript of the production-backed reference path."""
    slot_order = tuple(slot.slot_key for slot in policy.reviewers)
    panel = ReviewPanel.start(
        round_id=production_round_id(source),
        policy=policy,
        source=source,
        context=context,
        now_epoch_seconds=clock.now_epoch_seconds(),
        session_epoch=CONFORMANCE_SESSION_EPOCH,
    )
    stage = PlanReviewStage()
    item: SimpleNamespace = SimpleNamespace(payload={}, issue=None)
    ctx = _stage_context(clock)
    sessions: list[str] = []
    digests: list[str] = []
    aggregation_after = -1
    while True:
        job = panel.next_job(now_epoch_seconds=clock.now_epoch_seconds())
        if job is None:
            break
        request = job.request
        if isinstance(request, ParticipantReviewRequest):
            if source.source_kind == "plan":
                panel = _apply_plan_participant(
                    stage,
                    item,
                    ctx,
                    panel,
                    policy,
                    request,
                    executor,
                    job.deadline_epoch_seconds,
                )
            else:
                result = executor.run_participant(
                    request,
                    deadline_epoch_seconds=job.deadline_epoch_seconds,
                )
                panel = panel.accept_participant(result)
            sessions.append(panel.reviewer_session_key(request.slot.slot_key))
            digests.append(panel.source.content_digest)
            continue
        if not isinstance(request, AggregationRequest):
            raise RuntimeError("The reference panel returned an unknown job request.")
        aggregation_after = len(sessions)
        if source.source_kind == "plan":
            panel = _apply_plan_aggregate(
                stage,
                item,
                ctx,
                panel,
                policy,
                executor,
                request,
                job.deadline_epoch_seconds,
            )
        else:
            body = executor.run_aggregation(
                request,
                deadline_epoch_seconds=job.deadline_epoch_seconds,
            )
            canonical = CanonicalReview(
                stage="pr_review",
                round_id=panel.round_id,
                source_digest=panel.source.content_digest,
                aggregator_session_id=panel.aggregator_session_key(),
                body=body,
            )
            panel = panel.accept_aggregate(canonical)
    completed = panel.completed_round
    if completed is None:
        raise RuntimeError("The reference panel completed without a canonical review.")
    stage_result = StageResult(
        request_id="reference",
        stage=completed.stage,
        status="completed",
        payload={"canonical_review": completed.to_dict()},
    )
    return Transcript(
        slot_order=slot_order,
        participant_session_keys=tuple(sessions),
        participant_source_digests=tuple(digests),
        aggregation_after_all_participants=aggregation_after == len(slot_order),
        canonical_body=completed.body,
        canonical_stage=completed.stage,
        round_id=completed.round_id,
        plan_verdict=completed.plan_verdict,
        stage_result_shape=tuple(stage_result.to_dict().keys()),
    )
