"""Route one admitted Fleet turn through the normal worker boundary."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import queue
import subprocess
import tempfile
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.agents.selection import AgentSpec
from hephaestus.agents.workspace import SourceLane, WorkspaceBinding
from hephaestus.automation.current_plan import CurrentPlanRead
from hephaestus.automation.pipeline import fleet_execution, fleet_pipeline_runner
from hephaestus.automation.pipeline.jobs import AgentJob, JobResult
from hephaestus.automation.pipeline.worker_pool import WorkerPool
from hephaestus.automation.review_journal import PlanDiscoveryResult
from hephaestus.fleet.job_results import digest, owner_identity
from hephaestus.git.source_worktree import FleetAttemptFence, SourceWorkspaceManager
from hephaestus.utils.file_lock import LockUnavailableError, file_lock

_WORKER = "hephaestus.automation.pipeline.worker_pool"


def _git(path: Path, *args: str) -> str:
    """Use only the isolated repository made for this test."""
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout.strip()


def _source(
    tmp_path: Path, *, source_repository: str = "HomericIntelligence/Athena"
) -> tuple[SourceWorkspaceManager, WorkspaceBinding]:
    """Prepare an owned source receipt through its existing manager."""
    repository = tmp_path / "repository"
    repository.mkdir()
    _git(repository, "init", "-b", "main")
    _git(repository, "config", "user.email", "test@example.invalid")
    _git(repository, "config", "user.name", "Test User")
    (repository / "tracked.txt").write_text("initial source\n", encoding="utf-8")
    _git(repository, "add", "tracked.txt")
    _git(repository, "commit", "-m", "initial source")
    manager = SourceWorkspaceManager(repository, repository=source_repository)
    binding = manager.prepare(
        265, SourceLane.IMPLEMENTATION, _git(repository, "rev-parse", "HEAD"), branch="265-admitted"
    )
    return manager, binding


def _job(
    binding: WorkspaceBinding, *, operation: AgentOperation = AgentOperation.IMPLEMENT
) -> AgentJob:
    """Keep the normal implementation request and its real source binding."""
    return AgentJob(
        repo="Athena",
        issue=265,
        agent="codex",
        model="",
        prompt_builder=lambda: "Implement the admitted issue.",
        cwd=binding.cwd,
        workspace=binding,
        timeout_s=30,
        allowed_tools="Read,Write,Edit,Glob,Grep,Bash",
        execution_request=ExecutionRequest(
            AgentRole.IMPLEMENTER, operation, SessionLifecycle.START_NEW
        ),
        descr="implement" if operation is AgentOperation.IMPLEMENT else "test_fix",
    )


class _RecordingExecutor:
    """Record the handoff while checking the real source lease."""

    #: These worker tests never build a coordinator, so no admission exists yet.
    attempt: Any = None

    def __init__(self, manager: SourceWorkspaceManager, result: JobResult) -> None:
        self.manager = manager
        self.result = result
        self.calls: list[tuple[AgentJob, Path, float, threading.Event]] = []

    def execute(
        self,
        job: AgentJob,
        cwd: Path,
        *,
        deadline_s: float,
        shutdown: threading.Event,
        source_fence: FleetAttemptFence | None = None,
    ) -> JobResult:
        """Require exclusion for the complete external execution handoff."""
        with (
            pytest.raises(LockUnavailableError),
            file_lock(
                self.manager._lane_lock_path(265, SourceLane.IMPLEMENTATION),
                require_exclusive=True,
                blocking=False,
            ),
        ):
            pytest.fail("the worker released the source lane before Fleet execution")
        self.calls.append((job, cwd, deadline_s, shutdown))
        return self.result


def test_worker_routes_admitted_job_without_local_provider(tmp_path: Path) -> None:
    """The supplied executor runs under the source lease with one deadline."""
    assert "fleet_executor" in inspect.signature(WorkerPool).parameters, (
        "WorkerPool must accept the opt-in Fleet executor through its normal constructor"
    )
    manager, binding = _source(tmp_path)
    expected = JobResult(ok=True, value="The admitted implementation completed.")
    executor = _RecordingExecutor(manager, expected)
    shutdown = threading.Event()
    deadline = time.monotonic() + 20
    pool = WorkerPool(
        size=1, shutdown=shutdown, completion_q=queue.Queue(), fleet_executor=executor
    )
    try:
        with (
            patch(f"{_WORKER}.resolve_agent") as resolve,
            patch(f"{_WORKER}.run_agent_session") as native,
            patch(f"{_WORKER}.resume_agent_session") as resume,
            patch.object(pool, "_run_codex_implementation") as isolated,
        ):
            job = _job(binding)
            result = pool._run_agent(job, deadline_s=deadline)
        assert result is expected
        assert executor.calls == [(job, binding.cwd, deadline, shutdown)]
        resolve.assert_not_called()
        native.assert_not_called()
        resume.assert_not_called()
        isolated.assert_not_called()
        with file_lock(
            manager._lane_lock_path(265, SourceLane.IMPLEMENTATION),
            require_exclusive=True,
            blocking=False,
        ):
            assert manager._read_receipt(265, SourceLane.IMPLEMENTATION) is not None
    finally:
        pool.shutdown()


def test_worker_holds_later_model_job_without_fallback(tmp_path: Path) -> None:
    """A test-repair request cannot use the initial implementation admission."""
    assert "fleet_hold" in JobResult.__dataclass_fields__, (
        "JobResult must distinguish new Fleet admission from an ordinary retryable failure"
    )
    manager, binding = _source(tmp_path)
    executor = _RecordingExecutor(manager, JobResult(ok=True, value="must not execute"))
    pool = WorkerPool(
        size=1, shutdown=threading.Event(), completion_q=queue.Queue(), fleet_executor=executor
    )
    try:
        with (
            patch(f"{_WORKER}.resolve_agent") as resolve,
            patch(f"{_WORKER}.run_agent_session") as native,
            patch(f"{_WORKER}.resume_agent_session") as resume,
            patch.object(pool, "_run_codex_implementation") as isolated,
        ):
            result = pool._run_agent(_job(binding, operation=AgentOperation.TEST_FIX))
        assert result.ok is False
        assert result.fleet_hold == "new_admission_required"
        assert result.error == "fleet_new_admission_required"
        assert result.interrupted is False
        assert executor.calls == []
        resolve.assert_not_called()
        native.assert_not_called()
        resume.assert_not_called()
        isolated.assert_not_called()
    finally:
        pool.shutdown()


class _PrivateWorker:
    """Supply the existing private protocol without a provider or engine."""

    def __init__(
        self,
        session,
        manager,
        now,
        deadline,
        *,
        pending_only=False,
        lease_digest="c" * 64,
        provider_container=False,
        mixed_lifecycle_evidence=False,
    ) -> None:
        self.session = session
        self.manager = manager
        self.now = now
        self.deadline = deadline
        self.pending_only = pending_only
        self.lease_digest = lease_digest
        self.provider_container = provider_container
        self.mixed_lifecycle_evidence = mixed_lifecycle_evidence
        self.association = None
        self.reads = 0
        self.calls: list[Any] = []
        self.timeouts: list[float] = []
        self.terminal_sent = False

    def exchange(self, message, timeout):
        self.timeouts.append(timeout)
        if not 0 < timeout <= 300:
            raise ValueError("private attachment timeout must be at most 300 seconds")
        self.calls.append(message)
        operation = message["operation"]
        if operation == "inventory":
            return {
                **{
                    key: self.session[key]
                    for key in ("workerId", "poolId", "hostId", "allocationId", "generation")
                },
                "capacity": 1,
                "draining": False,
                "activeReservations": 1,
                "sessions": [dict(self.session)],
            }
        assert self.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations
        if operation == "associate-job":
            assert self.association is None
            self.association = dict(message)
            return {
                "schema": "hi/fleet/job/v1",
                "jobId": message["jobId"],
                "status": "associated",
                "lease": {"leaseId": "lease-1", "bindingDigest": self.lease_digest},
            }
        assert operation == "job-result"
        self.reads += 1
        if self.reads == 1:
            if self.pending_only:
                self.now[0] = self.deadline + 1
            return {
                "schema": "hi/fleet/job/v1",
                "jobId": message["jobId"],
                "status": "pending",
                "result": None,
            }
        if self.provider_container:
            self.session.update(
                activity="idle",
                outcome="completed",
                providerBackgroundCleanup="confirmed_empty",
                backgroundCleanup="unconfirmed",
                providerRetention={
                    "leaseId": "lease-1",
                    "digest": "d" * 64,
                    "kind": "provider-container-retained",
                },
                providerTurnId="turn-1",
            )
            if self.mixed_lifecycle_evidence:
                self.session["containmentDisposal"] = {
                    "leaseId": "lease-1",
                    "digest": "d" * 64,
                }
                self.session["backgroundCleanup"] = "confirmed_empty"
        else:
            self.session.update(
                activity="idle",
                outcome="completed",
                backgroundCleanup="confirmed_empty",
                containmentDisposal={"leaseId": "lease-1", "digest": "d" * 64},
                providerTurnId="turn-1",
            )
        self.terminal_sent = True
        answer = "The worker's actual final answer."
        result = {
            "schema": "hi/fleet/job-result/v1",
            "jobId": message["jobId"],
            "bindingDigest": message["bindingDigest"],
            "owner": owner_identity(self.session),
            "input": {
                "commandId": self.association["inputCommandId"],
                "idempotencyKey": self.association["inputIdempotencyKey"],
                "sha256": self.association["inputSha256"],
            },
            "providerTurnId": "turn-1",
            "outcome": "completed",
            "answer": {
                "itemId": "answer-1",
                "text": answer,
                "sha256": hashlib.sha256(answer.encode()).hexdigest(),
            },
            "error": None,
            "disposal": self.session.get("containmentDisposal"),
        }
        if self.mixed_lifecycle_evidence:
            result["disposal"] = self.session["containmentDisposal"]
        if self.provider_container:
            result["providerRetention"] = self.session["providerRetention"]
        return {
            "schema": "hi/fleet/job/v1",
            "jobId": message["jobId"],
            "status": "completed",
            "result": {**result, "sha256": digest(result)},
        }


class _Controller:
    """Keep the supported async client methods on their owning loop."""

    def __init__(self, record, worker, spool, manager, *, command_error=None) -> None:
        self.record = record
        self.worker = worker
        self.spool = spool
        self.manager = manager
        self.command_error = command_error
        self.loop = asyncio.get_running_loop()
        self.commands: list[Any] = []
        self.inputs: list[Any] = []

    async def fleet_get(self, kind, identity):
        assert asyncio.get_running_loop() is self.loop
        if kind == "sessions":
            assert identity == self.record["sessionId"]
            return dict(self.record)
        assert kind == "workers" and identity == self.record["workerId"]
        return {
            "schema": "hi/fleet/v1",
            "kind": "workers",
            "id": identity,
            "generation": self.record["generation"],
            "poolId": self.record["poolId"],
            "host": self.record["host"],
            "allocationId": self.record["allocationId"],
            "status": "created",
            "capacity": 1,
        }

    async def fleet_command(self, kind, identity, operation, body):
        assert asyncio.get_running_loop() is self.loop
        assert (kind, identity, operation) == ("sessions", self.record["sessionId"], "input")
        assert self.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations
        assert self.worker.association is not None
        assert set(body) == {"commandId", "idempotencyKey", "generation", "payload"}
        assert set(body["payload"]) == {"inputRef"}
        path = self.spool / body["payload"]["inputRef"]
        assert path.stat().st_mode & 0o077 == 0
        document = json.loads(path.read_bytes())
        assert document == {
            "schema": "hi/fleet/private-input/v1",
            "commandId": body["commandId"],
            "workerId": self.record["workerId"],
            "generation": self.record["generation"],
            "sessionId": identity,
            "kind": "input",
            "text": "Implement the admitted issue.",
        }
        self.inputs.append(document)
        self.commands.append(body)
        if self.command_error is not None:
            raise self.command_error
        self.worker.session.update(activity="model_working", providerTurnId="turn-1")
        envelope = {
            "schema": "hi/fleet/v1",
            **body,
            "operation": operation,
            "targetKind": kind,
            "targetId": identity,
            "workerId": self.record["workerId"],
            **{
                key: self.record[key]
                for key in ("taskId", "agentId", "sessionId", "executionId", "workspace", "stage")
            },
        }
        return {"command": envelope, "status": "completed"}


def _attempt(manager, binding, plan="Synthetic authenticated finalized plan."):
    """Bind an existing synthetic admission to the real owned source receipt."""
    attempt_type = getattr(fleet_execution, "FleetAttempt", None)
    assert callable(attempt_type), "the Fleet route needs its bound attempt"
    assignment = {
        "workerId": "worker-1",
        "poolId": "pool-1",
        "host": "laptop",
        "allocationId": "allocation-1",
        "generation": 1,
        "sessionId": "session-1",
        "taskId": "task-1",
        "executionId": "execution-1",
        "agentId": "agent-1",
        "workspace": str(binding.cwd),
        "stage": "implementation",
        "domain": "software",
        "hmasRole": "implementer",
        "issueUrl": "https://github.com/HomericIntelligence/Athena/issues/265",
    }
    return attempt_type(
        mode="local-source",
        repository="HomericIntelligence/Athena",
        issue=265,
        plan_sha256=hashlib.sha256(plan.encode()).hexdigest(),
        workspace=binding,
        source_receipt=manager._read_receipt(265, SourceLane.IMPLEMENTATION),
        assignment=assignment,
        provider_thread_id="thread-1",
        lease_id="lease-1",
        lease_binding_digest="c" * 64,
        job_id="job-1",
        command_id="input-1",
        idempotency_key="input-key-1",
        input_reference="e" * 32 + ".json",
        local_source=True,
    )


async def _protocol_case(
    tmp_path,
    *,
    pending_only=False,
    command_error=None,
    lease_digest="c" * 64,
    turn_budget_s=20,
    assignment_stage="implementation",
    provider_container=False,
    mixed_lifecycle_evidence=False,
):
    executor_type = getattr(fleet_execution, "FleetExecutor", None)
    assert callable(executor_type), "the Fleet route needs its concrete private-result executor"
    manager, binding = _source(tmp_path)
    plan = "Synthetic authenticated finalized plan."
    attempt = _attempt(manager, binding, plan)
    assignment = {
        **attempt.assignment,
        "stage": assignment_stage,
        "hmasRole": "task-agent",
    }
    session = {
        **{
            key: value
            for key, value in assignment.items()
            if key not in {"host", "domain", "hmasRole", "issueUrl"}
        },
        "hostId": assignment["host"],
        "providerThreadId": "thread-1",
        "providerTurnId": None,
        "released": False,
        "admissionReserved": True,
        "activity": "idle",
        "outcome": None,
    }
    now = [time.monotonic()]
    deadline = now[0] + turn_budget_s
    worker = _PrivateWorker(
        session,
        manager,
        now,
        deadline,
        pending_only=pending_only,
        lease_digest=lease_digest,
        provider_container=provider_container,
        mixed_lifecycle_evidence=mixed_lifecycle_evidence,
    )
    record = {
        "schema": "hi/fleet/v1",
        "kind": "sessions",
        "id": "session-1",
        **assignment,
        "claimStatus": "claimed",
        "status": "idle",
    }
    with tempfile.TemporaryDirectory(
        prefix="fleet-input-test-", dir=Path.home() / ".cache"
    ) as temporary:
        spool = Path(temporary)
        client = _Controller(record, worker, spool, manager, command_error=command_error)
        try:
            attempt = replace(attempt, assignment=assignment)
        except fleet_execution.FleetProtocolError as error:
            return SimpleNamespace(
                rejection=str(error),
                manager=manager,
                binding=binding,
                client=client,
                worker=worker,
                attempt=attempt,
                files={path.name: path.read_bytes() for path in spool.iterdir()},
            )
        executor = executor_type(
            attempt,
            client=client,
            loop=asyncio.get_running_loop(),
            private_spool=spool,
            worker_exchange=worker.exchange,
            plan_reader=lambda: CurrentPlanRead(PlanDiscoveryResult.found(plan), True),
            monotonic=lambda: now[0],
            poll_interval_s=0,
        )
        job = replace(
            _job(binding),
            timeout_s=max(30, int(turn_budget_s)),
            fleet_attempt=attempt,
            prompt_builder=lambda **_kwargs: "Implement the admitted issue.",
            prompt_kwargs={"issue_body": plan},
        )
        pool = WorkerPool(
            size=1, shutdown=threading.Event(), completion_q=queue.Queue(), fleet_executor=executor
        )
        try:
            with patch(f"{_WORKER}.resolve_agent") as local:
                result = await asyncio.to_thread(pool._run_agent, job, deadline_s=deadline)
            local.assert_not_called()
            files = {path.name: path.read_bytes() for path in spool.iterdir()}
            return SimpleNamespace(
                rejection=None,
                result=result,
                manager=manager,
                binding=binding,
                client=client,
                worker=worker,
                attempt=attempt,
                files=files,
            )
        finally:
            pool.shutdown()


_PLACEMENT_PLAN = "Synthetic authenticated finalized plan."
_PLACEMENT_BASE = "a" * 40
_PLACEMENT_HEAD = "b" * 40


def _placement_attempt(
    *,
    generation: int = 1,
    branch: str = "265-admitted",
    reserved_paths: tuple[str, ...] = ("tracked.txt",),
):
    """Build one admitted placement-form attempt for the controller record."""
    attempt_type = fleet_execution.FleetAttempt
    placement = fleet_execution.StagePlacement(
        worker_id="worker-1",
        pool_id="pool-1",
        host="laptop",
        allocation_id="allocation-1",
        generation=generation,
        workspace_key="workspace-key-1",
        base_revision=_PLACEMENT_BASE,
    )
    assignment = {
        "workerId": "worker-1",
        "poolId": "pool-1",
        "host": "laptop",
        "allocationId": "allocation-1",
        "generation": generation,
        "sessionId": "session-1",
        "taskId": "task-1",
        "executionId": "execution-1",
        "agentId": "agent-1",
        "stage": "implementation",
        "domain": "software",
        "hmasRole": "implementer",
        "issueUrl": "https://github.com/HomericIntelligence/Athena/issues/265",
    }
    return attempt_type(
        repository="HomericIntelligence/Athena",
        issue=265,
        plan_sha256=hashlib.sha256(_PLACEMENT_PLAN.encode()).hexdigest(),
        assignment=assignment,
        provider_thread_id="thread-1",
        lease_id="lease-1",
        lease_binding_digest="c" * 64,
        job_id="job-1",
        command_id="stage-1",
        idempotency_key="stage-key-1",
        input_reference="e" * 32 + ".json",
        placement=placement,
        branch=branch,
        reserved_paths=frozenset(reserved_paths),
    )


def _command_record(attempt, *, status, stage_result=None):
    """Build the recorded run-stage command read for this attempt."""
    placement = attempt.placement
    record = {
        "schema": "hi/fleet/v1",
        "commandId": attempt.command_id,
        "idempotencyKey": attempt.idempotency_key,
        "generation": placement.generation,
        "workspaceKey": placement.workspace_key,
        "baseRevision": placement.base_revision,
        "payload": {"inputRef": attempt.input_reference},
        "operation": "run-stage",
        "targetKind": "sessions",
        "targetId": attempt.assignment["sessionId"],
        "workerId": placement.worker_id,
        "status": status,
    }
    if stage_result is not None:
        record["stageResult"] = stage_result
    return record


def _stage_result(attempt, *, outcome="completed", head=_PLACEMENT_HEAD, answer=None, error=None):
    """Build one digest-bound stage-result record with a healthy answer."""
    placement = attempt.placement
    if outcome == "completed" and answer is None:
        text = "Implemented the admitted issue."
        answer = {
            "itemId": "item-1",
            "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
        }
    record = {
        "schema": "hi/fleet/stage-result/v1",
        "commandId": attempt.command_id,
        "workspaceKey": placement.workspace_key,
        "branch": attempt.branch,
        "headRevision": head,
        "outcome": outcome,
        "answer": answer,
        "error": error,
    }
    record["sha256"] = digest(record)
    return record


class _PlacementController:
    """Answer the controller reads that the placement form needs."""

    def __init__(self, attempt, *, recorded=None, receipt_generation=None) -> None:
        self.attempt = attempt
        self.placement = attempt.placement
        self.recorded = recorded
        self.receipt_generation = (
            self.placement.generation if receipt_generation is None else receipt_generation
        )
        self.command_reads = 0
        self.sent: list[tuple[Any, ...]] = []
        self.loop = asyncio.get_running_loop()

    async def fleet_get(self, kind, identity):
        assert asyncio.get_running_loop() is self.loop
        placement = self.placement
        if kind == "sessions":
            assert identity == self.attempt.assignment["sessionId"]
            return {
                "schema": "hi/fleet/v1",
                "kind": "sessions",
                "id": identity,
                **placement.to_dict(),
                "status": "idle",
            }
        if kind == "workers":
            assert identity == placement.worker_id
            return {
                "schema": "hi/fleet/v1",
                "kind": "workers",
                "id": identity,
                "poolId": placement.pool_id,
                "host": placement.host,
                "allocationId": placement.allocation_id,
                "generation": placement.generation,
                "status": "idle",
            }
        assert kind == "commands" and identity == self.attempt.command_id
        self.command_reads += 1
        return dict(self.recorded)

    async def fleet_command(self, kind, identity, operation, body):
        assert asyncio.get_running_loop() is self.loop
        self.sent.append((kind, identity, operation, body))
        placement = self.placement
        return {
            "schema": "hi/fleet/v1",
            **body,
            "operation": "run-stage",
            "targetKind": "sessions",
            "targetId": identity,
            "workerId": placement.worker_id,
            "poolId": placement.pool_id,
            "host": placement.host,
            "allocationId": placement.allocation_id,
            "generation": self.receipt_generation,
            "sessionId": self.attempt.assignment["sessionId"],
            "taskId": self.attempt.assignment["taskId"],
            "executionId": self.attempt.assignment["executionId"],
            "agentId": self.attempt.assignment["agentId"],
            "stage": self.attempt.assignment["stage"],
            "status": "pending",
        }


class _StageGitHub:
    """Return the external record that the terminal verification reads."""

    def __init__(
        self,
        *,
        head=_PLACEMENT_HEAD,
        pull_requests=((17,),),
        base=_PLACEMENT_BASE,
        body="Closes #265",
        changed=("tracked.txt",),
    ) -> None:
        self.head = head
        self.pull_requests = list(pull_requests)
        self.base = base
        self.body = body
        self.changed = changed
        self.pr_reads: list[int] = []

    def gh_branch_head(self, branch_name):
        return self.head

    def open_prs_for_branch(self, branch_name):
        return list(self.pull_requests)

    def gh_pr_state(self, pr_number):
        self.pr_reads.append(pr_number)
        return {"baseRefOid": self.base}

    def get_pr_body(self, pr_number):
        return self.body

    def pr_changed_paths(self, pr_number):
        return self.changed


async def _placement_case(
    tmp_path,
    *,
    recorded=None,
    github=None,
    receipt_generation=None,
    generation=1,
    controller_factory=None,
):
    """Run one placement-form turn through the normal worker boundary."""
    attempt = _placement_attempt(generation=generation)
    factory = controller_factory or _PlacementController
    controller = factory(attempt, recorded=recorded, receipt_generation=receipt_generation)
    github = github if github is not None else _StageGitHub()
    control_root = _placement_workspace(tmp_path)
    job = replace(
        _job(control_root),
        workspace=None,
        cwd=control_root,
        fleet_attempt=attempt,
        prompt_builder=lambda **_kwargs: _PLACEMENT_PLAN,
        prompt_kwargs={"issue_body": _PLACEMENT_PLAN},
    )
    with tempfile.TemporaryDirectory(
        prefix="fleet-placement-", dir=Path.home() / ".cache"
    ) as temporary:
        spool = Path(temporary)
        executor = fleet_execution.FleetExecutor(
            attempt,
            client=controller,
            loop=asyncio.get_running_loop(),
            private_spool=spool,
            plan_reader=lambda: CurrentPlanRead(PlanDiscoveryResult.found(_PLACEMENT_PLAN), True),
            github=github,
            poll_interval_s=0,
        )
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            fleet_executor=executor,
        )
        try:
            result = await asyncio.to_thread(pool._run_agent, job, deadline_s=None)
        finally:
            pool.shutdown()
    return SimpleNamespace(
        result=result,
        attempt=attempt,
        controller=controller,
        github=github,
        spool=spool,
    )


def _placement_workspace(tmp_path):
    """Return an absolute host directory that is not a source worktree."""
    path = tmp_path / "control-node"
    path.mkdir(exist_ok=True)
    return path


def test_control_node_restart_reattaches_the_recorded_command(tmp_path):
    """A recorded in-flight stage is read back, never sent again."""
    attempt = _placement_attempt()
    pending = _command_record(attempt, status="pending")

    class _RecordingController(_PlacementController):
        def __init__(self, attempt, *, recorded, receipt_generation=None) -> None:
            super().__init__(attempt, recorded=recorded)
            self.serves = [
                dict(pending),
                dict(pending),
                _command_record(
                    attempt,
                    status="completed",
                    stage_result=_stage_result(attempt),
                ),
            ]

        async def fleet_get(self, kind, identity):
            if kind != "commands":
                return await super().fleet_get(kind, identity)
            self.command_reads += 1
            return self.serves.pop(0)

    case = asyncio.run(
        _placement_case(tmp_path, recorded=pending, controller_factory=_RecordingController)
    )

    assert case.result.ok is True
    assert case.controller.sent == []
    assert case.controller.command_reads == 3


def test_worker_restart_stale_generation(tmp_path):
    """A receipt for another generation stops without a second command."""
    case = asyncio.run(_placement_case(tmp_path, receipt_generation=2))

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"
    assert len(case.controller.sent) == 1
    assert case.github.pr_reads == []


def test_stale_generation_rejected(tmp_path):
    """A recorded command from a stale generation is not trusted."""
    attempt = _placement_attempt()
    stale = {
        **_command_record(attempt, status="completed"),
        "generation": 2,
    }
    case = asyncio.run(_placement_case(tmp_path, recorded=stale))

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"
    assert case.controller.sent == []


def test_head_revision_mismatch(tmp_path):
    """The recorded worker head must equal the GitHub branch head."""
    attempt = _placement_attempt()
    recorded = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))
    case = asyncio.run(
        _placement_case(
            tmp_path,
            recorded=recorded,
            github=_StageGitHub(head="d" * 40),
        )
    )

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"
    assert case.controller.sent == []


def test_missing_pull_request(tmp_path):
    """A completed stage must have exactly one open pull request."""
    attempt = _placement_attempt()
    recorded = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))
    case = asyncio.run(
        _placement_case(tmp_path, recorded=recorded, github=_StageGitHub(pull_requests=()))
    )

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"


def test_missing_closes_line(tmp_path):
    """The pull-request body must close the recorded issue."""
    attempt = _placement_attempt()
    recorded = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))
    case = asyncio.run(
        _placement_case(tmp_path, recorded=recorded, github=_StageGitHub(body="Summary only."))
    )

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"


def test_changed_path_outside_reservation(tmp_path):
    """Every changed path must stay inside the accepted reservation."""
    attempt = _placement_attempt()
    recorded = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))
    case = asyncio.run(
        _placement_case(
            tmp_path, recorded=recorded, github=_StageGitHub(changed=("untracked.txt",))
        )
    )

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"


def test_changed_path_read_failure_rejects_the_stage(tmp_path):
    """An unreadable changed-path listing cannot prove the reservation."""
    attempt = _placement_attempt()
    recorded = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))
    case = asyncio.run(
        _placement_case(tmp_path, recorded=recorded, github=_StageGitHub(changed=None))
    )

    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"


def test_reconcile_verifies_the_fresh_stage_result(tmp_path):
    """The terminal check ignores the earlier stale record copy."""
    attempt = _placement_attempt()
    stale = _command_record(
        attempt,
        status="completed",
        stage_result=_stage_result(attempt, head="d" * 40),
    )
    fresh = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))

    class _FreshResultController(_PlacementController):
        def __init__(self, attempt, *, recorded, receipt_generation=None) -> None:
            super().__init__(attempt, recorded=recorded)
            self.serves = [dict(stale), dict(fresh)]

        async def fleet_get(self, kind, identity):
            if kind != "commands":
                return await super().fleet_get(kind, identity)
            self.command_reads += 1
            return self.serves.pop(0)

    case = asyncio.run(
        _placement_case(tmp_path, recorded=stale, controller_factory=_FreshResultController)
    )

    assert case.result.ok is True
    assert case.controller.command_reads == 2


def test_fresh_dispatch_reaches_a_verified_success(tmp_path):
    """No recorded command permits one fresh dispatch and a verified result."""
    attempt = _placement_attempt()
    pending = _command_record(attempt, status="pending")
    completed = _command_record(attempt, status="completed", stage_result=_stage_result(attempt))

    class _FreshDispatchController(_PlacementController):
        def __init__(self, attempt, *, recorded, receipt_generation=None) -> None:
            super().__init__(attempt, recorded=recorded)
            self.serves = [{}, dict(pending), dict(completed)]

        async def fleet_get(self, kind, identity):
            if kind != "commands":
                return await super().fleet_get(kind, identity)
            self.command_reads += 1
            return self.serves.pop(0)

    case = asyncio.run(
        _placement_case(tmp_path, recorded={}, controller_factory=_FreshDispatchController)
    )

    assert case.result.ok is True
    assert len(case.controller.sent) == 1
    assert case.controller.command_reads == 3


def test_local_source_retained(tmp_path):
    """The single-host source form keeps its workspace binding."""
    manager, binding = _source(tmp_path)
    attempt = _attempt(manager, binding)
    assert attempt.local_source is True
    assert attempt.workspace == binding
    with pytest.raises(fleet_execution.FleetProtocolError):
        replace(attempt, placement=_placement_attempt().placement)


def test_private_result_follows_one_durable_input_and_pending_read(tmp_path):
    """Only matching terminal evidence can finish the admitted AgentJob."""
    case = asyncio.run(_protocol_case(tmp_path))
    assert case.result.ok is True
    assert case.result.value == "The worker's actual final answer."
    assert case.result.fleet_hold is None
    assert case.attempt.assignment["hmasRole"] == "task-agent"
    assert case.attempt.assignment["domain"] == "software"
    assert len(case.client.commands) == 1
    assert case.worker.reads == 2
    assert case.worker.terminal_sent
    assert list(case.files) == ["e" * 32 + ".json"]
    assert case.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations == ()


def test_private_result_accepts_a_retained_provider_container(tmp_path):
    """A long-lived agent container is retained while its completed turn is accepted."""
    case = asyncio.run(_protocol_case(tmp_path, provider_container=True))
    assert case.result.ok is True
    assert case.result.value == "The worker's actual final answer."
    assert case.result.fleet_hold is None
    assert case.worker.session["providerRetention"]["kind"] == "provider-container-retained"
    assert "containmentDisposal" not in case.worker.session
    assert case.worker.session["providerBackgroundCleanup"] == "confirmed_empty"
    assert case.worker.session["backgroundCleanup"] != "confirmed_empty"
    assert len(case.client.commands) == 1
    assert case.worker.reads == 2
    assert case.worker.terminal_sent
    assert case.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations == ()


def test_private_result_rejects_mixed_retention_and_disposal_evidence(tmp_path):
    """Retained provider evidence must not be paired with a claimed container disposal."""
    case = asyncio.run(
        _protocol_case(
            tmp_path,
            provider_container=True,
            mixed_lifecycle_evidence=True,
        )
    )
    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"


@pytest.mark.parametrize("stage", ["review", "planning"])
def test_matching_nonimplementation_admission_is_rejected_before_effects(tmp_path, stage):
    """Matching session ownership cannot authorize a different stage's model work."""
    case = asyncio.run(_protocol_case(tmp_path, assignment_stage=stage))
    assert case.client.record["stage"] == case.worker.session["stage"] == stage
    assert case.client.record["hmasRole"] == "task-agent"
    assert case.rejection == "fleet_implementation_admission_required"
    assert case.client.commands == []
    assert case.worker.calls == []
    assert case.worker.association is None
    assert case.files == {}
    assert case.manager._read_receipt(265, SourceLane.IMPLEMENTATION) == case.attempt.source_receipt


