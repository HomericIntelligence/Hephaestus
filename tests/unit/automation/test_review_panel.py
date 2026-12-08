"""Behavior tests for the sequential review-panel controller."""

from __future__ import annotations

import ast
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.review_contracts import (
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewRequest,
    ParticipantReviewResult,
    ReviewContractError,
    ReviewerSlot,
    ReviewPanelPolicy,
    ReviewPanelProgress,
    ReviewSlotAttempt,
    ReviewSourceSnapshot,
)
from hephaestus.automation.review_panel import (
    ReviewPanel,
    ReviewPanelDeadlineError,
    ReviewPanelError,
    ReviewPanelJob,
)


def _spec(agent: str = "claude", model: str = "sonnet") -> AgentSpec:
    """Return one deterministic agent selection."""
    return AgentSpec(agent=agent, model=model, thinking="")


def _policy(
    *,
    reviewer_count: int = 2,
    retry_max: int = 1,
    aggregator: AgentSpec | None = None,
    participant_max: int = 200_000,
    aggregate_max: int = 60_000,
    deadline_seconds: int = 3_600,
) -> ReviewPanelPolicy:
    """Return one small deterministic panel policy."""
    reviewers = tuple(
        ReviewerSlot(slot_key=f"slot-{index}", selection=_spec()) for index in range(reviewer_count)
    )
    return ReviewPanelPolicy(
        reviewers=reviewers,
        aggregator=aggregator or _spec("codex", "gpt-5"),
        participant_output_max_chars=participant_max,
        aggregate_output_max_chars=aggregate_max,
        reviewer_retry_max=retry_max,
        aggregator_retry_max=retry_max,
        round_deadline_seconds=deadline_seconds,
    )


def _plan_source() -> ReviewSourceSnapshot:
    """Return one deterministic plan snapshot."""
    return ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-7",
        content_digest="a" * 64,
        plan_revision=7,
    )


def _pr_source() -> ReviewSourceSnapshot:
    """Return one deterministic pull-request snapshot."""
    return ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id="pr-7",
        content_digest="b" * 64,
        base_object_id="c" * 40,
        head_object_id="d" * 40,
    )


def _start(
    *,
    policy: ReviewPanelPolicy | None = None,
    source: ReviewSourceSnapshot | None = None,
    now: int = 1_000,
) -> ReviewPanel:
    """Start one deterministic panel round."""
    return ReviewPanel.start(
        round_id="round-1",
        policy=policy or _policy(),
        source=source or _plan_source(),
        context="Review the supplied plan and report concrete findings.",
        now_epoch_seconds=now,
    )


def _next_job(panel: ReviewPanel, now: int = 1_000) -> ReviewPanelJob:
    """Return the next job and assert that the panel is active."""
    job = panel.next_job(now_epoch_seconds=now)
    assert job is not None
    return job


def _completed(
    panel: ReviewPanel,
    slot_key: str,
    *,
    text: str = "One concrete finding.",
    session_id: str | None = None,
) -> ParticipantReviewResult:
    """Return one completed participant result for the panel."""
    return ParticipantReviewResult(
        round_id=panel.round_id,
        slot_key=slot_key,
        session_id=session_id or panel.reviewer_session_key(slot_key),
        source_digest=panel.source.content_digest,
        raw_text=text,
        completion_state="completed",
    )


def _canonical(panel: ReviewPanel, body: str = "One aggregate review.") -> CanonicalReview:
    """Return one canonical plan review for the panel."""
    return CanonicalReview(
        stage="plan_review",
        round_id=panel.round_id,
        source_digest=panel.source.content_digest,
        aggregator_session_id=panel.aggregator_session_key(),
        body=body,
        plan_verdict="GO",
    )


