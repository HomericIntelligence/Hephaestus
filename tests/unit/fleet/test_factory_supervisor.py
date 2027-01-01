"""Exercise the lease-fenced factory worker supervisor with fake seams."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from hephaestus.fleet.factory_client import FactoryClientError
from hephaestus.fleet.factory_contract import DISPATCH_SCHEMA, FactoryDispatch, dispatch_subject
from hephaestus.fleet.factory_supervisor import (
    ClarificationRequest,
    DriveGreenContext,
    DriveGreenResult,
    FactoryWorkerError,
    FactoryWorkerSupervisor,
    ReviewContext,
    ReviewResult,
    StageContext,
    StageResult,
)
from hephaestus.nats.events import NATSEvent

pytestmark = pytest.mark.precommit

_HEAD = "a" * 40
_DIGEST = "sha256:" + "b" * 64
_FINDINGS = "https://github.com/owner/name/issues/42#issuecomment-1"


def make_dispatch(**overrides: object) -> FactoryDispatch:
    """Return one valid dispatch for the role under test."""
    values: dict[str, object] = {
        "task_id": "task-1",
        "repository": "owner/name",
        "issue": 42,
        "state": "state:needs-research",
        "generation": 2,
        "attempt": 1,
        "role": "research",
        "rework": False,
        "artifact": _DIGEST,
        "artifacts": {"research": _DIGEST},
        "approvals": {"research": False, "plan": False, "implementation": False},
        "last_verdict": None,
        "outbox_id": "outbox-1",
    }
    values.update(overrides)
    return FactoryDispatch(**values)  # type: ignore[arg-type]


def dispatch_payload(dispatch: FactoryDispatch) -> dict[str, object]:
    """Serialize a dispatch using the exact Agamemnon field names."""
    return {
        "schema": DISPATCH_SCHEMA,
        "taskId": dispatch.task_id,
        "repository": dispatch.repository,
        "issue": dispatch.issue,
        "state": dispatch.state,
        "generation": dispatch.generation,
        "attempt": dispatch.attempt,
        "role": dispatch.role,
        "rework": dispatch.rework,
        "artifact": dispatch.artifact,
        "artifacts": dispatch.artifacts,
        "approvals": dispatch.approvals,
        "lastVerdict": dispatch.last_verdict,
        "outboxId": dispatch.outbox_id,
    }


class FakeClient:
    """Record factory API calls and return configured lease results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []
        self.errors: dict[str, FactoryClientError] = {}
        self.claim_payload: dict[str, object] = {"claim": {"leaseId": "lease-1"}}
        self.heartbeat_started = threading.Event()
        self.heartbeat_gate: threading.Event | None = None

    def _record(self, name: str, args: tuple[object, ...], kwargs: dict[str, object]) -> None:
        self.calls.append((name, args, kwargs))
        error = self.errors.get(name)
        if error is not None:
            raise error

    def names(self) -> list[str]:
        """Return called method names in order."""
        return [name for name, _, _ in self.calls]

    def call(self, name: str) -> tuple[tuple[object, ...], dict[str, object]]:
        """Return the first recorded call for one method."""
        for called, args, kwargs in self.calls:
            if called == name:
                return args, kwargs
        raise AssertionError(f"{name} was not called")

    def claim(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self._record("claim", (task_id,), kwargs)
        return dict(self.claim_payload)

    def heartbeat(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self.heartbeat_started.set()
        self._record("heartbeat", (task_id,), kwargs)
        if self.heartbeat_gate is not None:
            self.heartbeat_gate.wait(timeout=2.0)
        return {"ok": True}

    def release(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self._record("release", (task_id,), kwargs)
        return {"ok": True}

    def record_artifact(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self._record("record_artifact", (task_id,), kwargs)
        return {"ok": True}

    def record_verdict(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self._record("record_verdict", (task_id,), kwargs)
        return {"ok": True}

    def ask_clarification(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self._record("ask_clarification", (task_id,), kwargs)
        return {"ok": True}

    def submit_work_request(self, task_id: str, request: dict[str, object]) -> dict[str, object]:
        self._record("submit_work_request", (task_id,), {"request": request})
        return {"ok": True}

    def record_merge_receipt(self, task_id: str, **kwargs: object) -> dict[str, object]:
        self._record("record_merge_receipt", (task_id,), kwargs)
        return {"ok": True}


class FakeRunner:
    """Return configured stage, review, and drive-green results."""

    def __init__(self) -> None:
        self.stage: StageResult | Callable[[StageContext], StageResult] = StageResult(
            artifact_kind="research-digest", artifact=_DIGEST
        )
        self.review: ReviewResult | Callable[[ReviewContext], ReviewResult] = ReviewResult(
            verdict="research-go"
        )
        self.drive: DriveGreenResult | Callable[[DriveGreenContext], DriveGreenResult] = (
            DriveGreenResult(merged_sha=_HEAD, changed_paths=("src/app.py",), pr_number=7)
        )
        self.stage_calls: list[StageContext] = []
        self.review_calls: list[ReviewContext] = []
        self.drive_calls: list[DriveGreenContext] = []

    def run_stage(self, context: StageContext) -> StageResult:
        self.stage_calls.append(context)
        return self.stage(context) if callable(self.stage) else self.stage

    def run_review(self, context: ReviewContext) -> ReviewResult:
        self.review_calls.append(context)
        return self.review(context) if callable(self.review) else self.review

    def run_drive_green(self, context: DriveGreenContext) -> DriveGreenResult:
        self.drive_calls.append(context)
        return self.drive(context) if callable(self.drive) else self.drive


def make_supervisor(
    tmp_path: Path,
    *,
    role: str = "research",
    client: FakeClient | None = None,
    runner: FakeRunner | None = None,
    **overrides: object,
) -> tuple[FactoryWorkerSupervisor, FakeClient, FakeRunner]:
    """Build one supervisor with fake client and runner seams."""
    fake_client = client or FakeClient()
    fake_runner = runner or FakeRunner()
    options: dict[str, object] = {
        "client": fake_client,
        "runner": fake_runner,
        "worker_id": "worker-1",
        "role": role,
        "workspace_root": tmp_path,
        "lease_seconds": 300,
        "uuid_factory": lambda: "abcdef1234567890",
    }
    options.update(overrides)
    supervisor = FactoryWorkerSupervisor(**options)  # type: ignore[arg-type]
    return supervisor, fake_client, fake_runner


def test_handle_event_ignores_other_subjects_and_roles(tmp_path: Path) -> None:
    """Non-factory subjects and other role queues are acknowledged without work."""
    supervisor, client, runner = make_supervisor(tmp_path)
    supervisor.handle_event(NATSEvent("hi.other.subject", {}, "", 1))
    other_role = make_dispatch(role="plan")
    supervisor.handle_event(
        NATSEvent(
            dispatch_subject("plan", other_role.task_id),
            dispatch_payload(other_role),
            "",
            2,
        )
    )
    assert client.names() == []
    assert runner.stage_calls == []


def test_handle_event_processes_matching_dispatch(tmp_path: Path) -> None:
    """A valid role dispatch is parsed and processed end to end."""
    supervisor, client, runner = make_supervisor(tmp_path)
    dispatch = make_dispatch()
    supervisor.handle_event(
        NATSEvent(
            dispatch_subject("research", dispatch.task_id),
            dispatch_payload(dispatch),
            "",
            3,
        )
    )
    assert client.names() == ["claim", "record_artifact", "record_verdict"]
    assert len(runner.stage_calls) == 1
    assert len(runner.review_calls) == 1


def test_handle_event_rejects_malformed_dispatch(tmp_path: Path) -> None:
    """A malformed payload raises so the subscriber applies its retry policy."""
    supervisor, _, _ = make_supervisor(tmp_path)
    with pytest.raises(ValueError):
        supervisor.handle_event(
            NATSEvent(dispatch_subject("research", "task-1"), {"bad": "payload"}, "", 4)
        )


@pytest.mark.parametrize(
    "code",
    [
        "claim_leased",
        "stale_generation",
        "claim_inactive",
        "role_mismatch",
        "admission_not_dispatched",
        "label_projection_pending",
        "clarification_pending",
        "task_not_found",
    ],
)
def test_process_dispatch_skips_claim_rejections(tmp_path: Path, code: str) -> None:
    """Contended, stale, or ineligible claims are skipped without release."""
    supervisor, client, runner = make_supervisor(tmp_path)
    client.errors["claim"] = FactoryClientError(409, code)
    assert supervisor.process_dispatch(make_dispatch()) == "skipped"
    assert client.names() == ["claim"]
    assert runner.stage_calls == []


def test_process_dispatch_wraps_non_skip_claim_failure(tmp_path: Path) -> None:
    """Transport failures before a claim surface as bounded worker errors."""
    supervisor, client, _ = make_supervisor(tmp_path)
    client.errors["claim"] = FactoryClientError(503, "factory_unavailable")
    with pytest.raises(FactoryWorkerError, match="factory_unavailable"):
        supervisor.process_dispatch(make_dispatch())
    assert client.names() == ["claim"]


@pytest.mark.parametrize(
    "payload",
    [{}, {"claim": None}, {"claim": {}}, {"claim": {"leaseId": ""}}],
)
def test_process_dispatch_requires_claim_lease_identity(
    tmp_path: Path, payload: dict[str, object]
) -> None:
    """A claim response without a lease identifier fails closed."""
    supervisor, client, _ = make_supervisor(tmp_path)
    client.claim_payload = payload
    with pytest.raises(FactoryWorkerError):
        supervisor.process_dispatch(make_dispatch())


def test_research_stage_records_artifact_and_go_verdict(tmp_path: Path) -> None:
    """A stage and fresh independent review record the bound artifact and verdict."""
    supervisor, client, runner = make_supervisor(tmp_path)
    assert supervisor.process_dispatch(make_dispatch()) == "completed"

    _, claim_kwargs = client.call("claim")
    assert claim_kwargs == {
        "generation": 2,
        "role": "research",
        "agent_id": "worker-1-research",
        "worker_id": "worker-1",
        "session_id": "worker-1-stage-task-1-g2-a1-abcdef12",
        "lease_seconds": 300,
    }

    stage = runner.stage_calls[0]
    assert stage.role == "research"
    assert stage.agent_id == "worker-1-research"
    assert stage.author_id == "worker-1:worker-1-stage-task-1-g2-a1-abcdef12"
    assert stage.workspace == tmp_path / "task-1"

    _, artifact_kwargs = client.call("record_artifact")
    assert artifact_kwargs == {
        "generation": 2,
        "lease_id": "lease-1",
        "worker_id": "worker-1",
        "artifact_kind": "research-digest",
        "artifact": _DIGEST,
    }

    review = runner.review_calls[0]
    assert review.session_id == "worker-1-review-task-1-g2-a1-abcdef12"
    assert review.reviewer_id == "worker-1:worker-1-review-task-1-g2-a1-abcdef12"
    assert review.author_id == stage.author_id
    assert review.artifact == _DIGEST
    assert review.artifact_kind == "research-digest"

    verdict_digest = hashlib.sha256(f"task-1:2:research-go:{_DIGEST}".encode()).hexdigest()[:32]
    _, verdict_kwargs = client.call("record_verdict")
    assert verdict_kwargs == {
        "generation": 2,
        "lease_id": "lease-1",
        "worker_id": "worker-1",
        "verdict_id": f"verdict-{verdict_digest}",
        "kind": "research-go",
        "artifact": _DIGEST,
        "reviewer": review.reviewer_id,
        "author": review.author_id,
        "findings_ref": None,
        "findings": None,
    }
    assert "release" not in client.names()


def test_stage_clarification_pauses_with_derived_question_and_scope(tmp_path: Path) -> None:
    """A clarification request uses a stable question ID and scope revision."""
    supervisor, client, runner = make_supervisor(tmp_path)
    runner.stage = StageResult(
        clarification=ClarificationRequest(question="  Which service?  ", options=("a", "b"))
    )
    assert supervisor.process_dispatch(make_dispatch()) == "clarification"
    _, kwargs = client.call("ask_clarification")
    assert kwargs["generation"] == 2
    assert kwargs["lease_id"] == "lease-1"
    assert kwargs["worker_id"] == "worker-1"
    assert kwargs["question_id"] == "Q-task-1-g2-research"
    assert kwargs["question"] == "Which service?"
    assert kwargs["options"] == ("a", "b")
    payload = json.dumps(
        {
            "taskId": "task-1",
            "generation": 2,
            "role": "research",
            "artifact": _DIGEST,
            "questionId": "Q-task-1-g2-research",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    assert kwargs["scope_revision"] == hashlib.sha256(payload.encode("utf-8")).hexdigest()
    assert "record_artifact" not in client.names()


def test_review_clarification_uses_explicit_question_id(tmp_path: Path) -> None:
    """A review clarification preserves an explicit bounded question identifier."""
    supervisor, client, runner = make_supervisor(tmp_path, role="plan")
    dispatch = make_dispatch(
        role="plan",
        state="state:needs-plan",
        artifact=_DIGEST,
        artifacts={"plan": _DIGEST},
    )
    runner.stage = StageResult(artifact_kind="plan-digest", artifact=_DIGEST)
    runner.review = ReviewResult(
        clarification=ClarificationRequest(question="Which rollout?", question_id="Q-rollout")
    )
    assert supervisor.process_dispatch(dispatch) == "clarification"
    _, kwargs = client.call("ask_clarification")
    assert kwargs["question_id"] == "Q-rollout"
    assert "record_verdict" not in client.names()


@pytest.mark.parametrize(
    "request_value",
    [
        ClarificationRequest(question="   "),
        ClarificationRequest(question="q" * 4097),
        ClarificationRequest(question="Which?", options=("x" * 257,)),
        ClarificationRequest(question="Which?", options=tuple("a" * 17)),
        ClarificationRequest(question="Which?", question_id="bad id"),
    ],
)
def test_invalid_clarification_fails_and_releases(
    tmp_path: Path, request_value: ClarificationRequest
) -> None:
    """Out-of-bounds clarification requests fail without pausing the task."""
    supervisor, client, runner = make_supervisor(tmp_path)
    runner.stage = StageResult(clarification=request_value)
    with pytest.raises(FactoryWorkerError, match="invalid_clarification_request"):
        supervisor.process_dispatch(make_dispatch())
    assert client.names() == ["claim", "release"]
    _, release_kwargs = client.call("release")
    assert release_kwargs["reason"] == "invalid_clarification_request"


@pytest.mark.parametrize(
    ("role", "state", "artifact_kind", "artifact", "verdict"),
    [
        ("research", "state:needs-research", "research-digest", _DIGEST, "research-no-go"),
        ("plan", "state:needs-plan", "plan-digest", _DIGEST, "plan-no-go"),
        (
            "implementation",
            "state:plan-go",
            "pr-head",
            _HEAD,
            "implementation-no-go",
        ),
    ],
)
def test_own_scope_no_go_records_verdict_with_findings(
    tmp_path: Path,
    role: str,
    state: str,
    artifact_kind: str,
    artifact: str,
    verdict: str,
) -> None:
    """A no-go finding for the current stage records its verdict and findings."""
    supervisor, client, runner = make_supervisor(tmp_path, role=role)
    dispatch = make_dispatch(role=role, state=state, artifact=artifact)
    runner.stage = StageResult(artifact_kind=artifact_kind, artifact=artifact)
    runner.review = ReviewResult(
        verdict=verdict,
        findings_ref=_FINDINGS,
        findings={"summary": "needs work"},
    )
    assert supervisor.process_dispatch(dispatch) == "completed"
    _, kwargs = client.call("record_verdict")
    assert kwargs["kind"] == verdict
    assert kwargs["findings_ref"] == _FINDINGS
    assert kwargs["findings"] == {"summary": "needs work"}
    assert "submit_work_request" not in client.names()


def test_no_go_missing_findings_fails_and_releases(tmp_path: Path) -> None:
    """A no-go verdict without a findings reference fails closed."""
    supervisor, client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(verdict="research-no-go")
    with pytest.raises(FactoryWorkerError, match="missing_findings"):
        supervisor.process_dispatch(make_dispatch())
    assert "release" in client.names()
    assert "record_verdict" not in client.names()


def test_go_verdict_with_scope_and_invalid_findings_fail(tmp_path: Path) -> None:
    """Go verdicts carry no scope and findings must be bounded JSON."""
    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(verdict="research-go", scope="plan")
    with pytest.raises(FactoryWorkerError, match="invalid_review_scope"):
        supervisor.process_dispatch(make_dispatch())

    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(
        verdict="research-no-go", findings_ref=_FINDINGS, findings={"value": float("nan")}
    )
    with pytest.raises(FactoryWorkerError, match="invalid_findings"):
        supervisor.process_dispatch(make_dispatch())

    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(
        verdict="research-no-go", findings_ref=_FINDINGS, findings={"blob": "x" * 70_000}
    )
    with pytest.raises(FactoryWorkerError, match="invalid_findings"):
        supervisor.process_dispatch(make_dispatch())


def test_invalid_findings_reference_fails(tmp_path: Path) -> None:
    """Invalid findings references and invalid verdicts fail before recording."""
    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(verdict="research-no-go", findings_ref="bad ref")
    with pytest.raises(FactoryWorkerError, match="missing_findings"):
        supervisor.process_dispatch(make_dispatch())

    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(verdict="plan-go")
    with pytest.raises(FactoryWorkerError, match="invalid_review_verdict"):
        supervisor.process_dispatch(make_dispatch())

    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(verdict="research-go", findings_ref="bad ref")
    with pytest.raises(FactoryWorkerError, match="invalid_findings_ref"):
        supervisor.process_dispatch(make_dispatch())


@pytest.mark.parametrize(
    ("role", "state", "artifact_kind", "artifact", "verdict", "scope"),
    [
        ("plan", "state:needs-plan", "plan-digest", _DIGEST, "plan-no-go", "requirements"),
        (
            "implementation",
            "state:plan-go",
            "pr-head",
            _HEAD,
            "implementation-no-go",
            "plan",
        ),
    ],
)
def test_upstream_no_go_routes_work_request_instead_of_verdict(
    tmp_path: Path,
    role: str,
    state: str,
    artifact_kind: str,
    artifact: str,
    verdict: str,
    scope: str,
) -> None:
    """Upstream findings become a rework WorkRequest for Agamemnon admission."""
    supervisor, client, runner = make_supervisor(tmp_path, role=role)
    dispatch = make_dispatch(role=role, state=state, artifact=artifact)
    runner.stage = StageResult(artifact_kind=artifact_kind, artifact=artifact)
    runner.review = ReviewResult(
        verdict=verdict,
        findings_ref=_FINDINGS,
        findings={"summary": "upstream defect"},
        scope=scope,
    )
    assert supervisor.process_dispatch(dispatch) == "completed"
    assert "record_verdict" not in client.names()
    _, kwargs = client.call("submit_work_request")
    request = kwargs["request"]
    assert isinstance(request, dict)
    assert request["type"] == "rework"
    assert request["repository"] == "owner/name"
    assert request["issue"] == 42
    assert request["parentTask"] == "task-1"
    assert request["attemptGeneration"] == "2"
    review = runner.review_calls[0]
    assert request["requester"] == review.reviewer_id
    assert request["requesterRole"] == role
    assert request["requesterSession"] == review.session_id
    assert request["requesterWorker"] == "worker-1"
    assert request["leaseId"] == "lease-1"
    expected_role = {
        "requirements": "research",
        "plan": "plan",
        "implementation": "implementation",
    }[scope]
    expected_stage = {
        "requirements": "state:research-no-go",
        "plan": "state:plan-no-go",
        "implementation": "state:implementation-no-go",
    }[scope]
    assert request["requestedStage"] == expected_stage
    assert request["requestedRole"] == expected_role
    assert request["requestedBudget"] == 1
    assert request["artifact"] == artifact
    assert request["scope"] == scope
    assert request["findingsRef"] == _FINDINGS
    assert request["findings"] == {"summary": "upstream defect"}
    assert request["causationId"] == dispatch.outbox_id
    assert request["correlationId"] == dispatch.task_id
    digest = hashlib.sha256(f"{artifact}:{_FINDINGS}:{scope}".encode()).hexdigest()[:12]
    assert request["id"] == f"rework-task-1-g2-{scope}-{digest}"


def test_upstream_no_go_rejects_unknown_scope(tmp_path: Path) -> None:
    """A reviewer cannot route findings to an unknown owner role."""
    supervisor, _, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(
        verdict="research-no-go", findings_ref=_FINDINGS, scope="infrastructure"
    )
    with pytest.raises(FactoryWorkerError, match="invalid_review_scope"):
        supervisor.process_dispatch(make_dispatch())


def test_upstream_no_go_requires_findings_reference(tmp_path: Path) -> None:
    """An upstream rework request needs a durable findings reference."""
    supervisor, _, runner = make_supervisor(tmp_path, role="plan")
    runner.stage = StageResult(artifact_kind="plan-digest", artifact=_DIGEST)
    runner.review = ReviewResult(verdict="plan-no-go", scope="requirements")
    with pytest.raises(FactoryWorkerError, match="missing_findings"):
        supervisor.process_dispatch(make_dispatch(role="plan", state="state:needs-plan"))


def test_work_request_failure_releases_with_code(tmp_path: Path) -> None:
    """A rejected WorkRequest releases the lease with the Agamemnon code."""
    supervisor, client, runner = make_supervisor(tmp_path, role="plan")
    runner.stage = StageResult(artifact_kind="plan-digest", artifact=_DIGEST)
    runner.review = ReviewResult(verdict="plan-no-go", findings_ref=_FINDINGS, scope="requirements")
    client.errors["submit_work_request"] = FactoryClientError(409, "stale_generation")
    assert (
        supervisor.process_dispatch(make_dispatch(role="plan", state="state:needs-plan"))
        == "skipped"
    )
    assert "release" not in client.names()


def test_invalid_stage_artifact_fails_before_recording(tmp_path: Path) -> None:
    """Stage results must match the role artifact kind and bounded value."""
    supervisor, client, runner = make_supervisor(tmp_path)
    runner.stage = StageResult(artifact_kind="pr-head", artifact=_HEAD)
    with pytest.raises(FactoryWorkerError, match="invalid_stage_artifact"):
        supervisor.process_dispatch(make_dispatch())
    assert "record_artifact" not in client.names()
    assert "release" in client.names()

    supervisor, client, runner = make_supervisor(tmp_path)
    runner.stage = StageResult()
    with pytest.raises(FactoryWorkerError, match="missing_stage_artifact"):
        supervisor.process_dispatch(make_dispatch())


def test_ambiguous_or_missing_review_result_fails(tmp_path: Path) -> None:
    """A review may return either a clarification or a verdict, never both."""
    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult(
        verdict="research-go", clarification=ClarificationRequest(question="Which?")
    )
    with pytest.raises(FactoryWorkerError, match="ambiguous_review_result"):
        supervisor.process_dispatch(make_dispatch())

    supervisor, _client, runner = make_supervisor(tmp_path)
    runner.review = ReviewResult()
    with pytest.raises(FactoryWorkerError, match="missing_review_verdict"):
        supervisor.process_dispatch(make_dispatch())


def test_runner_exception_code_is_preserved_and_released(tmp_path: Path) -> None:
    """A bounded runner failure code becomes the worker error and release reason."""

    class RunnerFailureError(RuntimeError):
        code = "agent_failed"

    supervisor, client, runner = make_supervisor(tmp_path)

    def fail(_context: StageContext) -> StageResult:
        raise RunnerFailureError("boom")

    runner.stage = fail
    with pytest.raises(FactoryWorkerError, match="agent_failed"):
        supervisor.process_dispatch(make_dispatch())
    _, release_kwargs = client.call("release")
    assert release_kwargs["reason"] == "agent_failed"


def test_unbounded_runner_exception_uses_worker_exception(tmp_path: Path) -> None:
    """An exception without a bounded code is reported as worker_exception."""
    supervisor, client, runner = make_supervisor(tmp_path)

    def fail(_context: StageContext) -> StageResult:
        raise RuntimeError("boom")

    runner.stage = fail
    with pytest.raises(FactoryWorkerError, match="worker_exception"):
        supervisor.process_dispatch(make_dispatch())
    _, release_kwargs = client.call("release")
    assert release_kwargs["reason"] == "worker_exception"


def test_release_failure_is_best_effort(tmp_path: Path) -> None:
    """A failed release does not hide the original worker failure."""
    supervisor, client, runner = make_supervisor(tmp_path)
    client.errors["release"] = FactoryClientError(503, "factory_unavailable")
    runner.stage = StageResult()
    with pytest.raises(FactoryWorkerError, match="missing_stage_artifact"):
        supervisor.process_dispatch(make_dispatch())


def test_lease_lost_during_heartbeat_skips_without_recording(tmp_path: Path) -> None:
    """A lease rejected by heartbeat stops the attempt before artifact recording."""
    supervisor, client, runner = make_supervisor(tmp_path, heartbeat_interval=0.01, lease_seconds=1)
    client.errors["heartbeat"] = FactoryClientError(409, "claim_expired")

    def wait_for_heartbeat(_context: StageContext) -> StageResult:
        assert client.heartbeat_started.wait(timeout=2.0)
        return StageResult(artifact_kind="research-digest", artifact=_DIGEST)

    runner.stage = wait_for_heartbeat
    assert supervisor.process_dispatch(make_dispatch()) == "skipped"
    assert "record_artifact" not in client.names()
    assert "release" not in client.names()


def test_lease_lost_on_artifact_write_skips(tmp_path: Path) -> None:
    """A terminal lease error while recording an artifact returns skipped."""
    supervisor, client, _ = make_supervisor(tmp_path)
    client.errors["record_artifact"] = FactoryClientError(409, "claim_inactive")
    assert supervisor.process_dispatch(make_dispatch()) == "skipped"
    assert "release" not in client.names()


def test_non_terminal_artifact_failure_releases_and_raises(tmp_path: Path) -> None:
    """A transient Agamemnon failure releases the claim and surfaces the error."""
    supervisor, client, _ = make_supervisor(tmp_path)
    client.errors["record_artifact"] = FactoryClientError(503, "factory_unavailable")
    with pytest.raises(FactoryWorkerError, match="factory_unavailable"):
        supervisor.process_dispatch(make_dispatch())
    _, release_kwargs = client.call("release")
    assert release_kwargs["reason"] == "factory_unavailable"


def test_verdict_transport_failure_and_lease_loss(tmp_path: Path) -> None:
    """Verdict calls distinguish transient errors from lost leases."""
    supervisor, client, _ = make_supervisor(tmp_path)
    client.errors["record_verdict"] = FactoryClientError(503, "factory_unavailable")
    with pytest.raises(FactoryWorkerError, match="factory_unavailable"):
        supervisor.process_dispatch(make_dispatch())
    assert "release" in client.names()

    supervisor, client, _ = make_supervisor(tmp_path)
    client.errors["record_verdict"] = FactoryClientError(409, "stale_generation")
    assert supervisor.process_dispatch(make_dispatch()) == "skipped"
    assert "release" not in client.names()


def test_clarification_transport_failure_and_lease_loss(tmp_path: Path) -> None:
    """Clarification calls distinguish transient errors from lost leases."""
    supervisor, client, runner = make_supervisor(tmp_path)
    runner.stage = StageResult(clarification=ClarificationRequest(question="Which?"))
    client.errors["ask_clarification"] = FactoryClientError(503, "factory_unavailable")
    with pytest.raises(FactoryWorkerError, match="factory_unavailable"):
        supervisor.process_dispatch(make_dispatch())
    assert "release" in client.names()

    supervisor, client, runner = make_supervisor(tmp_path)
    runner.stage = StageResult(clarification=ClarificationRequest(question="Which?"))
    client.errors["ask_clarification"] = FactoryClientError(409, "claim_inactive")
    assert supervisor.process_dispatch(make_dispatch()) == "skipped"
    assert "release" not in client.names()


def test_drive_green_records_verified_merge_receipt(tmp_path: Path) -> None:
    """Drive-green posts the verified merge receipt with lease identity."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    dispatch = make_dispatch(
        role="drive-green",
        state="state:implementation-go",
        artifact=_HEAD,
        artifacts={"implementation": _HEAD},
        approvals={"research": True, "plan": True, "implementation": True},
    )
    assert supervisor.process_dispatch(dispatch) == "completed"
    assert runner.stage_calls == []
    assert runner.review_calls == []
    context = runner.drive_calls[0]
    assert context.artifact == _HEAD
    assert context.reviewer_id == "worker-1:worker-1-stage-task-1-g2-a1-abcdef12"
    _, kwargs = client.call("record_merge_receipt")
    assert kwargs == {
        "generation": 2,
        "lease_id": "lease-1",
        "worker_id": "worker-1",
        "merged_sha": _HEAD,
        "pr_head": _HEAD,
        "pr_number": 7,
        "changed_paths": ("src/app.py",),
        "model_escalated": False,
        "human_approved": False,
    }
    assert "record_artifact" not in client.names()


def test_drive_green_findings_record_verdict_with_implementation_author(tmp_path: Path) -> None:
    """Drive-green findings bind the verdict to the implementation author."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    client.claim_payload = {
        "claim": {"leaseId": "lease-1"},
        "verdicts": [
            {"kind": "implementation-go", "author": "impl-author"},
            {"kind": "implementation-no-go", "author": "other"},
        ],
    }
    dispatch = make_dispatch(
        role="drive-green",
        state="state:implementation-go",
        artifact=_HEAD,
        artifacts={"implementation": _HEAD},
    )
    runner.drive = DriveGreenResult(
        findings_ref=_FINDINGS, findings={"checks": "failing"}, scope="implementation"
    )
    assert supervisor.process_dispatch(dispatch) == "completed"
    _, kwargs = client.call("record_verdict")
    assert kwargs["kind"] == "implementation-no-go"
    assert kwargs["author"] == "impl-author"
    assert kwargs["findings_ref"] == _FINDINGS
    assert "record_merge_receipt" not in client.names()
    assert "submit_work_request" not in client.names()


def test_drive_green_upstream_findings_route_rework(tmp_path: Path) -> None:
    """Drive-green findings with a plan scope route rework to planning."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    dispatch = make_dispatch(
        role="drive-green",
        state="state:implementation-go",
        artifact=_HEAD,
        artifacts={"implementation": _HEAD},
    )
    runner.drive = DriveGreenResult(findings_ref=_FINDINGS, scope="plan")
    assert supervisor.process_dispatch(dispatch) == "completed"
    _, kwargs = client.call("submit_work_request")
    request = kwargs["request"]
    assert isinstance(request, dict)
    assert request["scope"] == "plan"
    assert request["findingsRef"] == _FINDINGS
    assert request["leaseId"] == "lease-1"
    assert "record_verdict" not in client.names()


def test_drive_green_clarification_pauses_task(tmp_path: Path) -> None:
    """A high-risk merge pauses the drive-green task on its question."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    runner.drive = DriveGreenResult(
        clarification=ClarificationRequest(
            question="Merge manually?",
            question_id="Q-merge-task-1-g2",
        )
    )
    assert (
        supervisor.process_dispatch(make_dispatch(role="drive-green", artifact=_HEAD))
        == "clarification"
    )
    _, kwargs = client.call("ask_clarification")
    assert kwargs["question_id"] == "Q-merge-task-1-g2"


@pytest.mark.parametrize(
    "result",
    [
        DriveGreenResult(),
        DriveGreenResult(merged_sha=_HEAD, findings_ref=_FINDINGS),
    ],
)
def test_drive_green_requires_one_terminal_outcome(
    tmp_path: Path, result: DriveGreenResult
) -> None:
    """Drive-green must report exactly one merge receipt or findings reference."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    runner.drive = result
    with pytest.raises(FactoryWorkerError, match="invalid_drive_green_result"):
        supervisor.process_dispatch(make_dispatch(role="drive-green", artifact=_HEAD))
    assert "release" in client.names()


def test_drive_green_rejects_invalid_merge_sha(tmp_path: Path) -> None:
    """An invalid merged SHA is rejected before the receipt call."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    runner.drive = DriveGreenResult(merged_sha="not-a-sha", pr_number=7)
    with pytest.raises(FactoryWorkerError, match="invalid_merge_receipt"):
        supervisor.process_dispatch(make_dispatch(role="drive-green", artifact=_HEAD))
    assert "record_merge_receipt" not in client.names()


@pytest.mark.parametrize("pr_number", [None, 0, True])
def test_drive_green_rejects_missing_pr_number(tmp_path: Path, pr_number: object) -> None:
    """A merge receipt must identify the pull request for Agamemnon readback."""
    supervisor, client, runner = make_supervisor(tmp_path, role="drive-green")
    runner.drive = DriveGreenResult(merged_sha=_HEAD, pr_number=pr_number)  # type: ignore[arg-type]
    with pytest.raises(FactoryWorkerError, match="invalid_merge_receipt"):
        supervisor.process_dispatch(make_dispatch(role="drive-green", artifact=_HEAD))
    assert "record_merge_receipt" not in client.names()


def test_drive_green_receipt_lease_and_transport_errors(tmp_path: Path) -> None:
    """Receipt calls handle lost leases and transient failures distinctly."""
    supervisor, client, _ = make_supervisor(tmp_path, role="drive-green")
    client.errors["record_merge_receipt"] = FactoryClientError(409, "claim_owner_mismatch")
    assert (
        supervisor.process_dispatch(make_dispatch(role="drive-green", artifact=_HEAD)) == "skipped"
    )
    assert "release" not in client.names()

    supervisor, client, _ = make_supervisor(tmp_path, role="drive-green")
    client.errors["record_merge_receipt"] = FactoryClientError(503, "factory_unavailable")
    with pytest.raises(FactoryWorkerError, match="factory_unavailable"):
        supervisor.process_dispatch(make_dispatch(role="drive-green", artifact=_HEAD))
    assert "release" in client.names()


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"role": "review"}, "invalid factory role"),
        ({"worker_id": "../worker"}, "invalid factory worker identity"),
        ({"lease_seconds": 0}, "invalid factory lease seconds"),
        ({"heartbeat_interval": 0.0}, "invalid factory heartbeat interval"),
    ],
)
def test_supervisor_rejects_invalid_configuration(
    tmp_path: Path, kwargs: dict[str, object], message: str
) -> None:
    """Invalid role, identity, lease, or heartbeat settings fail at construction."""
    with pytest.raises(ValueError, match=message):
        make_supervisor(tmp_path, **kwargs)  # type: ignore[arg-type]


def test_implementation_author_defaults_without_go_verdict(tmp_path: Path) -> None:
    """Without a recorded implementation-go verdict the author falls back to implementation."""
    supervisor, _, _ = make_supervisor(tmp_path)
    assert supervisor._implementation_author({}) == "implementation"
    assert supervisor._implementation_author({"verdicts": "bad"}) == "implementation"
    assert (
        supervisor._implementation_author(
            {"verdicts": [{"kind": "implementation-go", "author": ""}]}
        )
        == "implementation"
    )


def test_implementation_stage_records_artifact_with_pr_number(tmp_path: Path) -> None:
    """Implementation artifact recording binds the PR number alongside the head."""
    supervisor, client, runner = make_supervisor(tmp_path, role="implementation")
    dispatch = make_dispatch(
        role="implementation",
        state="state:plan-go",
        artifact=_HEAD,
        artifacts={"implementation": _HEAD},
    )
    runner.stage = StageResult(artifact_kind="pr-head", artifact=_HEAD, pr_number=7)
    runner.review = ReviewResult(verdict="implementation-go")
    assert supervisor.process_dispatch(dispatch) == "completed"
    _, artifact_kwargs = client.call("record_artifact")
    assert artifact_kwargs == {
        "generation": 2,
        "lease_id": "lease-1",
        "worker_id": "worker-1",
        "artifact_kind": "pr-head",
        "artifact": _HEAD,
        "pr_number": 7,
    }