def test_ack_without_terminal_result_retains_the_fence(tmp_path):
    """An acknowledged input with an expired result deadline remains uncertain."""
    case = asyncio.run(_protocol_case(tmp_path, pending_only=True))
    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"
    assert len(case.client.commands) == 1
    assert case.worker.reads == 1
    assert not case.worker.terminal_sent
    assert case.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations


@pytest.mark.parametrize(
    "error", [ValueError("canonical task rejected input"), TimeoutError("input reply lost")]
)
def test_rejected_or_lost_input_reply_never_retries(tmp_path, error):
    """The durable attempt stays reserved without a second input submission."""
    case = asyncio.run(_protocol_case(tmp_path, command_error=error))
    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"
    assert len(case.client.commands) == 1
    assert case.worker.reads == 0
    assert case.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations


def test_association_lease_mismatch_stops_before_controller_input(tmp_path):
    """A replacement contained lease cannot consume the caller's old binding."""
    case = asyncio.run(_protocol_case(tmp_path, lease_digest="b" * 64))
    assert case.result.ok is False
    assert case.result.fleet_hold == "reconciliation_required"
    assert case.worker.association is not None
    assert case.client.commands == []
    assert case.worker.reads == 0
    assert case.manager._read_receipt(265, SourceLane.IMPLEMENTATION).obligations


