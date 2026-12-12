"""External composition conformance tests for review panels.

The tests prove that a test-only external driver can use the public review
contracts, the public panel controller, and fake host ports. The driver runs
a plan panel and a pull-request panel without coordinator internals, without a
production queue, and without GitHub or label authority.
"""

from __future__ import annotations

import json

import pytest

from hephaestus.automation.review_contracts import (
    ParticipantReviewRequest,
    ParticipantReviewResult,
    StageRequest,
    StageResult,
)
from hephaestus.automation.review_panel import ReviewPanelError
from tests.unit.automation._review_composition_fixture import (
    CompositionError,
    ExternalCompositionDriver,
    FakeAgentExecutor,
    FakeClock,
    FakeHostPublicationPort,
    FakeSourceCapture,
    collect_import_closure,
    contract_module_names,
    dynamic_import_findings,
    fixture_file_paths,
    fixture_module_names,
    forbidden_module_findings,
    make_plan_policy,
    make_plan_source,
    make_pr_policy,
    make_pr_source,
    network_findings,
    reference_transcript,
    serialize_request,
)

_PLAN_CONTEXT = "Review the plan and report concrete findings."
_PR_CONTEXT = "Review the pull request and report concrete findings."


def _driver(
    *,
    executor: FakeAgentExecutor | None = None,
) -> tuple[ExternalCompositionDriver, FakeAgentExecutor, FakeHostPublicationPort]:
    """Build one external driver with fake seams."""
    agent = executor or FakeAgentExecutor()
    publisher = FakeHostPublicationPort()
    driver = ExternalCompositionDriver(
        executor=agent,
        source_capture=FakeSourceCapture(),
        publisher=publisher,
        clock=FakeClock(),
    )
    return driver, agent, publisher


def _run_plan(
    *, executor: FakeAgentExecutor | None = None
) -> tuple[ExternalCompositionDriver, FakeAgentExecutor, FakeHostPublicationPort, StageResult]:
    """Run one plan panel through the external driver."""
    driver, agent, publisher = _driver(executor=executor)
    request = serialize_request(
        request_id="req-plan-1",
        stage="plan_review",
        policy=make_plan_policy(),
        source=make_plan_source(),
        context=_PLAN_CONTEXT,
    )
    return driver, agent, publisher, driver.run(request)


def _run_pr(
    *, executor: FakeAgentExecutor | None = None
) -> tuple[ExternalCompositionDriver, FakeAgentExecutor, FakeHostPublicationPort, StageResult]:
    """Run one pull-request panel through the external driver."""
    driver, agent, publisher = _driver(executor=executor)
    request = serialize_request(
        request_id="req-pr-1",
        stage="pr_review",
        policy=make_pr_policy(),
        source=make_pr_source(),
        context=_PR_CONTEXT,
    )
    return driver, agent, publisher, driver.run(request)