def test_default_panel_starts_two_reviewers_and_then_aggregates() -> None:
    """The default panel runs both reviewers before one aggregation job."""
    panel = _start()

    assert panel.progress.phase == "reviewing"
    assert panel.progress.next_slot_key == "slot-0"

    first = _next_job(panel)
    assert isinstance(first.request, ParticipantReviewRequest)
    assert first.request.slot.slot_key == "slot-0"
    assert first.session_key == panel.reviewer_session_key("slot-0")

    after_first = panel.accept_participant(_completed(panel, "slot-0"))
    second = _next_job(after_first)
    assert isinstance(second.request, ParticipantReviewRequest)
    assert second.request.slot.slot_key == "slot-1"
    assert second.session_key != first.session_key

    after_second = after_first.accept_participant(_completed(after_first, "slot-1"))
    aggregation = _next_job(after_second)
    assert isinstance(aggregation.request, AggregationRequest)
    assert [item.slot_key for item in aggregation.request.participants] == [
        "slot-0",
        "slot-1",
    ]
    assert aggregation.session_key == after_second.aggregator_session_key()
    assert aggregation.session_key not in {first.session_key, second.session_key}
    assert aggregation.deadline_epoch_seconds == after_second.progress.deadline_epoch_seconds


def test_aggregation_waits_for_every_reviewer() -> None:
    """The controller never returns an aggregate job for a partial panel."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))

    job = _next_job(panel)
    assert isinstance(job.request, ParticipantReviewRequest)
    assert job.request.slot.slot_key == "slot-1"

    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(_canonical(panel))


def test_same_provider_and_model_still_have_distinct_sessions() -> None:
    """Independent slots differ by slot identity, not by provider identity."""
    policy = _policy()
    panel = _start(policy=policy)

    first = panel.reviewer_session_key("slot-0")
    second = panel.reviewer_session_key("slot-1")
    aggregate = panel.aggregator_session_key()

    assert first != second
    assert aggregate not in {first, second}
    assert policy.reviewers[0].selection == policy.reviewers[1].selection


def test_reviewer_retry_preserves_successful_siblings() -> None:
    """A failed reviewer retries alone and earlier results remain usable."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))

    panel = panel.record_reviewer_failure(
        slot_key="slot-1",
        failure_class="provider_transport_timeout",
        retryable=True,
        now_epoch_seconds=1_010,
    )

    assert panel.progress.phase == "reviewing"
    assert panel.progress.next_slot_key == "slot-1"
    assert [result.slot_key for result in panel.participants] == ["slot-0"]
    assert panel.attempt_count("slot-1") == 2

    retry = _next_job(panel, 1_010)
    assert isinstance(retry.request, ParticipantReviewRequest)
    assert retry.request.slot.slot_key == "slot-1"

    panel = panel.accept_participant(_completed(panel, "slot-1"))
    aggregation = _next_job(panel, 1_010)
    assert isinstance(aggregation.request, AggregationRequest)
    assert [result.slot_key for result in aggregation.request.participants] == [
        "slot-0",
        "slot-1",
    ]


def test_terminal_reviewer_failure_never_produces_a_canonical_review() -> None:
    """A terminal reviewer failure leaves the panel incomplete."""
    panel = _start()
    panel = panel.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_auth",
        retryable=False,
        now_epoch_seconds=1_010,
    )

    assert panel.progress.phase == "failed"
    assert panel.progress.terminal_state == "failed"
    assert panel.progress.failure_class == "provider_auth"
    assert panel.next_job(now_epoch_seconds=1_010) is None
    assert panel.completed_round is None

    with pytest.raises(ReviewPanelError):
        panel.accept_participant(_completed(panel, "slot-1"))


def test_aggregator_retry_does_not_rerun_reviewers() -> None:
    """An aggregation failure retries only the aggregation session."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    panel = panel.record_aggregator_failure(
        failure_class="provider_transport_timeout",
        retryable=True,
        now_epoch_seconds=1_020,
    )

    assert panel.progress.phase == "aggregating"
    assert panel.aggregator_attempt_count == 2
    assert [result.slot_key for result in panel.participants] == ["slot-0", "slot-1"]

    retry = _next_job(panel, 1_020)
    assert isinstance(retry.request, AggregationRequest)
    assert retry.request.participants == panel.participants

    panel = panel.accept_aggregate(_canonical(panel))
    assert panel.progress.phase == "complete"
    assert panel.completed_round == _canonical(_start())


def test_terminal_aggregator_failure_never_produces_a_canonical_review() -> None:
    """A terminal aggregation failure leaves the round incomplete."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.record_aggregator_failure(
        failure_class="invalid_aggregate_schema",
        retryable=False,
        now_epoch_seconds=1_020,
    )

    assert panel.progress.phase == "failed"
    assert panel.progress.terminal_state == "failed"
    assert panel.progress.failure_class == "invalid_aggregate_schema"
    assert panel.next_job(now_epoch_seconds=1_020) is None
    assert panel.completed_round is None