def test_long_turn_budget_uses_bounded_private_attachment_requests(tmp_path):
    """An ordinary implementation budget fits the existing attachment's request limit."""
    case = asyncio.run(_protocol_case(tmp_path, turn_budget_s=1800))
    assert case.result.ok is True
    assert len(case.client.commands) == 1
    assert case.worker.terminal_sent
    assert case.worker.timeouts and max(case.worker.timeouts) <= 40


def test_private_final_answer_is_not_copied_to_generic_completion_events(tmp_path):
    """The normal stage receives its answer without publishing it as a diagnostic."""
    from hephaestus.automation.pipeline.coordinator_runtime import CoordinatorRuntime

    case = asyncio.run(_protocol_case(tmp_path))
    answer = "The worker's actual final answer."
    assert case.result.ok is True and case.result.value == answer
    fields = CoordinatorRuntime._job_result_event_fields(case.result)
    assert answer not in json.dumps(fields)
    assert fields["ok"] is True


def _fleet_coordinator(
    tmp_path,
    *,
    config_overrides=None,
    plan="Synthetic authenticated finalized plan.",
    source_repository="HomericIntelligence/Athena",
    host_requires_isolation=False,
):
    """Construct the normal coordinator and worker lanes with one admitted attempt."""
    from hephaestus.automation.pipeline.coordinator import Coordinator
    from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
    from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

    assert "fleet_executor" in inspect.signature(Coordinator).parameters, (
        "the normal Coordinator must accept the opt-in Fleet executor"
    )
    manager, binding = _source(tmp_path, source_repository=source_repository)
    attempt = _attempt(manager, binding, plan)
    config = PipelineConfig(
        org="HomericIntelligence",
        repos=["Athena"],
        issues=[265],
        loops=1,
        max_workers=1,
        parallel_repos=1,
        agent="codex",
        no_advise=True,
        enable_learn=False,
        run_pre_pr_tests=True,
        rate_guard_enabled=False,
        repo_roots={"Athena": binding.reusable_root},
        projects_dir=tmp_path,
    )
    config = replace(config, **(config_overrides or {}))
    loop = asyncio.new_event_loop()
    executor = fleet_execution.FleetExecutor(
        attempt,
        client=Mock(),
        loop=loop,
        private_spool=tmp_path / "unused-private-spool",
        worker_exchange=Mock(),
        plan_reader=Mock(),
    )
    try:
        with patch(
            "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
            return_value=host_requires_isolation,
        ):
            coordinator = Coordinator(
                config,
                github=FakeStageGitHub(),
                fleet_executor=executor,
                install_signals=False,
            )
    except Exception:
        loop.close()
        raise
    return coordinator, executor, manager, binding, loop


