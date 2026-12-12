"""Control-only stage executor: one immutable command, verified results."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

import pytest

from hephaestus.automation.pipeline.stage_executor import (
    StageExecutor,
    StagePlacement,
    StageProtocolError,
    StageReceiptMissingError,
    digest_for_body,
    reference_for_body,
)
from hephaestus.fleet import stage_contract

_BASE = "a" * 40
_ISSUE = 265
_REPOSITORY = "HomericIntelligence/Athena"
_PROMPT_BODY = b"BEGIN_TEST_ISSUE_BODY\nBuild the prompt body.\nEND_TEST_ISSUE_BODY"
_BUDGETS = {"deadlineSeconds": 30, "testTimeoutSeconds": 30, "maxTurns": 1}
_RESULT_REF = "f" * 32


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


def _command(
    executor: StageExecutor,
    *,
    stage: str = "planning",
    plan_sha256: str | None = None,
    branch: str | None = None,
    command_id: str = "command-1",
    idempotency_key: str = "key-1",
    placement: StagePlacement | None = None,
    budgets: dict | None = None,
    reference: str | None = None,
) -> dict:
    return executor.build_command(
        command_id=command_id,
        idempotency_key=idempotency_key,
        stage=stage,
        repository=_REPOSITORY,
        issue=_ISSUE,
        placement=placement if placement is not None else _placement(),
        prompt_reference=reference if reference is not None else reference_for_body(_PROMPT_BODY),
        prompt_sha256=digest_for_body(_PROMPT_BODY),
        plan_sha256=plan_sha256,
        branch=branch,
        budgets=budgets if budgets is not None else _BUDGETS,
    )


def _result(
    command: dict,
    *,
    outcome: str = "completed",
    body_reference: str | None = None,
    head_revision: str | None = None,
    branch: str | None = None,
    **overrides,
) -> dict:
    result: dict[str, Any] = {
        "schema": stage_contract.RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": outcome,
        "stage": command["stage"],
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": head_revision if head_revision is not None else _BASE,
        "branch": branch if branch is not None else "265-auto-impl",
        "pullRequest": (
            {"number": 101, "url": "https://github.com/HomericIntelligence/Athena/pull/101"}
            if outcome == "completed"
            else None
        ),
        "changedPaths": ["tracked.txt"] if outcome == "completed" else [],
        "tests": None,
        "reasonCode": None if outcome == "completed" else "provider_error",
        "message": None,
        "resultRef": body_reference,
    }
    result.update(overrides)
    if outcome == "completed":
        result["headRevision"] = head_revision if head_revision is not None else _BASE
        result["branch"] = branch if branch is not None else "265-auto-impl"
        result["pullRequest"] = {
            "number": 101,
            "url": "https://github.com/HomericIntelligence/Athena/pull/101",
        }
    result["sha256"] = stage_contract.digest({k: v for k, v in result.items() if k != "sha256"})
    return result


class _FakeChannel:
    """Async private object channel with scripted control."""

    def __init__(self) -> None:
        self.bodies: dict[str, bytes] = {}
        self.prepares = 0
        self.writes: list[tuple[str, str, str]] = []
        self.reads: list[tuple[str, str | None, str]] = []

    async def prepare(self) -> None:
        self.prepares += 1

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> None:
        self.writes.append((reference, sha256, request_id))
        self.bodies[reference] = body

    async def read(self, *, reference: str, sha256: str | None, consumer: str) -> bytes:
        self.reads.append((reference, sha256, consumer))
        if reference not in self.bodies:
            raise KeyError(reference)
        return self.bodies[reference]


def _store_body(channel: _FakeChannel, body: bytes) -> str:
    reference = reference_for_body(body)
    channel.bodies[reference] = body
    return reference


def _result_for_body(command: dict, channel: _FakeChannel, body: bytes, **overrides) -> dict:
    return _result(command, body_reference=_store_body(channel, body), **overrides)


class _FakeController:
    """Async controller with one recorded receipt per command ID."""

    def __init__(self) -> None:
        self.submitted: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.scripts: dict[str, list[dict]] = {}
        self.tests_command: str | None = None
        self.target_id: str | None = None

    async def submit_stage(
        self,
        command: dict,
        *,
        tests_command: str | None = None,
        target_id: str | None = None,
        reservation_paths=(),
        pull_request=None,
        intent_digest: str | None = None,
    ) -> dict:
        self.submitted.append(dict(command))
        self.tests_command = tests_command
        self.target_id = target_id
        self.reservation_paths = tuple(reservation_paths)
        self.pull_request = pull_request
        command_id = command["commandId"]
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
        script = self.scripts.pop(command_id, None)
        if script:
            receipt = script.pop(0)
            self.receipts[command_id] = receipt
            return dict(receipt)
        return dict(self.receipts[command_id])


def _executor(controller=None, channel=None):
    return StageExecutor(
        controller=controller if controller is not None else _FakeController(),
        channel=channel if channel is not None else _FakeChannel(),
        loop=asyncio.get_running_loop(),
        poll_interval_s=0.01,
    )


def _run(coro):
    """Run one coroutine with a private loop, like the FleetExecutor tests."""
    return asyncio.run(coro)


def test_placement_validates_identity() -> None:
    """Invalid identities are rejected."""
    with pytest.raises(StageProtocolError, match="worker_id"):
        StagePlacement(
            worker_id="bad id!",
            pool_id="p",
            host="h",
            allocation_id=None,
            generation=1,
            workspace_key="ws",
            base_revision=_BASE,
        )
    with pytest.raises(StageProtocolError, match="pool_id"):
        StagePlacement(
            worker_id="w",
            pool_id="bad id!",
            host="h",
            allocation_id=None,
            generation=1,
            workspace_key="ws",
            base_revision=_BASE,
        )
    with pytest.raises(StageProtocolError, match="host"):
        StagePlacement(
            worker_id="w",
            pool_id="p",
            host="",
            allocation_id=None,
            generation=1,
            workspace_key="ws",
            base_revision=_BASE,
        )
    with pytest.raises(StageProtocolError, match="generation"):
        StagePlacement(
            worker_id="w",
            pool_id="p",
            host="h",
            allocation_id=None,
            generation=0,
            workspace_key="ws",
            base_revision=_BASE,
        )
    with pytest.raises(StageProtocolError, match="workspace_key"):
        StagePlacement(
            worker_id="w",
            pool_id="p",
            host="h",
            allocation_id=None,
            generation=1,
            workspace_key="BAD_KEY",
            base_revision=_BASE,
        )
    with pytest.raises(StageProtocolError, match="base_revision"):
        StagePlacement(
            worker_id="w",
            pool_id="p",
            host="h",
            allocation_id=None,
            generation=1,
            workspace_key="ws",
            base_revision="nope",
        )
    with pytest.raises(StageProtocolError, match="allocation_id"):
        StagePlacement(
            worker_id="w",
            pool_id="p",
            host="h",
            allocation_id="bad id!",
            generation=1,
            workspace_key="ws",
            base_revision=_BASE,
        )


def test_placement_accepts_absent_allocation() -> None:
    """An absent allocation identifier is accepted."""
    placement = StagePlacement(
        worker_id="w",
        pool_id="p",
        host="laptop",
        allocation_id=None,
        generation=1,
        workspace_key="ws-1",
        base_revision=_BASE,
    )
    assert placement.allocation_id is None
    assert placement.to_dict()["allocationId"] is None
    assert placement.assignment_dict()["allocationId"] is None


def test_build_command_validates_placement_and_prompt() -> None:
    """Invalid placements are rejected."""

    async def exercise():
        executor = _executor()
        with pytest.raises(StageProtocolError, match="placement"):
            executor.build_command(
                command_id="command-1",
                idempotency_key="key-1",
                stage="planning",
                repository=_REPOSITORY,
                issue=_ISSUE,
                placement=None,
                prompt_reference="e" * 32,
                prompt_sha256=digest_for_body(_PROMPT_BODY),
                plan_sha256=None,
                branch=None,
                budgets=_BUDGETS,
            )

    asyncio.run(exercise())


def test_build_command_returns_validated_contract() -> None:
    """A valid command returns the validated contract document."""

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-1",
            idempotency_key="key-1",
            stage="planning",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference=reference_for_body(_PROMPT_BODY),
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch=None,
            budgets=_BUDGETS,
        )
        assert command["schema"] == stage_contract.STAGE_SCHEMA
        assert command["commandId"] == "command-1"
        assert command["stage"] == "planning"
        assert command["workspaceKey"] == "ws-1"
        assert command["baseRevision"] == _BASE
        assert command["promptRef"] == reference_for_body(_PROMPT_BODY)
        assert command["promptSha256"] == digest_for_body(_PROMPT_BODY)
        assert command["assignment"] == _placement().assignment_dict()
        assert command["budgets"] == _BUDGETS

    asyncio.run(exercise())


def test_build_command_rejects_bad_budgets() -> None:
    """Bad or incomplete budgets are rejected."""

    async def exercise():
        executor = _executor()
        with pytest.raises(StageProtocolError, match="budgets"):
            executor.build_command(
                command_id="command-1",
                idempotency_key="key-1",
                stage="planning",
                repository=_REPOSITORY,
                issue=_ISSUE,
                placement=_placement(),
                prompt_reference="e" * 32,
                prompt_sha256=digest_for_body(_PROMPT_BODY),
                plan_sha256=None,
                branch=None,
                budgets={"deadlineSeconds": 0, "testTimeoutSeconds": 30, "maxTurns": 1},
            )
        with pytest.raises(StageProtocolError, match="budgets"):
            executor.build_command(
                command_id="command-1",
                idempotency_key="key-1",
                stage="planning",
                repository=_REPOSITORY,
                issue=_ISSUE,
                placement=_placement(),
                prompt_reference="e" * 32,
                prompt_sha256=digest_for_body(_PROMPT_BODY),
                plan_sha256=None,
                branch=None,
                budgets={"deadlineSeconds": 30, "maxTurns": 1},
            )

    asyncio.run(exercise())


def test_publish_prompt_writes_body_under_deterministic_reference() -> None:
    """Prompt bodies are written under a deterministic reference."""

    async def exercise():
        channel = _FakeChannel()
        executor = _executor(channel=channel)
        reference = await asyncio.to_thread(executor.publish_prompt, _PROMPT_BODY)
        assert reference == reference_for_body(_PROMPT_BODY)
        assert reference_for_body(_PROMPT_BODY) == reference
        assert channel.prepares == 1
        assert channel.writes == [(reference, digest_for_body(_PROMPT_BODY), reference)]
        assert channel.bodies[reference] == _PROMPT_BODY

    asyncio.run(exercise())


def test_execute_runs_one_command_and_returns_verified_result() -> None:
    """A completed terminal receipt verifies against planSha256 and the digest."""
    channel = _FakeChannel()
    plan_body = b"The generated plan body."
    command_id = "command-1"
    # The result helper stores the body under its digest-bound reference.

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, channel)
        command = _command(
            executor,
            plan_sha256=digest_for_body(plan_body),
            command_id=command_id,
        )
        result_doc = _result_for_body(command, channel, plan_body, outcome="completed")
        receipt = {
            "schema": "hi/fleet/v1",
            "commandId": command_id,
            "status": "completed",
            "result": result_doc,
        }
        # Simulate the scripted transition: first the receipt reads pending,
        # then completed on the next read.
        controller.scripts[command_id] = [receipt]
        kwargs = {"deadline_s": time.monotonic() + 30, "shutdown": threading.Event()}
        outcome = await asyncio.to_thread(executor.execute, command, **kwargs)
        return outcome, controller

    outcome, controller = asyncio.run(exercise())
    assert outcome.stage == "planning"
    assert outcome.outcome == "completed"
    assert outcome.body == plan_body
    assert len(controller.submitted) == 1


def test_execute_refuses_a_second_execution() -> None:
    """One command ID, one intent: one executor executes once."""
    channel = _FakeChannel()
    # The result helper stores the body under its digest-bound reference.

    async def exercise():
        executor = _executor(channel=channel)
        command = _command(executor, stage="pr_review", command_id="command-2")
        executor.controller.scripts["command-2"] = [
            {
                "schema": "hi/fleet/v1",
                "commandId": "command-2",
                "status": "completed",
                "result": _result_for_body(command, channel, b"body", stage="pr_review"),
            }
        ]
        kwargs = {"deadline_s": time.monotonic() + 30, "shutdown": threading.Event()}
        outcome = await asyncio.to_thread(executor.execute, command, **kwargs)
        assert outcome.outcome == "completed"
        # A different command on the same executor is refused; the same
        # immutable command is reconciled without resubmitting.
        different = _command(executor, stage="pr_review", command_id="command-3")
        with pytest.raises(StageProtocolError, match="new_admission_required"):
            await asyncio.to_thread(executor.execute, different, **kwargs)
        reconciled = await asyncio.to_thread(executor.execute, command, **kwargs)
        assert reconciled.outcome == "completed"

    asyncio.run(exercise())


def test_resume_reads_recorded_receipt_and_never_resends() -> None:
    """A fresh executor resumes a recorded command without resubmitting."""
    channel = _FakeChannel()
    plan_body = b"The sealed plan body."
    # The result helper stores the body under its digest-bound reference.

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, channel)
        command = _command(executor, command_id="command-3", plan_sha256=digest_for_body(plan_body))
        result_doc = _result_for_body(command, channel, plan_body)
        # Simulate a recorded command: the controller owns the receipt already.
        controller.receipts["command-3"] = {
            "schema": "hi/fleet/v1",
            "commandId": "command-3",
            "status": "completed",
            "result": result_doc,
        }
        outcome = await asyncio.to_thread(
            executor.resume, command, deadline_s=time.monotonic() + 30, shutdown=threading.Event()
        )
        assert outcome.outcome == "completed"
        assert outcome.body == plan_body
        assert controller.submitted == []
        assert controller.receipts["command-3"]["status"] == "completed"

    asyncio.run(exercise())


def test_resume_never_resends_when_pending() -> None:
    """Pending and accepted receipts are read, never re-submitted."""

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, _FakeChannel())
        command = _command(executor, command_id="command-4")
        controller.receipts["command-4"] = {
            "schema": "hi/fleet/v1",
            "commandId": "command-4",
            "status": "pending",
        }
        # The command is pending but the scripted receipt never completes:
        # the wait must not resubmit, so the executor must exhaust its budget.
        with pytest.raises(StageProtocolError):
            await asyncio.to_thread(
                executor.resume,
                command,
                deadline_s=time.monotonic() + 0.01,
                shutdown=threading.Event(),
            )
        assert controller.submitted == []

    asyncio.run(exercise())


def test_failed_terminal_maps_to_reconciliation() -> None:
    """A failed terminal receipt is not resent."""

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, _FakeChannel())
        command = _command(executor, command_id="command-5")
        controller.receipts["command-5"] = {
            "schema": "hi/fleet/v1",
            "commandId": "command-5",
            "status": "failed",
        }
        with pytest.raises(StageProtocolError, match="stage_failed"):
            await asyncio.to_thread(
                executor.execute,
                command,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
            )
        assert controller.submitted == []  # resumed receipt is not resent

    asyncio.run(exercise())


def test_unknown_receipt_status_maps_to_reconciliation() -> None:
    """An unknown receipt status maps to reconciliation."""

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, _FakeChannel())
        command = _command(executor, command_id="command-6")
        controller.receipts["command-6"] = {
            "schema": "hi/fleet/v1",
            "commandId": "command-6",
            "status": "mysterious",
        }
        with pytest.raises(StageProtocolError, match="reconciliation_required"):
            await asyncio.to_thread(
                executor.resume,
                command,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
            )

    asyncio.run(exercise())


def test_resume_missing_receipt_is_refused() -> None:
    """A missing receipt is refused."""

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, _FakeChannel())
        command = _command(executor, command_id="command-7")
        with pytest.raises(StageProtocolError, match="resume_missing"):
            await asyncio.to_thread(
                executor.resume,
                command,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
            )

    asyncio.run(exercise())


def test_verification_rejects_plan_sha256_mismatch() -> None:
    """A plan body that does not match the sealed hash is rejected."""

    async def exercise():
        channel = _FakeChannel()
        plan_body = b"The sealed plan body."
        # The result helper stores the body under its digest-bound reference.
        executor = _executor(channel=channel)
        command = _command(
            executor,
            command_id="command-8",
            plan_sha256=digest_for_body(b"different body"),
        )
        result_doc = _result_for_body(command, channel, plan_body)
        with pytest.raises(StageProtocolError, match="plan_sha256_mismatch"):
            await asyncio.wait_for(
                asyncio.to_thread(
                    _sync_verify,
                    executor,
                    command,
                    result_doc,
                    deadline_s=time.monotonic() + 30,
                    shutdown=threading.Event(),
                ),
                timeout=10,
            )

    asyncio.run(exercise())


def test_verification_rejects_digest_mismatch() -> None:
    """A tampered result document is rejected."""

    async def exercise():
        channel = _FakeChannel()
        body = b"Findings body."
        executor = _executor(channel=channel)
        command = _command(executor, stage="pr_review", command_id="command-9")
        result_doc = _result_for_body(command, channel, body, head_revision="c" * 40)
        result_doc["sha256"] = "0" * 64
        with pytest.raises(StageProtocolError, match="result_invalid"):
            await asyncio.wait_for(
                asyncio.to_thread(
                    _sync_verify,
                    executor,
                    command,
                    result_doc,
                    deadline_s=time.monotonic() + 30,
                    shutdown=threading.Event(),
                ),
                timeout=10,
            )

    asyncio.run(exercise())


def test_verification_rejects_result_body_reference_mismatch() -> None:
    """A result body must belong to its immutable content reference."""

    async def exercise():
        channel = _FakeChannel()
        findings = b'{"verdict":"GO","summary":"ok","comments":[]}'
        channel.bodies[_RESULT_REF] = findings
        executor = _executor(channel=channel)
        command = _command(executor, stage="pr_review", command_id="command-9-ref")
        result_doc = _result(command, body_reference=_RESULT_REF, head_revision=_BASE)
        with pytest.raises(StageProtocolError, match="result_body_reference_mismatch"):
            await asyncio.wait_for(
                asyncio.to_thread(
                    _sync_verify,
                    executor,
                    command,
                    result_doc,
                    deadline_s=time.monotonic() + 30,
                    shutdown=threading.Event(),
                ),
                timeout=10,
            )

    asyncio.run(exercise())


def _sync_verify(executor, command, result, **kwargs):
    return executor.verify_completed(command, result, **kwargs)


def test_review_head_mismatch_is_rejected() -> None:
    """Findings bound to the wrong head are rejected."""

    async def exercise():
        channel = _FakeChannel()
        findings = b'{"verdict":"GO","summary":"ok","comments":[]}'
        executor = _executor(channel=channel)
        command = _command(executor, stage="pr_review", command_id="command-10")
        result_doc = _result_for_body(command, channel, findings, head_revision="c" * 40)
        with pytest.raises(StageProtocolError, match="review_head_mismatch"):
            await asyncio.wait_for(
                asyncio.to_thread(
                    _sync_verify,
                    executor,
                    command,
                    result_doc,
                    deadline_s=time.monotonic() + 30,
                    shutdown=threading.Event(),
                    expected_head=_BASE,
                ),
                timeout=10,
            )

    asyncio.run(exercise())


def test_review_head_match_passes() -> None:
    """Findings bound to the reviewed head pass."""

    async def exercise():
        channel = _FakeChannel()
        findings = b'{"verdict":"GO","summary":"ok","comments":[]}'
        # The result helper stores the body under its digest-bound reference.
        executor = _executor(channel=channel)
        command = _command(executor, stage="pr_review", command_id="command-11")
        result_doc = _result_for_body(command, channel, findings, head_revision=_BASE)
        outcome = await asyncio.wait_for(
            asyncio.to_thread(
                _sync_verify,
                executor,
                command,
                result_doc,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
                expected_head=_BASE,
            ),
            timeout=10,
        )
        assert outcome.outcome == "completed"
        assert outcome.body == findings

    asyncio.run(exercise())


def test_verify_publication_checks_github_record() -> None:
    """The control accepts an implementation result only from the GitHub record."""
    repository = _REPOSITORY

    class _Reader:
        def branch_head(self, repo, branch):
            return _BASE if branch == "265-auto-impl" else None

        def pull_request(self, repo, number):
            if number != 101:
                return None
            return {
                "state": "open",
                "base": _BASE,
                "headRefName": "265-auto-impl",
                "headRefOid": _BASE,
                "body": f"Summary\n\nCloses #{_ISSUE}\n",
            }

        def changed_paths(self, repo, number):
            return ("tracked.txt",)

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-12",
            idempotency_key="key-1",
            stage="implementation",
            repository=repository,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch="265-auto-impl",
            budgets=_BUDGETS,
        )
        result_doc = _result(
            command, outcome="completed", head_revision=_BASE, branch="265-auto-impl"
        )
        executor.verify_publication(
            command,
            result_doc,
            reader=_Reader(),
            reservation_paths=["tracked.txt"],
            expected_base=_BASE,
            expected_head=_BASE,
            number=101,
            issue=_ISSUE,
        )

    asyncio.run(exercise())


def test_verify_publication_accepts_an_advanced_base_ancestor() -> None:
    """A main advance after admission does not fail publication readback."""
    advanced_base = "f" * 40

    class _Reader:
        def branch_head(self, repo, branch):
            return _BASE

        def pull_request(self, repo, number):
            return {
                "state": "open",
                "base": advanced_base,
                "headRefName": "265-auto-impl",
                "headRefOid": _BASE,
                "body": f"Summary\n\nCloses #{_ISSUE}\n",
            }

        def is_ancestor(self, repo, ancestor, descendant):
            return (ancestor, descendant) == (_BASE, advanced_base)

        def changed_paths(self, repo, number):
            return ("tracked.txt",)

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-base-advance",
            idempotency_key="key-base-advance",
            stage="implementation",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch="265-auto-impl",
            budgets=_BUDGETS,
        )
        result_doc = _result(command, head_revision=_BASE, branch="265-auto-impl")
        executor.verify_publication(
            command,
            result_doc,
            reader=_Reader(),
            reservation_paths=["tracked.txt"],
            expected_base=_BASE,
            expected_head=_BASE,
            number=101,
            issue=_ISSUE,
        )

    asyncio.run(exercise())


def test_verify_publication_rejects_a_disjoint_base() -> None:
    """A PR base that does not descend from the admitted base is rejected."""
    advanced_base = "f" * 40

    class _Reader:
        def branch_head(self, repo, branch):
            return _BASE

        def pull_request(self, repo, number):
            return {
                "state": "open",
                "base": advanced_base,
                "headRefName": "265-auto-impl",
                "headRefOid": _BASE,
                "body": f"Summary\n\nCloses #{_ISSUE}\n",
            }

        def is_ancestor(self, repo, ancestor, descendant):
            return False

        def changed_paths(self, repo, number):
            return ("tracked.txt",)

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-base-disjoint",
            idempotency_key="key-base-disjoint",
            stage="implementation",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch="265-auto-impl",
            budgets=_BUDGETS,
        )
        result_doc = _result(command, head_revision=_BASE, branch="265-auto-impl")
        with pytest.raises(StageProtocolError, match="base_mismatch"):
            executor.verify_publication(
                command,
                result_doc,
                reader=_Reader(),
                reservation_paths=["tracked.txt"],
                expected_base=_BASE,
                expected_head=_BASE,
                number=101,
                issue=_ISSUE,
            )

    asyncio.run(exercise())


def test_verify_publication_rejects_missing_closes_line() -> None:
    """A PR without a Closes line is rejected."""

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-13",
            idempotency_key="key-1",
            stage="implementation",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch="265-auto-impl",
            budgets=_BUDGETS,
        )

        class _Reader:
            def branch_head(self, repo, branch):
                return _BASE

            def pull_request(self, repo, number):
                return {
                    "state": "open",
                    "base": _BASE,
                    "headRefName": "265-auto-impl",
                    "headRefOid": _BASE,
                    "body": "no closing line",
                }

            def changed_paths(self, repo, number):
                return ("tracked.txt",)

        result_doc = _result(command, head_revision=_BASE, branch="265-auto-impl")
        with pytest.raises(StageProtocolError, match="closes_line"):
            executor.verify_publication(
                command,
                result_doc,
                reader=_Reader(),
                reservation_paths=["tracked.txt"],
                expected_base=_BASE,
                expected_head=_BASE,
                number=101,
                issue=_ISSUE,
            )

    asyncio.run(exercise())


def test_verify_publication_rejects_changed_path_mismatch() -> None:
    """GitHub and worker changed-path evidence must agree exactly."""

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-15",
            idempotency_key="key-1",
            stage="implementation",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch="265-auto-impl",
            budgets=_BUDGETS,
        )

        class _Reader:
            def branch_head(self, repo, branch):
                return _BASE

            def pull_request(self, repo, number):
                return {
                    "state": "open",
                    "base": _BASE,
                    "headRefName": "265-auto-impl",
                    "headRefOid": _BASE,
                    "body": f"Closes #{_ISSUE}",
                }

            def changed_paths(self, repo, number):
                return ("other.txt",)

        result_doc = _result(
            command, head_revision=_BASE, branch="265-auto-impl", changedPaths=["tracked.txt"]
        )
        with pytest.raises(StageProtocolError, match="stage_publication_changed_paths_mismatch"):
            executor.verify_publication(
                command,
                result_doc,
                reader=_Reader(),
                reservation_paths=["tracked.txt"],
                expected_base=_BASE,
                expected_head=_BASE,
                number=101,
                issue=_ISSUE,
            )

    asyncio.run(exercise())


def test_verify_publication_rejects_path_outside_reservation() -> None:
    """A changed path outside the reservation is rejected."""

    async def exercise():
        executor = _executor()
        command = executor.build_command(
            command_id="command-14",
            idempotency_key="key-1",
            stage="implementation",
            repository=_REPOSITORY,
            issue=_ISSUE,
            placement=_placement(),
            prompt_reference="e" * 32,
            prompt_sha256=digest_for_body(_PROMPT_BODY),
            plan_sha256=None,
            branch="265-auto-impl",
            budgets=_BUDGETS,
        )

        class _Reader:
            def branch_head(self, repo, branch):
                return _BASE

            def pull_request(self, repo, number):
                return {
                    "state": "open",
                    "base": _BASE,
                    "headRefName": "265-auto-impl",
                    "headRefOid": _BASE,
                    "body": f"Closes #{_ISSUE}",
                }

            def changed_paths(self, repo, number):
                return ("other.txt",)

        result_doc = _result(
            command, head_revision=_BASE, branch="265-auto-impl", changedPaths=["other.txt"]
        )
        with pytest.raises(StageProtocolError, match="reservation"):
            executor.verify_publication(
                command,
                result_doc,
                reader=_Reader(),
                reservation_paths=["tracked.txt"],
                expected_base=_BASE,
                expected_head=_BASE,
                number=101,
                issue=_ISSUE,
            )

    asyncio.run(exercise())


def test_execute_rejects_changed_tests_command_for_same_command_id() -> None:
    """A read-first replay cannot change the admitted envelope and continue."""
    channel = _FakeChannel()
    plan_body = b"The generated plan body."

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, channel)
        command = _command(executor, plan_sha256=digest_for_body(plan_body))
        result_doc = _result_for_body(command, channel, plan_body)
        controller.scripts[command["commandId"]] = [
            {
                "schema": "hi/fleet/v1",
                "commandId": command["commandId"],
                "status": "completed",
                "result": result_doc,
            }
        ]
        kwargs = {"deadline_s": time.monotonic() + 30, "shutdown": threading.Event()}
        first = await asyncio.to_thread(
            executor.execute, command, tests_command="pytest first", **kwargs
        )
        assert first.outcome == "completed"
        with pytest.raises(StageProtocolError, match="stage_intent_mismatch"):
            await asyncio.to_thread(
                executor.execute, command, tests_command="pytest changed", **kwargs
            )
        assert len(controller.submitted) == 1

    asyncio.run(exercise())


def test_read_first_receipt_rejects_mismatched_envelope_digest() -> None:
    """A persisted receipt must authenticate tests and session intent before replay."""
    channel = _FakeChannel()
    plan_body = b"The generated plan body."

    async def exercise():
        controller = _FakeController()
        executor = _executor(controller, channel)
        command = _command(executor, plan_sha256=digest_for_body(plan_body))
        result_doc = _result_for_body(command, channel, plan_body)
        controller.receipts[command["commandId"]] = {
            "schema": "hi/fleet/v1",
            "commandId": command["commandId"],
            "status": "completed",
            "result": result_doc,
            "intentDigest": "0" * 64,
        }
        with pytest.raises(StageProtocolError, match="stage_intent_mismatch"):
            await asyncio.to_thread(
                executor.execute,
                command,
                deadline_s=time.monotonic() + 30,
                shutdown=threading.Event(),
                tests_command="pytest required",
                target_id="stage-admitted",
            )
        assert controller.submitted == []

    asyncio.run(exercise())


def test_verify_publication_accepts_github_uppercase_open() -> None:
    """GitHub's uppercase OPEN state is a valid open pull request."""

    async def exercise():
        executor = _executor()
        command = _command(executor, stage="implementation", branch="265-auto-impl")
        result_doc = _result(command, head_revision=_BASE, branch="265-auto-impl")

        class _Reader:
            def branch_head(self, repo, branch):
                return _BASE

            def pull_request(self, repo, number):
                return {
                    "state": "OPEN",
                    "base": _BASE,
                    "headRefName": "265-auto-impl",
                    "headRefOid": _BASE,
                    "body": f"Closes #{_ISSUE}",
                }

            def changed_paths(self, repo, number):
                return ("tracked.txt",)

        executor.verify_publication(
            command,
            result_doc,
            reader=_Reader(),
            reservation_paths=["tracked.txt"],
            expected_base=_BASE,
            expected_head=_BASE,
            number=101,
            issue=_ISSUE,
        )

    asyncio.run(exercise())


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("headRefName", "foreign-branch", "stage_publication_head_branch_mismatch"),
        ("headRefOid", "c" * 40, "stage_publication_head_oid_mismatch"),
    ],
)
def test_verify_publication_binds_pr_head_identity(field: str, value: str, reason: str) -> None:
    """The PR head branch and OID must equal the admitted implementation result."""

    async def exercise():
        executor = _executor()
        command = _command(executor, stage="implementation", branch="265-auto-impl")
        result_doc = _result(command, head_revision=_BASE, branch="265-auto-impl")

        class _Reader:
            def branch_head(self, repo, branch):
                return _BASE

            def pull_request(self, repo, number):
                document = {
                    "state": "OPEN",
                    "base": _BASE,
                    "headRefName": "265-auto-impl",
                    "headRefOid": _BASE,
                    "body": f"Closes #{_ISSUE}",
                }
                document[field] = value
                return document

            def changed_paths(self, repo, number):
                return ("tracked.txt",)

        with pytest.raises(StageProtocolError, match=reason):
            executor.verify_publication(
                command,
                result_doc,
                reader=_Reader(),
                reservation_paths=["tracked.txt"],
                expected_base=_BASE,
                expected_head=_BASE,
                number=101,
                issue=_ISSUE,
            )

    asyncio.run(exercise())
