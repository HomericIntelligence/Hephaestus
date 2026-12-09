"""Tests for versioned review-panel composition contracts."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation import review_contracts
from hephaestus.automation.review_contracts import (
    REVIEW_CONTRACT_SCHEMA_VERSION,
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewRequest,
    ParticipantReviewResult,
    ReviewChangeSet,
    ReviewContractError,
    ReviewCoverageDecision,
    ReviewerSlot,
    ReviewFileChange,
    ReviewJournal,
    ReviewPanelPolicy,
    ReviewPanelProgress,
    ReviewSlotAttempt,
    ReviewSourceSnapshot,
    StageRequest,
    StageResult,
)

_DIGEST = "a" * 64
_BASE_OBJECT_ID = "b" * 40
_HEAD_OBJECT_ID = "c" * 40
_ROUND_ID = "11111111-1111-1111-1111-111111111111"


def _slot(slot_key: str, *, agent: str = "claude") -> ReviewerSlot:
    return ReviewerSlot(
        slot_key=slot_key,
        selection=AgentSpec(agent=agent, model="claude-sonnet-4-6"),
    )


def _policy(
    reviewers: tuple[ReviewerSlot, ...] | None = None,
    *,
    aggregator: AgentSpec | None = None,
    **overrides: Any,
) -> ReviewPanelPolicy:
    values: dict[str, Any] = {
        "reviewers": reviewers or (_slot("reviewer-1"), _slot("reviewer-2")),
        "aggregator": aggregator or AgentSpec(agent="codex", model="gpt-6-astra"),
    }
    values.update(overrides)
    return ReviewPanelPolicy(**values)


def _plan_snapshot() -> ReviewSourceSnapshot:
    return ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-3832-r1",
        content_digest=_DIGEST,
        plan_revision=1,
    )


def _pull_request_snapshot() -> ReviewSourceSnapshot:
    return ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id="pr-3832-abc123",
        content_digest=_DIGEST,
        base_object_id=_BASE_OBJECT_ID,
        head_object_id=_HEAD_OBJECT_ID,
    )


def _completed_result(slot_key: str, *, text: str = "A finding.") -> ParticipantReviewResult:
    return ParticipantReviewResult(
        round_id=_ROUND_ID,
        slot_key=slot_key,
        session_id=f"pr-review:{_ROUND_ID}:participant:{slot_key}",
        source_digest=_DIGEST,
        raw_text=text,
        completion_state="completed",
    )


def _failed_result(slot_key: str) -> ParticipantReviewResult:
    return ParticipantReviewResult(
        round_id=_ROUND_ID,
        slot_key=slot_key,
        session_id=f"pr-review:{_ROUND_ID}:participant:{slot_key}",
        source_digest=_DIGEST,
        raw_text="",
        completion_state="failed",
        failure_class="provider_timeout",
    )


def _aggregation_request() -> AggregationRequest:
    return AggregationRequest(
        round_id=_ROUND_ID,
        source=_pull_request_snapshot(),
        participants=(
            _completed_result("reviewer-1"),
            _completed_result("reviewer-2", text="A second finding."),
        ),
        aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
        context="Review the pull request diff.",
    )


def _canonical_plan_review() -> CanonicalReview:
    return CanonicalReview(
        stage="plan_review",
        round_id=_ROUND_ID,
        source_digest=_DIGEST,
        aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
        body="The plan is ready.",
        plan_verdict="GO",
    )


def _canonical_pull_request_review() -> CanonicalReview:
    return CanonicalReview(
        stage="pr_review",
        round_id=_ROUND_ID,
        source_digest=_DIGEST,
        aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
        body="One finding needs a response.",
        pr_verdict="comment",
        grade="B",
    )


def _file_change() -> ReviewFileChange:
    return ReviewFileChange(
        path="hephaestus/automation/review_contracts.py",
        status="added",
        new_mode="100644",
        new_object_id="d" * 40,
    )


def _progress() -> ReviewPanelProgress:
    return ReviewPanelProgress(
        round_id=_ROUND_ID,
        phase="reviewing",
        next_slot_key="reviewer-2",
        completed_slot_keys=("reviewer-1",),
        slot_attempts=(ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),),
        aggregate_state="pending",
        deadline_epoch_seconds=1_800_000_000,
    )


ALL_CONTRACTS = [
    _slot("reviewer-1"),
    _policy(),
    _plan_snapshot(),
    _pull_request_snapshot(),
    ParticipantReviewRequest(
        round_id=_ROUND_ID,
        slot=_slot("reviewer-1"),
        source=_plan_snapshot(),
        session_id=f"plan-review:{_ROUND_ID}:reviewer-1",
        context="Review this plan.",
    ),
    _aggregation_request(),
    _completed_result("reviewer-1"),
    _failed_result("reviewer-2"),
    _canonical_plan_review(),
    _canonical_pull_request_review(),
    ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=2),
    _progress(),
    _file_change(),
    ReviewChangeSet(changes=(_file_change(),), patch_digest=_DIGEST),
    ReviewCoverageDecision(
        decision="delta",
        reason="The change adds one file.",
        covered_content_digest=_DIGEST,
    ),
    StageRequest(
        request_id="request-1",
        stage="plan_review",
        payload={"issue": 3832, "nested": {"ok": True, "items": [1, 2]}},
    ),
    StageResult(
        request_id="request-1",
        stage="plan_review",
        status="completed",
        payload={"published": True},
    ),
]


@pytest.mark.parametrize("contract", ALL_CONTRACTS, ids=lambda item: type(item).__name__)
def test_contract_has_one_json_round_trip(contract: Any) -> None:
    """Round-trip each contract through JSON."""
    payload = contract.to_dict()

    assert payload["schema_version"] == REVIEW_CONTRACT_SCHEMA_VERSION
    assert json.loads(json.dumps(payload)) == payload
    assert type(contract).from_dict(json.loads(json.dumps(payload))) == contract


def test_nested_contracts_restore_their_value_types() -> None:
    """Restore nested contract and tuple types from JSON data."""
    restored = ReviewPanelPolicy.from_dict(json.loads(json.dumps(_policy().to_dict())))

    assert isinstance(restored.reviewers, tuple)
    assert all(isinstance(slot, ReviewerSlot) for slot in restored.reviewers)
    assert isinstance(restored.aggregator, AgentSpec)


def test_panel_policy_accepts_distinct_slots_with_the_same_selection() -> None:
    """Accept two distinct slots that use the same agent selection."""
    policy = _policy(
        reviewers=(_slot("reviewer-1"), _slot("reviewer-2")),
        aggregator=AgentSpec(agent="claude", model="claude-sonnet-4-6"),
    )

    restored = ReviewPanelPolicy.from_dict(policy.to_dict())

    assert restored == policy
    assert len({slot.slot_key for slot in restored.reviewers}) == 2
    assert restored.reviewers[0].selection == restored.reviewers[1].selection


def test_panel_policy_rejects_fewer_than_two_reviewers() -> None:
    """Reject a panel with fewer than two reviewers."""
    with pytest.raises(ReviewContractError):
        _policy(reviewers=(_slot("reviewer-1"),))


def test_panel_policy_rejects_more_than_the_maximum_reviewers() -> None:
    """Reject a panel with more than the maximum reviewers."""
    reviewers = tuple(_slot(f"reviewer-{index}") for index in range(1, 6))

    with pytest.raises(ReviewContractError):
        _policy(reviewers=reviewers)


def test_panel_policy_rejects_duplicate_slot_keys() -> None:
    """Reject duplicate reviewer slot keys."""
    with pytest.raises(ReviewContractError):
        _policy(reviewers=(_slot("reviewer-1"), _slot("reviewer-1")))


@pytest.mark.parametrize(
    "overrides",
    [
        {"min_reviewers": 1},
        {"max_reviewers": 5},
        {"participant_output_max_chars": 0},
        {"aggregate_input_max_chars": 1_000_001},
        {"aggregate_output_max_chars": 60_001},
        {"reviewer_retry_max": 6},
        {"aggregator_retry_max": 6},
        {"round_deadline_seconds": 0},
        {"round_deadline_seconds": 86_401},
    ],
)
def test_panel_policy_rejects_out_of_bounds_values(overrides: dict[str, Any]) -> None:
    """Reject panel policy values outside their bounds."""
    with pytest.raises(ReviewContractError):
        _policy(**overrides)


@pytest.mark.parametrize(
    "schema_version",
    [None, 2, True, "1"],
    ids=["missing", "newer", "boolean", "string"],
)
def test_contract_rejects_a_missing_or_unsupported_version(schema_version: object) -> None:
    """Reject a missing, malformed, or unsupported schema version."""
    payload = _slot("reviewer-1").to_dict()
    if schema_version is None:
        payload.pop("schema_version")
    else:
        payload["schema_version"] = schema_version

    with pytest.raises(ReviewContractError):
        ReviewerSlot.from_dict(payload)


def test_contract_constructor_rejects_an_unsupported_version() -> None:
    """Reject an unsupported schema version at construction time."""
    with pytest.raises(ReviewContractError):
        ReviewerSlot(
            slot_key="reviewer-1",
            selection=AgentSpec(agent="claude", model="claude-sonnet-4-6"),
            schema_version=2,
        )


def test_contract_rejects_unknown_and_missing_fields() -> None:
    """Reject unknown fields and missing required fields."""
    payload = _slot("reviewer-1").to_dict()

    with pytest.raises(ReviewContractError):
        ReviewerSlot.from_dict({**payload, "unexpected": "value"})

    without_slot_key = dict(payload)
    del without_slot_key["slot_key"]
    with pytest.raises(ReviewContractError):
        ReviewerSlot.from_dict(without_slot_key)


def test_stage_request_rejects_non_serializable_payload() -> None:
    """Reject a stage payload that is not JSON-compatible."""
    with pytest.raises(ReviewContractError):
        StageRequest(
            request_id="request-1",
            stage="plan_review",
            payload={"unsupported": {1, 2}},
        )


def test_stage_request_payload_is_canonical_json_data() -> None:
    """Store a stage payload as canonical JSON data."""
    request = StageRequest(
        request_id="request-1",
        stage="plan_review",
        payload={"z": 1, "nested": {"b": 2, "a": 1}},
    )

    assert list(request.payload) == ["nested", "z"]
    assert StageRequest.from_dict(request.to_dict()) == request


def test_stage_result_failure_requires_a_failure_class() -> None:
    """Require a failure class only for a failed stage result."""
    with pytest.raises(ReviewContractError):
        StageResult(
            request_id="request-1",
            stage="plan_review",
            status="failed",
            payload={},
        )

    with pytest.raises(ReviewContractError):
        StageResult(
            request_id="request-1",
            stage="plan_review",
            status="completed",
            payload={},
            failure_class="provider_timeout",
        )


def test_canonical_review_has_no_reviewed_merge_sha() -> None:
    """Keep a reviewed merge SHA out of the canonical review."""
    review = _canonical_plan_review()
    payload = review.to_dict()

    assert review.plan_verdict == "GO"
    assert "merge" not in " ".join(CanonicalReview.__dataclass_fields__)
    assert "merge" not in " ".join(payload)
    with pytest.raises(ReviewContractError):
        CanonicalReview.from_dict({**payload, "reviewed_merge_sha": _HEAD_OBJECT_ID})


def test_canonical_review_rejects_a_cross_stage_verdict() -> None:
    """Reject a plan verdict on a pull-request review."""
    with pytest.raises(ReviewContractError):
        CanonicalReview(
            stage="pr_review",
            round_id=_ROUND_ID,
            source_digest=_DIGEST,
            aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
            body="A review.",
            plan_verdict="GO",
        )


@pytest.mark.parametrize("verdict", [["GO"], {"value": "GO"}])
def test_plan_review_rejects_a_non_string_verdict(verdict: Any) -> None:
    """Reject a non-string plan verdict through the contract error."""
    with pytest.raises(ReviewContractError):
        CanonicalReview(
            stage="plan_review",
            round_id=_ROUND_ID,
            source_digest=_DIGEST,
            aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
            body="The plan review result.",
            plan_verdict=verdict,
        )

    payload = _canonical_plan_review().to_dict()
    payload["plan_verdict"] = verdict
    with pytest.raises(ReviewContractError):
        CanonicalReview.from_dict(payload)


@pytest.mark.parametrize("verdict", ["GO", "NOGO"])
def test_plan_verdict_tokens_are_supported(verdict: str) -> None:
    """Accept each supported plan verdict token."""
    review = CanonicalReview(
        stage="plan_review",
        round_id=_ROUND_ID,
        source_digest=_DIGEST,
        aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
        body="The plan review result.",
        plan_verdict=verdict,
    )

    assert CanonicalReview.from_dict(review.to_dict()) == review


def test_coverage_decision_has_no_merge_authority() -> None:
    """Keep merge authority out of a coverage decision."""
    decision = ReviewCoverageDecision(
        decision="delta",
        reason="The new commit changes one file.",
        covered_content_digest=_DIGEST,
    )

    assert set(decision.to_dict()) == {
        "decision",
        "reason",
        "covered_content_digest",
        "schema_version",
    }
    assert not any(
        "merge" in field_name or "head" in field_name
        for field_name in ReviewCoverageDecision.__dataclass_fields__
    )
    with pytest.raises(ReviewContractError):
        ReviewCoverageDecision.from_dict({**decision.to_dict(), "merge_sha": _HEAD_OBJECT_ID})


def test_aggregation_requires_two_completed_participants() -> None:
    """Require two completed participants for aggregation."""
    with pytest.raises(ReviewContractError):
        AggregationRequest(
            round_id=_ROUND_ID,
            source=_pull_request_snapshot(),
            participants=(_completed_result("reviewer-1"),),
            aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
            context="Review the pull request diff.",
        )


def test_aggregation_rejects_failed_and_duplicate_participants() -> None:
    """Reject failed or duplicate participants in aggregation."""
    with pytest.raises(ReviewContractError):
        AggregationRequest(
            round_id=_ROUND_ID,
            source=_pull_request_snapshot(),
            participants=(
                _completed_result("reviewer-1"),
                _failed_result("reviewer-2"),
            ),
            aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
            context="Review the pull request diff.",
        )

    with pytest.raises(ReviewContractError):
        AggregationRequest(
            round_id=_ROUND_ID,
            source=_pull_request_snapshot(),
            participants=(
                _completed_result("reviewer-1"),
                _completed_result("reviewer-1"),
            ),
            aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
            context="Review the pull request diff.",
        )


def test_aggregation_rejects_mixed_source_digests() -> None:
    """Reject participant results from different source digests."""
    other = ParticipantReviewResult(
        round_id=_ROUND_ID,
        slot_key="reviewer-2",
        session_id="session-2",
        source_digest="e" * 64,
        raw_text="A finding from another source.",
        completion_state="completed",
    )

    with pytest.raises(ReviewContractError):
        AggregationRequest(
            round_id=_ROUND_ID,
            source=_pull_request_snapshot(),
            participants=(_completed_result("reviewer-1"), other),
            aggregator_session_id=f"pr-review:{_ROUND_ID}:aggregator",
            context="Review the pull request diff.",
        )


@pytest.mark.parametrize(
    "base_object_id",
    ["A" * 40, "a" * 39, "g" * 40, "a" * 41],
)
def test_pull_request_snapshot_rejects_malformed_object_ids(base_object_id: str) -> None:
    """Reject malformed pull-request object IDs."""
    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="pull_request",
            snapshot_id="pr-3832",
            content_digest=_DIGEST,
            base_object_id=base_object_id,
            head_object_id=_HEAD_OBJECT_ID,
        )


def test_plan_snapshot_rejects_pull_request_metadata() -> None:
    """Reject Git object IDs on a plan snapshot."""
    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="plan",
            snapshot_id="plan-3832",
            content_digest=_DIGEST,
            plan_revision=1,
            head_object_id=_HEAD_OBJECT_ID,
        )


def test_participant_result_bounds_and_completion_state() -> None:
    """Enforce participant result bounds and completion state."""
    with pytest.raises(ReviewContractError):
        ParticipantReviewResult(
            round_id=_ROUND_ID,
            slot_key="reviewer-1",
            session_id="session-1",
            source_digest=_DIGEST,
            raw_text="x" * 200_001,
            completion_state="completed",
        )

    with pytest.raises(ReviewContractError):
        ParticipantReviewResult(
            round_id=_ROUND_ID,
            slot_key="reviewer-1",
            session_id="session-1",
            source_digest=_DIGEST,
            raw_text="A finding.",
            completion_state="failed",
        )

    with pytest.raises(ReviewContractError):
        ParticipantReviewResult(
            round_id=_ROUND_ID,
            slot_key="reviewer-1",
            session_id="session-1",
            source_digest=_DIGEST,
            raw_text="",
            completion_state="completed",
        )


def test_participant_request_rejects_an_oversized_context() -> None:
    """Reject participant context above the bound."""
    with pytest.raises(ReviewContractError):
        ParticipantReviewRequest(
            round_id=_ROUND_ID,
            slot=_slot("reviewer-1"),
            source=_plan_snapshot(),
            session_id=f"plan-review:{_ROUND_ID}:reviewer-1",
            context="x" * 200_001,
        )


def test_progress_rejects_an_out_of_bounds_attempt_count() -> None:
    """Reject an attempt count above the bound."""
    with pytest.raises(ReviewContractError):
        ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=6)


def test_contract_module_does_not_import_coordinator_internals() -> None:
    """Keep coordinator internals out of the contract module."""
    module_path = Path(review_contracts.__file__)
    tree = ast.parse(module_path.read_text(encoding="utf-8"))
    imported = {
        f"{node.module}.{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
        for alias in node.names
    }
    imported.update(
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    )
    imported.update(
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    )

    forbidden = {
        "hephaestus.automation.pipeline.coordinator_types",
        "hephaestus.automation.pipeline.stage_base",
        "hephaestus.automation.pipeline.jobs",
        "hephaestus.automation.pipeline.worker_protocol",
    }
    assert not any(
        name == boundary or name.startswith(f"{boundary}.")
        for name in imported
        for boundary in forbidden
    )


def test_aggregation_rejects_duplicate_participant_sessions() -> None:
    """Reject participant results that share one reviewer session."""
    session_id = "review-session-1"
    with pytest.raises(ReviewContractError):
        AggregationRequest(
            round_id=_ROUND_ID,
            source=_pull_request_snapshot(),
            participants=(
                replace(_completed_result("reviewer-1"), session_id=session_id),
                replace(_completed_result("reviewer-2"), session_id=session_id),
            ),
            aggregator_session_id="aggregate-session-1",
            context="Review the pull request diff.",
        )


def test_aggregation_rejects_an_aggregator_session_collision() -> None:
    """Reject an aggregator session that matches a participant session."""
    participant = _completed_result("reviewer-1")
    with pytest.raises(ReviewContractError):
        AggregationRequest(
            round_id=_ROUND_ID,
            source=_pull_request_snapshot(),
            participants=(participant, _completed_result("reviewer-2")),
            aggregator_session_id=participant.session_id,
            context="Review the pull request diff.",
        )


def test_progress_tracks_aggregator_attempts_and_phase_consistency() -> None:
    """Require aggregation attempts and consistent terminal progress."""
    aggregating = replace(
        _progress(),
        phase="aggregating",
        next_slot_key=None,
        completed_slot_keys=("reviewer-1", "reviewer-2"),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
            ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
        ),
        aggregate_state="running",
        aggregator_attempt_count=1,
    )

    assert ReviewPanelProgress.from_dict(aggregating.to_dict()) == aggregating
    with pytest.raises(ReviewContractError):
        replace(aggregating, aggregator_attempt_count=0)
    with pytest.raises(ReviewContractError):
        replace(_progress(), terminal_state="published")
    with pytest.raises(ReviewContractError):
        replace(
            _progress(),
            phase="failed",
            next_slot_key=None,
            aggregate_state="failed",
            terminal_state="failed",
        )
    with pytest.raises(ReviewContractError):
        replace(
            aggregating,
            phase="complete",
            aggregate_state="complete",
            terminal_state="failed",
        )


@pytest.mark.parametrize(
    ("phase", "terminal_state", "aggregate_state", "aggregator_attempt_count", "failure_class"),
    [
        ("complete", None, "complete", 1, None),
        ("complete", "published", "complete", 1, None),
        ("failed", "failed", "pending", 0, "provider_timeout"),
        ("failed", "failed", "failed", 1, "provider_timeout"),
        ("cancelled", "cancelled", "pending", 0, None),
        ("cancelled", "cancelled", "failed", 1, None),
    ],
)
def test_progress_accepts_terminal_phases(
    phase: str,
    terminal_state: str | None,
    aggregate_state: str,
    aggregator_attempt_count: int,
    failure_class: str | None,
) -> None:
    """Accept each consistent terminal progress state."""
    progress = replace(
        _progress(),
        phase=phase,
        next_slot_key=None,
        completed_slot_keys=("reviewer-1", "reviewer-2"),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
            ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
        ),
        aggregate_state=aggregate_state,
        aggregator_attempt_count=aggregator_attempt_count,
        terminal_state=terminal_state,
        failure_class=failure_class,
    )

    assert ReviewPanelProgress.from_dict(progress.to_dict()) == progress


def test_progress_rejects_excess_slots_and_a_completed_next_slot() -> None:
    """Bound progress slots and keep the next slot unfinished."""
    with pytest.raises(ReviewContractError):
        replace(
            _progress(),
            completed_slot_keys=("r1", "r2", "r3", "r4", "r5"),
            slot_attempts=tuple(
                ReviewSlotAttempt(slot_key=name, attempt_count=1)
                for name in ("r1", "r2", "r3", "r4", "r5")
            ),
        )
    with pytest.raises(ReviewContractError):
        replace(_progress(), next_slot_key="reviewer-1")


def test_stage_payload_rejects_cycles_depth_surrogates_and_subclasses() -> None:
    """Reject payload shapes that cannot become bounded canonical JSON."""
    cyclic: dict[str, object] = {}
    cyclic["self"] = cyclic
    with pytest.raises(ReviewContractError):
        StageRequest(request_id="request-1", stage="plan_review", payload=cyclic)

    nested: object = "leaf"
    for _ in range(70):
        nested = {"next": nested}
    with pytest.raises(ReviewContractError):
        StageRequest(
            request_id="request-1",
            stage="plan_review",
            payload={"nested": nested},
        )

    with pytest.raises(ReviewContractError):
        StageRequest(
            request_id="request-1",
            stage="plan_review",
            payload={"text": "\ud800"},
        )

    class Text(str):
        """A string subclass with no added behavior."""

    with pytest.raises(ReviewContractError):
        StageRequest(
            request_id="request-1",
            stage="plan_review",
            payload={"text": Text("value")},
        )
    with pytest.raises(ReviewContractError):
        StageRequest(
            request_id="request-1",
            stage="plan_review",
            payload={Text("key"): "value"},
        )


def test_file_change_rejects_unequal_object_id_lengths() -> None:
    """Reject old and new object IDs with different Git hash lengths."""
    with pytest.raises(ReviewContractError):
        replace(
            _file_change(),
            status="modified",
            old_mode="100644",
            old_object_id="a" * 40,
            new_object_id="b" * 64,
        )


def test_change_set_rejects_duplicate_paths() -> None:
    """Reject a change set that describes one path two times."""
    with pytest.raises(ReviewContractError):
        ReviewChangeSet(changes=(_file_change(), _file_change()), patch_digest=_DIGEST)


def test_review_journal_covers_participant_recovery() -> None:
    """Expose participant-result recovery through the journal port."""
    for method_name in (
        "load_participant_results",
        "save_participant_result",
        "delete_participant_results",
    ):
        assert callable(getattr(ReviewJournal, method_name))


@pytest.mark.parametrize(
    "slot_key",
    ["", "bad key", "x" * 129, "bad\x00key", "\ud800"],
    ids=["empty", "identifier", "long", "nul", "surrogate"],
)
def test_slot_rejects_invalid_identifiers(slot_key: str) -> None:
    """Reject empty, malformed, long, NUL, or surrogate slot identifiers."""
    with pytest.raises(ReviewContractError):
        _slot(slot_key)


def test_panel_and_snapshot_reject_invalid_shapes() -> None:
    """Reject invalid reviewer lists, source kinds, and snapshot identities."""
    with pytest.raises(ReviewContractError):
        _policy(reviewers=[_slot("reviewer-1"), _slot("reviewer-2")])  # type: ignore[arg-type]
    with pytest.raises(ReviewContractError):
        _policy(reviewers=(_slot("reviewer-1"), object()))  # type: ignore[arg-type]
    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="unknown",
            snapshot_id="snapshot-1",
            content_digest=_DIGEST,
        )
    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="pull_request",
            snapshot_id="pr-3832",
            content_digest=_DIGEST,
            plan_revision=1,
            base_object_id="a" * 40,
            head_object_id="b" * 40,
        )
    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="pull_request",
            snapshot_id="pr-3832",
            content_digest=_DIGEST,
            base_object_id="a" * 40,
            head_object_id="b" * 64,
        )


def test_requests_reject_invalid_slot_and_source_types() -> None:
    """Reject a participant request with a non-slot or non-snapshot value."""
    with pytest.raises(ReviewContractError):
        ParticipantReviewRequest(
            round_id=_ROUND_ID,
            slot=object(),  # type: ignore[arg-type]
            source=_plan_snapshot(),
            session_id="review-session-1",
            context="Review the plan.",
        )
    with pytest.raises(ReviewContractError):
        ParticipantReviewRequest(
            round_id=_ROUND_ID,
            slot=_slot("reviewer-1"),
            source=object(),  # type: ignore[arg-type]
            session_id="review-session-1",
            context="Review the plan.",
        )


def test_file_change_and_stage_contracts_reject_invalid_shapes() -> None:
    """Reject invalid paths, statuses, change sets, and stage envelopes."""
    with pytest.raises(ReviewContractError):
        replace(_file_change(), path="../outside")
    with pytest.raises(ReviewContractError):
        replace(_file_change(), status="bogus")
    with pytest.raises(ReviewContractError):
        replace(_file_change(), status="renamed")
    with pytest.raises(ReviewContractError):
        replace(_file_change(), previous_path="old.py")
    with pytest.raises(ReviewContractError):
        ReviewChangeSet(changes=[_file_change()], patch_digest=_DIGEST)  # type: ignore[arg-type]
    with pytest.raises(ReviewContractError):
        ReviewChangeSet(changes=(object(),), patch_digest=_DIGEST)  # type: ignore[arg-type]
    with pytest.raises(ReviewContractError):
        ReviewCoverageDecision(
            decision="unknown",
            reason="A reason.",
            covered_content_digest=_DIGEST,
        )
    with pytest.raises(ReviewContractError):
        StageRequest(request_id="request-1", stage="bad stage", payload={})
    with pytest.raises(ReviewContractError):
        StageRequest(request_id="request-1", stage="plan_review", payload=[])  # type: ignore[arg-type]
    with pytest.raises(ReviewContractError):
        StageResult(
            request_id="request-1",
            stage="plan_review",
            status="unknown",
            payload={},
        )
    with pytest.raises(ReviewContractError):
        StageResult(
            request_id="request-1",
            stage="plan_review",
            status="completed",
            payload=[],  # type: ignore[arg-type]
        )
    with pytest.raises(ReviewContractError):
        StageResult(
            request_id="request-1",
            stage="plan_review",
            status="failed",
            payload={},
            failure_class="bad failure",
        )


def test_progress_rejects_inconsistent_phase_fields() -> None:
    """Reject invalid progress slot, aggregate, and terminal combinations."""
    with pytest.raises(ReviewContractError):
        replace(_progress(), phase="unknown")
    with pytest.raises(ReviewContractError):
        replace(
            _progress(),
            completed_slot_keys=["reviewer-1"],  # type: ignore[arg-type]
        )
    with pytest.raises(ReviewContractError):
        replace(
            _progress(),
            completed_slot_keys=("reviewer-1", "reviewer-1"),
            slot_attempts=(ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),),
        )
    with pytest.raises(ReviewContractError):
        replace(
            _progress(),
            slot_attempts=[ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1)],  # type: ignore[arg-type]
        )
    with pytest.raises(ReviewContractError):
        replace(
            _progress(),
            aggregate_state="unknown",
        )
    with pytest.raises(ReviewContractError):
        replace(_progress(), terminal_state="unknown")
    with pytest.raises(ReviewContractError):
        replace(_progress(), aggregate_state="running")
    with pytest.raises(ReviewContractError):
        replace(_progress(), aggregator_attempt_count=1)
    # A reviewing panel may have no next slot only when it is ready to aggregate.
    with pytest.raises(ReviewContractError):
        replace(_progress(), next_slot_key=None)
    ready = replace(
        _progress(),
        next_slot_key=None,
        completed_slot_keys=("reviewer-1", "reviewer-2"),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
            ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
        ),
    )
    assert ready.next_slot_key is None


def test_progress_requires_completed_slots_for_ready_aggregating_and_complete() -> None:
    """Reject incomplete ready, aggregating, and complete progress."""
    with pytest.raises(ReviewContractError):
        ReviewPanelProgress(
            round_id=_ROUND_ID,
            phase="reviewing",
            next_slot_key=None,
            completed_slot_keys=("reviewer-1",),
            slot_attempts=(ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),),
            aggregate_state="pending",
            deadline_epoch_seconds=1_800_000_000,
        )
    with pytest.raises(ReviewContractError):
        ReviewPanelProgress(
            round_id=_ROUND_ID,
            phase="aggregating",
            next_slot_key=None,
            completed_slot_keys=("reviewer-1",),
            slot_attempts=(ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),),
            aggregate_state="running",
            deadline_epoch_seconds=1_800_000_000,
            aggregator_attempt_count=1,
        )
    with pytest.raises(ReviewContractError):
        ReviewPanelProgress(
            round_id=_ROUND_ID,
            phase="complete",
            next_slot_key=None,
            completed_slot_keys=("reviewer-1",),
            slot_attempts=(ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),),
            aggregate_state="complete",
            deadline_epoch_seconds=1_800_000_000,
            aggregator_attempt_count=1,
        )


def test_progress_rejects_failure_class_on_successful_terminal_states() -> None:
    """Reject failure classes on complete and cancelled panels."""
    with pytest.raises(ReviewContractError):
        ReviewPanelProgress(
            round_id=_ROUND_ID,
            phase="complete",
            next_slot_key=None,
            completed_slot_keys=("reviewer-1", "reviewer-2"),
            slot_attempts=(
                ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
                ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
            ),
            aggregate_state="complete",
            deadline_epoch_seconds=1_800_000_000,
            aggregator_attempt_count=1,
            failure_class="provider_timeout",
        )
    with pytest.raises(ReviewContractError):
        ReviewPanelProgress(
            round_id=_ROUND_ID,
            phase="cancelled",
            next_slot_key=None,
            completed_slot_keys=("reviewer-1", "reviewer-2"),
            slot_attempts=(
                ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
                ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
            ),
            aggregate_state="pending",
            deadline_epoch_seconds=1_800_000_000,
            terminal_state="cancelled",
            failure_class="provider_timeout",
        )


def test_text_like_validators_reject_string_subclasses() -> None:
    """Reject exact-string-looking values with a subclass type."""

    class Digest(str):
        pass

    class GitObjectID(str):
        pass

    class FileMode(str):
        pass

    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="pull_request",
            snapshot_id="snapshot-1",
            content_digest=Digest(_DIGEST),
            base_object_id=GitObjectID("a" * 40),
            head_object_id="b" * 40,
        )
    with pytest.raises(ReviewContractError):
        ReviewFileChange(
            path="path.py",
            status="modified",
            new_mode=FileMode("100644"),
        )


def test_panel_policy_rejects_a_panel_below_its_declared_minimum() -> None:
    """Enforce a policy's declared minimum at the policy boundary."""
    with pytest.raises(ReviewContractError):
        _policy(
            reviewers=(_slot("reviewer-1"), _slot("reviewer-2")),
            min_reviewers=3,
            max_reviewers=4,
        )
    policy = _policy(
        reviewers=(_slot("reviewer-1"), _slot("reviewer-2"), _slot("reviewer-3")),
        min_reviewers=3,
        max_reviewers=4,
    )

    assert len(policy.reviewers) == 3