def test_normal_coordinator_supplies_fleet_executor_to_its_real_worker(tmp_path):
    """Production construction keeps the normal worker and GitHub job runner."""
    from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner

    coordinator, executor, _, _, loop = _fleet_coordinator(tmp_path)
    try:
        assert isinstance(coordinator.pool, WorkerPool)
        assert coordinator.pool._fleet_executor is executor
        assert isinstance(coordinator.pool._github_job_runner, PipelineGitHubJobRunner)
        assert coordinator.pool._host_capabilities is not None
    finally:
        coordinator._shutdown_pool()
        loop.close()


@pytest.mark.parametrize("hold", ["reconciliation_required", "new_admission_required"])
def test_coordinator_holds_without_stage_retry_or_source_cleanup(tmp_path, monkeypatch, hold):
    """A held attempt ends locally while the admitted workspace remains owned."""
    from hephaestus.automation.pipeline.jobs import JobHandle
    from hephaestus.automation.pipeline.routing import StageName
    from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
    from tests.unit.automation.pipeline.conftest import claim_test_item

    coordinator, executor, manager, binding, loop = _fleet_coordinator(tmp_path)
    item = WorkItem(
        repo="Athena",
        kind=ItemKind.ISSUE,
        issue=265,
        stage=StageName.IMPLEMENTATION,
        state="IMPLEMENT_WAIT",
        branch=executor.attempt.source_receipt.branch,
        worktree=str(binding.cwd),
        payload={
            "_impl_source_workspace": binding.to_dict(),
            "_impl_source_revision": binding.revision,
            "_impl_source_receipt": executor.attempt.source_receipt,
        },
    )
    job = replace(_job(binding), fleet_attempt=executor.attempt)
    handle = JobHandle(job=job, on_done_state="TEST_WAIT")
    before = manager._read_receipt(265, SourceLane.IMPLEMENTATION)
    callback = Mock()
    advance = Mock()
    monkeypatch.setattr(coordinator.stages[StageName.IMPLEMENTATION], "on_job_done", callback)
    monkeypatch.setattr(coordinator, "_run_item", advance)
    try:
        claim_test_item(coordinator, item)
        coordinator.in_flight[handle] = item
        coordinator.inflight_per_repo[item.repo] = 1
        coordinator._handle_completion(
            handle, JobResult(ok=False, error="fleet_result_unconfirmed", fleet_hold=hold)
        )
        callback.assert_not_called()
        advance.assert_not_called()
        assert item.stage is StageName.IMPLEMENTATION
        assert item.state == "IMPLEMENT_WAIT"
        assert item.result is not None and not item.result.passed
        assert hold in item.result.reason
        assert coordinator._all_idle()
        assert coordinator.live_work_count == 0
        assert coordinator._exit_code() == 1
        assert manager._read_receipt(265, SourceLane.IMPLEMENTATION) == before
        assert binding.cwd.is_dir()
        assert coordinator._active_preserved_worktrees() == [("Athena", 265, str(binding.cwd))]
        assert item.session_ids == {}
    finally:
        coordinator._shutdown_pool()
        loop.close()


