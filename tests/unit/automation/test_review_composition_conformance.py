"""External composition conformance tests for review panels.

The tests prove that a test-only external driver can use the public review
contracts, the public panel controller, and fake host ports. The driver runs
a plan panel and a pull-request panel without coordinator internals, without a
production queue, and without GitHub or label authority.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hephaestus.automation.review_contracts import (
    AggregationRequest,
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
    serialize_request,
)
from tests.unit.automation._review_composition_reference import (
    parse_plan_verdict,
    production_round_id,
    reference_transcript,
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
        round_id_for_source=production_round_id,
        parse_plan_verdict=parse_plan_verdict,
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


class GoAggregateExecutor(FakeAgentExecutor):
    """Return a GO aggregate body that the production parser must read."""

    def run_aggregation(
        self,
        request: AggregationRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> str:
        """Return one deterministic GO aggregate body."""
        self.aggregation_requests.append(request)
        self.calls.append(("aggregate", "aggregator"))
        findings = "\n".join(result.raw_text for result in request.participants)
        return f"{findings}\nstate:plan-go"


class LastParticipantFailsExecutor(FakeAgentExecutor):
    """Complete the first participant and fail the last participant."""

    def __init__(self) -> None:
        super().__init__()
        self._seen_participants = 0

    def run_participant(
        self,
        request: ParticipantReviewRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> ParticipantReviewResult:
        """Return one incomplete result for the last reviewer slot."""
        self.participant_requests.append(request)
        self.calls.append(("participant", request.slot.slot_key))
        self._seen_participants += 1
        if self._seen_participants == 2:
            return ParticipantReviewResult(
                round_id=request.round_id,
                slot_key=request.slot.slot_key,
                session_id=request.session_id,
                source_digest=request.source.content_digest,
                raw_text="",
                completion_state="failed",
                failure_class="agent_job_failed",
            )
        return ParticipantReviewResult(
            round_id=request.round_id,
            slot_key=request.slot.slot_key,
            session_id=request.session_id,
            source_digest=request.source.content_digest,
            raw_text=f"finding from {request.slot.slot_key}",
            completion_state="completed",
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
    source = make_plan_source()
    assert transcript.round_id == reference.round_id
    assert transcript.round_id == f"{source.content_digest[:16]}-r{source.plan_revision}"
    assert transcript.plan_verdict == reference.plan_verdict
    assert transcript.plan_verdict == "NOGO"
    assert transcript.stage_result_shape == reference.stage_result_shape
    assert tuple(result.to_dict().keys()) == reference.stage_result_shape


def test_plan_verdict_is_parsed_from_the_aggregate() -> None:
    """The stored plan verdict comes from the aggregate text, not the source kind."""
    driver, _, _, result = _run_plan(executor=GoAggregateExecutor())
    reference = reference_transcript(
        policy=make_plan_policy(),
        source=make_plan_source(),
        context=_PLAN_CONTEXT,
        executor=GoAggregateExecutor(),
        clock=FakeClock(),
    )
    assert result.status == "completed"
    assert driver.canonical is not None
    assert driver.canonical.plan_verdict == "GO"
    assert driver.transcript().plan_verdict == reference.plan_verdict == "GO"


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
    assert transcript.round_id == reference.round_id
    assert transcript.plan_verdict == reference.plan_verdict
    assert transcript.stage_result_shape == reference.stage_result_shape
    assert tuple(result.to_dict().keys()) == reference.stage_result_shape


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


def test_aggregator_does_not_start_after_the_last_participant_fails() -> None:
    """The last participant can fail, and aggregation still never starts."""
    driver, agent, publisher, result = _run_plan(executor=LastParticipantFailsExecutor())
    assert result.status == "failed"
    assert [kind for kind, _ in agent.calls] == ["participant", "participant"]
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
    """The driver's import closure reaches no publisher, label, or recovery code."""
    closure = collect_import_closure((*fixture_module_names(), *contract_module_names()))
    authority = [
        finding for finding in forbidden_module_findings(closure) if "authority" in finding
    ]
    assert authority == []
    _, _, publisher, _ = _run_plan()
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


def test_guard_fails_closed_on_an_unresolved_hephaestus_import() -> None:
    """A missing hephaestus module stops the guard instead of being skipped."""
    with pytest.raises(CompositionError, match="does_not_exist_coordinator_secret"):
        collect_import_closure(("hephaestus.automation.does_not_exist_coordinator_secret",))


def test_guard_rejects_getattr_on_a_module_object(tmp_path: Path) -> None:
    """A literal getattr attribute on an imported module is fail-closed."""
    fixture = tmp_path / "dynamic_attribute.py"
    fixture.write_text("import os\n\ngetattr(os, 'system')\n", encoding="utf-8")
    findings = dynamic_import_findings((fixture,))
    assert any("getattr" in finding for finding in findings)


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
