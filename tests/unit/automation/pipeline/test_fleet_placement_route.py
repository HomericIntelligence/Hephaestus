"""Drive the cross-host placement route through the normal coordinator.

The production intake seeds the worker-owned placement route: the planning
item carries the placement, planning completes through the worker route,
implementation runs through the admitted Fleet executor, and the
implementation publication advances straight to worker-owned review.
No host-A workspace is required. The legacy local-source route is left
unchanged (covered by its own coordinator-level tests).
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest.mock import patch

from hephaestus.automation.current_plan import read_current_plan
from hephaestus.automation.pipeline.coordinator import Coordinator
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.pipeline.fleet_execution import FleetAttempt, FleetExecutor
from hephaestus.automation.pipeline.github_jobs import GitHubJob, ReadCurrentPlanScopeRequest
from hephaestus.automation.pipeline.jobs import (
    AgentJob,
    JobHandle,
    JobResult,
)
from hephaestus.automation.pipeline.routing import StageName
from hephaestus.automation.pipeline.stage_executor import StagePlacement
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.automation.state_labels import STATE_PLAN_GO
from hephaestus.fleet import stage_contract
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub
from tests.unit.automation.test_finalized_plan_scope import _finalized_body

_BASE = "a" * 40
_REVIEW_HEAD = "c" * 40
_ISSUE = 265

_BODY = _finalized_body("## Files to Modify\n\n- `tracked.txt`")
_PLAN_BODY = b"## Files to Modify\n\n- `tracked.txt`\n\nfinalized plan\n"
_FINDINGS_BODY = (
    b'Looked at the change.\n\n```json\n{"verdict":"GO","summary":"ok","comments":[]}\n```'
)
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
        "mode": "placement",
        "repository": "HomericIntelligence/Athena",
        "issue": _ISSUE,
        "plan_sha256": hashlib.sha256(_BODY.encode()).hexdigest(),
        "command_id": "command-1",
        "idempotency_key": "key-1",
        "branch": "265-auto-impl",
        "reservation_paths": ("tracked.txt",),
        "placement": _placement(),
    }
    values.update(overrides)
    return FleetAttempt(**values)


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


class _FakeChannel:
    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}

    async def prepare(self) -> None:
        return None

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> None:
        self.bodies[reference] = body

    async def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        if reference not in self.bodies:
            raise KeyError(reference)
        return self.bodies[reference]


def _reference_for(command: dict, channel: _FakeChannel) -> str:
    stage = command.get("stage")
    if stage == "planning":
        body = _PLAN_BODY
    elif stage == "pr_review":
        body = _FINDINGS_BODY
    else:
        return ""
    reference = hashlib.sha256(body).hexdigest()[:32]
    channel.bodies[reference] = body
    return reference


def _result_document(command: dict, *, reference: str | None = None) -> dict:
    stage = command.get("stage")
    if stage == "implementation":
        head = _BASE
        branch = "265-auto-impl"
        pull_request = {"number": 101, "url": _PR_URL}
        changed_paths = ["tracked.txt"]
    elif stage == "pr_review":
        head = _REVIEW_HEAD
        branch = None
        pull_request = None
        changed_paths = []
    else:
        head = None
        branch = None
        pull_request = None
        changed_paths = []
    result = {
        "schema": stage_contract.RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": "completed",
        "stage": stage,
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": head,
        "branch": branch,
        "pullRequest": pull_request,
        "changedPaths": changed_paths,
        "tests": None,
        "reasonCode": None,
        "message": None,
        "resultRef": reference if stage != "implementation" else None,
    }
    result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
    return result


class _FakeClient:
    def __init__(self) -> None:
        self.commands: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.workers: dict[str, dict] = {}
        self._commands: dict[str, dict] = {}
        self._sessions: dict[str, dict] = {}
        self.channel: _FakeChannel | None = None

    def attach_channel(self, channel: _FakeChannel) -> None:
        self.channel = channel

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
                "host": "laptop",
                "allocationId": "allocation-1",
                "generation": body["generation"],
                "workspace": body["payload"]["workspace"],
                "stage": body["payload"]["stage"],
                "released": False,
                "admissionReserved": True,
                "activity": "unknown",
                "outcome": None,
                "issueRefs": body["payload"]["issueRefs"],
                "agentId": body["payload"]["agentId"],
                "taskId": body["payload"]["taskId"],
                "executionId": body["payload"]["executionId"],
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
        self._commands[command_id] = dict(body["command"])
        receipt = {"schema": "hi/fleet/job/v1", "commandId": command_id, "status": "pending"}
        self.receipts[command_id] = receipt
        return dict(receipt)

    async def fleet_get(self, kind: str, resource_id: str) -> dict | None:
        if kind == "commands":
            if resource_id not in self.receipts:
                return None
            receipt = self.receipts[resource_id]
            if receipt.get("status") == "pending":
                command = self._commands.get(resource_id) or {}
                if self.channel is not None:
                    receipt = _result_document(
                        command, reference=_reference_for(command, self.channel)
                    )
                else:
                    receipt = _result_document(command)
                self.receipts[resource_id] = receipt
                return dict(receipt)
            return dict(receipt)
        if kind == "workers":
            return self.workers.get(resource_id)
        if kind == "sessions":
            record = self._sessions.get(resource_id)
            return dict(record) if record is not None else None
        raise AssertionError(f"unexpected fleet_get: {kind}/{resource_id}")

    def seed_worker(self, worker_id: str, record: dict | None) -> None:
        if record is not None:
            self.workers[worker_id] = record


class _Reader:
    def __init__(self, *, head: str = _BASE, base: str = _BASE, body: str | None = None) -> None:
        self.head = head
        self.base = base
        self.body = body if body is not None else f"Summary\n\nCloses #{_ISSUE}\n"
        self._paths = ("tracked.txt",)

    def branch_head(self, repository: str, branch: str) -> str | None:
        return self.head

    def pull_request(self, repository: str, number: int) -> Mapping[str, Any] | None:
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
        return self._paths


def _complete_scope_reads(coordinator, pending):
    """Use the existing scope reader at its normal worker-result boundary."""
    for _ in range(3):
        if not pending or not isinstance(pending[0].job, GitHubJob):
            return
        handle = pending.pop(0)
        assert isinstance(handle.job.request, ReadCurrentPlanScopeRequest)
        receipt = PipelineGitHubJobRunner._read_current_plan_scope(
            handle.job.request, coordinator.github
        )
        coordinator._handle_completion(handle, JobResult(ok=True, value=receipt))
    raise AssertionError("the stage repeated its scope read without progressing")


def _deployment(tmp_path: Path, github: FakeStageGitHub):
    loop = asyncio.new_event_loop()
    # The placement route drives async coroutines through this loop; pump it in
    # a daemon thread exactly as the pipeline runner does with its main loop.
    pump = threading.Thread(target=loop.run_forever, daemon=True)
    pump.start()
    client = _FakeClient()
    client.seed_worker("worker-1", _worker_record())
    channel = _FakeChannel()
    client.attach_channel(channel)
    reader = _Reader()
    attempt = _attempt()
    executor = FleetExecutor(
        attempt,
        client=client,
        loop=loop,
        channel=channel,
        github_reader=reader,
        plan_reader=lambda: read_current_plan(_ISSUE, github),
        poll_interval_s=0.0,
        reservation_paths=("tracked.txt",),
        tests_command="pytest tests/unit/automation/pipeline",
    )
    session = asyncio.run_coroutine_threadsafe(executor.establish_session(), loop).result(timeout=5)
    executor._target_id = session
    config = PipelineConfig(
        org="HomericIntelligence",
        repos=["Athena"],
        issues=[_ISSUE],
        loops=1,
        max_workers=1,
        parallel_repos=1,
        agent="codex",
        no_advise=True,
        enable_learn=False,
        run_pre_pr_tests=True,
        rate_guard_enabled=False,
        repo_roots={"Athena": tmp_path},
        projects_dir=tmp_path,
    )
    with patch(
        "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
        return_value=False,
    ):
        coordinator = Coordinator(
            config,
            github=github,
            fleet_executor=executor,
            install_signals=False,
        )
    return coordinator, executor, client, channel, reader, loop, attempt


def _stop_loop(loop: asyncio.AbstractEventLoop) -> None:
    loop.call_soon_threadsafe(loop.stop)
    for _ in range(500):
        if not loop.is_running():
            break
        time.sleep(0.01)
    loop.close()


def test_placement_intake_seeds_the_worker_route(tmp_path, monkeypatch):
    """Placement intake binds the worker route without a host-A workspace."""
    github = FakeStageGitHub(
        labels=[STATE_PLAN_GO], issue_body=_BODY, issue_title="Implement the admitted issue"
    )
    (coordinator, _executor, _client, _channel, _reader, loop, attempt) = _deployment(
        tmp_path, github
    )
    try:
        entry = coordinator._seed_direct_issue_entry("Athena", _ISSUE, github=github)
        assert entry.stage is StageName.PLANNING
        item = coordinator._prepare_direct_item(entry, "Athena", _BASE)

        # Placement intake: never a local worktree; the placement is bound;
        # the issue body is admitted and sealed. The executor is resolved
        # fresh per command — nothing unpicklable rides the item.
        assert item.worktree == ""
        assert item.payload["_stage_placement"] is attempt.placement
        assert item.payload["_fleet_attempt_digest"] == attempt.binding_digest
        assert item.payload["_fleet_plan_sha256"] == attempt.plan_sha256
        assert "_stage_executor" not in item.payload
        assert item.result is None

        # The production setup seam builds a fresh executor per resolution.
        from hephaestus.automation.pipeline.stage_executor import resolve_stage_setup

        setup_first = resolve_stage_setup(item, coordinator._ctx_for(item))
        setup_second = resolve_stage_setup(item, coordinator._ctx_for(item))
        assert setup_first is not None
        assert setup_second is not None
        assert setup_first.executor is not setup_second.executor
    finally:
        coordinator._shutdown_pool()
        _stop_loop(loop)


def test_placement_route_advances_past_implementation_to_pr_review(tmp_path, monkeypatch):
    """The route reaches worker-owned PR review after publication."""
    github = FakeStageGitHub(
        labels=[STATE_PLAN_GO],
        issue_body=_BODY,
        issue_title="Implement the admitted issue",
        pr_review_context={
            "pr_head_sha": _REVIEW_HEAD,
            "pr_base_sha": _BASE,
            "pr_base_branch": "main",
            "pr_title": "Implementation",
            "pr_description": "d",
        },
    )
    (coordinator, executor, client, _channel, _reader, loop, _attempt_obj) = _deployment(
        tmp_path, github
    )
    pending, submitted = [], []

    def submit(job, on_done_state, **kwargs):
        handle = JobHandle(job=job, on_done_state=on_done_state)
        pending.append(handle)
        submitted.append(job)
        return handle

    monkeypatch.setattr(coordinator.pool, "submit", submit)
    try:
        item = coordinator._prepare_direct_item(
            coordinator._seed_direct_issue_entry("Athena", _ISSUE, github=github),
            "Athena",
            _BASE,
        )
        coordinator._push_item(item, item.stage, enter=True)
        for _ in range(8):
            coordinator._drain_queues()
            if any(getattr(handle.job, "descr", "") == "implement" for handle in pending):
                break
        _complete_scope_reads(coordinator, pending)
        implementation = next(
            handle for handle in pending if getattr(handle.job, "descr", "") == "implement"
        )
        job = implementation.job
        assert isinstance(job, AgentJob)
        assert job.descr == "implement"
        assert job.workspace is None
        assert job.fleet_attempt is executor.attempt

        # The worker owned publication: the PR exists in GitHub by the time
        # the control reconciles the job completion.
        github._open_pr = 101
        coordinator._handle_completion(implementation, JobResult(ok=True, value="PR #101"))

        # The placement route must advance to PR_REVIEW, not hold.
        assert item.stage is StageName.PR_REVIEW, item.result
        for _ in range(8):
            coordinator._drain_queues()
            if any(
                c.get("operation") == "run-stage" and "pr_review" in c["body"]["command"]["stage"]
                for c in client.commands
            ):
                break
        review_call = next(
            c
            for c in client.commands
            if c.get("operation") == "run-stage" and c["body"]["command"]["stage"] == "pr_review"
        )
        # The review command names the exact reviewed head, not the admitted base.
        assert review_call["body"]["command"]["baseRevision"] == _REVIEW_HEAD
        assert review_call["body"]["command"]["baseRevision"] != _BASE
        # The item adopts the worker-created PR.
        assert item.pr == 101
    finally:
        coordinator._shutdown_pool()
        _stop_loop(loop)


def test_fresh_planning_implementation_review_share_one_admitted_session(tmp_path, monkeypatch):
    """A fresh worker plan is sealed privately and drives implementation and exact-head review."""
    issue_body = "Fresh issue without a finalized plan."
    github = FakeStageGitHub(
        labels=[],
        issue_body=issue_body,
        issue_title="Implement the fresh issue",
        has_plan=False,
        pr_review_context={
            "pr_head_sha": _REVIEW_HEAD,
            "pr_base_sha": _BASE,
            "pr_base_branch": "main",
            "pr_head_branch": "265-auto-impl",
            "pr_title": "Implementation",
            "pr_description": "d",
            "pr_diff": "diff --git a/tracked.txt b/tracked.txt\n+new line\n",
        },
    )
    (coordinator, executor, client, channel, _reader, loop, _attempt_obj) = _deployment(
        tmp_path, github
    )
    executor.attempt = FleetAttempt(
        mode="placement",
        repository="HomericIntelligence/Athena",
        issue=_ISSUE,
        plan_sha256=hashlib.sha256(issue_body.encode()).hexdigest(),
        command_id="command-1",
        idempotency_key="key-1",
        branch="265-auto-impl",
        reservation_paths=("tracked.txt",),
        placement=_placement(),
    )
    pending, submitted = [], []

    def submit(job, on_done_state, **kwargs):
        handle = JobHandle(job=job, on_done_state=on_done_state)
        pending.append(handle)
        submitted.append(job)
        return handle

    monkeypatch.setattr(coordinator.pool, "submit", submit)
    try:
        item = coordinator._prepare_direct_item(
            coordinator._seed_direct_issue_entry("Athena", _ISSUE, github=github),
            "Athena",
            _BASE,
        )
        assert item.result is None, item.result
        coordinator._push_item(item, item.stage, enter=True)
        implementation = None
        for _ in range(30):
            coordinator._drain_queues()
            if pending and isinstance(pending[0].job, GitHubJob):
                _complete_scope_reads(coordinator, pending)
            implementation = next(
                (handle for handle in pending if getattr(handle.job, "descr", "") == "implement"),
                None,
            )
            if implementation is not None:
                break
        assert implementation is not None, item.result
        job = implementation.job
        assert isinstance(job, AgentJob)
        revised_plan = _PLAN_BODY.decode()
        # The plan travels in its own field; implementation receives the
        # admitted issue requirements.
        assert item.payload["plan_text"] == revised_plan
        assert job.prompt_kwargs["issue_body"] == issue_body
        assert job.fleet_attempt is executor.attempt
        assert job.fleet_attempt.plan_sha256 == hashlib.sha256(_PLAN_BODY).hexdigest()

        github._open_pr = 101
        outcome = executor.execute(
            job,
            job.cwd,
            deadline_s=time.monotonic() + 30,
            shutdown=threading.Event(),
        )
        assert outcome.ok, outcome.error
        coordinator._handle_completion(implementation, JobResult(ok=True, value=outcome.value))
        assert item.stage is StageName.PR_REVIEW, item.result

        for _ in range(20):
            coordinator._drain_queues()
            if any(
                "pr_review" in c["body"].get("command", {}).get("stage", "")
                for c in client.commands
            ):
                break
        run_stage = [c for c in client.commands if c["operation"] == "run-stage"]
        stages = [c["body"]["command"]["stage"] for c in run_stage]
        assert stages == ["planning", "implementation", "pr_review"]
        target_ids = {c["body"]["targetId"] for c in run_stage}
        assert len(target_ids) == 1
        assert target_ids != {None}
        assert (
            run_stage[1]["body"]["command"]["planSha256"] == hashlib.sha256(_PLAN_BODY).hexdigest()
        )
        review_command = run_stage[2]["body"]["command"]
        assert review_command["baseRevision"] == _REVIEW_HEAD
        review_prompt = channel.bodies[review_command["promptRef"]].decode()
        assert "diff --git a/tracked.txt b/tracked.txt" in review_prompt

        (receipt,) = github.comments[_ISSUE]
        assert revised_plan not in receipt
        assert '"resultRef"' in receipt
        assert item.payload["_fleet_plan_result_ref"] in receipt
        assert item.payload["_fleet_attempt_digest"] == executor.attempt.binding_digest
    finally:
        coordinator._shutdown_pool()
        _stop_loop(loop)