def test_deadline_expiry_blocks_new_jobs_and_retries() -> None:
    """A timed-out round cannot start another job or retry a failed slot."""
    panel = _start(policy=_policy(deadline_seconds=10), now=1_000)

    with pytest.raises(ReviewPanelDeadlineError):
        panel.next_job(now_epoch_seconds=1_010)

    panel = panel.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_transport_timeout",
        retryable=True,
        now_epoch_seconds=1_010,
    )

    assert panel.progress.phase == "failed"
    assert panel.progress.failure_class == "deadline_exceeded"
    assert panel.completed_round is None


def test_cancellation_stops_the_round_without_a_canonical_review() -> None:
    """A cancelled round keeps earlier work but publishes nothing."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))

    cancelled = panel.cancel()

    assert cancelled.progress.phase == "cancelled"
    assert cancelled.progress.terminal_state == "cancelled"
    assert cancelled.next_job(now_epoch_seconds=1_010) is None
    assert cancelled.completed_round is None
    assert [result.slot_key for result in cancelled.participants] == ["slot-0"]

    with pytest.raises(ReviewPanelError):
        cancelled.accept_participant(_completed(cancelled, "slot-1"))


def test_serialized_progress_restores_the_same_next_job() -> None:
    """A serialized in-progress round resumes at the same reviewer job."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    before = _next_job(panel, 1_010)

    restored = ReviewPanel.from_dict(panel.to_dict())

    assert restored == panel
    after = _next_job(restored, 1_010)
    assert isinstance(after.request, ParticipantReviewRequest)
    assert after == before


def test_completed_round_round_trips_with_its_canonical_review() -> None:
    """A complete round preserves its canonical review through serialization."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.accept_aggregate(_canonical(panel))

    restored = ReviewPanel.from_dict(panel.to_dict())

    assert restored == panel
    assert restored.completed_round == panel.completed_round
    assert restored.next_job(now_epoch_seconds=1_010) is None


def test_a_completed_round_accepts_only_one_aggregate() -> None:
    """Accepting the aggregate charges one completed round, not two."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.accept_aggregate(_canonical(panel))

    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(_canonical(panel))


def test_resume_rejects_a_changed_policy_or_source() -> None:
    """A changed roster, provider, model, or source cannot resume the round."""
    panel = _start()
    payload = panel.to_dict()

    changed_roster = _policy()
    changed_roster = replace(
        changed_roster,
        reviewers=(
            ReviewerSlot(slot_key="slot-0", selection=_spec()),
            ReviewerSlot(slot_key="slot-1", selection=_spec()),
            ReviewerSlot(slot_key="slot-2", selection=_spec()),
        ),
    )
    changed_model = replace(
        _policy(),
        reviewers=(
            ReviewerSlot(slot_key="slot-0", selection=_spec(model="opus")),
            ReviewerSlot(slot_key="slot-1", selection=_spec()),
        ),
    )
    changed_source = replace(_plan_source(), content_digest="f" * 64)

    with pytest.raises(ReviewPanelError):
        ReviewPanel.resume(payload, policy=changed_roster, source=_plan_source())
    with pytest.raises(ReviewPanelError):
        ReviewPanel.resume(payload, policy=changed_model, source=_plan_source())
    with pytest.raises(ReviewPanelError):
        ReviewPanel.resume(payload, policy=_policy(), source=changed_source)

    assert ReviewPanel.resume(payload, policy=_policy(), source=_plan_source()) == panel


def test_participant_output_and_aggregate_output_bounds_are_enforced() -> None:
    """A policy can tighten the contract bounds for one panel."""
    panel = _start(policy=_policy(participant_max=5))

    with pytest.raises(ReviewPanelError):
        panel.accept_participant(_completed(panel, "slot-0", text="123456"))

    panel = _start(policy=_policy(aggregate_max=5))
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(_canonical(panel, body="123456"))