def test_reviewer_slot_rejects_an_unset_selection() -> None:
    """Require an agent-configured identity for a reviewer slot."""
    with pytest.raises(ReviewContractError):
        ReviewerSlot(slot_key="reviewer-1", selection=AgentSpec())


def test_panel_policy_rejects_an_unset_aggregator() -> None:
    """Require an agent-configured identity for the aggregator."""
    with pytest.raises(ReviewContractError):
        _policy(aggregator=AgentSpec())


def test_pull_request_snapshot_rejects_equal_base_and_head() -> None:
    """Reject a pull-request snapshot whose base and head are the same."""
    with pytest.raises(ReviewContractError):
        ReviewSourceSnapshot(
            source_kind="pull_request",
            snapshot_id="pr-3832",
            content_digest=_DIGEST,
            base_object_id=_BASE_OBJECT_ID,
            head_object_id=_BASE_OBJECT_ID,
        )


def test_file_change_rejects_an_all_zero_mode() -> None:
    """Reject an all-zero Git file mode."""
    with pytest.raises(ReviewContractError):
        replace(_file_change(), old_mode="000000")
    with pytest.raises(ReviewContractError):
        replace(_file_change(), new_mode="000000")


def test_change_set_paths_are_case_sensitive() -> None:
    """Keep distinct POSIX paths distinct even when they differ only in case."""
    changes = (
        replace(_file_change(), path="A/b.py"),
        replace(_file_change(), path="a/b.py"),
    )

    change_set = ReviewChangeSet(changes=changes, patch_digest=_DIGEST)

    assert len({change.path for change in change_set.changes}) == 2