@pytest.mark.parametrize(
    "overrides",
    [
        {"issues": [265, 266]},
        {"repos": ["Athena", "Odysseus"]},
        {"max_workers": 2},
        {"parallel_repos": 2},
        {"loops": 2},
        {"repo_source_factory": lambda _shutdown: iter(["Athena"])},
        {"enable_learn": True},
        {"no_advise": False},
        {"agent": "claude"},
        {"global_spec": AgentSpec(agent="codex", model="operator-selected-model")},
        {"implementer_spec": AgentSpec(agent="codex", model="operator-selected-model")},
        {"plan_reviewer_spec": AgentSpec(agent="codex", model="operator-selected-model")},
        {"prs": [17]},
        {"rebase": True},
        {"update_plan": True},
        {"force": True},
        {"dry_run": True},
        {"run_pre_pr_tests": False},
    ],
    ids=[
        "extra-issue",
        "extra-repo",
        "extra-worker",
        "parallel-repos",
        "extra-pass",
        "discovery",
        "learning",
        "advice",
        "wrong-provider",
        "model-override",
        "role-model-override",
        "fallback",
        "pr-intake",
        "rebase",
        "plan-update",
        "force",
        "dry-run",
        "tests-disabled",
    ],
)
def test_fleet_coordinator_rejects_unadmitted_work_configuration(tmp_path, overrides):
    """An opt-in run cannot broaden its admission or silently ignore execution choices."""
    created = []
    try:
        with pytest.raises(ValueError, match="fleet"):
            created.append(_fleet_coordinator(tmp_path, config_overrides=overrides))
    finally:
        for coordinator, _, _, _, loop in created:
            coordinator._shutdown_pool()
            loop.close()