def test_participant_result_must_match_the_round_and_current_slot() -> None:
    """The controller rejects a stale, mismatched, or out-of-order result."""
    panel = _start()

    wrong_round = replace(_completed(panel, "slot-0"), round_id="other-round")
    wrong_digest = replace(_completed(panel, "slot-0"), source_digest="f" * 64)
    wrong_slot = _completed(panel, "slot-1")

    with pytest.raises(ReviewPanelError):
        panel.accept_participant(wrong_round)
    with pytest.raises(ReviewPanelError):
        panel.accept_participant(wrong_digest)
    with pytest.raises(ReviewPanelError):
        panel.accept_participant(wrong_slot)

    with pytest.raises(ReviewContractError):
        participant = _completed(panel, "slot-0")
        replace(participant, completion_state="completed", raw_text="")


def test_aggregate_must_match_the_expected_stage_and_source() -> None:
    """A plan panel accepts only one canonical plan review for its source."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    wrong_stage = CanonicalReview(
        stage="pr_review",
        round_id=panel.round_id,
        source_digest=panel.source.content_digest,
        aggregator_session_id=panel.aggregator_session_key(),
        body="Wrong stage.",
    )
    wrong_digest = replace(_canonical(panel), source_digest="f" * 64)

    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(wrong_stage)
    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(wrong_digest)


def test_round_state_rejects_unknown_fields_and_versions() -> None:
    """Serialized panel state uses one strict schema."""
    payload = _start().to_dict()

    unknown = dict(payload)
    unknown["unexpected"] = True
    with pytest.raises(ReviewPanelError):
        ReviewPanel.from_dict(unknown)

    missing = dict(payload)
    missing.pop("progress")
    with pytest.raises(ReviewPanelError):
        ReviewPanel.from_dict(missing)

    version = dict(payload)
    version["schema_version"] = 99
    with pytest.raises(ReviewPanelError):
        ReviewPanel.from_dict(version)


def test_controller_module_has_no_github_git_or_coordinator_imports() -> None:
    """The controller remains free of transport, provider, and coordinator code."""
    from hephaestus.automation import review_panel

    source = Path(review_panel.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.append(node.module)

    forbidden = (
        "subprocess",
        "socket",
        "http",
        "urllib",
        "requests",
        "aiohttp",
        "asyncio",
        "importlib",
        "hephaestus.git",
        "hephaestus.automation.pipeline",
        "hephaestus.agents.runtime",
        "github",
    )
    for module_name in imported:
        assert not module_name.startswith(forbidden), module_name


def test_retry_policy_zero_fails_on_the_first_reviewer_error() -> None:
    """A zero retry budget makes the first reviewer failure terminal."""
    panel = _start(policy=_policy(retry_max=0))
    panel = panel.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_transport_timeout",
        retryable=True,
        now_epoch_seconds=1_010,
    )

    assert panel.progress.phase == "failed"
    assert panel.progress.terminal_state == "failed"
    assert panel.completed_round is None


def test_job_requires_an_active_round() -> None:
    """A terminal round never returns another job."""
    panel = _start()
    panel = panel.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_auth",
        retryable=False,
        now_epoch_seconds=1_010,
    )

    job: ReviewPanelJob | None = panel.next_job(now_epoch_seconds=1_010)
    assert job is None


def test_participant_result_rejects_a_session_for_a_different_slot() -> None:
    """A participant result cannot borrow another reviewer's session identity."""
    panel = _start()
    wrong = replace(
        _completed(panel, "slot-0"),
        session_id=panel.reviewer_session_key("slot-1"),
    )

    with pytest.raises(ReviewPanelError):
        panel.accept_participant(wrong)


