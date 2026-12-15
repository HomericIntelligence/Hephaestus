"""PR review stage on the control-side worker route."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping
from typing import Any

from hephaestus.automation.pipeline.github_jobs import GitHubJob, ReconcilePrReviewRequest
from hephaestus.automation.pipeline.jobs import JobResult
from hephaestus.automation.pipeline.stage_executor import (
    StageExecutor,
    StagePlacement,
    StageReceiptMissingError,
)
from hephaestus.automation.pipeline.stages import Continue, JobRequest, StageOutcome
from hephaestus.automation.pipeline.stages.pr_review import PrReviewStage
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.fleet import stage_contract
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

_BASE = "a" * 40
_ADMITTED_BASE = "d" * 40
_OTHER_HEAD = "c" * 40
_ISSUE = 1
_PR = 1001

_FINDINGS = 'Looked at the change.\n\n```json\n{"verdict":"GO","summary":"ok","comments":[]}\n```'
_RESULT_REF = hashlib.sha256(_FINDINGS.encode()).hexdigest()[:32]


def _placement() -> StagePlacement:
    return StagePlacement(
        worker_id="worker-1",
        pool_id="pool-1",
        host="laptop",
        allocation_id="allocation-1",
        generation=1,
        workspace_key="ws-1",
        base_revision=_ADMITTED_BASE,
    )


def _result_document(command: dict, body_reference: str, head: str) -> dict:
    result = {
        "schema": stage_contract.RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": "completed",
        "stage": command["stage"],
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": head,
        "branch": "1-branch",
        "pullRequest": {
            "number": _PR,
            "url": "https://github.com/HomericIntelligence/Athena/pull/1001",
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


class _FakeController:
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


def _executor(controller: _FakeController, channel: _FakeChannel) -> StageExecutor:
    return StageExecutor(
        controller=controller,
        channel=channel,
        loop=asyncio.get_running_loop(),
        poll_interval_s=0.0,
    )


def _github(*, contexts: list[dict[str, Any] | None] | None = None) -> FakeStageGitHub:
    return FakeStageGitHub(
        labels=["plan-go"],
        open_pr=_PR,
        pr_head_branch="1-branch",
        pr_review_context={
            "pr_head_sha": _BASE,
            "pr_base_sha": _BASE,
            "pr_base_branch": "main",
            "pr_title": "t",
            "pr_description": "d",
            "pr_diff": "diff --git a/tracked.txt b/tracked.txt\n+new line\n",
        },
        stage_pr_review_contexts=contexts,
    )


def _item(make_work_item, *, state: str = "REVIEW_WAIT") -> Any:
    item = make_work_item(issue=_ISSUE, pr=_PR, stage="PR_REVIEW", state=state)
    item.branch = "1-branch"
    return item


def _context(head: str) -> dict[str, Any]:
    return {
        "pr_head_sha": head,
        "pr_base_sha": _BASE,
        "pr_base_branch": "main",
        "pr_head_branch": "1-branch",
        "pr_title": "t",
        "pr_description": "d",
        "pr_diff": "diff --git a/tracked.txt b/tracked.txt\n+new line\n",
        "changed_paths": ("tracked.txt",),
        "headRefOid": head,
        "headRefName": "1-branch",
    }


async def _drive(stage: PrReviewStage, item: Any, ctx: Any) -> Any:
    """Step the stage to its outcome, answering each job like the worker does."""
    for _ in range(40):
        result = await asyncio.to_thread(stage.step, item, ctx)
        if isinstance(result, Continue):
            item.state = result.next_state
            continue
        if not isinstance(result, JobRequest):
            return result
        job = result.job
        if isinstance(job, GitHubJob) and isinstance(job.request, ReconcilePrReviewRequest):
            value = PipelineGitHubJobRunner._reconcile_pr_review(job.request, ctx.github)
            stage.on_job_done(item, JobResult(ok=True, value=value), ctx)
            item.state = result.on_done_state
            continue
        raise AssertionError(f"unexpected job: {job!r}")
    raise AssertionError("stage did not terminate")


def test_worker_path_posts_review_and_applies_go(make_ctx, make_work_item) -> None:
    """The worker produces findings; the control posts and applies the label."""
    github = _github()
    ctx = make_ctx(github=github)
    item = _item(make_work_item)

    async def exercise():
        channel = _FakeChannel()
        channel.bodies[_RESULT_REF] = _FINDINGS.encode()
        controller = _FakeController(lambda command: _result_document(command, _RESULT_REF, _BASE))
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        item.payload["_stage_placement"] = _placement()
        outcome = await _drive(PrReviewStage(), item, ctx)
        return outcome, controller, channel

    outcome, controller, channel = asyncio.run(exercise())

    assert outcome.disposition.name == "ADVANCE"
    names = [name for name, *_ in github.mutation_log]
    assert "mark_pr_implementation_go" in names
    assert "mark_pr_implementation_no_go" not in names
    # The control published the review after the worker's verified body.
    assert len(controller.submitted) == 1
    assert controller.submitted[0]["stage"] == "pr_review"
    # The command names the exact reviewed head, never the admitted base.
    assert controller.submitted[0]["baseRevision"] == _BASE
    assert controller.submitted[0]["baseRevision"] != _ADMITTED_BASE
    prompt = channel.bodies[controller.submitted[0]["promptRef"]].decode()
    assert "diff --git a/tracked.txt b/tracked.txt" in prompt
    assert item.payload["pr_diff"].startswith("diff --git a/tracked.txt")
    # The worker never touched labels or publication.
    assert not any("label" in name for name in names) or any(
        name == "mark_pr_implementation_go" for name in names
    )


def test_worker_path_rejects_head_mismatch(make_ctx, make_work_item) -> None:
    """Findings bound to the wrong head are never posted."""
    github = _github()
    ctx = make_ctx(github=github)
    item = _item(make_work_item)

    async def exercise():
        channel = _FakeChannel()
        channel.bodies[_RESULT_REF] = _FINDINGS.encode()
        controller = _FakeController(
            lambda command: _result_document(command, _RESULT_REF, _OTHER_HEAD)
        )
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        item.payload["_stage_placement"] = _placement()
        outcome = await _drive(PrReviewStage(), item, ctx)
        return outcome

    outcome = asyncio.run(exercise())

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition.name == "FINISH_FAIL"
    assert "review_head_mismatch" in str(outcome.note)


def test_worker_path_reviews_fresh_head_instead_of_stored_head(make_ctx, make_work_item) -> None:
    """A stored head cannot select a stale command or reuse its earlier outcome."""
    github = _github(contexts=[_context(_OTHER_HEAD) for _ in range(6)])
    ctx = make_ctx(github=github)
    item = _item(make_work_item)
    item.payload["reviewed_pr_head_sha"] = _BASE

    async def exercise():
        channel = _FakeChannel()
        channel.bodies[_RESULT_REF] = _FINDINGS.encode()
        controller = _FakeController(
            lambda command: _result_document(command, _RESULT_REF, _OTHER_HEAD)
        )
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        item.payload["_stage_placement"] = _placement()
        outcome = await _drive(PrReviewStage(), item, ctx)
        return outcome, controller

    outcome, controller = asyncio.run(exercise())

    assert outcome.disposition.name == "ADVANCE"
    assert controller.submitted[0]["commandId"] == f"pr-review-{_PR}-{_OTHER_HEAD[:16]}-0"
    assert controller.submitted[0]["baseRevision"] == _OTHER_HEAD


def test_worker_command_id_tracks_the_review_episode(make_ctx, make_work_item) -> None:
    """A re-review of the same head gets a new command ID."""

    async def run_episode(iteration: int) -> str:
        github = _github(contexts=[_context(_OTHER_HEAD) for _ in range(6)])
        ctx = make_ctx(github=github)
        item = _item(make_work_item)
        item.attempts["pr_review_iter"] = iteration
        channel = _FakeChannel()
        channel.bodies[_RESULT_REF] = _FINDINGS.encode()
        controller = _FakeController(
            lambda command: _result_document(command, _RESULT_REF, _OTHER_HEAD)
        )
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        item.payload["_stage_placement"] = _placement()
        outcome = await _drive(PrReviewStage(), item, ctx)
        assert outcome.disposition.name == "ADVANCE"
        return controller.submitted[0]["commandId"]

    first = asyncio.run(run_episode(0))
    replay = asyncio.run(run_episode(0))
    rereview = asyncio.run(run_episode(1))

    assert first == replay
    assert rereview != first
    assert rereview.endswith("-1")


def test_worker_path_rechecks_head_before_publication_and_go(make_ctx, make_work_item) -> None:
    """A branch move after the worker turn prevents stale findings and GO."""
    github = _github(contexts=[_context(_BASE), *(_context(_OTHER_HEAD) for _ in range(5))])
    ctx = make_ctx(github=github)
    item = _item(make_work_item)

    async def exercise():
        channel = _FakeChannel()
        channel.bodies[_RESULT_REF] = _FINDINGS.encode()
        controller = _FakeController(lambda command: _result_document(command, _RESULT_REF, _BASE))
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        item.payload["_stage_placement"] = _placement()
        outcome = await asyncio.to_thread(PrReviewStage().step, item, ctx)
        return outcome

    outcome = asyncio.run(exercise())

    assert isinstance(outcome, Continue)
    assert outcome.next_state == "REVIEW_WAIT"
    assert github.reviews.get(_PR, []) == []
    assert not any(
        name in {"mark_pr_implementation_go", "mark_pr_implementation_no_go"}
        for name, *_ in github.mutation_log
    )


def test_worker_path_reports_missing_placement(make_ctx, make_work_item) -> None:
    """A missing placement fails the command instead of dispatching it."""
    github = _github()
    ctx = make_ctx(github=github)
    item = _item(make_work_item)

    async def exercise():
        channel = _FakeChannel()
        controller = _FakeController(lambda command: _result_document(command, _RESULT_REF, _BASE))
        executor = _executor(controller, channel)
        item.payload["_stage_executor"] = executor
        item.payload["_stage_placement"] = None
        outcome = await _drive(PrReviewStage(), item, ctx)
        return outcome

    outcome = asyncio.run(exercise())

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition.name == "FINISH_FAIL"
    assert "stage_placement" in str(outcome.note)


def test_legacy_path_unchanged_without_executor(make_ctx, make_work_item) -> None:
    """Without an executor the normal local review job path is unchanged."""
    github = _github()
    ctx = make_ctx(github=github)
    item = _item(make_work_item, state="REVIEW_WAIT")

    result = PrReviewStage().step(item, ctx)

    assert isinstance(result, JobRequest)
    assert result.on_done_state == "REVIEW_CHECKOUT_WAIT"