_CODEX_ADAPTER_SELECTION = {
    "codex_isolation_adapter": "podman-linux",
    "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
    "codex_isolation_deployment_lock_sha256": "a" * 64,
}

_INCOMPLETE_CODEX_SELECTIONS = [
    {},
    {"codex_isolation_adapter": "podman-linux"},
    {"codex_isolation_deployment_lock": Path("/deployment/lock.json")},
    {"codex_isolation_deployment_lock_sha256": "a" * 64},
    {
        "codex_isolation_adapter": "podman-linux",
        "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
    },
    {
        "codex_isolation_adapter": "podman-linux",
        "codex_isolation_deployment_lock_sha256": "a" * 64,
    },
    {
        "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
        "codex_isolation_deployment_lock_sha256": "a" * 64,
    },
]
_INCOMPLETE_CODEX_SELECTION_IDS = [
    "no-selection",
    "adapter-only",
    "lock-only",
    "sha-only",
    "missing-sha",
    "missing-lock",
    "missing-adapter",
]


@pytest.mark.parametrize(
    "selection",
    _INCOMPLETE_CODEX_SELECTIONS,
    ids=_INCOMPLETE_CODEX_SELECTION_IDS,
)
def test_supported_fleet_host_rejects_incomplete_codex_selection(tmp_path, selection):
    """A supported Fleet host requires the complete Codex adapter selection."""
    with pytest.raises(ValueError, match="fleet_pipeline_provider_configuration_invalid"):
        _fleet_coordinator(
            tmp_path,
            config_overrides=selection,
            host_requires_isolation=True,
        )