def test_aggregate_rejects_an_aggregator_session_borrowed_from_a_reviewer() -> None:
    """The canonical review cannot be produced by one of the participant sessions."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    wrong = replace(
        _canonical(panel),
        aggregator_session_id=panel.reviewer_session_key("slot-0"),
    )

    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(wrong)


def test_start_rejects_invalid_context_and_time() -> None:
    """The round cannot start with an invalid context or clock value."""
    with pytest.raises(ReviewPanelError):
        ReviewPanel.start(
            round_id="round-1",
            policy=_policy(),
            source=_plan_source(),
            context="x" * 200_001,
            now_epoch_seconds=1_000,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanel.start(
            round_id="round-1",
            policy=_policy(),
            source=_plan_source(),
            context="Review.",
            now_epoch_seconds=-1,
        )


def test_job_rejects_invalid_request_key_and_deadline() -> None:
    """The job contract rejects malformed identity and time values."""
    panel = _start()
    request = _next_job(panel).request
    with pytest.raises(ReviewPanelError):
        ReviewPanelJob(
            request=cast("ParticipantReviewRequest", object()),
            session_key="session",
            deadline_epoch_seconds=1_001,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanelJob(
            request=request,
            session_key="",
            deadline_epoch_seconds=1_001,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanelJob(
            request=request,
            session_key="session",
            deadline_epoch_seconds=0,
        )


def test_next_job_rejects_deadline_during_aggregation() -> None:
    """Aggregation also respects the shared round deadline."""
    panel = _start(policy=_policy(deadline_seconds=20))
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    with pytest.raises(ReviewPanelDeadlineError):
        panel.next_job(now_epoch_seconds=1_020)


def test_accept_aggregate_rejects_a_non_canonical_review() -> None:
    """Only one canonical review can be accepted."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    with pytest.raises(ReviewPanelError):
        panel.accept_aggregate(cast("CanonicalReview", object()))


def test_record_reviewer_failure_rejects_an_invalid_failure_class() -> None:
    """Reviewer failure classes remain bounded identifiers."""
    panel = _start()

    with pytest.raises(ReviewPanelError):
        panel.record_reviewer_failure(
            slot_key="slot-0",
            failure_class="bad failure",
            retryable=True,
            now_epoch_seconds=1_001,
        )


