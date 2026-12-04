"""Tests for versioned review-panel composition contracts."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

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
        context="Review the pull request diff.",
    )


def _canonical_plan_review() -> CanonicalReview:
    return CanonicalReview(
        stage="plan_review",
        round_id=_ROUND_ID,
        source_digest=_DIGEST,
        body="The plan is ready.",
        plan_verdict="GO",
    )


def _canonical_pull_request_review() -> CanonicalReview:
    return CanonicalReview(
        stage="pr_review",
        round_id=_ROUND_ID,
        source_digest=_DIGEST,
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
        node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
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