def test_renamed_and_copied_files_require_paired_object_ids() -> None:
    """Require old and new object IDs for renamed and copied entries."""
    renamed = ReviewFileChange(
        path="new.py",
        status="renamed",
        previous_path="old.py",
        old_object_id="a" * 40,
        new_object_id="b" * 40,
    )
    assert renamed.status == "renamed"

    copied = ReviewFileChange(
        path="copy.py",
        status="copied",
        previous_path="source.py",
        old_object_id="a" * 40,
        new_object_id="c" * 40,
    )
    assert copied.status == "copied"

    with pytest.raises(ReviewContractError):
        replace(renamed, new_object_id=None)
    with pytest.raises(ReviewContractError):
        replace(renamed, old_object_id=None)
    with pytest.raises(ReviewContractError):
        replace(copied, new_object_id=None)
    with pytest.raises(ReviewContractError):
        replace(copied, old_object_id=None)


def test_stage_payload_is_immutable_and_round_trips() -> None:
    """Freeze the payload while keeping to_dict/from_dict compatible."""
    request = StageRequest(
        request_id="request-1",
        stage="plan_review",
        payload={"z": 1, "nested": {"b": 2, "a": [1, 2]}},
    )

    stored = cast(dict[str, Any], request.payload)
    with pytest.raises(TypeError):
        stored["z"] = 42
    nested = cast(dict[str, Any], request.payload["nested"])
    with pytest.raises(TypeError):
        nested["b"] = 3

    raw = cast(dict[str, Any], request.to_dict()["payload"])
    assert raw == {"nested": {"a": [1, 2], "b": 2}, "z": 1}

    round_tripped = StageRequest.from_dict(request.to_dict())
    assert round_tripped == request

    # A fresh to_dict result is not shared state: mutating it cannot leak in.
    raw["z"] = 99
    raw["nested"]["a"] = [99]
    fresh = cast(dict[str, Any], request.to_dict()["payload"])
    assert fresh == {"nested": {"a": [1, 2], "b": 2}, "z": 1}