def test_supported_fleet_host_accepts_complete_codex_selection(tmp_path):
    """A supported Fleet host accepts the complete Codex adapter selection."""
    coordinator, _, _, _, loop = _fleet_coordinator(
        tmp_path,
        config_overrides=_CODEX_ADAPTER_SELECTION,
        host_requires_isolation=True,
    )
    try:
        assert coordinator.config.codex_isolation_adapter == "podman-linux"
    finally:
        coordinator._shutdown_pool()
        loop.close()


@pytest.mark.parametrize(
    "selection",
    [*_INCOMPLETE_CODEX_SELECTIONS[1:], _CODEX_ADAPTER_SELECTION],
    ids=[*_INCOMPLETE_CODEX_SELECTION_IDS[1:], "complete"],
)
def test_unsupported_fleet_host_rejects_codex_selection(tmp_path, selection):
    """An unsupported Fleet host keeps the native-only provider rule."""
    with pytest.raises(ValueError, match="fleet_pipeline_provider_configuration_invalid"):
        _fleet_coordinator(
            tmp_path,
            config_overrides=selection,
            host_requires_isolation=False,
        )


def _public_route_setup(tmp_path, monkeypatch):
    """Supply a sealed plan through the existing GitHub read interface."""
    from hephaestus.automation.pipeline_github import PipelineGitHub
    from hephaestus.automation.state_labels import STATE_PLAN_GO
    from tests.unit.automation.test_finalized_plan_scope import _finalized_body

    monkeypatch.setattr(
        "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
        lambda *_args, **_kwargs: False,
    )
    route = getattr(fleet_pipeline_runner, "run_fleet_pipeline", None)
    assert callable(route), "Fleet needs a public async entry through the normal Coordinator"
    body = _finalized_body("## Files to Modify\n- `tracked.txt`")
    prototype, executor, manager, binding, loop = _fleet_coordinator(tmp_path, plan=body)
    config, attempt = prototype.config, executor.attempt
    prototype._shutdown_pool()
    loop.close()
    snapshot = {
        "number": 265,
        "state": "OPEN",
        "title": "Implement the admitted issue",
        "body": body,
        "bodyDigest": hashlib.sha256(body.encode()).hexdigest(),
        "labels": [{"name": STATE_PLAN_GO}],
    }
    monkeypatch.setattr(PipelineGitHub, "gh_issue_json", lambda self, number: dict(snapshot))
    return route, config, attempt, body, manager, binding


def test_public_async_route_uses_normal_coordinator_and_caller_owned_interfaces(
    tmp_path, monkeypatch
):
    """The supported entry supplies its real worker while preserving client loop ownership."""
    from hephaestus.automation.pipeline.coordinator import Coordinator

    route, config, attempt, body, _, _ = _public_route_setup(tmp_path, monkeypatch)
    observed = []
    client, exchange = Mock(), Mock()

    async def exercise():
        caller_loop = asyncio.get_running_loop()

        def run(coordinator):
            try:
                executor = coordinator.pool._fleet_executor
                assert isinstance(coordinator.pool, WorkerPool)
                assert executor.attempt is attempt
                assert executor.client is client
                assert executor.loop is caller_loop
                assert not coordinator._install_signals
                plan = executor.plan_reader()
                assert plan.finalized_body and plan.plan.plan_text == body
                observed.append(coordinator)
                return 7
            finally:
                coordinator._shutdown_pool()

        monkeypatch.setattr(Coordinator, "run", run)
        return await route(
            config,
            client=client,
            attempt=attempt,
            private_spool=tmp_path / "unused-private-spool",
            worker_exchange=exchange,
        )

    assert asyncio.run(exercise()) == 7
    assert len(observed) == 1
    client.aclose.assert_not_called()
    exchange.assert_not_called()