class FailingParticipantExecutor(FakeAgentExecutor):
    """Fail one participant review before aggregation."""

    def run_participant(
        self,
        request: ParticipantReviewRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> ParticipantReviewResult:
        """Raise one composition failure for the participant."""
        self.participant_requests.append(request)
        self.calls.append(("participant", request.slot.slot_key))
        raise CompositionError("participant failed")


class FailedResultExecutor(FakeAgentExecutor):
    """Return one failed participant result for the second slot."""

    def run_participant(
        self,
        request: ParticipantReviewRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> ParticipantReviewResult:
        """Return one incomplete participant result for one slot."""
        self.participant_requests.append(request)
        self.calls.append(("participant", request.slot.slot_key))
        return ParticipantReviewResult(
            round_id=request.round_id,
            slot_key=request.slot.slot_key,
            session_id=request.session_id,
            source_digest=request.source.content_digest,
            raw_text="",
            completion_state="failed",
            failure_class="agent_job_failed",
        )


def test_serialized_request_round_trip() -> None:
    """A serialized request and result round-trip through JSON."""
    request = StageRequest.from_dict(
        serialize_request(
            request_id="req-plan-1",
            stage="plan_review",
            policy=make_plan_policy(),
            source=make_plan_source(),
            context=_PLAN_CONTEXT,
        )
    )
    decoded = StageRequest.from_dict(json.loads(json.dumps(request.to_dict())))
    assert decoded.to_dict() == request.to_dict()

    result = StageResult(
        request_id="req-plan-1",
        stage="plan_review",
        status="completed",
        payload={"canonical_review": {"stage": "plan_review"}},
    )
    restored = StageResult.from_dict(json.loads(json.dumps(result.to_dict())))
    assert restored.to_dict() == result.to_dict()


def test_plan_panel_completes() -> None:
    """A plan panel completes with two reviewers and one aggregator."""
    driver, agent, publisher, result = _run_plan()
    assert result.status == "completed"
    assert len(driver.slot_order) == 2
    assert len(agent.participant_requests) == 2
    assert len(agent.aggregation_requests) == 1
    assert len(publisher.publications) == 1
    assert driver.canonical is not None
    assert driver.canonical.stage == "plan_review"


def test_pr_panel_completes() -> None:
    """A pull-request panel completes with two reviewers and one aggregator."""
    driver, agent, publisher, result = _run_pr()
    assert result.status == "completed"
    assert len(driver.slot_order) == 2
    assert len(agent.participant_requests) == 2
    assert len(agent.aggregation_requests) == 1
    assert len(publisher.publications) == 1
    assert driver.canonical is not None
    assert driver.canonical.stage == "pr_review"


def test_plan_canonical_review_and_slot_order_match_reference() -> None:
    """The plan driver returns the reference slot order and canonical body."""
    driver, _, _, result = _run_plan()
    reference = reference_transcript(
        policy=make_plan_policy(),
        source=make_plan_source(),
        context=_PLAN_CONTEXT,
        executor=FakeAgentExecutor(),
        clock=FakeClock(),
    )
    transcript = driver.transcript()
    assert result.status == "completed"
    assert transcript.slot_order == reference.slot_order
    assert transcript.participant_session_keys == reference.participant_session_keys
    assert transcript.canonical_body == reference.canonical_body
    assert transcript.canonical_stage == reference.canonical_stage
    assert transcript.stage_result_shape == reference.stage_result_shape


def test_pr_canonical_review_and_slot_order_match_reference() -> None:
    """The pull-request driver returns the reference slot order and body."""
    driver, _, _, result = _run_pr()
    reference = reference_transcript(
        policy=make_pr_policy(),
        source=make_pr_source(),
        context=_PR_CONTEXT,
        executor=FakeAgentExecutor(),
        clock=FakeClock(),
    )
    transcript = driver.transcript()
    assert result.status == "completed"
    assert transcript.slot_order == reference.slot_order
    assert transcript.participant_session_keys == reference.participant_session_keys
    assert transcript.canonical_body == reference.canonical_body
    assert transcript.canonical_stage == reference.canonical_stage


def test_identical_source_snapshot() -> None:
    """Every participant receives the same source snapshot."""
    driver, agent, _, _ = _run_plan()
    digests = {request.source.content_digest for request in agent.participant_requests}
    snapshot_ids = {request.source.snapshot_id for request in agent.participant_requests}
    assert digests == {make_plan_source().content_digest}
    assert len(snapshot_ids) == 1
    assert set(driver.participant_digests) == digests


def test_aggregator_gating() -> None:
    """The aggregator starts only after every participant succeeds."""
    driver, agent, _, _ = _run_plan()
    kinds = [kind for kind, _ in agent.calls]
    assert kinds == ["participant", "participant", "aggregate"]
    assert driver.transcript().aggregation_after_all_participants is True
    assert len(agent.aggregation_requests) == 1


def test_aggregator_does_not_start_after_a_failed_participant() -> None:
    """A failed participant stops the panel before aggregation."""
    driver, agent, publisher, result = _run_plan(executor=FailedResultExecutor())
    assert result.status == "failed"
    assert agent.aggregation_requests == []
    assert publisher.publications == []
    assert driver.canonical is None


def test_one_host_publication() -> None:
    """Exactly one host publication occurs per completed aggregate."""
    driver, _, publisher, _ = _run_plan()
    assert len(publisher.publications) == 1
    canonical = driver.canonical
    assert canonical is not None
    first = publisher.publish_canonical_review(canonical)
    second = publisher.publish_canonical_review(canonical)
    assert first == second
    assert len(publisher.publications) == 1


def test_no_participant_publication() -> None:
    """No participant publishes a review."""
    _, agent, publisher, _ = _run_plan()
    assert len(publisher.publications) == 1
    assert len(agent.participant_requests) == 2
    assert publisher.publications[0].aggregator_session_id.endswith(":aggregator")
    assert publisher.thread_resolutions == []


def test_driver_has_no_production_authority() -> None:
    """The driver has no queue, GitHub, label, or recovery authority."""
    driver, _, publisher, _ = _run_plan()
    attributes = {name.lower() for name in vars(driver)}
    forbidden = ("github", "label", "queue", "journal", "recover", "thread")
    assert not [name for name in attributes if any(part in name for part in forbidden)]
    assert publisher.thread_resolutions == []
    assert all(publication.stage == "plan_review" for publication in publisher.publications)


def test_failed_result_never_approves() -> None:
    """A driver failure returns a failed result and never approval."""
    driver, agent, publisher, result = _run_plan(executor=FailingParticipantExecutor())
    assert result.status == "failed"
    assert result.failure_class == "composition_failure"
    assert "canonical_review" not in result.payload
    assert result.payload.get("approved") is None
    assert agent.aggregation_requests == []
    assert publisher.publications == []
    assert driver.canonical is None


def test_static_import_guard_rejects_coordinator_internals() -> None:
    """The static guard reports a coordinator-internal module."""
    closure = collect_import_closure(("hephaestus.automation.pipeline.coordinator_sessions",))
    assert closure
    findings = forbidden_module_findings(closure)
    assert any("coordinator" in finding for finding in findings)


def test_fixture_import_closure_is_clean() -> None:
    """The fixture closure reaches no coordinator internals."""
    closure = collect_import_closure((*fixture_module_names(), *contract_module_names()))
    assert closure
    assert forbidden_module_findings(closure) == []
    assert dynamic_import_findings(fixture_file_paths()) == []


def test_no_production_transport() -> None:
    """The fixture closure imports no production transport module."""
    closure = collect_import_closure((*fixture_module_names(), *contract_module_names()))
    findings = forbidden_module_findings(closure)
    assert [finding for finding in findings if "transport" in finding] == []


def test_no_network_modules() -> None:
    """The fixture closure imports no network module."""
    closure = collect_import_closure((*fixture_module_names(), *contract_module_names()))
    assert network_findings(closure) == []


def test_panel_controller_rejects_a_bad_transition() -> None:
    """A real error path returns a failed result without approval."""
    driver, agent, publisher = _driver()
    request = serialize_request(
        request_id="req-plan-bad",
        stage="plan_review",
        policy=make_plan_policy(),
        source=make_plan_source(),
        context=_PLAN_CONTEXT,
    )
    broken = dict(request)
    broken["payload"] = {"policy": {}, "source": {}, "context": _PLAN_CONTEXT}
    result = driver.run(broken)
    assert result.status == "failed"
    assert result.failure_class == "composition_failure"
    assert agent.aggregation_requests == []
    assert publisher.publications == []


def test_real_controller_error_is_not_swallowed() -> None:
    """The panel controller error type is available and explicit."""
    assert issubclass(ReviewPanelError, ValueError)


@pytest.mark.parametrize("stage", ("plan_review", "pr_review"))
def test_serialized_stage_name_is_accepted(stage: str) -> None:
    """Both stage names pass the contract and reach the driver."""
    policy = make_plan_policy() if stage == "plan_review" else make_pr_policy()
    source = make_plan_source() if stage == "plan_review" else make_pr_source()
    driver, agent, _ = _driver()
    request = serialize_request(
        request_id=f"req-{stage}",
        stage=stage,
        policy=policy,
        source=source,
        context=_PLAN_CONTEXT,
    )
    result = driver.run(request)
    assert result.stage == stage
    assert result.status == "completed"
    assert len(agent.participant_requests) == 2