def test_progress_rejects_inconsistent_aggregate_attempts() -> None:
    """Reject aggregate and attempt combinations that cannot occur."""
    failed_pending = replace(
        _progress(),
        phase="failed",
        next_slot_key=None,
        completed_slot_keys=("reviewer-1",),
        slot_attempts=(ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),),
        aggregate_state="pending",
        terminal_state="failed",
        failure_class="provider_timeout",
    )
    # The reviewer-failure-only path is legitimate: no aggregate attempt.
    assert ReviewPanelProgress.from_dict(failed_pending.to_dict()) == failed_pending

    # A pending aggregate cannot have an attempt.
    with pytest.raises(ReviewContractError):
        replace(failed_pending, aggregator_attempt_count=1)

    # A failed aggregate cannot have zero attempts.
    with pytest.raises(ReviewContractError):
        replace(failed_pending, aggregate_state="failed")

    # A failed aggregate without completed slots below the panel minimum is
    # inconsistent: aggregation only dispatches after enough slots complete.
    with pytest.raises(ReviewContractError):
        replace(failed_pending, aggregate_state="failed", aggregator_attempt_count=1)

    # A cancelled panel can preserve an attempt on a pending aggregate.
    cancelled = replace(
        _progress(),
        phase="cancelled",
        next_slot_key=None,
        completed_slot_keys=("reviewer-1", "reviewer-2"),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
            ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
        ),
        aggregate_state="pending",
        aggregator_attempt_count=1,
        terminal_state="cancelled",
    )
    assert ReviewPanelProgress.from_dict(cancelled.to_dict()) == cancelled

    # A complete panel cannot have zero aggregate attempts.
    complete = replace(
        _progress(),
        phase="complete",
        next_slot_key=None,
        completed_slot_keys=("reviewer-1", "reviewer-2"),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
            ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
        ),
        aggregate_state="complete",
        aggregator_attempt_count=1,
        terminal_state="published",
    )
    assert ReviewPanelProgress.from_dict(complete.to_dict()) == complete
    with pytest.raises(ReviewContractError):
        replace(complete, aggregator_attempt_count=0)