def test_record_aggregator_failure_rejects_an_invalid_failure_class() -> None:
    """Aggregation failure classes remain bounded identifiers."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    with pytest.raises(ReviewPanelError):
        panel.record_aggregator_failure(
            failure_class="bad failure",
            retryable=True,
            now_epoch_seconds=1_001,
        )


def test_cancel_and_retry_reject_invalid_attempts_in_the_wrong_phase() -> None:
    """Terminal and wrong-phase transitions fail closed."""
    panel = _start()
    with pytest.raises(ReviewPanelError):
        panel.record_aggregator_failure(
            failure_class="provider_timeout",
            retryable=True,
            now_epoch_seconds=1_001,
        )
    with pytest.raises(ReviewPanelError):
        panel.accept_participant(cast("ParticipantReviewResult", object()))

    panel = panel.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_auth",
        retryable=False,
        now_epoch_seconds=1_010,
    )
    with pytest.raises(ReviewPanelError):
        panel.cancel()


def test_attempt_count_rejects_an_unknown_slot() -> None:
    """The controller cannot report attempts for an unconfigured slot."""
    panel = _start()

    with pytest.raises(ReviewPanelError):
        panel.attempt_count("slot-99")


def test_aggregation_rejects_an_oversized_input_before_creating_the_job() -> None:
    """The controller does not start aggregation when its bound is exceeded."""
    policy = _policy()
    policy = replace(policy, aggregate_input_max_chars=10)
    panel = _start(policy=policy)
    panel = panel.accept_participant(_completed(panel, "slot-0", text="x"))
    panel = panel.accept_participant(_completed(panel, "slot-1", text="x"))

    with pytest.raises(ReviewPanelError):
        panel.next_job(now_epoch_seconds=1_000)


def test_from_dict_rejects_an_invalid_policy_mapping() -> None:
    """Restored state cannot use a malformed policy mapping."""
    payload = _start().to_dict()
    payload = dict(payload)
    payload["policy"] = "not-a-mapping"

    with pytest.raises(ReviewPanelError):
        ReviewPanel.from_dict(payload)


def test_three_reviewers_complete_in_order() -> None:
    """The sequential controller also supports a bounded three-reviewer panel."""
    policy = _policy(reviewer_count=3)
    panel = _start(policy=policy)

    first = _next_job(panel)
    assert isinstance(first.request, ParticipantReviewRequest)
    assert first.request.slot.slot_key == "slot-0"

    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    third = _next_job(panel)
    assert isinstance(third.request, ParticipantReviewRequest)
    assert third.request.slot.slot_key == "slot-2"

    panel = panel.accept_participant(_completed(panel, "slot-2"))
    aggregate = _next_job(panel)
    assert isinstance(aggregate.request, AggregationRequest)
    assert [result.slot_key for result in aggregate.request.participants] == [
        "slot-0",
        "slot-1",
        "slot-2",
    ]


def test_constructor_rejects_inconsistent_state() -> None:
    """Invalid state types and unsupported schema versions cannot be built."""
    panel = _start()
    bad_progress = panel.progress

    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=cast("ReviewPanelPolicy", object()),
            source=panel.source,
            context=panel.context,
            progress=bad_progress,
            participants=panel.participants,
            canonical_review=panel.canonical_review,
            schema_version=1,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=cast("ReviewSourceSnapshot", object()),
            context=panel.context,
            progress=bad_progress,
            participants=panel.participants,
            canonical_review=panel.canonical_review,
            schema_version=1,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=cast("ReviewPanelProgress", object()),
            participants=panel.participants,
            canonical_review=panel.canonical_review,
            schema_version=1,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=bad_progress,
            participants=cast("tuple[ParticipantReviewResult, ...]", []),
            canonical_review=panel.canonical_review,
            schema_version=1,
        )
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=bad_progress,
            participants=panel.participants,
            canonical_review=cast("CanonicalReview", object()),
            schema_version=99,
        )


def test_constructor_rejects_round_and_canonical_mismatches() -> None:
    """The reconstructed panel must agree with its round and terminal evidence."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.accept_aggregate(_canonical(panel))

    bad_round = replace(panel.progress, round_id="other-round")
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=bad_round,
            participants=panel.participants,
            canonical_review=panel.canonical_review,
            schema_version=1,
        )

    assert panel.canonical_review is not None
    bad_round_canonical = replace(panel.canonical_review, round_id="other-round")
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=panel.progress,
            participants=panel.participants,
            canonical_review=bad_round_canonical,
            schema_version=1,
        )

    bad_stage = replace(panel.canonical_review, stage="pr_review", plan_verdict=None)
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=panel.progress,
            participants=panel.participants,
            canonical_review=bad_stage,
            schema_version=1,
        )


def test_constructor_rejects_participant_inconsistencies() -> None:
    """A completed slot must have its result in the recorded order."""
    panel = _start()
    bad_progress = replace(
        panel.progress,
        next_slot_key="slot-1",
        completed_slot_keys=("slot-0",),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="slot-0", attempt_count=1),
            ReviewSlotAttempt(slot_key="slot-1", attempt_count=1),
        ),
    )

    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=bad_progress,
            participants=(),
            canonical_review=None,
            schema_version=1,
        )

    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=bad_progress,
            participants=(_completed(panel, "slot-1"),),
            canonical_review=None,
            schema_version=1,
        )


def test_constructor_rejects_unknown_policy_slots_and_aggregator_attempt_bound() -> None:
    """The reconstructed round cannot exceed its policy or use an unknown slot."""
    panel = _start()
    bad_progress = replace(
        panel.progress,
        next_slot_key="slot-99",
        completed_slot_keys=(),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="slot-0", attempt_count=1),
            ReviewSlotAttempt(slot_key="slot-99", attempt_count=1),
        ),
    )
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=bad_progress,
            participants=(),
            canonical_review=None,
            schema_version=1,
        )

    complete = _start()
    complete = complete.accept_participant(_completed(complete, "slot-0"))
    complete = complete.accept_participant(_completed(complete, "slot-1"))
    complete = complete.accept_aggregate(_canonical(complete))
    over_bound_progress = replace(complete.progress, aggregator_attempt_count=5)
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=complete.round_id,
            policy=complete.policy,
            source=complete.source,
            context=complete.context,
            progress=over_bound_progress,
            participants=complete.participants,
            canonical_review=complete.canonical_review,
            schema_version=1,
        )


