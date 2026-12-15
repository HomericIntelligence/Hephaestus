"""Planning stage on the control-side worker route."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from typing import Any

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.pipeline.stage_executor import (
    StageExecutor,
    StagePlacement,
    StageReceiptMissingError,
)
from hephaestus.automation.pipeline.stages import JobRequest, StageOutcome
from hephaestus.automation.pipeline.stages.implementation.implementation import (
    _commit_issue_metadata,
    build_implementation_prompt,
)
from hephaestus.automation.pipeline.stages.planning import PlanningStage
from hephaestus.automation.requirements_recovery import ATHENA_FINALIZED_PLAN_PREFIX
from hephaestus.fleet import stage_contract
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

_BASE = "a" * 40
_RESULT_REF = "f" * 32
_ISSUE = 265

_FINALIZED_BODY = (
    "## Files to Modify\n\n- `tracked.txt`\n\n## Why\n\nUse the reviewed plan.\n\n"
    f"{ATHENA_FINALIZED_PLAN_PREFIX}R={'a' * 64} P=123456789:{'b' * 64} "
    f"V=987654321:{'c' * 64} F={'d' * 64} -->"
)
_PLAIN_ISSUE_BODY = "plain issue text about a thing to change"


def _placement() -> StagePlacement:
    return StagePlacement(
        worker_id="worker-1",
        pool_id="pool-1",
        host="laptop",
        allocation_id="allocation-1",
        generation=1,
        workspace_key="ws-1",
        base_revision=_BASE,
    )


def _result_document(command: dict, body_reference: str) -> dict:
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
        "pullRequest": {
            "number": 101,
            "url": "https://github.com/HomericIntelligence/Athena/pull/101",
        },
        "changedPaths": ["tracked.txt"],
        "tests": None,
        "reasonCode": None,
        "message": None,
        "resultRef": body_reference,
    }
    result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
    return result


class _FakeChannel:
    """Async private channel: records prepared/written references."""

    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}
        self.prepares: list[str] = []
        self.writes: list[str] = []

    async def prepare(self) -> None:
        return None

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> None:
        self.writes.append(reference)
        self.bodies[reference] = body

    async def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        if reference not in self.bodies:
            raise KeyError(reference)
        return self.bodies[reference]


def _body_reference(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:32]


class _FakeController:
    """Async controller that auto-completes a submitted command."""

    def __init__(self, result_builder) -> None:
        self.submitted: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.commands: dict[str, dict] = {}
        self.result_builder = result_builder
        self.tests_command: str | None = None
        self.target_id: str | None = None

    async def submit_stage(
        self,
        command: Mapping[str, Any],
        *,
        tests_command: str | None = None,
        target_id: str | None = None,
        reservation_paths=(),
        pull_request=None,
        intent_digest: str | None = None,
    ) -> Mapping[str, Any]:
        self.submitted.append(dict(command))
        self.tests_command = tests_command
        self.target_id = target_id
        self.reservation_paths = tuple(reservation_paths)
        self.pull_request = pull_request
        command_id = command["commandId"]
        self.commands[command_id] = dict(command)
        receipt = {
            "schema": "hi/fleet/v1",
            "commandId": command_id,
            "status": "pending",
            "intentDigest": intent_digest,
        }
        self.receipts[command_id] = receipt
        return dict(receipt)

    async def read_stage(self, command_id: str) -> dict:
        if command_id not in self.receipts:
            raise StageReceiptMissingError(command_id)
        receipt = self.receipts[command_id]
        if receipt["status"] == "pending":
            result = self.result_builder(self.commands[command_id])
            receipt = {
                "schema": "hi/fleet/v1",
                "commandId": command_id,
                "status": "completed",
                "result": result,
            }
            self.receipts[command_id] = receipt
        return dict(receipt)


class _FakeFailedController(_FakeController):
    """Controller that records one terminal failed stage receipt."""

    async def read_stage(self, command_id: str) -> dict:
        if command_id not in self.receipts:
            raise StageReceiptMissingError(command_id)
        receipt = self.receipts[command_id]
        if receipt["status"] == "pending":
            receipt = {
                "schema": "hi/fleet/v1",
                "commandId": command_id,
                "status": "failed",
                "intentDigest": receipt.get("intentDigest"),
            }
            self.receipts[command_id] = receipt
        return dict(receipt)


def _executor(controller: _FakeController, channel: _FakeChannel) -> StageExecutor:
    return StageExecutor(
        controller=controller,
        channel=channel,
        loop=asyncio.get_running_loop(),
        poll_interval_s=0.0,
    )


async def _run_step(stage: PlanningStage, ctx: Any, item: Any) -> Any:
    return await asyncio.to_thread(stage.step, item, ctx)


def _make_worker_fixture(make_ctx, make_work_item, issue_body, worker_body, config_overrides=None):
    """Build the item, GitHub and worker-side fakes for one stage step."""
    github = FakeStageGitHub(issue_title="Implement the admitted issue", issue_body=issue_body)
    ctx = make_ctx(github=github, config_overrides=config_overrides)
    item = make_work_item(issue=_ISSUE, state="PLAN_WAIT")
    item.payload["issue_body"] = issue_body
    item.payload["issue_title"] = "Implement the admitted issue"
    item.payload["advise_findings"] = ""
    item.payload["issue_history"] = ""

    channel = _FakeChannel()
    result_ref = _body_reference(worker_body)
    channel.bodies[result_ref] = worker_body
    controller = _FakeController(lambda command: _result_document(command, result_ref))
    executor = _executor(controller, channel)
    item.payload["_stage_executor"] = executor
    item.payload["_stage_placement"] = _placement()
    return ctx, item, controller, channel, executor


def test_worker_path_records_verified_plan(make_ctx, make_work_item) -> None:
    """The sealed plan body is recorded only after the hash check passes."""

    async def exercise():
        ctx, item, controller, _channel, _ = _make_worker_fixture(
            make_ctx, make_work_item, _FINALIZED_BODY, _FINALIZED_BODY.encode()
        )
        result = await _run_step(PlanningStage(), ctx, item)
        return result, item, controller, ctx

    result, item, controller, ctx = asyncio.run(exercise())

    assert isinstance(result, StageOutcome)
    assert result.disposition.name == "ADVANCE"
    assert item.payload["_stage_plan_recorded"] is True
    plan_text = item.payload["plan_text"]
    assert plan_text == _FINALIZED_BODY
    assert item.payload["issue_body"] == _FINALIZED_BODY
    assert item.payload["_fleet_plan_sha256"] == hashlib.sha256(plan_text.encode()).hexdigest()
    assert item.payload["_fleet_plan_result_ref"] == _body_reference(_FINALIZED_BODY.encode())
    # GitHub receives the reference receipt, never the raw plan body.
    assert controller.submitted[0].get("promptSha256")
    assert "body" not in controller.submitted[0]
    assert controller.submitted[0]["stage"] == "planning"
    assert len(controller.submitted) == 1
    (receipt,) = ctx.github.comments[_ISSUE]
    assert _FINALIZED_BODY not in receipt
    assert '"resultRef"' in receipt
    assert '"plan_text"' not in receipt


def test_worker_path_records_fresh_plan(make_ctx, make_work_item) -> None:
    """A fresh planning command records the verified body hash."""
    worker_body = b"## Plan\n\nThe plan the worker generated.\n\n"

    async def exercise():
        ctx, item, controller, _channel, _ = _make_worker_fixture(
            make_ctx, make_work_item, _PLAIN_ISSUE_BODY, worker_body
        )
        result = await _run_step(PlanningStage(), ctx, item)
        return result, item, controller, ctx

    result, item, controller, ctx = asyncio.run(exercise())

    assert isinstance(result, StageOutcome)
    assert result.disposition.name == "ADVANCE"
    assert item.payload["_stage_plan_recorded"] is True
    assert item.payload["plan_text"] == worker_body.decode()
    # The issue requirements stay intact for the implementation prompt and
    # commit metadata; the plan travels in its own field.
    assert item.payload["issue_body"] == _PLAIN_ISSUE_BODY
    assert item.payload["_fleet_plan_sha256"] == hashlib.sha256(worker_body).hexdigest()
    assert item.payload["_fleet_plan_result_ref"] == _body_reference(worker_body)
    assert len(controller.submitted) == 1
    (receipt,) = ctx.github.comments[_ISSUE]
    assert worker_body.decode() not in receipt
    assert _body_reference(worker_body) in receipt
    assert '"digest"' in receipt
    assert '"bindingDigest"' in receipt
    prompt = build_implementation_prompt(
        _ISSUE,
        issue_title=item.payload["issue_title"],
        issue_body=item.payload["issue_body"],
    )
    assert _PLAIN_ISSUE_BODY in prompt
    assert _commit_issue_metadata(item) == (
        "Implement the admitted issue",
        _PLAIN_ISSUE_BODY,
    )


def test_worker_command_id_tracks_the_planning_intent(make_ctx, make_work_item) -> None:
    """A new planning attempt gets a new command ID; replay keeps the same one."""

    async def run_attempt(attempt: int) -> str:
        ctx, item, controller, _channel, _ = _make_worker_fixture(
            make_ctx, make_work_item, _PLAIN_ISSUE_BODY, b"## Plan\n\nA plan.\n\n"
        )
        item.attempts["plan"] = attempt
        result = await _run_step(PlanningStage(), ctx, item)
        assert isinstance(result, StageOutcome)
        return controller.submitted[0]["commandId"]

    first = asyncio.run(run_attempt(0))
    replay = asyncio.run(run_attempt(0))
    new_intent = asyncio.run(run_attempt(1))

    assert first == replay
    assert new_intent != first
    assert new_intent.endswith("-1")


def test_worker_failure_advances_the_planning_episode(make_ctx, make_work_item) -> None:
    """A terminal worker failure starts a new episode; replay keeps its ID."""

    async def fail_once():
        ctx, item, _controller, _channel, _ = _make_worker_fixture(
            make_ctx, make_work_item, _PLAIN_ISSUE_BODY, b"## Plan\n\nA plan.\n\n"
        )
        channel = _FakeChannel()
        controller = _FakeFailedController(lambda command: _result_document(command, _RESULT_REF))
        item.payload["_stage_executor"] = _executor(controller, channel)
        result = await _run_step(PlanningStage(), ctx, item)
        return result, item, controller, ctx

    first_result, first_item, first_controller, ctx = asyncio.run(fail_once())
    _replay_result, replay_item, replay_controller, _ = asyncio.run(fail_once())

    assert isinstance(first_result, StageOutcome)
    assert first_result.disposition.name == "FINISH_FAIL"
    assert "stage_failed" in str(first_result.note)
    assert first_item.attempts["plan"] == 1
    assert replay_item.attempts["plan"] == 1
    first_id = first_controller.submitted[0]["commandId"]
    replay_id = replay_controller.submitted[0]["commandId"]
    assert first_id == replay_id
    assert first_id.endswith("-0")

    async def next_intent():
        channel = _FakeChannel()
        controller = _FakeFailedController(lambda command: _result_document(command, _RESULT_REF))
        first_item.payload["_stage_executor"] = _executor(controller, channel)
        result = await _run_step(PlanningStage(), ctx, first_item)
        return result, controller

    next_result, next_controller = asyncio.run(next_intent())
    assert next_result.disposition.name == "FINISH_FAIL"
    next_id = next_controller.submitted[0]["commandId"]
    assert next_id != first_id
    assert next_id.endswith("-1")


def test_worker_path_refuses_plan_hash_mismatch(make_ctx, make_work_item) -> None:
    """A body that does not match the sealed plan is never recorded."""
    mismatch_body = b"A different body with the same channel reference"

    async def exercise():
        ctx, item, _controller, _channel, _ = _make_worker_fixture(
            make_ctx, make_work_item, _FINALIZED_BODY, mismatch_body
        )
        result = await _run_step(PlanningStage(), ctx, item)
        return result, item

    result, item = asyncio.run(exercise())

    assert isinstance(result, StageOutcome)
    assert result.disposition.name == "FINISH_FAIL"
    assert "plan_sha256_mismatch" in str(result.note)
    assert item.payload.get("_stage_plan_recorded") is not True
    assert not item.payload.get("plan_text")


def test_worker_path_reports_missing_placement(make_ctx, make_work_item) -> None:
    """A missing placement fails the command instead of dispatching it."""
    github = FakeStageGitHub(issue_title="Fresh issue", issue_body=_PLAIN_ISSUE_BODY)
    ctx = make_ctx(github=github)
    item = make_work_item(issue=_ISSUE, state="PLAN_WAIT")
    item.payload["issue_body"] = _PLAIN_ISSUE_BODY

    async def exercise():
        channel = _FakeChannel()
        controller = _FakeController(lambda command: _result_document(command, _RESULT_REF))
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        return await _run_step(PlanningStage(), ctx, item)

    result = asyncio.run(exercise())

    assert isinstance(result, StageOutcome)
    assert result.disposition.name == "FINISH_FAIL"
    assert "stage_placement" in str(result.note)


def test_worker_path_omitted_budget_uses_adaptive_ladder(make_ctx, make_work_item) -> None:
    """An omitted budget resolves through the adaptive ladder, not the stored default."""

    async def exercise(attempts):
        ctx, item, controller, _channel, _ = _make_worker_fixture(
            make_ctx,
            make_work_item,
            _PLAIN_ISSUE_BODY,
            b"## Plan\n\nA worker-generated plan.\n\n",
            config_overrides={"planner_timeout": None, "planner_timeout_explicit": False},
        )
        item.attempts["plan"] = attempts
        result = await _run_step(PlanningStage(), ctx, item)
        return result, controller

    # Attempt 1 (2700) and attempt 2 (3600) against an omitted ladder.
    for attempts, expected in [(1, 2700), (2, 3600)]:
        result, controller = asyncio.run(exercise(attempts))
        assert isinstance(result, StageOutcome)
        assert controller.submitted[0]["budgets"]["deadlineSeconds"] == expected


def test_worker_path_omitted_opencode_budget_stays_fixed(make_ctx, make_work_item) -> None:
    """An omitted OpenCode budget is the fixed 7200 s provider default."""

    async def exercise():
        ctx, item, controller, _channel, _ = _make_worker_fixture(
            make_ctx,
            make_work_item,
            _PLAIN_ISSUE_BODY,
            b"## Plan\n\nA worker-generated plan.\n\n",
            config_overrides={
                "planner_timeout": None,
                "planner_timeout_explicit": False,
                "global_spec": AgentSpec(agent="opencode2"),
                "planner_spec": AgentSpec(agent="opencode2"),
            },
        )
        item.attempts["plan"] = 2
        result = await _run_step(PlanningStage(), ctx, item)
        return result, controller

    result, controller = asyncio.run(exercise())

    assert isinstance(result, StageOutcome)
    assert controller.submitted[0]["budgets"]["deadlineSeconds"] == 7200
    assert controller.submitted[0]["budgets"]["testTimeoutSeconds"] == 7200


def test_worker_path_explicit_budget_wins(make_ctx, make_work_item) -> None:
    """An explicit budget is never replaced by the adaptive ladder."""

    async def exercise(explicit):
        ctx, item, controller, _channel, _ = _make_worker_fixture(
            make_ctx,
            make_work_item,
            _PLAIN_ISSUE_BODY,
            b"## Plan\n\nA worker-generated plan.\n\n",
            config_overrides={
                "planner_timeout": explicit,
                "planner_timeout_explicit": True,
            },
        )
        item.attempts["plan"] = 2
        result = await _run_step(PlanningStage(), ctx, item)
        return result, controller

    for explicit in (1800, 123):
        result, controller = asyncio.run(exercise(explicit))
        assert isinstance(result, StageOutcome)
        assert controller.submitted[0]["budgets"]["deadlineSeconds"] == explicit


def test_legacy_plan_job_path_unchanged(make_ctx, make_work_item) -> None:
    """Without an injected executor the normal plan job path is unchanged."""
    ctx = make_ctx()
    item = make_work_item(issue=4, state="PLAN_WAIT")
    item.payload["issue_title"] = "Retry failure"
    item.payload["issue_body"] = "The loop retries forever."

    result = PlanningStage().step(item, ctx)

    assert isinstance(result, JobRequest)
    assert result.on_done_state == "VERIFY"