def test_progress_rejects_a_failure_class_on_a_successful_phase() -> None:
    """Reject a retry failure class on complete and cancelled panels."""
    ready = replace(
        _progress(),
        next_slot_key=None,
        completed_slot_keys=("reviewer-1", "reviewer-2"),
        slot_attempts=(
            ReviewSlotAttempt(slot_key="reviewer-1", attempt_count=1),
            ReviewSlotAttempt(slot_key="reviewer-2", attempt_count=1),
        ),
    )
    running = replace(
        ready,
        phase="aggregating",
        aggregate_state="running",
        aggregator_attempt_count=1,
    )

    for progression in (ready, running):
        with_failure = replace(progression, failure_class="provider_timeout")
        assert ReviewPanelProgress.from_dict(with_failure.to_dict()) == with_failure

    cancelled = replace(
        running,
        phase="cancelled",
        aggregate_state="pending",
        terminal_state="cancelled",
    )
    assert ReviewPanelProgress.from_dict(cancelled.to_dict()) == cancelled

    with pytest.raises(ReviewContractError):
        replace(
            ready,
            phase="complete",
            aggregate_state="complete",
            aggregator_attempt_count=1,
            failure_class="provider_timeout",
        )
    with pytest.raises(ReviewContractError):
        replace(cancelled, failure_class="provider_timeout")