def test_public_route_reads_the_plan_from_the_shared_github_record(tmp_path, monkeypatch):
    """The runner gives one GitHub accessor to the executor and the coordinator."""
    github = SimpleNamespace(
        gh_issue_json=lambda _issue: {"body": "Issue body without a finalized plan."},
        discover_plan=lambda _issue: PlanDiscoveryResult.found("Record plan"),
    )
    built: dict[str, Any] = {}

    def run():
        return built["executor"].plan_reader().plan.plan_text

    coordinator = SimpleNamespace(run=run)

    def build(_config, *, fleet_executor, install_signals, github):
        assert not install_signals
        built["executor"] = fleet_executor
        built["github"] = github
        return coordinator

    monkeypatch.setattr(fleet_pipeline_runner, "validate_fleet_config", lambda *_args: None)
    monkeypatch.setattr(
        fleet_pipeline_runner,
        "_github_accessor",
        lambda _config: (github, lambda _repo, _root: github),
    )
    monkeypatch.setattr(fleet_pipeline_runner, "_build_pipeline_coordinator", build)
    attempt = SimpleNamespace(issue=265, repository="org/repo", local_source=True)

    result = asyncio.run(
        fleet_pipeline_runner.run_fleet_pipeline(
            SimpleNamespace(),
            client=Mock(),
            attempt=attempt,
            private_spool=tmp_path / "unused-private-spool",
            worker_exchange=Mock(),
        )
    )

    assert result == "Record plan"
    assert built["github"] is github


class _PlacementClient:
    """Controlled fleet-management client for the placement runner tests."""

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}

    async def fleet_command(self, kind, resource_id, operation, body):
        if operation == "start":
            session_id = body["targetId"]
            self._sessions[session_id] = {
                "sessionId": session_id,
                "workerId": body["workerId"],
                "poolId": "pool-1",
                "hostId": "laptop",
                "allocationId": "allocation-1",
                "generation": body["generation"],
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
        return {
            "schema": "hi/fleet/job/v1",
            "commandId": body["command"]["commandId"],
            "status": "pending",
        }

    async def fleet_get(self, kind, resource_id):
        if kind == "workers":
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
        if kind == "sessions":
            record = self._sessions.get(resource_id)
            return dict(record) if record is not None else None
        return None


class _PlacementChannel:
    async def prepare(self) -> None:
        return None

    async def write(self, *, reference, body, sha256, request_id) -> None:
        return None

    async def read(self, *, reference, sha256, consumer) -> bytes:
        return b""


class _CoordinatorStub:
    def __init__(self) -> None:
        pass

    def run(self):
        return 0


def _placement_config(tmp_path, **overrides):
    from hephaestus.automation.pipeline.coordinator_types import PipelineConfig

    config = PipelineConfig(
        org="HomericIntelligence",
        repos=["Athena"],
        issues=[265],
        scope=None,
        run_pre_pr_tests=True,
        pre_pr_test_argv=("uv", "run", "pytest", "tests", "-q"),
        projects_dir=tmp_path,
        repo_roots={},
        repo_state_roots={},
    )
    if overrides:
        from dataclasses import replace

        config = replace(config, **overrides)
    return config


def test_public_async_route_derives_the_configured_tests_command(tmp_path, monkeypatch):
    """The implementation intake carries the configured tests command."""
    config = _placement_config(tmp_path)
    attempt = _placement_attempt()
    built = {}

    def build(_config, *, fleet_executor, install_signals, github=None):
        built["executor"] = fleet_executor
        return _CoordinatorStub()

    monkeypatch.setattr(fleet_pipeline_runner, "validate_fleet_config", lambda *_args: None)
    monkeypatch.setattr(fleet_pipeline_runner, "_build_pipeline_coordinator", build)

    result = asyncio.run(
        fleet_pipeline_runner.run_fleet_pipeline(
            config,
            client=_PlacementClient(),
            attempt=attempt,
            channel=_PlacementChannel(),
            github_reader=None,
            reservation_paths=None,
            private_spool=tmp_path / "unused-private-spool",
            worker_exchange=Mock(),
        )
    )

    assert result == 0
    executor = built["executor"]
    assert executor.attempt is attempt
    assert executor._tests_command == "uv run pytest tests -q"
    assert executor._tests_command.strip()


def test_public_async_route_establishes_the_session_before_dispatch(tmp_path, monkeypatch):
    """The production runner establishes the session through the legacy intake."""
    config = _placement_config(tmp_path)
    attempt = _placement_attempt()
    built = {}

    def build(_config, *, fleet_executor, install_signals, github=None):
        built["executor"] = fleet_executor
        return _CoordinatorStub()

    monkeypatch.setattr(fleet_pipeline_runner, "validate_fleet_config", lambda *_args: None)
    monkeypatch.setattr(fleet_pipeline_runner, "_build_pipeline_coordinator", build)

    client = _PlacementClient()
    result = asyncio.run(
        fleet_pipeline_runner.run_fleet_pipeline(
            config,
            client=client,
            attempt=attempt,
            channel=_PlacementChannel(),
            github_reader=None,
            reservation_paths=None,
            private_spool=tmp_path / "unused-private-spool",
            worker_exchange=Mock(),
        )
    )

    assert result == 0
    executor = built["executor"]
    # The session identity is derived from the immutable command, never
    # blindly trusted — the runner establishes the real admitted session.
    expected_session = f"stage-{attempt.command_id}"
    assert executor._target_id == expected_session
    assert executor._target_id != attempt.command_id
    assert client._sessions[expected_session]["stage"] == "pipeline"


def test_async_route_cancellation_waits_for_the_owned_coordinator_thread(tmp_path, monkeypatch):
    """Cancellation signals the finite worker lifecycle and waits for its exit."""
    from hephaestus.automation.pipeline.coordinator import Coordinator

    route, config, attempt, _, manager, binding = _public_route_setup(tmp_path, monkeypatch)
    started, finished = threading.Event(), threading.Event()
    before = manager._read_receipt(265, SourceLane.IMPLEMENTATION)

    def run(coordinator):
        started.set()
        try:
            assert coordinator.worker_shutdown_event.wait(2), "cancel must interrupt owned work"
            assert coordinator.shutdown_event.is_set()
            return 130
        finally:
            coordinator._shutdown_pool()
            finished.set()

    monkeypatch.setattr(Coordinator, "run", run)

    async def exercise():
        task = asyncio.create_task(
            route(
                config,
                client=Mock(),
                attempt=attempt,
                private_spool=tmp_path / "unused-private-spool",
                worker_exchange=Mock(),
            )
        )
        assert await asyncio.to_thread(started.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert finished.is_set(), "a cancelled wrapper must not leave its writer thread running"

    asyncio.run(exercise())
    assert manager._read_receipt(265, SourceLane.IMPLEMENTATION) == before
    assert binding.cwd.is_dir()