def test_failed_phase_rejects_a_canonical_review() -> None:
    """A failed round cannot retain a fabricated aggregate."""
    panel = _start()
    panel = panel.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_auth",
        retryable=False,
        now_epoch_seconds=1_010,
    )
    with pytest.raises(ReviewPanelError):
        replace(panel, canonical_review=_canonical(panel))


def test_cancelled_phase_rejects_a_canonical_review() -> None:
    """A cancelled round cannot publish a fabricated aggregate."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.cancel()
    with pytest.raises(ReviewPanelError):
        replace(panel, canonical_review=_canonical(panel))


def test_aggregating_phase_rejects_a_canonical_review() -> None:
    """Aggregation cannot be complete before its aggregate is accepted."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    with pytest.raises(ReviewPanelError):
        replace(panel, canonical_review=_canonical(panel))


def test_complete_phase_requires_a_canonical_review() -> None:
    """A complete round cannot lose its accepted aggregate."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.accept_aggregate(_canonical(panel))
    with pytest.raises(ReviewPanelError):
        replace(panel, canonical_review=None)


def test_reviewing_phase_rejects_aggregate_evidence() -> None:
    """A still-reviewing round cannot contain an accepted aggregate."""
    panel = _start()
    with pytest.raises(ReviewPanelError):
        replace(panel, canonical_review=_canonical(panel))


def test_job_rejects_a_session_key_that_does_not_match_the_request() -> None:
    """A hand-built job cannot claim an unrelated panel session."""
    panel = _start()
    job = _next_job(panel)
    with pytest.raises(ReviewPanelError):
        ReviewPanelJob(
            request=job.request,
            session_key=panel.reviewer_session_key("slot-1"),
            deadline_epoch_seconds=job.deadline_epoch_seconds,
        )

    aggregating = panel.accept_participant(_completed(panel, "slot-0"))
    aggregating = aggregating.accept_participant(_completed(aggregating, "slot-1"))
    aggregate_job = _next_job(aggregating)
    with pytest.raises(ReviewPanelError):
        ReviewPanelJob(
            request=aggregate_job.request,
            session_key=panel.reviewer_session_key("slot-0"),
            deadline_epoch_seconds=aggregate_job.deadline_epoch_seconds,
        )


def test_restore_rejects_a_canonical_review_with_a_different_aggregator_session() -> None:
    """A tampered completed state cannot re-enter through from_dict or resume."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.accept_aggregate(_canonical(panel))

    payload = panel.to_dict()
    canonical = dict(cast(dict[str, object], payload["canonical_review"]))
    canonical["aggregator_session_id"] = "attacker-session"
    payload["canonical_review"] = canonical

    with pytest.raises(ReviewPanelError):
        ReviewPanel.from_dict(payload)
    with pytest.raises(ReviewPanelError):
        ReviewPanel.resume(payload, policy=panel.policy, source=panel.source)


def test_aggregator_deadline_blocks_retry_and_publishes_nothing() -> None:
    """An expired round terminalizes the aggregate without publishing."""
    panel = _start(policy=_policy(deadline_seconds=10), now=1_000)
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    with pytest.raises(ReviewPanelDeadlineError):
        panel.next_job(now_epoch_seconds=1_010)

    panel = panel.record_aggregator_failure(
        failure_class="provider_transport_timeout",
        retryable=True,
        now_epoch_seconds=1_010,
    )

    assert panel.progress.phase == "failed"
    assert panel.progress.aggregate_state == "failed"
    assert panel.progress.failure_class == "deadline_exceeded"
    assert panel.completed_round is None


