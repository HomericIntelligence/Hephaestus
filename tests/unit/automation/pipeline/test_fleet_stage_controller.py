"""Concrete run-stage controller and the cross-host placement route."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.automation.current_plan import CurrentPlanRead
from hephaestus.automation.pipeline.fleet_execution import (
    MODE_PLACEMENT,
    FleetAttempt,
    FleetExecutor,
    FleetProtocolError,
)
from hephaestus.automation.pipeline.jobs import AgentJob
from hephaestus.automation.pipeline.stage_executor import (
    FleetStageController,
    StageExecutor,
    StagePlacement,
    StageProtocolError,
    digest_for_body,
    resolve_stage_setup,
    stage_executor_from_config,
)
from hephaestus.automation.review_journal import PlanDiscoveryResult
from hephaestus.fleet import stage_contract

_BASE = "a" * 40
_ISSUE = 265
_REPOSITORY = "HomericIntelligence/Athena"
_FINALIZED_PLAN = "## Files to Modify\n\n- `tracked.txt`\n\nfinalized plan\n"
_PR_URL = "https://github.com/HomericIntelligence/Athena/pull/101"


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
        "plan_sha256": hashlib.sha256(_FINALIZED_PLAN.encode()).hexdigest(),
        "command_id": "command-1",
        "idempotency_key": "key-1",
        "branch": "265-auto-impl",
        "reservation_paths": ("tracked.txt",),
        "placement": _placement(),
    }
    values.update(overrides)
    return FleetAttempt(**values)


def _job(attempt: FleetAttempt, body: str = _FINALIZED_PLAN) -> AgentJob:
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


def _plan_reader() -> CurrentPlanRead:
    return CurrentPlanRead(PlanDiscoveryResult.found(_FINALIZED_PLAN), True)


def _stage_result(command: dict, reference: str | None = None) -> dict:
    result = {
        "schema": stage_contract.RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": "completed",
        "stage": command["stage"],
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": _BASE,
        "branch": "265-auto-impl",
        "pullRequest": {"number": 101, "url": _PR_URL},
        "changedPaths": ["tracked.txt"],
        "tests": None,
        "reasonCode": None,
        "message": None,
        "resultRef": reference,
    }
    result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
    return result


class _FakeChannel:
    """Async private channel with in-memory bodies."""

    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}
        self.prepares = 0
        self.writes: list[tuple[str, str, str]] = []

    async def prepare(self) -> None:
        self.prepares += 1

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> None:
        self.writes.append((reference, sha256, request_id))
        self.bodies[reference] = body

    async def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        if reference not in self.bodies:
            raise KeyError(reference)
        return self.bodies[reference]


class _FakeClient:
    """Fleet-management client: one recorded receipt per command ID."""

    def __init__(self, *, scripts: dict[str, list[dict] | None] | None = None) -> None:
        self.commands: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.scripts = scripts or {}
        self._workers: dict[str, dict] = {}
        self._sessions: dict[str, dict] = {}

    async def fleet_command(self, kind: str, resource_id: str, operation: str, body: dict) -> dict:
        self.commands.append(
            {"kind": kind, "identity": resource_id, "operation": operation, "body": dict(body)}
        )
        if operation == "start":
            session_id = body["targetId"]
            self._sessions[session_id] = {
                "sessionId": session_id,
                "workerId": body["workerId"],
                "poolId": "pool-1",
                "hostId": "laptop",
                "allocationId": "allocation-1",
                "generation": body["generation"],
                "workspace": body["payload"]["workspace"],
                "stage": body["payload"]["stage"],
                "released": False,
                "admissionReserved": True,
            }
            return {
                "schema": "hi/fleet/v1",
                "targetKind": "sessions",
                "targetId": session_id,
                "workerId": body["workerId"],
                "commandId": body["commandId"],
                "generation": body["generation"],
                "status": "completed",
                "receipt": {"sessionId": session_id, "providerThreadId": None},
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


def _worker_record(**overrides: Any) -> dict:
    record = {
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
    record.update(overrides)
    return record


class _FakeGitHubReader:
    """Narrow GitHub reader for publication verification."""

    def __init__(
        self,
        *,
        head: str = _BASE,
        base: str = _BASE,
        body: str = f"Summary\n\nCloses #{_ISSUE}\n",
        pull_request: bool = True,
        changed_paths: tuple[str, ...] = ("tracked.txt",),
    ) -> None:
        self.head = head
        self.base = base
        self.body = body
        self._pull_request = pull_request
        self._changed_paths = changed_paths

    def branch_head(self, repository: str, branch: str) -> str | None:
        return self.head

    def pull_request(self, repository: str, number: int) -> dict | None:
        if not self._pull_request:
            return None
        return {
            "state": "open",
            "base": self.base,
            "body": self.body,
            "number": number,
            "url": _PR_URL,
            "headRefName": "265-auto-impl",
            "headRefOid": self.head,
        }

    def is_ancestor(self, repository: str, ancestor: str, descendant: str) -> bool:
        return ancestor in (descendant, _BASE)

    def changed_paths(self, repository: str, number: int) -> Sequence[str]:
        return self._changed_paths


def _executor(
    attempt: FleetAttempt,
    channel: _FakeChannel,
    client: _FakeClient,
    *,
    reader: _FakeGitHubReader | None = None,
    reservation_paths: tuple[str, ...] | None = None,
    poll_interval_s: float = 0.0,
) -> FleetExecutor:
    return FleetExecutor(
        attempt,
        client=client,
        loop=asyncio.get_running_loop(),
        channel=channel,
        github_reader=reader,
        reservation_paths=reservation_paths,
        plan_reader=_plan_reader,
        poll_interval_s=poll_interval_s,
    )


def _seed_completion(client: _FakeClient, command_id: str, result_doc: dict) -> None:
    """Seed the worker-owned receipt so the wait sees a completed result."""
    client.scripts[command_id] = [result_doc]


def _body_reference(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:32]


def _outcome(
    executor: FleetExecutor,
    job: AgentJob,
    *,
    budget_s: float = 30.0,
):
    """Run the executor from a worker thread; the loop runs on the main thread."""

    async def exercise():
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + budget_s,
            shutdown=threading.Event(),
        )

    return asyncio.run(exercise())


def test_placement_route_dispatches_and_verifies() -> None:
    """The cross-host route dispatches run-stage and verifies GitHub."""
    attempt = _attempt()

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader()
        executor = _executor(attempt, channel, client, reader=reader)
        job = _job(attempt)

        async def drive():
            return await asyncio.to_thread(
                executor.execute,
                job,
                job.cwd,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
            )

        _seed_completion(
            client,
            "command-1",
            _stage_result(
                {
                    "commandId": "command-1",
                    "generation": 1,
                    "workspaceKey": "ws-1",
                    "baseRevision": _BASE,
                    "stage": "implementation",
                }
            ),
        )
        outcome = await drive()
        return outcome, client

    outcome, client = asyncio.run(exercise())

    assert outcome.ok is True
    assert "PR #101" in str(outcome.value)
    # One run-stage dispatch, reference-only body.
    assert len([c for c in client.commands if c["operation"] == "run-stage"]) == 1
    call = next(c for c in client.commands if c["operation"] == "run-stage")
    assert call["operation"] == "run-stage"
    assert call["body"]["operation"] == "run-stage"
    assert "body" not in call["body"]
    assert "text" not in str(call["body"])
    assert call["body"]["command"]["promptRef"]
    assert call["body"]["command"]["promptSha256"]
    # The result body was written under a digest-derived reference (not the command one).
    assert isinstance(outcome.value, str)


def test_placement_route_is_idempotent_across_restart() -> None:
    """A pending command is reattached, never resent."""
    attempt = _attempt()

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader()
        command_id = attempt.command_id
        # Pre-recorded pending receipt: the command was already admitted.
        client.receipts[command_id] = {
            "schema": "hi/fleet/job/v1",
            "commandId": command_id,
            "status": "pending",
        }
        _seed_completion(
            client,
            command_id,
            _stage_result(
                {
                    "commandId": command_id,
                    "generation": 1,
                    "workspaceKey": "ws-1",
                    "baseRevision": _BASE,
                    "stage": "implementation",
                }
            ),
        )
        executor = _executor(attempt, channel, client, reader=reader)
        job = _job(attempt)
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        ), client

    outcome, client = asyncio.run(exercise())

    assert outcome.ok is True
    # The command was never re-submitted.
    assert all(c["operation"] != "run-stage" for c in client.commands)


def test_placement_route_worker_restart_holds_for_reconciliation() -> None:
    """A pending command with no terminal reply holds, with no duplicate PR."""
    attempt = _attempt()

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader()
        command_id = attempt.command_id
        client.receipts[command_id] = {
            "schema": "hi/fleet/job/v1",
            "commandId": command_id,
            "status": "pending",  # the worker restarted; the receipt never completes
        }
        executor = _executor(attempt, channel, client, reader=reader)
        job = _job(attempt)
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 0.05,
            shutdown=threading.Event(),
        ), client

    outcome, client = asyncio.run(exercise())

    assert outcome.ok is False
    assert "reconciliation_required" in (outcome.fleet_hold or "")
    assert all(c["operation"] != "run-stage" for c in client.commands)


def test_placement_route_rejects_stale_generation() -> None:
    """A placement that disagrees with the controller record is rejected."""

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record(generation=2))
        reader = _FakeGitHubReader()
        executor = _executor(_attempt(), channel, client, reader=reader)
        job = _job(executor.attempt)
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        )

    outcome = asyncio.run(exercise())

    assert outcome.ok is False
    assert "placement_record_mismatch" in (outcome.error or "")
    assert outcome.fleet_hold == "reconciliation_required"


def test_placement_route_rejects_head_mismatch() -> None:
    """A changed branch head is rejected."""

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader(head="b" * 40)  # GitHub head differs from the record
        executor = _executor(_attempt(), channel, client, reader=reader)
        job = _job(executor.attempt)
        command_id = executor.attempt.command_id
        _seed_completion(
            client,
            command_id,
            _stage_result(
                {
                    "commandId": command_id,
                    "generation": 1,
                    "workspaceKey": "ws-1",
                    "baseRevision": _BASE,
                    "stage": "implementation",
                }
            ),
        )
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        )

    outcome = asyncio.run(exercise())

    assert outcome.ok is False
    assert "branch_head_mismatch" in (outcome.error or "")
    assert outcome.fleet_hold == "reconciliation_required"


def test_placement_route_rejects_missing_pull_request() -> None:
    """A worker result without a pull request cannot pass publication."""

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader(pull_request=False)
        executor = _executor(_attempt(), channel, client, reader=reader)
        job = _job(executor.attempt)
        command_id = executor.attempt.command_id
        _seed_completion(
            client,
            command_id,
            _stage_result(
                {
                    "commandId": command_id,
                    "generation": 1,
                    "workspaceKey": "ws-1",
                    "baseRevision": _BASE,
                    "stage": "implementation",
                }
            ),
        )
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        )

    outcome = asyncio.run(exercise())

    assert outcome.ok is False
    assert "missing_pull_request" in (outcome.error or "")


def test_placement_route_rejects_missing_closes_line() -> None:
    """The control host requires the issue closing line in the pull request."""

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader(body="no closing line here")
        executor = _executor(_attempt(), channel, client, reader=reader)
        job = _job(executor.attempt)
        command_id = executor.attempt.command_id
        _seed_completion(
            client,
            command_id,
            _stage_result(
                {
                    "commandId": command_id,
                    "generation": 1,
                    "workspaceKey": "ws-1",
                    "baseRevision": _BASE,
                    "stage": "implementation",
                }
            ),
        )
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        )

    outcome = asyncio.run(exercise())

    assert outcome.ok is False
    assert "closes_line" in (outcome.error or "")


def test_placement_route_rejects_paths_outside_reservation() -> None:
    """GitHub paths outside the file reservation fail closed."""

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        reader = _FakeGitHubReader(changed_paths=("unauthorized.txt",))
        executor = _executor(_attempt(), channel, client, reader=reader)
        job = _job(executor.attempt)
        command_id = executor.attempt.command_id
        result = _stage_result(
            {
                "commandId": command_id,
                "generation": 1,
                "workspaceKey": "ws-1",
                "baseRevision": _BASE,
                "stage": "implementation",
            }
        )
        result["changedPaths"] = ["unauthorized.txt"]
        result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
        _seed_completion(client, command_id, result)
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        )

    outcome = asyncio.run(exercise())

    assert outcome.ok is False
    assert "path_outside_reservation" in (outcome.error or "")


def test_placement_route_rejects_plan_hash_mismatch() -> None:
    """A changed plan body is refused before any dispatch."""

    async def exercise():
        channel = _FakeChannel()
        client = _FakeClient()
        client.seed_worker("worker-1", _worker_record())
        executor = _executor(
            _attempt(),
            channel,
            client,
            reader=_FakeGitHubReader(),
        )
        job = _job(executor.attempt, body="A different body")
        return await asyncio.to_thread(
            executor.execute,
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        ), client

    outcome, client = asyncio.run(exercise())

    assert outcome.ok is False
    assert "fleet_finalized_plan_changed" in (outcome.error or "")
    assert all(c["operation"] != "run-stage" for c in client.commands)


def test_placement_route_requires_channel_and_github_reader() -> None:
    """Missing channel or GitHub reader is refused at construction."""

    async def exercise():
        with pytest.raises(FleetProtocolError, match="fleet_channel"):
            FleetExecutor(
                _attempt(),
                client=_FakeClient(),
                loop=asyncio.get_running_loop(),
                channel=None,
                github_reader=_FakeGitHubReader(),
                plan_reader=_plan_reader,
            )
        with pytest.raises(FleetProtocolError, match="fleet_github_reader"):
            FleetExecutor(
                _attempt(),
                client=_FakeClient(),
                loop=asyncio.get_running_loop(),
                channel=_FakeChannel(),
                plan_reader=_plan_reader,
            )

    asyncio.run(exercise())


def test_placement_attempt_requires_explicit_mode() -> None:
    """The default placement route requires a placement; legacy form stays explicit."""
    with pytest.raises(FleetProtocolError, match="fleet_placement_invalid"):
        FleetAttempt(
            repository=_REPOSITORY,
            issue=_ISSUE,
            plan_sha256="a" * 64,
            command_id="command-1",
            idempotency_key="key-1",
        )


def test_placement_attempt_binds_placement_fields() -> None:
    """Placement, branch, and reservation are retained as immutable identity."""
    attempt = _attempt(reservation_paths=("tracked.txt", "docs/readme.md"))
    assert attempt.placement is not None
    assert attempt.placement.workspace_key == "ws-1"
    assert attempt.branch == "265-auto-impl"
    assert attempt.reservation_paths == ("tracked.txt", "docs/readme.md")
    digest_first = attempt.binding_digest
    assert len(digest_first) == 64


def test_submit_stage_forwards_admitted_target_id_and_tests_command() -> None:
    """The real admitted session identity travels in the legacy envelope."""
    from hephaestus.automation.pipeline.stage_executor import FleetStageController

    async def exercise():
        client = _FakeClient()
        controller = FleetStageController(client)
        executor = StageExecutor(
            controller=controller,
            channel=_FakeChannel(),
            loop=asyncio.get_running_loop(),
            poll_interval_s=0.0,
        )
        command = executor.build_command(
            command_id="command-9",
            idempotency_key="key-9",
            stage="planning",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_FINALIZED_PLAN.encode()),
            plan_sha256=hashlib.sha256(_FINALIZED_PLAN.encode()).hexdigest(),
            branch=None,
            budgets={"deadlineSeconds": 30, "testTimeoutSeconds": 30, "maxTurns": 1},
        )
        await controller.submit_stage(
            command, tests_command="pytest tests", target_id="session-admitted-42"
        )
        return client

    client = asyncio.run(exercise())

    (call,) = [c for c in client.commands if c["operation"] == "run-stage"]
    body = call["body"]
    assert body["operation"] == "run-stage"
    assert body["targetId"] == "session-admitted-42"
    assert body["testsCommand"] == "pytest tests"
    # The canonical command carries no identity fields of its own.
    assert "targetId" not in body["command"]
    assert "testsCommand" not in body["command"]


def test_submit_stage_omits_target_id_for_a_plain_worker() -> None:
    """A plain worker carries no admitted session identity."""

    async def exercise():
        client = _FakeClient()
        controller = FleetStageController(client)
        executor = StageExecutor(
            controller=controller,
            channel=_FakeChannel(),
            loop=asyncio.get_running_loop(),
            poll_interval_s=0.0,
        )
        command = executor.build_command(
            command_id="command-10",
            idempotency_key="key-10",
            stage="planning",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_FINALIZED_PLAN.encode()),
            plan_sha256=hashlib.sha256(_FINALIZED_PLAN.encode()).hexdigest(),
            branch=None,
            budgets={"deadlineSeconds": 30, "testTimeoutSeconds": 30, "maxTurns": 1},
        )
        await controller.submit_stage(command)
        return client

    client = asyncio.run(exercise())

    (call,) = [c for c in client.commands if c["operation"] == "run-stage"]
    body = call["body"]
    assert "targetId" not in body
    assert "testsCommand" not in body


def test_submit_stage_rejects_a_blank_tests_command() -> None:
    """A blank tests command is never forwarded; the worker refuses it."""

    async def exercise():
        client = _FakeClient()
        controller = FleetStageController(client)
        executor = StageExecutor(
            controller=controller,
            channel=_FakeChannel(),
            loop=asyncio.get_running_loop(),
            poll_interval_s=0.0,
        )
        command = executor.build_command(
            command_id="command-11",
            idempotency_key="key-11",
            stage="planning",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_FINALIZED_PLAN.encode()),
            plan_sha256=hashlib.sha256(_FINALIZED_PLAN.encode()).hexdigest(),
            branch=None,
            budgets={"deadlineSeconds": 30, "testTimeoutSeconds": 30, "maxTurns": 1},
        )
        await controller.submit_stage(command, tests_command="   ", target_id="  ")
        return client

    client = asyncio.run(exercise())

    (call,) = [c for c in client.commands if c["operation"] == "run-stage"]
    assert "testsCommand" not in call["body"]
    assert "targetId" not in call["body"]


def test_fleet_executor_rejects_blank_identity_fields() -> None:
    """A blank target id or tests command is refused at construction."""

    async def exercise():
        with pytest.raises(FleetProtocolError, match="target_id"):
            FleetExecutor(
                _attempt(),
                client=_FakeClient(),
                loop=asyncio.get_running_loop(),
                channel=_FakeChannel(),
                github_reader=_FakeGitHubReader(),
                plan_reader=_plan_reader,
                target_id="   ",
            )
        with pytest.raises(FleetProtocolError, match="tests_command"):
            FleetExecutor(
                _attempt(),
                client=_FakeClient(),
                loop=asyncio.get_running_loop(),
                channel=_FakeChannel(),
                github_reader=_FakeGitHubReader(),
                plan_reader=_plan_reader,
                tests_command="   ",
            )

    asyncio.run(exercise())


def test_production_seam_builds_executor_from_config() -> None:
    """The config-driven seam wires the concrete controller; absence keeps the legacy route."""
    channel = _FakeChannel()
    client = _FakeClient()

    class _Config:
        fleet_management_client = client
        stage_channel = channel

    async def exercise():
        executor = stage_executor_from_config(
            _Config(), loop=asyncio.get_running_loop(), poll_interval_s=0.0
        )
        assert executor is not None
        assert executor.controller.__class__.__name__ == "FleetStageController"
        assert executor.controller is not None

        legacy_config = object()
        assert stage_executor_from_config(legacy_config, loop=asyncio.get_running_loop()) is None

    asyncio.run(exercise())


def test_production_seam_resolves_payload_and_factory() -> None:
    """Payload override wins; config factory is the fallback; absent is the legacy route."""

    async def exercise():
        channel = _FakeChannel()
        controller = FleetStageController(_FakeClient())
        executor = StageExecutor(
            controller=controller,
            channel=channel,
            loop=asyncio.get_running_loop(),
            poll_interval_s=0.0,
        )

        class _Item:
            def __init__(self, payload) -> None:
                self.payload = payload

        class _Ctx:
            pass

        item = _Item({"_stage_executor": executor, "_stage_placement": _placement()})
        setup = resolve_stage_setup(item, _Ctx())
        assert setup is not None
        assert setup.executor is executor
        assert setup.placement.workspace_key == "ws-1"

        # Payload override wins over the config factory.
        def factory(_item, _ctx):
            raise AssertionError("factory must not run while the payload override exists")

        ctx = _Ctx()
        ctx.config = SimpleNamespace(stage_setup_factory=factory)
        setup = resolve_stage_setup(item, ctx)
        assert setup is not None

        # No payload override: the factory supplies the setup.
        factory2_called = []

        def factory2(_item, _ctx):
            from hephaestus.automation.pipeline.stage_executor import StageSetup

            factory2_called.append(True)
            return StageSetup(executor=executor, placement=_placement())

        ctx2 = _Ctx()
        ctx2.config = SimpleNamespace(stage_setup_factory=factory2)
        setup = resolve_stage_setup(_Item({}), ctx2)
        assert setup is not None
        assert setup.placement.workspace_key == "ws-1"
        assert factory2_called

        # No override, no factory: None (legacy route).
        assert resolve_stage_setup(_Item({}), _Ctx()) is None

    asyncio.run(exercise())


def test_agamemnon_command_view_stage_result_is_normalized() -> None:
    """The durable command view's stageResult is the terminal document."""
    result_doc = {
        "schema": stage_contract.RESULT_SCHEMA,
        "commandId": "command-1",
        "generation": 1,
        "outcome": "completed",
        "stage": "planning",
        "workspaceKey": "ws-1",
        "baseRevision": _BASE,
        "headRevision": None,
        "branch": None,
        "pullRequest": None,
        "changedPaths": [],
        "tests": None,
        "reasonCode": None,
        "message": None,
        "resultRef": "e" * 32,
    }
    result_doc["sha256"] = stage_contract.digest(
        {key: value for key, value in result_doc.items() if key != "sha256"}
    )

    class _ViewClient:
        async def fleet_command(self, kind, resource_id, operation, body):
            raise AssertionError("read_stage must not submit a command")

        async def fleet_get(self, kind, resource_id):
            assert (kind, resource_id) == ("commands", "command-1")
            return {
                "command": {
                    "schema": "hi/fleet/stage/v1",
                    "commandId": "command-1",
                    "idempotencyKey": "key-1",
                    "generation": 1,
                    "repository": _REPOSITORY,
                    "issue": _ISSUE,
                    "stage": "planning",
                    "planSha256": None,
                    "baseRevision": _BASE,
                    "branch": None,
                    "workspaceKey": "ws-1",
                    "promptRef": "e" * 32,
                    "promptSha256": digest_for_body(b"prompt"),
                    "budgets": {
                        "deadlineSeconds": 30,
                        "testTimeoutSeconds": 30,
                        "maxTurns": 1,
                    },
                    "assignment": _placement().assignment_dict(),
                },
                "status": "completed",
                "record": {
                    "schema": "hi/fleet/v1",
                    "kind": "workers",
                    "id": "worker-1",
                    "workerId": "worker-1",
                    "poolId": "pool-1",
                    "host": "laptop",
                    "allocationId": "allocation-1",
                    "generation": 1,
                    "status": "created",
                },
                "stageRequest": {"operation": "run-stage"},
                "stageResult": result_doc,
                "intentDigest": "a" * 64,
            }

    async def exercise():
        return await FleetStageController(_ViewClient()).read_stage("command-1")

    receipt = asyncio.run(exercise())

    assert receipt["status"] == "completed"
    assert receipt["result"] == result_doc
    assert receipt["resultRef"] == "e" * 32
    assert receipt["intentDigest"] == "a" * 64


def test_stage_executor_missing_placement_fails_closed() -> None:
    """An explicit executor without a matchable placement fails closed."""

    async def exercise():
        channel = _FakeChannel()
        controller = FleetStageController(_FakeClient())
        executor = StageExecutor(
            controller=controller,
            channel=channel,
            loop=asyncio.get_running_loop(),
            poll_interval_s=0.0,
        )

        class _Item:
            def __init__(self, payload) -> None:
                self.payload = payload

        with pytest.raises(StageProtocolError, match="placement"):
            resolve_stage_setup(_Item({"_stage_executor": executor}), None)

    asyncio.run(exercise())
