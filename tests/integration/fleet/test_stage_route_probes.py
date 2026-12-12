"""Production-wiring integration probes for the control-side stage route.

These probes drive the real production classes — ``FleetStageController``,
``StageExecutor`` and ``FleetExecutor`` — with controlled transport, private-channel
and GitHub boundaries. They assert recorded facts about the wire (the command body,
the result reference, and the exact head) and never claim a live two-host route.
No live canary is run: no real provider, no real worker, no real GitHub.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.automation.pipeline.fleet_execution import (
    MODE_PLACEMENT,
    FleetAttempt,
    FleetExecutor,
)
from hephaestus.automation.pipeline.jobs import AgentJob
from hephaestus.automation.pipeline.stage_executor import (
    FleetStageController,
    StageExecutor,
    StagePlacement,
)
from hephaestus.fleet import stage_contract

pytestmark = pytest.mark.integration

_BASE = "a" * 40
_HEAD = "c" * 40
_ISSUE = 265
_REPOSITORY = "HomericIntelligence/Athena"
_PR = 101
_PR_URL = "https://github.com/HomericIntelligence/Athena/pull/101"
_PROMPT = b"BEGIN_ISSUE_BODY\nImplement the admitted issue.\nEND_ISSUE_BODY"
_PLAN_BODY = b"## Files to Modify\n\n- `tracked.txt`\n\nfinalized plan\n"
_FINDINGS = 'Looked at the change.\n\n```json\n{"verdict":"GO","summary":"ok","comments":[]}\n```'


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _placement(**overrides: Any) -> StagePlacement:
    values: dict[str, Any] = {
        "worker_id": "worker-1",
        "pool_id": "pool-1",
        "host": "laptop",
        "allocation_id": "allocation-1",
        "generation": 1,
        "workspace_key": "ws-1",
        "base_revision": _BASE,
    }
    values.update(overrides)
    return StagePlacement(**values)


def _attempt(**overrides: Any) -> FleetAttempt:
    values: dict[str, Any] = {
        "mode": MODE_PLACEMENT,
        "repository": _REPOSITORY,
        "issue": _ISSUE,
        "plan_sha256": _digest(_PLAN_BODY),
        "command_id": "command-1",
        "idempotency_key": "key-1",
        "branch": "265-auto-impl",
        "reservation_paths": ("tracked.txt",),
        "placement": _placement(),
    }
    values.update(overrides)
    return FleetAttempt(**values)


def _command(
    executor: StageExecutor,
    *,
    stage: str,
    command_id: str = "command-1",
    base_revision: str | None = None,
    branch: str | None = None,
    plan_sha256: str | None = None,
) -> dict[str, Any]:
    reference = hashlib.sha256(_PROMPT).hexdigest()[:32]
    return executor.build_command(
        command_id=command_id,
        idempotency_key="key-1",
        stage=stage,
        repository=_REPOSITORY,
        issue=_ISSUE,
        placement=_placement(),
        prompt_reference=reference,
        prompt_sha256=_digest(_PROMPT),
        plan_sha256=plan_sha256,
        branch=branch,
        budgets={"deadlineSeconds": 30, "testTimeoutSeconds": 30, "maxTurns": 1},
        base_revision=base_revision,
    )


def _result_document(
    command: dict[str, Any],
    *,
    reference: str | None = None,
    outcome: str = "completed",
    head: str = _BASE,
    branch: str | None = None,
    pull_request: bool = True,
    changed_paths: list[str] | None = None,
) -> dict[str, Any]:
    result = {
        "schema": stage_contract.RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": outcome,
        "stage": command["stage"],
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": head if outcome == "completed" else None,
        "branch": branch if outcome == "completed" else None,
        "pullRequest": (
            {"number": _PR, "url": _PR_URL} if outcome == "completed" and pull_request else None
        ),
        "changedPaths": changed_paths if changed_paths is not None else [],
        "tests": None,
        "reasonCode": None if outcome == "completed" else "provider_error",
        "message": None,
        "resultRef": reference if outcome == "completed" else None,
    }
    result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
    return result


class _Channel:
    """Async private channel with in-memory bodies."""

    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}
        self.prepares = 0
        self.writes: list[str] = []

    async def prepare(self) -> None:
        self.prepares += 1

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> None:
        self.writes.append(reference)
        self.bodies[reference] = body

    async def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        if reference not in self.bodies:
            raise KeyError(reference)
        return self.bodies[reference]


class _Client:
    """Fleet-management client: one recorded receipt per command ID."""

    def __init__(self) -> None:
        self.commands: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.scripts: dict[str, list[dict]] = {}
        self._workers: dict[str, dict] = {}
        self._sessions: dict[str, dict] = {}

    async def fleet_command(self, kind: str, resource_id: str, operation: str, body: dict) -> dict:
        self.commands.append(
            {"kind": kind, "identity": resource_id, "operation": operation, "body": dict(body)}
        )
        if operation == "start":
            # Legacy intake: create the session and return the legacy receipt.
            session_id = body["targetId"]
            self._sessions[session_id] = {
                "sessionId": session_id,
                "workerId": body["workerId"],
                "poolId": "pool-1",
                "hostId": "laptop",
                "host": "laptop",
                "allocationId": "allocation-1",
                "generation": body["generation"],
                "workspace": f"{body['payload']['workspace']}",
                "stage": body["payload"]["stage"],
                "released": False,
                "admissionReserved": True,
                "activity": "unknown",
                "outcome": None,
                "providerThreadId": None,
                "providerTurnId": None,
                "waitingReason": None,
                "issueRefs": body["payload"]["issueRefs"],
                "agentId": body["payload"]["agentId"],
                "taskId": body["payload"]["taskId"],
                "executionId": body["payload"]["executionId"],
            }
            return {
                "schema": "hi/fleet/v1",
                "eventId": f"worker-1:{body['generation']}:{body['commandId']}:completed",
                "targetKind": "sessions",
                "targetId": session_id,
                "workerId": body["workerId"],
                "commandId": body["commandId"],
                "generation": body["generation"],
                "status": "completed",
                "receipt": {
                    "sessionId": session_id,
                    "providerThreadId": None,
                },
            }
        command_id = body["command"]["commandId"]
        receipt = {"schema": "hi/fleet/job/v1", "commandId": command_id, "status": "pending"}
        self.receipts[command_id] = receipt
        return dict(receipt)

    async def fleet_get(self, kind: str, resource_id: str) -> dict | None:
        if kind == "commands":
            if resource_id not in self.receipts:
                return None
            script = self.scripts.pop(resource_id, None)
            if script:
                receipt = script.pop(0)
                self.receipts[resource_id] = receipt
                return dict(receipt)
            return dict(self.receipts[resource_id])
        if kind == "workers":
            return self._workers.get(resource_id)
        if kind == "sessions":
            record = self._sessions.get(resource_id)
            return dict(record) if record is not None else None
        raise AssertionError(f"unexpected fleet_get: {kind}/{resource_id}")

    def seed_worker(self, worker_id: str, record: dict | None) -> None:
        if record is not None:
            self._workers[worker_id] = record


class _Reader:
    """Narrow GitHub reader for publication verification."""

    def __init__(
        self,
        *,
        head: str = _BASE,
        base: str = _BASE,
        body: str | None = None,
        head_ref_name: str = "265-auto-impl",
    ) -> None:
        self.head = head
        self.base = base
        self.body = body if body is not None else f"Summary\n\nCloses #{_ISSUE}\n"
        self.head_ref_name = head_ref_name

    def branch_head(self, repository: str, branch: str) -> str | None:
        return self.head

    def pull_request(self, repository: str, number: int) -> Mapping[str, Any] | None:
        return {
            "state": "open",
            "base": self.base,
            "body": self.body,
            "number": number,
            "url": _PR_URL,
            "headRefName": self.head_ref_name,
            "headRefOid": self.head,
        }

    def is_ancestor(self, repository: str, ancestor: str, descendant: str) -> bool:
        return ancestor in (descendant, _BASE)

    def changed_paths(self, repository: str, number: int) -> Sequence[str]:
        return ("tracked.txt",)


def _worker_record() -> dict:
    return {
        "schema": "hi/fleet/v1",
        "kind": "workers",
        "id": "worker-1",
        "workerId": "worker-1",
        "poolId": "pool-1",
        "host": "laptop",
        "allocationId": "allocation-1",
        "generation": 1,
        "status": "created",
    }


def _stage_executor(client: _Client, channel: _Channel) -> StageExecutor:
    return StageExecutor(
        controller=FleetStageController(client),
        channel=channel,
        loop=asyncio.get_running_loop(),
        poll_interval_s=0.0,
    )


def _job(attempt: FleetAttempt, *, body: str = "finalized plan") -> AgentJob:
    return AgentJob(
        repo="Athena",
        issue=_ISSUE,
        agent="codex",
        model="",
        prompt_builder=lambda **kwargs: f"BEGIN_issue_body\n{kwargs['issue_body']}\nEND_issue_body",
        cwd=Path("/tmp/unused-worktree"),
        workspace=None,
        timeout_s=30,
        allowed_tools="Read,Write,Edit,Glob,Grep,Bash",
        execution_request=ExecutionRequest(
            AgentRole.IMPLEMENTER, AgentOperation.IMPLEMENT, SessionLifecycle.START_NEW
        ),
        prompt_kwargs={"issue_body": body},
        descr="implement",
        fleet_attempt=attempt,
    )


def _plan_reader(plan_text: str = _PLAN_BODY.decode()) -> Any:
    from hephaestus.automation.current_plan import CurrentPlanRead
    from hephaestus.automation.review_journal import PlanDiscoveryResult

    return lambda: CurrentPlanRead(PlanDiscoveryResult.found(plan_text), True)


def _run(async_fn: Any) -> Any:
    return asyncio.run(async_fn())


def _seed_completion(client: _Client, command_id: str, result_doc: dict) -> None:
    """Seed the worker-owned receipt so the wait sees a completed result."""
    client.scripts[command_id] = [result_doc]


def test_planning_probe_dispatches_through_production_wiring() -> None:
    """A planning command travels the real controller and binds its reference."""

    async def exercise():
        channel = _Channel()
        client = _Client()
        client.seed_worker("worker-1", _worker_record())
        executor = _stage_executor(client, channel)
        plan_body = _PLAN_BODY
        plan_digest = hashlib.sha256(plan_body).hexdigest()

        # Build the command with the sealed plan hash the control owns.
        command = executor.build_command(
            command_id="command-1",
            idempotency_key="key-1",
            stage="planning",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference=hashlib.sha256(_PROMPT).hexdigest()[:32],
            prompt_sha256=_digest(_PROMPT),
            plan_sha256=plan_digest,
            branch=None,
            budgets={"deadlineSeconds": 30, "testTimeoutSeconds": 30, "maxTurns": 1},
        )

        # The worker-owned reply carries the evidence body by reference.
        result = _result_document(command, reference=hashlib.sha256(plan_body).hexdigest()[:32])
        channel.bodies[hashlib.sha256(plan_body).hexdigest()[:32]] = plan_body
        _seed_completion(client, "command-1", result)

        outcome = await asyncio.to_thread(
            executor.execute, command, deadline_s=time.monotonic() + 30, shutdown=threading.Event()
        )
        return outcome, client

    outcome, client = _run(exercise)

    assert outcome.stage == "planning"
    assert outcome.outcome == "completed"
    assert outcome.body == _PLAN_BODY
    # The command body carried only the canonical command and no payload.
    (call,) = [c for c in client.commands if c["operation"] == "run-stage"]
    assert call["operation"] == "run-stage"
    assert call["body"]["command"]["stage"] == "planning"
    assert call["body"]["command"]["planSha256"] == _digest(_PLAN_BODY)
    assert "payload" not in call["body"]


def test_implementation_probe_carries_tests_command_and_verifies_publication() -> None:
    """The implementation intake carries the configured tests command."""

    async def exercise():
        channel = _Channel()
        client = _Client()
        client.seed_worker("worker-1", _worker_record())
        reader = _Reader()
        attempt = _attempt()
        executor = FleetExecutor(
            attempt,
            client=client,
            loop=asyncio.get_running_loop(),
            channel=channel,
            github_reader=reader,
            plan_reader=_plan_reader(),
            poll_interval_s=0.0,
            tests_command="pytest tests/unit/automation/pipeline",
        )
        job = _job(attempt, body=_PLAN_BODY.decode())

        # The worker-owned completion carries the publication facts the
        # control verifies against GitHub.
        mirror = {
            "commandId": attempt.command_id,
            "generation": attempt.placement.generation,
            "workspaceKey": attempt.placement.workspace_key,
            "baseRevision": attempt.placement.base_revision,
            "stage": attempt.stage,
        }
        result = _result_document(
            mirror,
            head=_BASE,
            branch="265-auto-impl",
            changed_paths=["tracked.txt"],
        )
        _seed_completion(client, "command-1", result)

        # Drive the production path: prompt -> command -> dispatch -> verify.
        def drive():
            return executor.execute(
                job,
                job.cwd,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
            )

        return await asyncio.to_thread(drive), client, channel

    outcome, client, _unused_channel = _run(exercise)

    assert outcome.ok is True
    run_stage = [c for c in client.commands if c["operation"] == "run-stage"]
    (call,) = run_stage
    body = call["body"]
    assert body["operation"] == "run-stage"
    assert body["testsCommand"] == "pytest tests/unit/automation/pipeline"
    assert body["command"]["stage"] == "implementation"
    assert body["command"]["baseRevision"] == _BASE
    assert body["command"]["branch"] == "265-auto-impl"
    assert body["command"]["repository"] == _REPOSITORY
    assert body["command"]["issue"] == _ISSUE
    assert body["command"]["branch"] == "265-auto-impl"
    assert body["pullRequest"] is None
    assert body["command"]["planSha256"] == _digest(_PLAN_BODY)
    assert body["targetId"] == "stage-command-1"
    assert body["testsCommand"] == "pytest tests/unit/automation/pipeline"
    assert body["reservationPaths"] == ["tracked.txt"]
    assert body["intentDigest"] == stage_contract.envelope_digest(
        body["command"],
        tests_command=body["testsCommand"],
        target_id=body["targetId"],
        reservation_paths=body["reservationPaths"],
        pull_request=None,
    )


def test_pr_review_probe_names_reviewed_head_as_base_revision() -> None:
    """A pr_review command names the exact reviewed head, not the admitted base."""

    async def exercise():
        channel = _Channel()
        client = _Client()
        client.seed_worker("worker-1", _worker_record())
        executor = _stage_executor(client, channel)
        command = _command(
            executor,
            stage="pr_review",
            command_id="pr-review-101-c0",
            base_revision=_HEAD,  # the exact reviewed PR head
            branch="265-auto-impl",
        )
        assert command["baseRevision"] == _HEAD
        assert command["baseRevision"] != _BASE

        findings_body = _FINDINGS.encode("utf-8")
        reference = hashlib.sha256(findings_body).hexdigest()[:32]
        channel.bodies[reference] = findings_body
        result = _result_document(
            command,
            reference=reference,
            head=_HEAD,
            pull_request=False,
        )
        result["branch"] = "265-auto-impl"
        result["pullRequest"] = {"number": _PR, "url": _PR_URL}
        result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
        _seed_completion(client, "pr-review-101-c0", result)

        outcome = await asyncio.to_thread(
            executor.execute,
            command,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
            expected_head=_HEAD,
        )
        return outcome, client

    outcome, client = _run(exercise)

    assert outcome.stage == "pr_review"
    assert outcome.outcome == "completed"
    assert outcome.result["baseRevision"] == _HEAD
    assert outcome.result["headRevision"] == _HEAD
    (call,) = [c for c in client.commands if c["operation"] == "run-stage"]
    body = call["body"]
    assert body["command"]["baseRevision"] == _HEAD
    assert body["command"]["baseRevision"] != _BASE


def test_contained_admission_probe_carries_target_id() -> None:
    """The admitted session identity reaches the worker dispatch."""

    async def exercise():
        channel = _Channel()
        client = _Client()
        client.seed_worker("worker-1", _worker_record())
        reader = _Reader()
        attempt = _attempt()
        executor = FleetExecutor(
            attempt,
            client=client,
            loop=asyncio.get_running_loop(),
            channel=channel,
            github_reader=reader,
            plan_reader=_plan_reader(),
            poll_interval_s=0.0,
            target_id="session-1",
        )
        job = _job(attempt, body=_PLAN_BODY.decode())
        mirror = {
            "commandId": attempt.command_id,
            "generation": attempt.placement.generation,
            "workspaceKey": attempt.placement.workspace_key,
            "baseRevision": attempt.placement.base_revision,
            "stage": attempt.stage,
        }
        result = _result_document(
            mirror,
            head=_BASE,
            branch="265-auto-impl",
            changed_paths=["tracked.txt"],
        )
        _seed_completion(client, "command-1", result)
        # The caller establishes the real admitted session first — the supplied
        # id is verified against the legacy session registry, never trusted.
        client._sessions["session-1"] = {
            "sessionId": "session-1",
            "workerId": "worker-1",
            "poolId": "pool-1",
            "hostId": "laptop",
            "host": "laptop",
            "allocationId": "allocation-1",
            "generation": 1,
            "workspace": "ws-1",
            "stage": "implementation",
            "released": False,
            "admissionReserved": True,
        }

        def drive():
            return executor.execute(
                job,
                job.cwd,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
            )

        return await asyncio.to_thread(drive), client

    outcome, client = _run(exercise)

    assert outcome.ok is True
    (call,) = [c for c in client.commands if c["operation"] == "run-stage"]
    assert call["body"]["targetId"] == "session-1"
    # The planning/review route leaves targetId unset when the caller passes none.


def test_restart_probe_reattaches_without_resending() -> None:
    """A restarted command reattaches; the immutable ID is never resent."""

    async def exercise():
        channel = _Channel()
        client = _Client()
        client.seed_worker("worker-1", _worker_record())
        executor = _stage_executor(client, channel)
        command = _command(executor, stage="planning")
        # Pre-recorded pending receipt: the command was already admitted.
        client.receipts["command-1"] = {
            "schema": "hi/fleet/job/v1",
            "commandId": "command-1",
            "status": "pending",
        }
        findings_ref = hashlib.sha256(_PLAN_BODY).hexdigest()[:32]
        channel.bodies[findings_ref] = _PLAN_BODY
        result = _result_document(command, reference=findings_ref)
        _seed_completion(client, "command-1", result)
        outcome = await asyncio.to_thread(
            executor.execute, command, deadline_s=time.monotonic() + 30, shutdown=threading.Event()
        )
        return outcome, client

    outcome, client = _run(exercise)

    assert outcome.outcome == "completed"
    # The command was never re-submitted.
    assert client.commands == []


def test_contained_admission_probe_binds_session_workspace_and_lease(tmp_path, monkeypatch) -> None:
    """The contained worker accepts a real admitted session and rejects foreign ids."""
    from hephaestus.fleet.pipeline_stage_runner import StageRefusalError
    from tests.unit.fleet.test_stage_runner_pipeline import (
        FakeGitOps,
        FakePR,
        make_runner,
        make_worker,
    )

    worker = make_worker(tmp_path)

    class _StubRegistry:
        def parameters(self, session, operation):
            return {
                "environments": [
                    {
                        "environmentId": "ws-contained-g1",
                        "cwd": "/workspace",
                        "runtimeWorkspaceRoots": ["/workspace"],
                    }
                ]
            }

        def lease_for(self, session):
            return self

    worker.environment_registry = _StubRegistry()  # type: ignore[assignment]
    worker.containment_supervisor = object()  # type: ignore[assignment]
    workspace = worker.workspace_root / "ws-contained"
    workspace.mkdir(parents=True)

    leaked = hashlib.sha256(_PROMPT).hexdigest()
    command = {
        "schema": stage_contract.STAGE_SCHEMA,
        "commandId": "command-0001",
        "idempotencyKey": "intent-1",
        "generation": 1,
        "repository": "owner/name",
        "issue": 3853,
        "stage": "implementation",
        "planSha256": None,
        "baseRevision": "a" * 40,
        "branch": "3853-branch",
        "workspaceKey": "ws-contained",
        "promptRef": "b" * 32,
        "promptSha256": leaked,
        "budgets": {"deadlineSeconds": 300, "testTimeoutSeconds": 120, "maxTurns": 4},
        "assignment": {
            "workerId": "worker-a",
            "poolId": "local",
            "host": "laptop",
            "allocationId": None,
            "generation": 1,
        },
    }

    def admitted_session(session_id: str, workspace_path: str) -> dict:
        return {
            "workerId": "worker-a",
            "poolId": "local",
            "hostId": "laptop",
            "allocationId": None,
            "generation": 1,
            "sessionId": session_id,
            "workspace": workspace_path,
            "agentId": "agent-1",
            "taskId": "task-3853",
            "executionId": "execution-1",
            "stage": "implementation",
            "issueRefs": ["owner/name#3853"],
            "providerThreadId": None,
            "providerTurnId": None,
            "activity": "unknown",
            "waitingReason": None,
            "released": False,
            "admissionReserved": True,
            "outcome": None,
        }

    lease = {"leaseId": "1" * 32, "bindingDigest": "a" * 64}

    monkeypatch.setattr(worker, "_job_lease", lambda _session: lease)
    worker.journal.append("session", admitted_session("stage-admitted", str(workspace)))

    # The stage command names the same workspace the session admitted.
    command["workspaceKey"] = "ws-contained"
    runner = make_runner(worker, FakeGitOps(), FakePR())
    result = runner.run(command, _PROMPT, target_id="stage-admitted")

    workspace_path = worker.workspace_root / "ws-contained"
    assert workspace_path == workspace
    assert result["outcome"] in {"completed", "failed", "blocked"}  # boundary outcome, not refusal
    session = worker.journal.sessions["stage-admitted"]
    assert session["sessionId"] == "stage-admitted"
    assert session["lease"] == lease

    # A foreign session id is never accepted.
    with pytest.raises(StageRefusalError, match="stage_session_not_admitted"):
        runner.run(command, _PROMPT, target_id="stage-foreign")


def test_contained_admission_probe_rejects_foreign_workspace(tmp_path, monkeypatch) -> None:
    """An admitted session bound to a different workspace is refused."""
    from hephaestus.fleet.pipeline_stage_runner import StageRefusalError
    from tests.unit.fleet.test_stage_runner_pipeline import (
        FakeGitOps,
        FakePR,
        make_runner,
        make_worker,
    )

    worker = make_worker(tmp_path)
    worker.environment_registry = object()  # type: ignore[assignment]
    worker.containment_supervisor = object()  # type: ignore[assignment]
    foreign = worker.workspace_root / "ws-foreign"
    foreign.mkdir(parents=True)
    admitted = {
        "workerId": "worker-a",
        "poolId": "local",
        "hostId": "laptop",
        "allocationId": None,
        "generation": 1,
        "sessionId": "stage-foreign",
        "workspace": str(foreign),
        "agentId": "agent-1",
        "taskId": "task-3853",
        "executionId": "execution-1",
        "stage": "implementation",
        "issueRefs": ["owner/name#3853"],
        "providerThreadId": None,
        "providerTurnId": None,
        "activity": "unknown",
        "waitingReason": None,
        "released": False,
        "admissionReserved": True,
        "outcome": None,
    }
    worker.journal.append("session", admitted)
    command = {
        "schema": stage_contract.STAGE_SCHEMA,
        "commandId": "command-0001",
        "idempotencyKey": "intent-1",
        "generation": 1,
        "repository": "owner/name",
        "issue": 3853,
        "stage": "implementation",
        "planSha256": None,
        "baseRevision": "a" * 40,
        "branch": "3853-branch",
        "workspaceKey": "ws-contained",
        "promptRef": "b" * 32,
        "promptSha256": hashlib.sha256(_PROMPT).hexdigest(),
        "budgets": {"deadlineSeconds": 300, "testTimeoutSeconds": 120, "maxTurns": 4},
        "assignment": {
            "workerId": "worker-a",
            "poolId": "local",
            "host": "laptop",
            "allocationId": None,
            "generation": 1,
        },
    }

    runner = make_runner(worker, FakeGitOps(), FakePR())
    with pytest.raises(StageRefusalError, match="stage_session_workspace_mismatch"):
        runner.run(command, _PROMPT, target_id="stage-foreign")


def test_result_ref_resolution_uses_the_production_channel(tmp_path, monkeypatch) -> None:
    """The fresh executor resolves references through the production channel."""
    channel = _Channel()
    client = _Client()
    client.seed_worker("worker-1", _worker_record())

    async def exercise():
        attempt = _attempt()
        executor = FleetExecutor(
            attempt,
            client=client,
            loop=asyncio.get_running_loop(),
            channel=channel,
            github_reader=_Reader(),
            plan_reader=_plan_reader(),
            poll_interval_s=0.0,
        )
        fresh = executor.fresh_stage_executor()
        # The same production channel drives the planning/review route.
        assert fresh.channel is channel
        # The canonical command and the shared identity travel unchanged.
        command = _command(fresh, stage="planning")
        assert command["workspaceKey"] == attempt.placement.workspace_key
        assert command["generation"] == attempt.placement.generation
        assert command["assignment"]["workerId"] == attempt.placement.worker_id

    asyncio.run(exercise())