def test_cancel_from_aggregating_keeps_the_aggregate_state_pending() -> None:
    """Cancellation is distinct from aggregation failure."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))

    cancelled = panel.cancel()

    assert cancelled.progress.phase == "cancelled"
    assert cancelled.progress.aggregate_state == "pending"
    assert cancelled.progress.terminal_state == "cancelled"
    assert cancelled.completed_round is None


def test_serialization_round_trips_active_and_terminal_phases() -> None:
    """Restore keeps aggregating and terminal phases usable."""
    reviewing = _start()
    assert (
        ReviewPanel.resume(reviewing.to_dict(), policy=reviewing.policy, source=reviewing.source)
        == reviewing
    )

    aggregating = reviewing.accept_participant(_completed(reviewing, "slot-0"))
    aggregating = aggregating.accept_participant(_completed(aggregating, "slot-1"))
    restored_aggregating = ReviewPanel.resume(
        aggregating.to_dict(),
        policy=aggregating.policy,
        source=aggregating.source,
    )
    assert restored_aggregating == aggregating
    assert _next_job(restored_aggregating).request == _next_job(aggregating).request

    failed = _start()
    failed = failed.record_reviewer_failure(
        slot_key="slot-0",
        failure_class="provider_auth",
        retryable=False,
        now_epoch_seconds=1_010,
    )
    restored_failed = ReviewPanel.resume(
        failed.to_dict(), policy=failed.policy, source=failed.source
    )
    assert restored_failed == failed

    cancelled = _start()
    cancelled = cancelled.accept_participant(_completed(cancelled, "slot-0"))
    cancelled = cancelled.cancel()
    restored_cancelled = ReviewPanel.resume(
        cancelled.to_dict(),
        policy=cancelled.policy,
        source=cancelled.source,
    )
    assert restored_cancelled == cancelled


def test_stale_attempt_count_cannot_reset_a_slot_record() -> None:
    """Hand-forged regressions fail closed instead of resetting attempts."""
    policy = _policy(retry_max=2)
    panel = _start(policy=policy)
    stale_attempts = (
        ReviewSlotAttempt(slot_key="slot-0", attempt_count=3),
        ReviewSlotAttempt(slot_key="slot-1", attempt_count=2),
    )
    stale_progress = replace(
        panel.progress,
        slot_attempts=stale_attempts,
    )
    stale = replace(panel, progress=stale_progress)

    with pytest.raises(ReviewPanelError):
        stale.accept_participant(_completed(stale, "slot-0"))


def test_pull_request_source_completes_a_host_published_round() -> None:
    """A pull-request source completes with a PR-stage canonical review."""
    panel = _start(source=_pr_source())
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    canonical = CanonicalReview(
        stage="pr_review",
        round_id=panel.round_id,
        source_digest=panel.source.content_digest,
        aggregator_session_id=panel.aggregator_session_key(),
        body="One aggregate pull-request review.",
        pr_verdict="GO",
        grade="A-",
    )

    complete = panel.accept_aggregate(canonical)

    assert complete.progress.phase == "complete"
    assert complete.completed_round == canonical
    assert complete.completed_round.stage == "pr_review"


def test_resume_a_complete_round_preserves_the_canonical_review() -> None:
    """Restored completed rounds retain their canonical review state."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))
    panel = panel.accept_participant(_completed(panel, "slot-1"))
    panel = panel.accept_aggregate(_canonical(panel))

    restored = ReviewPanel.resume(panel.to_dict(), policy=panel.policy, source=panel.source)

    assert restored == panel
    assert restored.completed_round == panel.completed_round


def test_reviewer_attempt_count_cannot_exceed_the_policy_bound() -> None:
    """Hand-forged attempt records are rejected by the constructor."""
    panel = _start()
    over_bound_progress = replace(
        panel.progress,
        slot_attempts=(
            ReviewSlotAttempt(slot_key="slot-0", attempt_count=3),
            ReviewSlotAttempt(slot_key="slot-1", attempt_count=1),
        ),
    )
    with pytest.raises(ReviewPanelError):
        ReviewPanel(
            round_id=panel.round_id,
            policy=panel.policy,
            source=panel.source,
            context=panel.context,
            progress=over_bound_progress,
            participants=panel.participants,
            canonical_review=panel.canonical_review,
            schema_version=1,
        )


def test_record_reviewer_failure_rejects_a_non_current_slot() -> None:
    """A failure cannot mark a slot that is not the panel's current slot."""
    panel = _start()
    panel = panel.accept_participant(_completed(panel, "slot-0"))

    with pytest.raises(ReviewPanelError):
        panel.record_reviewer_failure(
            slot_key="slot-0",
            failure_class="provider_auth",
            retryable=False,
            now_epoch_seconds=1_010,
        )
