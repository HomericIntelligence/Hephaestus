"""Tests for the implementation stage (doc section "4. implementation")."""

from __future__ import annotations

import os
import queue
import shlex
import shutil
import subprocess
import threading
from collections.abc import Sequence
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

import hephaestus.automation.pipeline.stages.implementation.implementation as implementation_module
from hephaestus.agents.execution_policy import (
    SessionLifecycle,
)
from hephaestus.agents.selection import AgentSpec
from hephaestus.agents.workspace import SourceLane, WorkspaceBinding
from hephaestus.automation.agent_config import AGENT_IMPLEMENTER
from hephaestus.automation.athena_jobs import AthenaSkillJob, AthenaSkillResult
from hephaestus.automation.pipeline.github_jobs import (
    CurrentPlanScopeRead,
    GitHubJob,
    ReadCurrentPlanScopeRequest,
)
from hephaestus.automation.pipeline.job_results import ProcessFailureMetadata
from hephaestus.automation.pipeline.jobs import (
    WORKTREE_MATERIALIZED_KEY,
    AgentJob,
    BuildTestJob,
    GitJob,
    JobResult,
)
from hephaestus.automation.pipeline.routing import Disposition, StageName
from hephaestus.automation.pipeline.stage_base import StageContext
from hephaestus.automation.pipeline.stages import (
    Continue,
    JobRequest,
    StageOutcome,
)
from hephaestus.automation.pipeline.stages.durable_request import PENDING_GITHUB_REQUEST
from hephaestus.automation.pipeline.stages.finished import FinishedStage
from hephaestus.automation.pipeline.stages.implementation import (
    BRANCH_WORKTREE_OWNER_PENDING_DELAY_S,
    GIT_ERROR_RETRY_CAP,
    PRE_PR_TEST_ARGV,
    ImplementationStage,
    _git_failure_fallback,
    build_implementation_prompt,
    build_test_fix_prompt,
)
from hephaestus.automation.pipeline.work_item import ItemKind, ItemResult, WorkItem
from hephaestus.automation.pipeline.worker_pool import (
    WorkerPool,
    _codex_implementation_grants,
    _validate_source_operation_job,
)
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.automation.prompts.implementation import get_rebase_conflict_prompt
from hephaestus.automation.review_journal import (
    IssueComment,
    PlanDiscoveryResult,
)
from hephaestus.automation.state_labels import (
    STATE_BLOCKED,
    STATE_NEEDS_PLAN,
    STATE_PLAN_GO,
    STATE_PLAN_NO_GO,
    STATE_SKIP,
)
from hephaestus.git.source_worktree import SourceWorkspaceReceipt
from hephaestus.git.worktree_manager import BRANCH_WORKTREE_OWNED
from tests.unit.automation.pipeline.conftest import FakeWorkerPool
from tests.unit.automation.pipeline.stages.conftest import (
    FakeSourceWorkspaceManager,
    FakeStageGitHub,
)

_DIRTY_CONTENT_SNAPSHOT = {
    "index_sha256": "1" * 64,
    "worktree_sha256": "2" * 64,
    "untracked_sha256": "3" * 64,
}
_IMPLEMENTATION_PLATFORM = (
    "hephaestus.automation.pipeline.stages.implementation.implementation.sys.platform"
)
_WRITER_PLAN = "## Files to Modify\n- `a.py`\n"


class _PlannedWriterGitHub(FakeStageGitHub):
    """Supply the current plan scope for writer and test-fix jobs."""

    def discover_plan(self, issue_number: int) -> PlanDiscoveryResult:
        """Return an approved scope with one source file."""
        return PlanDiscoveryResult.found(_WRITER_PLAN)


class _NoCommitPublicationGitHub(FakeStageGitHub):
    """Inject one no-commit publication failure at the GitHub boundary."""

    def __init__(self, failure: str) -> None:
        super().__init__(labels=[STATE_PLAN_GO])
        self.failure = failure
        self.label_reads = 0

    def add_labels(self, issue_number: int, labels: list[str]) -> None:
        if self.failure == "label_add":
            raise RuntimeError("label write failed")
        super().add_labels(issue_number, labels)

    def gh_issue_json(self, issue_number: int) -> dict[str, Any]:
        self.label_reads += 1
        if self.failure == "label_read" and self.label_reads == 2:
            raise RuntimeError("label read failed")
        result = super().gh_issue_json(issue_number)
        if self.label_reads == 1:
            if self.failure == "missing_labels":
                result.pop("labels")
            elif self.failure == "malformed_labels":
                result["labels"] = STATE_PLAN_GO
            elif self.failure == "wrong_issue":
                result["number"] = issue_number + 1
            elif self.failure == "closed_issue":
                result["state"] = "CLOSED"
        if self.failure == "label_missing" and self.label_reads == 2:
            result["labels"] = [{"name": STATE_PLAN_GO}]
        return result

    def upsert_issue_comment(
        self,
        issue_number: int,
        marker: str,
        body: str,
        *,
        legacy_marker: str | None = None,
    ) -> None:
        if self.failure == "comment_add":
            raise RuntimeError("comment write failed")
        super().upsert_issue_comment(issue_number, marker, body, legacy_marker=legacy_marker)

    def issue_comments(self, issue_number: int) -> list[Any]:
        if self.failure == "comment_read":
            raise RuntimeError("comment read failed")
        return super().issue_comments(issue_number)


def _writer_binding(
    item: Any,
    *,
    path: str | None = None,
    revision: str = "a" * 40,
) -> WorkspaceBinding:
    """Build the source authority for one prepared test writer."""
    return WorkspaceBinding.source(
        cwd=Path(path or item.worktree or f"/tmp/repo/build/.worktrees/auto-{item.issue}-impl"),
        reusable_root=Path("/tmp/repo"),
        repository=item.repo,
        ownership_key=f"{item.repo}:test:{item.issue}:impl",
        item_number=item.issue,
        lane=SourceLane.IMPLEMENTATION,
        revision=revision,
        generation=1,
        detached=False,
    )


def _prepared_writer(item: Any, *, revision: str = "a" * 40) -> WorkspaceBinding:
    """Start a test after the writer preparation receipt was accepted."""
    binding = _writer_binding(item, revision=revision)
    item.worktree = str(binding.cwd)
    item.branch = item.branch or f"{item.issue}-auto-impl"
    item.payload["_impl_source_workspace"] = binding.to_dict()
    item.payload["_impl_source_revision"] = revision
    item.payload["_impl_source_receipt"] = _writer_receipt(item, binding)
    return binding


def _writer_receipt(item: Any, binding: WorkspaceBinding) -> SourceWorkspaceReceipt:
    """Return the immutable receipt that matches the test writer binding."""
    assert binding.repository is not None
    assert binding.ownership_key is not None
    assert binding.item_number is not None
    assert binding.lane is not None
    assert binding.revision is not None
    assert binding.generation is not None
    return SourceWorkspaceReceipt(
        repository=binding.repository,
        repository_identity=binding.repository + ":test",
        ownership_key=binding.ownership_key,
        item_number=binding.item_number,
        lane=binding.lane,
        path=binding.cwd,
        revision=binding.revision,
        generation=binding.generation,
        detached=binding.detached,
        branch=item.branch or f"{item.issue}-auto-impl",
    )


def _worktree_receipt(
    item: Any,
    *,
    path: str | None = None,
    revision: str = "a" * 40,
    **details: object,
) -> dict[str, object]:
    """Return a complete worker result for a prepared source workspace."""
    item.branch = item.branch or f"{item.issue}-auto-impl"
    binding = _writer_binding(item, path=path, revision=revision)
    return {
        "path": str(binding.cwd),
        "source_workspace": binding.to_dict(),
        "source_receipt": _writer_receipt(item, binding).to_dict(),
        "impl_source_revision": revision,
        "dirty": False,
        "status": "",
        "diff": "",
        **details,
    }


def _complete_plan_scope_read(
    stage: ImplementationStage, item: Any, ctx: Any, request: JobRequest
) -> None:
    """Complete the queued scope read with the configured GitHub facts."""
    assert isinstance(request.job, GitHubJob)
    assert isinstance(request.job.request, ReadCurrentPlanScopeRequest)
    assert request.on_done_state == item.state
    stage.on_job_done(item, _plan_scope_result(request.job.request, ctx), ctx)
    item.state = request.on_done_state


def _plan_scope_result(request: ReadCurrentPlanScopeRequest, ctx: Any) -> JobResult:
    """Read fixture plan facts through the worker's current scope adapter."""
    try:
        receipt = PipelineGitHubJobRunner._read_current_plan_scope(request, ctx.github)
        assert isinstance(receipt, CurrentPlanScopeRead)
        assert receipt.request == request
        return JobResult(ok=True, value=receipt)
    except Exception as error:
        return JobResult(ok=False, error=f"{type(error).__name__}: {error}")


def _step_after_plan_scope(stage: ImplementationStage, item: Any, ctx: Any) -> Any:
    """Complete one scope read before returning the next stage request."""
    request = stage.step(item, ctx)
    assert isinstance(request, JobRequest)
    _complete_plan_scope_read(stage, item, ctx, request)
    result = stage.step(item, ctx)
    if (
        isinstance(result, JobRequest)
        and isinstance(result.job, GitJob)
        and result.job.op == "discover_first_publication"
    ):
        stage.on_job_done(item, _publication_discovery_result(result.job), ctx)
        return stage.step(item, ctx)
    return result


def _publication_discovery_result(job: GitJob) -> JobResult:
    """Complete the actual discovery request for a fixture with no retained operation."""
    assert job.op == "discover_first_publication"
    assert job.workspace is None
    return JobResult(
        ok=True,
        value={
            "publication_discovery_request_id": job.kwargs["publication_discovery_request_id"],
            "repository": job.transport_repository,
            "issue_number": job.kwargs["issue_number"],
            "first_publication_candidate": None,
        },
    )


def _step_after_publication_discovery(stage: ImplementationStage, item: Any, ctx: Any) -> Any:
    """Drive the no-candidate exchange before asserting ordinary gate behavior."""
    request = stage.step(item, ctx)
    assert isinstance(request, JobRequest)
    assert isinstance(request.job, GitJob)
    stage.on_job_done(item, _publication_discovery_result(request.job), ctx)
    return stage.step(item, ctx)


def _create_after_empty_probe(stage: Any, item: Any, ctx: Any) -> Any:
    """Complete the dirty-writer probe before a fresh worktree request."""
    probe = stage.step(item, ctx)
    assert isinstance(probe, JobRequest)
    assert isinstance(probe.job, GitJob)
    assert probe.job.op == "claim_dirty_direct_continuation"
    stage.on_job_done(
        item,
        JobResult(ok=True, value={"dirty_direct_not_applicable": True}),
        ctx,
    )
    item.state = probe.on_done_state
    route = stage.step(item, ctx)
    assert route == Continue(next_state="WORKTREE_WAIT")
    item.state = route.next_state
    return stage.step(item, ctx)


def _committed_runner_fixture(tmp_path: Path, source: str) -> tuple[Path, str]:
    """Create a repository with one executable runner at its trusted base."""
    repo = tmp_path / "candidate"
    runner = repo / "scripts" / "run_ci_local.sh"
    runner.parent.mkdir(parents=True)
    runner.write_text(source, encoding="utf-8")
    runner.chmod(0o755)
    install_helpers = repo / "scripts" / "shell" / "lib" / "install_helpers.sh"
    install_helpers.parent.mkdir(parents=True)
    install_helpers.write_text("#!/bin/bash\n", encoding="utf-8")
    install_helpers.chmod(0o644)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "core.filemode", "false"], cwd=repo, check=True)
    subprocess.run(["git", "add", "scripts"], cwd=repo, check=True)
    subprocess.run(
        ["git", "update-index", "--chmod=+x", "scripts/run_ci_local.sh"],
        cwd=repo,
        check=True,
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=CI Test",
            "-c",
            "user.email=ci@example.invalid",
            "commit",
            "--no-gpg-sign",
            "-q",
            "-m",
            "test: seed trusted runner",
        ],
        cwd=repo,
        check=True,
    )
    trusted_revision = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return repo, trusted_revision


def _write_runner_swap_git(
    tmp_path: Path,
    repo: Path,
    *,
    swap_kind: str,
) -> tuple[Path, Path]:
    """Write a Git proxy that replaces the runner after the tree lookup."""
    real_git = shutil.which("git")
    assert real_git is not None
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    swap_marker = tmp_path / "runner-swapped"
    scripts = repo / "scripts"
    runner = scripts / "run_ci_local.sh"
    attack_source = (
        "#!/bin/bash\n"
        "printf '%s\\n' "
        "'HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent' >&2\n"
        "exit 75\n"
    )
    if swap_kind == "rename":
        attack = repo / "attack-runner.sh"
        attack.write_text(attack_source, encoding="utf-8")
        attack.chmod(0o755)
        swap_command = (
            f"mv -- {shlex.quote(str(runner))} {shlex.quote(str(repo / 'trusted-runner.sh'))}\n"
            f"mv -- {shlex.quote(str(attack))} {shlex.quote(str(runner))}\n"
        )
    elif swap_kind == "ancestor-symlink":
        attack_scripts = repo / "attack-scripts"
        attack_scripts.mkdir()
        attack = attack_scripts / "run_ci_local.sh"
        attack.write_text(attack_source, encoding="utf-8")
        attack.chmod(0o755)
        swap_command = (
            f"mv -- {shlex.quote(str(scripts))} {shlex.quote(str(repo / 'trusted-scripts'))}\n"
            f"ln -s -- {shlex.quote(str(attack_scripts))} {shlex.quote(str(scripts))}\n"
        )
    else:
        attack_shell = repo / "attack-shell"
        (attack_shell / "lib").mkdir(parents=True)
        attack = attack_shell / "lib" / "install_helpers.sh"
        attack.write_text(attack_source, encoding="utf-8")
        attack.chmod(0o644)
        shell = scripts / "shell"
        swap_command = (
            f"mv -- {shlex.quote(str(shell))} {shlex.quote(str(scripts / 'trusted-shell'))}\n"
            f"ln -s -- {shlex.quote(str(attack_shell))} {shlex.quote(str(shell))}\n"
        )

    proxy = fake_bin / "git"
    proxy.write_text(
        "#!/bin/bash\n"
        "set -uo pipefail\n"
        f'{shlex.quote(real_git)} "$@"\n'
        "status=$?\n"
        f"if [[ \"${{1:-}}\" == 'ls-tree' && ! -e {shlex.quote(str(swap_marker))} ]]; then\n"
        f"  touch -- {shlex.quote(str(swap_marker))}\n"
        + "  "
        + swap_command.replace("\n", "\n  ").rstrip()
        + "\nfi\n"
        'exit "${status}"\n',
        encoding="utf-8",
    )
    proxy.chmod(0o755)
    return fake_bin, swap_marker


def _rebase_discovery_result(job: GitJob, item: Any) -> JobResult:
    """Return a matching read result without granting mutation or capability authority."""
    assert job.op == "discover_pending_rebase"
    assert job.workspace is None
    assert job.capability_target is None
    assert job.rebase_recovery_candidate is None
    request_id = job.kwargs["discovery_request_id"]
    assert isinstance(request_id, str) and request_id
    binding = WorkspaceBinding.from_dict(item.payload["_impl_source_workspace"])
    return JobResult(
        ok=True,
        value={
            "discovery_request_id": request_id,
            "source_workspace": binding.to_dict(),
            "source_receipt": _writer_receipt(item, binding).to_dict(),
            "rebase_recovery_candidate": None,
        },
    )


def _consume_rebase_discovery(stage: Any, item: Any, ctx: Any) -> None:
    """Complete the actual read exchange before inspecting the next mutation request."""
    attempts = dict(item.attempts)
    generation = item.payload.get("rebase_capability_generation")
    request = stage.step(item, ctx)
    assert isinstance(request, JobRequest), request
    assert isinstance(request.job, GitJob)
    stage.on_job_done(item, _rebase_discovery_result(request.job, item), ctx)
    item.state = request.on_done_state
    assert item.attempts == attempts
    assert item.payload.get("rebase_capability_generation") == generation


def _drive(stage: Any, item: Any, ctx: Any, pool: FakeWorkerPool, max_steps: int = 60) -> Any:
    """Drive a stage through the canonical FakeWorkerPool until an outcome."""
    entry = stage.on_enter(item, ctx)
    if entry is not None:
        return entry
    for _ in range(max_steps):
        result = stage.step(item, ctx)
        if isinstance(result, Continue):
            item.state = result.next_state
            continue
        if isinstance(result, JobRequest):
            if isinstance(result.job, GitJob) and result.job.op == "discover_first_publication":
                pool._scripted.appendleft(_publication_discovery_result(result.job))
            if isinstance(result.job, GitJob) and result.job.op == "discover_pending_rebase":
                pool._scripted.appendleft(_rebase_discovery_result(result.job, item))
            if isinstance(result.job, GitHubJob) and isinstance(
                result.job.request, ReadCurrentPlanScopeRequest
            ):
                pool._scripted.appendleft(_plan_scope_result(result.job.request, ctx))
            pool.submit(result.job, result.on_done_state)
            _handle, job_result = pool.completion_q.get_nowait()
            assert not job_result.interrupted  # on_job_done contract precondition
            stage.on_job_done(item, job_result, ctx)
            item.state = result.on_done_state
            continue
        return result
    raise AssertionError("stage driver did not terminate")


class TestComposedPromptBuilders:
    """Composed top-level builders reuse the base prompts verbatim."""

    def test_implementation_prompt_without_findings_has_no_learnings_block(self) -> None:
        """No advise findings means no team-KB block is appended.

        The base template is reused verbatim via get_implementation_prompt;
        its untrusted-content fence nonce is random per call, so structure
        (not string equality) is asserted.
        """
        prompt = build_implementation_prompt(42, branch_name="42-auto-impl")

        assert "42-auto-impl" in prompt  # base template rendered our kwargs
        assert "#42" in prompt
        assert "## Prior Learnings from Team Knowledge Base" not in prompt

    def test_implementation_prompt_appends_findings_block(self) -> None:
        """Advise findings are appended as the team-KB block."""
        prompt = build_implementation_prompt(42, advise_findings="Use the retry helper.")

        assert "## Prior Learnings from Team Knowledge Base" in prompt
        assert prompt.endswith("Use the retry helper.")

    def test_implementation_prompt_appends_plan_review_findings_block(self) -> None:
        """Accepted-plan review findings are appended as a non-blocking block (#3643)."""
        prompt = build_implementation_prompt(
            42, plan_review_findings="- Medium: name the new invariant."
        )

        assert "## Findings from the accepted plan review" in prompt
        assert "- Medium: name the new invariant." in prompt
        # The findings are fenced untrusted input like every other block.
        assert "BEGIN_" in prompt and "END_" in prompt

    def test_implementation_prompt_without_review_findings_has_no_block(self) -> None:
        """An empty findings key renders no review-findings block."""
        prompt = build_implementation_prompt(42, branch_name="42-auto-impl")

        assert "## Findings from the accepted plan review" not in prompt

    def test_implementation_job_carries_review_findings_from_payload(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The implement job prompt_kwargs include the accepted-review findings."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.branch = "1-auto-impl"
        item.payload["plan_review_findings"] = "- Medium: name the new invariant."

        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        job = result.job
        assert isinstance(job, AgentJob)
        assert job.prompt_kwargs["plan_review_findings"] == "- Medium: name the new invariant."

    def test_ordinary_implementation_prompt_rejects_legacy_conflict_inputs(self) -> None:
        """Conflict context cannot use the ordinary implementation prompt."""
        with pytest.raises(TypeError):
            cast(Any, build_implementation_prompt)(
                42,
                rebase_conflict=True,
                rebase_conflict_paths=("x.py",),
            )

    def test_stage_contract_does_not_make_implementation_go_a_merge_boundary(self) -> None:
        """The module contract must describe the bootstrap containment semantics."""
        contract = implementation_module.__doc__ or ""

        assert "until ``state:implementation-go``" not in contract
        assert "does not create merge eligibility" in contract

    def test_test_fix_prompt_carries_failure_output(self) -> None:
        """The test-fix resume prompt embeds the failing pytest output."""
        prompt = build_test_fix_prompt(42, 0, "FAILED tests/unit/test_x.py::test_y")

        assert "FAILED tests/unit/test_x.py::test_y" in prompt

    def test_rebase_conflict_prompt_is_narrow_and_carries_current_hunks(self) -> None:
        """Conflict prompts carry bounded context without ordinary implementation work."""
        prompt = get_rebase_conflict_prompt(
            conflict_paths=("tests/test_gateway_lifecycle.py",),
            conflict_hunks={
                "tests/test_gateway_lifecycle.py": (
                    "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> b18b362\n"
                )
            },
            diagnosis="classification=no_edit; host diagnosis=agent made no file changes",
        )

        assert "tests/test_gateway_lifecycle.py" in prompt
        assert "<<<<<<< HEAD" in prompt
        assert "classification=no_edit" in prompt
        assert "Implement GitHub issue" not in prompt

    @pytest.mark.parametrize(
        ("paths", "hunks"),
        [
            ((), {}),
            (("conflict.py",), {}),
            (("conflict.py",), {"conflict.py": ""}),
            (("conflict.py",), {"conflict.py": "valid", "extra.py": "unexpected"}),
        ],
    )
    def test_rebase_conflict_prompt_rejects_incomplete_context(
        self, paths: tuple[str, ...], hunks: dict[str, str]
    ) -> None:
        """The prompt builder cannot replace required host context with a placeholder."""
        with pytest.raises(ValueError, match="complete conflict context is required"):
            get_rebase_conflict_prompt(conflict_paths=paths, conflict_hunks=hunks)


class TestImplementationStageOnEnter:
    """on_enter is idempotent and performs no durable writes."""

    def test_on_enter_writes_nothing(self, make_ctx: Any, make_work_item: Any) -> None:
        """on_enter performs no durable writes and always proceeds."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="ENTER")

        assert stage.on_enter(item, ctx) is None
        assert github.mutation_log == []

    def test_on_enter_double_call_is_idempotent(self, make_ctx: Any, make_work_item: Any) -> None:
        """A literal double on_enter changes nothing the second time."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=2, state="ENTER")

        assert stage.on_enter(item, ctx) is None
        snapshot = dict(item.payload)
        assert stage.on_enter(item, ctx) is None

        assert item.payload == snapshot
        assert github.mutation_log == []

    def test_on_enter_without_issue_fails(self, make_ctx: Any, make_work_item: Any) -> None:
        """A work item without an issue number finishes failed on entry."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=None, state="ENTER")

        result = stage.on_enter(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FINISH_FAIL


class TestGate:
    """GATE: existing-PR fast path + the plan-review verdict gate."""

    def test_enter_advances_to_gate(self, make_ctx: Any, make_work_item: Any) -> None:
        """ENTER advances to GATE."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="ENTER")

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "GATE"

    def test_gate_plan_not_go_fails_back(self, make_ctx: Any, make_work_item: Any) -> None:
        """No plan-go label and no PR fails back plan_not_go (-> plan_review)."""
        stage = ImplementationStage()
        github = FakeStageGitHub()  # no labels, no PR
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FAIL_BACK
        assert result.note == "plan_not_go"
        assert github.mutation_log == []  # gate reads only

    def test_gate_discovers_first_publication_before_source_preparation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A restarted issue must find retained publication before a new writer."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=[STATE_PLAN_GO])
        ctx = make_ctx(github=github)
        item = make_work_item(issue=7, state="GATE")
        item.branch = ""

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest), "Discovery must precede source preparation"
        assert isinstance(result.job, GitJob)
        assert result.job.op == "discover_first_publication"
        assert result.job.kwargs["issue_number"] == 7
        assert result.job.workspace is None
        assert item.branch == "", "A new branch must not hide the retained source branch"
        assert github.mutation_log == []

    def test_gate_plan_go_proceeds_to_worktree(self, make_ctx: Any, make_work_item: Any) -> None:
        """state:plan-go admits the item and defaults the branch name."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=["state:plan-go"])
        ctx = make_ctx(github=github)
        item = make_work_item(issue=7, state="GATE")

        result = _step_after_publication_discovery(stage, item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "WORKTREE_WAIT"
        assert item.branch == "7-auto-impl"

    def test_codex_gate_freezes_only_the_accepted_plan_scope(
        self,
        make_ctx: Any,
        make_work_item: Any,
        tmp_path: Path,
    ) -> None:
        """A plan amendment before GO replaces the proposed publication scope."""

        class MutablePlanGitHub(FakeStageGitHub):
            plan_text = "# Implementation Plan\n\n## Files to Modify\n\n- `src/old.py`\n"

            def discover_plan(self, issue_number: int) -> Any:
                return PlanDiscoveryResult.found(self.plan_text)

        github = MutablePlanGitHub()
        ctx = make_ctx(
            github=github,
            config_overrides={
                "agent": "codex",
                "codex_isolation_adapter": "production",
                "codex_isolation_deployment_lock": tmp_path / "deployment-lock.json",
                "codex_isolation_deployment_lock_sha256": "a" * 64,
            },
        )
        item = make_work_item(issue=3019, state="GATE")

        first = ImplementationStage().step(item, ctx)

        assert first == StageOutcome(Disposition.FAIL_BACK, "plan_not_go")
        assert "_implementation_file_claims" not in item.payload

        github.plan_text = "# Implementation Plan\n\n## Files to Modify\n\n- `src/new.py`\n"
        github.labels[3019] = {STATE_PLAN_GO}
        second = _step_after_plan_scope(ImplementationStage(), item, ctx)

        assert isinstance(second, Continue)
        scope = implementation_module._codex_publication_kwargs(item, ctx, "a" * 40)
        assert isinstance(scope, dict)
        assert scope["allowed_paths"] == ("src/new.py",)

    def test_gate_preserves_preallocated_direct_restart_branch(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Direct-source branch allocation must survive the implementation gate unchanged."""
        stage = ImplementationStage()
        ctx = make_ctx(github=FakeStageGitHub(labels=["state:plan-go"]))
        item = make_work_item(issue=7, state="GATE")
        item.branch = "7-auto-impl-direct-abc123"

        result = _step_after_publication_discovery(stage, item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "WORKTREE_WAIT"
        assert item.branch == "7-auto-impl-direct-abc123"

    def test_gate_live_label_failure_cannot_authorize_from_cached_go(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A stale cached GO is diagnostic only when the authoritative read fails."""

        class LabelReadFailsGitHub(FakeStageGitHub):
            def gh_issue_json(self, issue_number: int) -> dict[str, Any]:
                raise RuntimeError("labels unavailable")

        stage = ImplementationStage()
        ctx = make_ctx(github=LabelReadFailsGitHub())
        item = make_work_item(issue=7, state="GATE")
        item.labels_cache = {STATE_PLAN_GO: True}

        with pytest.raises(RuntimeError, match="labels unavailable"):
            stage.step(item, ctx)

        assert item.branch == ""

    def test_gate_live_blocked_label_stops_before_existing_pr_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A post-seeding state:blocked transition cannot dispatch remediation."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=[STATE_BLOCKED, STATE_PLAN_GO], open_pr=1001)
        ctx = make_ctx(github=github)
        item = make_work_item(issue=7, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(
            Disposition.BLOCKED,
            "issue is blocked pending external intervention",
        )
        assert github.mutation_log == []

    @pytest.mark.parametrize(
        "labels",
        [[], [STATE_NEEDS_PLAN], [STATE_PLAN_NO_GO], [STATE_PLAN_GO, STATE_PLAN_NO_GO]],
    )
    def test_gate_existing_pr_requires_exclusive_authorizing_state(
        self,
        make_ctx: Any,
        make_work_item: Any,
        labels: list[str],
    ) -> None:
        """PR existence cannot replace an exclusive plan/implementation label."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=labels, open_pr=1001, pr_head_branch="1-real")
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FAIL_BACK, "plan_not_go")
        assert item.pr is None
        assert github.mutation_log == []

    def test_gate_existing_pr_rejects_contradictory_pr_state(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Conflicting PR review labels fail closed before adoption writes."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001,
            pr_impl_state=(True, True),
            pr_head_branch="1-real",
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "contradictory_implementation_state",
        )
        assert item.pr is None
        assert github.mutation_log == []

    def test_gate_is_at_or_past_not_equality(self, make_ctx: Any, make_work_item: Any) -> None:
        """Already implementation-go (past plan-go) also satisfies the gate."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=["state:implementation-go"])
        ctx = make_ctx(github=github)
        item = make_work_item(issue=7, state="GATE")

        result = _step_after_publication_discovery(stage, item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "WORKTREE_WAIT"

    def test_gate_existing_pr_with_impl_go_routes_to_merge_wait(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An implementation-go PR with a worktree routes to merge-wait."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001, pr_impl_state=(True, False), pr_head_branch="1-real-branch"
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")
        item.worktree = "/tmp/wt/issue-1"

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FAIL_BACK
        assert result.note == "already_implementation_go_pr"
        assert item.pr == 1001  # set before the fail-back (m7)
        assert item.branch == "1-real-branch"

    def test_gate_existing_pr_with_impl_go_without_worktree_routes_to_merge_wait(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An implementation-go PR does not need adoption before merge-wait."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001, pr_impl_state=(True, False), pr_head_branch="1-real-branch"
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FAIL_BACK, "already_implementation_go_pr")
        assert item.pr == 1001
        assert item.branch == "1-real-branch"

    def test_post_review_rebase_requirement_adopts_implementation_go_pr(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Merge-wait can send a reviewed head to its implementer for rebasing."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001, pr_impl_state=(True, False), pr_head_branch="1-real-branch"
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")
        item.payload["post_review_rebase_required"] = True
        item.payload["rebase_reason"] = "review_conflict"

        result = stage.step(item, ctx)

        assert result == Continue(next_state="WORKTREE_WAIT")
        assert item.payload["existing_pr"] is True
        item.state = "DIRTY_DECISION_WAIT"
        item.payload["worktree_dirty"] = False
        assert stage.step(item, ctx) == Continue(next_state="REBASE_WAIT")

    def test_reviewed_behind_pr_enters_finalization_rebase(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A GO pull request behind origin uses the post-review rebase path."""
        github = FakeStageGitHub(
            pr_impl_state=(True, False),
            pr_state={
                "state": "OPEN",
                "autoMergeRequest": None,
                "headRefOid": "a" * 40,
                "baseRefName": "main",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "BEHIND",
            },
        )
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        item.payload.update(rebase_reason="review_conflict", reviewed_pr_head_sha="a" * 40)
        item.session_ids[AGENT_IMPLEMENTER] = "implementer-session"
        _prepared_writer(item)
        stage = ImplementationStage()
        ctx = make_ctx(
            github=github,
            config_overrides={
                "implementer_spec": AgentSpec(agent="claude", model="implementer-model"),
                "merge_wait_spec": AgentSpec(agent="codex", model="merge-wait-model"),
                "codex_isolation_adapter": "test-adapter",
                "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
                "codex_isolation_deployment_lock_sha256": "a" * 64,
            },
        )
        _consume_rebase_discovery(stage, item, ctx)

        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        assert request.job.descr == "prepare_conflict_rebase"
        assert request.job.agent == "codex"
        assert request.job.model == "merge-wait-model"
        assert request.job.session_agent == AGENT_IMPLEMENTER
        assert request.job.session_key == "merge-wait"
        assert request.job.resume_session_id is None
        assert request.job.execution_request is not None
        assert request.job.execution_request.lifecycle == SessionLifecycle.START_NEW
        assert request.job.codex_isolation_adapter == "test-adapter"
        assert request.job.codex_isolation_deployment_lock == Path("/deployment/lock.json")
        assert request.job.codex_isolation_deployment_lock_sha256 == "a" * 64
        assert item.session_ids[AGENT_IMPLEMENTER] == "implementer-session"

    def test_dependency_sync_does_not_authorize_rebase(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An old dependency-sync state does not authorize a rebase."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        item.worktree = "/tmp/writer"
        item.branch = "1-auto-impl"
        item.payload.update(
            {
                "post_review_rebase_required": True,
                "scope_dependency_sync_required": True,
                "scope_dependency_merge_shas": ["b" * 40],
            }
        )

        _prepared_writer(item)
        request = stage.step(item, ctx)

        assert request == StageOutcome(Disposition.FINISH_FAIL, "rebase_reason_unavailable")
        assert item.payload.get("rebase_conflict") is not True

    def test_gate_existing_fork_with_impl_go_routes_to_merge_wait(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A reviewed fork needs no writable head before merge-wait."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001,
            pr_impl_state=(True, False),
            pr_head_branch="fork-feature",
            pr_head_writable=False,
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FAIL_BACK, "already_implementation_go_pr")
        assert item.pr == 1001
        assert item.branch == "fork-feature"

    def test_gate_existing_item_pr_merged_finishes_before_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A late fail-back must terminalize a PR that merged before adoption."""

        class MergedGitHub(FakeStageGitHub):
            def get_pr_head_branch(self, pr_number: int) -> str | None:
                raise AssertionError("merged PRs should finish before branch adoption")

            def pr_has_implementation_state_label(self, pr_number: int) -> tuple[bool, bool]:
                raise AssertionError("merged PRs should finish before label routing")

        stage = ImplementationStage()
        ctx = make_ctx(github=MergedGitHub(pr_state={"state": "MERGED"}))
        item = make_work_item(issue=1, pr=1001, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FINISH_PASS, "merged")

    def test_gate_existing_item_pr_with_merged_at_finishes_before_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A truthy mergedAt terminalizes even when state is not MERGED."""

        class MergedGitHub(FakeStageGitHub):
            def get_pr_head_branch(self, pr_number: int) -> str | None:
                raise AssertionError("merged PRs should finish before branch adoption")

            def pr_has_implementation_state_label(self, pr_number: int) -> tuple[bool, bool]:
                raise AssertionError("merged PRs should finish before label routing")

        stage = ImplementationStage()
        ctx = make_ctx(github=MergedGitHub(pr_state={"state": "OPEN", "mergedAt": "2026-07-10"}))
        item = make_work_item(issue=1, pr=1001, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FINISH_PASS, "merged")

    def test_gate_existing_item_pr_closed_finishes_before_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A late fail-back must terminalize a PR that closed before adoption."""

        class ClosedGitHub(FakeStageGitHub):
            def get_pr_head_branch(self, pr_number: int) -> str | None:
                raise AssertionError("closed PRs should finish before branch adoption")

            def pr_has_implementation_state_label(self, pr_number: int) -> tuple[bool, bool]:
                raise AssertionError("closed PRs should finish before label routing")

        stage = ImplementationStage()
        ctx = make_ctx(github=ClosedGitHub(pr_state={"state": "CLOSED"}))
        item = make_work_item(issue=1, pr=1001, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FINISH_FAIL, "closed")

    def test_gate_existing_pr_without_impl_go_adopts_via_worktree(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An existing non-GO unarmed PR is adopted without mutation.

        Adoption routes through WORKTREE_WAIT so pr_review's address leg gets
        an isolated worktree on the ADOPTED branch (never the shared checkout).
        """
        stage = ImplementationStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO],
            open_pr=1001,
            pr_head_branch="1-some-real-branch",
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "WORKTREE_WAIT"
        assert item.pr == 1001
        assert item.branch == "1-some-real-branch"  # never assumed {issue}-auto-impl
        assert item.payload["existing_pr"] is True
        assert github.mutation_log == []

    def test_gate_existing_pr_stands_down_when_auto_merge_is_externally_armed(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An external arm blocks adoption and receives zero pipeline mutation."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO],
            open_pr=1001,
            pr_state={"state": "OPEN", "headRefOid": "a" * 40, "autoMergeRequest": {}},
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.BLOCKED, "auto_merge_already_armed"
        )
        assert github.mutation_log == []

    def test_gate_existing_pr_rejects_a_partial_state_before_worktree_creation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A missing null auto-merge field cannot authorize existing-PR adoption."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO],
            open_pr=1001,
            pr_state={"state": "OPEN", "headRefOid": "a" * 40},
        )
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, make_ctx(github=github))

        assert result == StageOutcome(Disposition.FINISH_FAIL, "pr_state_unverified")
        assert item.worktree == ""
        assert github.mutation_log == []

    def test_gate_existing_fork_pr_fails_closed_before_worktree_or_agent(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Fork heads cannot be addressed by pushing a base-origin branch."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO],
            open_pr=1001,
            pr_head_branch="fork-feature",
            pr_head_writable=False,
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, pr=1001, state="GATE")

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FINISH_FAIL, "pr_head_not_writable")
        assert github.mutation_log == []

    def test_adopted_worktree_job_syncs_without_trunk_reset(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The adopted branch's worktree is synced, never reset to trunk.

        Anti-clobber (_prepare_worktree_for_existing_pr): refresh_base must
        be False and sync_to_remote True so pushed commits are never
        discarded.
        """
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        item.branch = "1-some-real-branch"
        item.payload["existing_pr"] = True

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.kwargs == {
            "issue_number": 1,
            "branch_name": "1-some-real-branch",
            "refresh_base": False,
            "repo_root": "/tmp/repo",
            "source_lane": "impl",
            "sync_to_remote": True,
            "pr_number": 1001,
            "implementation_adoption_head": "a" * 40,
        }

    def test_adopted_clean_worktree_advances_to_pr_review(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A clean adopted worktree goes directly to review."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="DIRTY_DECISION_WAIT")
        item.payload["existing_pr"] = True

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "ADOPTED"

        item.state = "ADOPTED"
        outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE

    def test_adopted_empty_diff_failback_runs_substantive_implementation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An empty reviewed diff reuses the PR writer but does not re-review it."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="ADOPTED")
        item.payload["empty_diff_reimplementation"] = True

        outcome = stage.step(item, make_ctx())

        assert outcome == Continue(next_state="ADVISE_WAIT")
        assert "empty_diff_reimplementation" not in item.payload

    def test_adopted_dirty_worktree_salvages_then_advances(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A dirty adopted worktree runs the salvage decision before review."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="DIRTY_DECISION_WAIT")
        item.payload["existing_pr"] = True
        item.payload["worktree_dirty"] = True

        _prepared_writer(item)
        item.payload["worktree_content_snapshot"] = _DIRTY_CONTENT_SNAPSHOT
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert result.job.descr == "dirty_decision"
        assert result.on_done_state == "DIRTY_DECISION_WAIT"

    def test_rebase_wait_rebases_and_lease_publishes_the_writer_before_review(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The implementation stage, not the reviewer, owns branch rebasing."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        item.payload["rebase_reason"] = "manual"
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/implementation-writer"

        binding = _prepared_writer(item)
        _consume_rebase_discovery(stage, item, ctx)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert result.job.op == "rebase"
        assert result.job.descr == "rebase_implementation_writer"
        assert result.job.kwargs == {
            "cwd": Path("/tmp/implementation-writer"),
            "repo_root": "/tmp/repo",
            "issue_number": 1,
            "base_branch": "main",
            "remote": "origin",
            "publish_rebased_head": True,
            "branch": "1-auto-impl",
            "expected_remote_sha": "a" * 40,
            "rebase_reason": "manual",
            "pr_number": 1001,
        }

        stage.on_job_done(
            item,
            JobResult(ok=True, value=_worktree_receipt(item, rebased=True)),
            ctx,
        )
        assert stage.step(item, ctx) == Continue(next_state="ADOPTED")

    def test_successful_rebase_persists_published_head_for_remediation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A remediation turn binds to the post-rebase head, not the reviewed head."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        item.payload.update(
            {
                "implementation_remediation": True,
                "reviewed_pr_head_sha": "a" * 40,
            }
        )
        _prepared_writer(item)

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(item, revision="b" * 40, rebased=True, head_sha="b" * 40),
            ),
            make_ctx(),
        )

        assert item.payload["_impl_source_revision"] == "b" * 40
        receipt = item.payload["_impl_source_receipt"]
        assert isinstance(receipt, SourceWorkspaceReceipt)
        assert receipt.revision == "b" * 40
        assert receipt.to_binding(Path("/tmp/repo")) == WorkspaceBinding.from_dict(
            item.payload["_impl_source_workspace"]
        )

    def test_rebase_conflict_uses_edit_only_agent_and_separate_budget(
        self,
        make_ctx: Any,
        make_work_item: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A paused rebase gets a bounded edit-only agent turn."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        _prepared_writer(item)
        item.payload["rebase_reason"] = "manual"
        result = JobResult(
            ok=False,
            value={
                "rebased": False,
                "conflict_paths": ("hephaestus/example.py",),
                "conflict_snapshot": {"hephaestus/example.py": "before"},
                "content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "conflict_context_version": 1,
                "conflict_hunks": {
                    "hephaestus/example.py": (
                        "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                    )
                },
                "conflict_index_snapshot": "1" * 64,
                "paused_head_sha": "c" * 40,
                "base_sha": "b" * 40,
                "expected_remote_sha": "a" * 40,
            },
            error="mechanical rebase hit conflicts; resolution required",
        )

        with caplog.at_level("WARNING", logger=implementation_module.__name__):
            stage.on_job_done(item, result, ctx)

        assert item.payload["rebase_conflict"] is True
        assert item.payload["rebase_conflict_paths"] == ("hephaestus/example.py",)
        assert item.payload["rebase_conflict_index_snapshot"] == "1" * 64
        assert item.payload["rebase_paused_head_sha"] == "c" * 40
        assert caplog.messages == [
            "implementation:1: writer rebase paused for host-owned conflict resolution"
        ]

        item.payload.update(
            {
                "issue_title": "Resolve schema validation",
                "issue_body": "Keep the existing behavior.",
            }
        )
        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONFLICT_WAIT")
        item.state = "REBASE_CONFLICT_WAIT"
        item.attempts["implement"] = ctx.budget("implement")

        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        assert request.job.prompt_builder is get_rebase_conflict_prompt
        assert request.job.allowed_tools == "Read,Write,Edit,Glob,Grep"
        assert _codex_implementation_grants(request.job) == (
            "workspace-write",
            ("Edit", "Glob", "Grep", "Read", "Write"),
            True,
        )
        assert request.on_done_state == "REBASE_CONFLICT_VALIDATE_WAIT"
        prompt = request.job.prompt_builder(**request.job.prompt_kwargs)
        assert "hephaestus/example.py" in prompt
        assert "<<<<<<< HEAD" in prompt

    def test_review_conflict_uses_merge_wait_session_and_isolation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Review repair must not resume or overwrite the implementer session."""
        stage = ImplementationStage()
        ctx = make_ctx(
            config_overrides={
                "implementer_spec": AgentSpec(agent="claude", model="implementer-model"),
                "merge_wait_spec": AgentSpec(agent="codex", model="merge-wait-model"),
                "codex_isolation_adapter": "test-adapter",
                "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
                "codex_isolation_deployment_lock_sha256": "a" * 64,
            }
        )
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        _prepared_writer(item)
        item.payload.update(
            {
                "rebase_reason": "review_conflict",
                "rebase_conflict": True,
                "rebase_conflict_paths": ("hephaestus/example.py",),
                "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_conflict_context_version": 1,
                "rebase_conflict_hunks": {
                    "hephaestus/example.py": (
                        "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                    )
                },
            }
        )
        item.session_ids[AGENT_IMPLEMENTER] = "implementer-session"
        item.session_ids["merge-wait"] = "merge-wait-session"
        merge_wait_binding = object()
        item.session_bindings["merge-wait"] = merge_wait_binding

        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        assert request.job.agent == "codex"
        assert request.job.model == "merge-wait-model"
        assert request.job.session_agent == AGENT_IMPLEMENTER
        assert request.job.session_key == "merge-wait"
        assert request.job.resume_session_id == "merge-wait-session"
        assert request.job.resume_binding is merge_wait_binding
        assert request.job.execution_request is not None
        assert request.job.execution_request.lifecycle == SessionLifecycle.RESUME_REQUIRED
        assert request.job.codex_isolation_adapter == "test-adapter"
        assert request.job.codex_isolation_deployment_lock == Path("/deployment/lock.json")
        assert request.job.codex_isolation_deployment_lock_sha256 == "a" * 64

    def test_rebase_conflict_attempts_are_bounded_independently(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Conflict retries terminate without consuming normal implementation turns."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("hephaestus/example.py",),
                "rebase_conflict_context_version": 1,
                "rebase_conflict_hunks": {
                    "hephaestus/example.py": (
                        "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                    )
                },
            }
        )
        item.attempts["implement"] = ctx.budget("implement")
        item.attempts["rebase_conflict"] = ctx.budget("rebase_conflict")

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "rebase_conflict_exhausted"
        )

    def test_rebase_conflict_in_implement_wait_bypasses_ordinary_budget(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A host conflict routed through IMPLEMENT_WAIT keeps its conflict turn."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="IMPLEMENT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("hephaestus/example.py",),
                "rebase_conflict_context_version": 1,
                "rebase_conflict_hunks": {
                    "hephaestus/example.py": (
                        "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                    )
                },
            }
        )
        _prepared_writer(item)
        item.payload["rebase_content_snapshot"] = _DIRTY_CONTENT_SNAPSHOT
        item.payload["rebase_paused_head_sha"] = "a" * 40
        item.attempts["implement"] = ctx.budget("implement")

        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONFLICT_WAIT")

        item.state = "REBASE_CONFLICT_WAIT"
        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        assert request.job.descr == "resolve_rebase_conflict"
        assert item.attempts["implement"] == ctx.budget("implement")

    def test_rebase_conflict_reentry_bypasses_exhausted_ordinary_budget(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A second host conflict still gets its own bounded agent turn."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        item.payload["rebase_reason"] = "manual"
        item.attempts["implement"] = ctx.budget("implement")
        item.attempts["rebase_conflict"] = 1

        _prepared_writer(item)
        _consume_rebase_discovery(stage, item, ctx)
        item.state = "REBASE_CONTINUE_WAIT"
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                value={
                    "conflict_paths": ("hephaestus/example.py",),
                    "conflict_snapshot": {"hephaestus/example.py": "after first pass"},
                    "content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                    "conflict_context_version": 1,
                    "conflict_hunks": {
                        "hephaestus/example.py": (
                            "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                        )
                    },
                    "conflict_index_snapshot": "2" * 64,
                    "paused_head_sha": "d" * 40,
                    "base_sha": "b" * 40,
                    "expected_remote_sha": "a" * 40,
                },
                error="rebase conflict resolution required: hephaestus/example.py",
            ),
            ctx,
        )

        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONFLICT_WAIT")

        item.state = "REBASE_CONFLICT_WAIT"
        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        assert request.job.descr == "resolve_rebase_conflict"
        assert item.attempts["implement"] == ctx.budget("implement")
        assert item.attempts["rebase_conflict"] == 1

    def test_rebase_continuation_failure_retains_safe_diagnostic(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Terminal rebase failures preserve host-redacted recovery evidence."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="host rebase continuation signing failed",
                value={
                    "failure_kind": "signing",
                    "phase": "rebase_continue",
                    "returncode": 128,
                    "exception_class": "CalledProcessError",
                    "receipt_error": "receipt unavailable",
                },
                stdout_tail="safe stdout",
                stderr_tail="safe stderr",
            ),
            ctx,
        )

        assert item.payload["rebase_failure_diagnostic"] == {
            "failure_kind": "signing",
            "phase": "rebase_continue",
            "returncode": 128,
            "exception_class": "CalledProcessError",
            "receipt_error": "receipt unavailable",
            "stdout_tail": "safe stdout",
            "stderr_tail": "safe stderr",
        }

        item.state = "REBASE_CONTINUE_WAIT"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL,
            "implementation_rebase_failed: failure_kind=signing; "
            "phase=rebase_continue; returncode=128; exception_class=CalledProcessError; "
            "stderr=safe stderr; stdout=safe stdout",
        )

    def test_rebase_timeout_classification_reaches_terminal_reason(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An empty rebase timeout stays classified in the terminal reason."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="host rebase rebase_continue timed out",
                value={
                    "failure_kind": "continuation",
                    "phase": "rebase_continue",
                    "exception_class": "TimeoutExpired",
                    "receipt_error": "",
                },
            ),
            ctx,
        )

        item.state = "REBASE_CONTINUE_WAIT"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL,
            "implementation_rebase_failed: failure_kind=continuation; "
            "phase=rebase_continue; exception_class=TimeoutExpired",
        )

    def test_rebase_continuation_failure_redacts_all_durable_diagnostics(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Continuation receipts never persist secret-like worker diagnostics."""
        secret = "sk" + "-live_12345678901234567890"
        long_suffix = "x" * 600
        long_tail = "x" * 4100
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=f"host continuation failed: token={secret} {long_suffix}",
                value={
                    "failure_kind": "continuation",
                    "phase": "rebase_continue",
                    "returncode": 128,
                    "receipt_error": f"receipt token={secret} {long_suffix}",
                },
                stdout_tail=f"{long_tail} stdout token={secret}",
                stderr_tail=f"{long_tail} stderr token={secret}",
            ),
            ctx,
        )

        diagnostic = item.payload["rebase_failure_diagnostic"]
        persisted = (
            item.payload["rebase_error_detail"],
            diagnostic["receipt_error"],
            diagnostic["stdout_tail"],
            diagnostic["stderr_tail"],
        )
        assert all(secret not in value for value in persisted)
        assert all("<redacted>" in value for value in persisted)
        assert all(len(value) <= 500 for value in persisted[:2])
        assert all(len(value) <= 4000 for value in persisted[2:])

    def test_rebase_publication_failure_is_terminal_without_resubmission(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A failed exact publication terminates the completed rebase."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="publish failed: remote head unchanged",
                value={
                    "failure_kind": "publish_remote_head_unchanged",
                    "publication_failure_diagnostic": {
                        "failure_kind": "publication",
                        "phase": "push",
                        "head_sha": "b" * 40,
                        "returncode": 1,
                        "exception_class": "CalledProcessError",
                        "remote_state": "unchanged",
                    },
                },
                stderr_tail="hook rejected",
            ),
            ctx,
        )

        assert item.payload["publication_failure_diagnostic"]["head_sha"] == "b" * 40
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL,
            "implementation_rebase_failed: failure_kind=publication; phase=push; "
            "remote_state=unchanged; returncode=1; exception_class=CalledProcessError; "
            "stderr=hook rejected",
        )

    @pytest.mark.parametrize("queue_state", ["REBASE_WAIT", "REBASE_CONTINUE_WAIT"])
    @pytest.mark.parametrize(
        ("failure_kind", "error"),
        [
            ("publish_lease_drift", "publish failed: lease drift"),
            ("publish_remote_head_changed", "publish failed: remote head changed"),
        ],
    )
    def test_rebase_publication_remote_change_is_terminal(
        self,
        make_ctx: Any,
        make_work_item: Any,
        queue_state: str,
        failure_kind: str,
        error: str,
    ) -> None:
        """A changed exact-publication head stops each rebase completion route."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state=queue_state)

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=error,
                value={
                    "failure_kind": failure_kind,
                    "publication_failure_diagnostic": {
                        "failure_kind": "publication",
                        "phase": "push",
                        "head_sha": "b" * 40,
                        "returncode": 1,
                        "exception_class": "CalledProcessError",
                        "remote_state": "changed",
                    },
                },
                stderr_tail="remote moved",
            ),
            ctx,
        )

        assert "rebase_head_drift" not in item.payload
        assert item.payload["publication_failure_diagnostic"]["remote_state"] == "changed"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL,
            "implementation_rebase_failed: failure_kind=publication; phase=push; "
            "remote_state=changed; returncode=1; exception_class=CalledProcessError; "
            "stderr=remote moved",
        )

    def test_successful_conflict_agent_requires_host_completion_before_flags_clear(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An agent exit alone cannot authorize or publish a rebased head."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "post_review_rebase_required": True,
                "rebase_reason": "manual",
                "rebase_conflict": True,
                "rebase_conflict_paths": ("hephaestus/example.py",),
                "rebase_conflict_snapshot": {"hephaestus/example.py": "before"},
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )

        binding = _prepared_writer(item)
        stage.on_job_done(item, JobResult(ok=True, value="resolved"), ctx)

        assert item.payload["rebase_conflict"] is True
        assert item.payload["post_review_rebase_required"] is True
        assert item.attempts["rebase_conflict"] == 1

        item.state = "REBASE_CONFLICT_VALIDATE_WAIT"
        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value={
                    "conflict_paths": ("hephaestus/example.py",),
                    "conflict_snapshot": {"hephaestus/example.py": "after"},
                    "content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                    "conflict_context_version": 1,
                    "conflict_hunks": {"hephaestus/example.py": "resolved"},
                    "conflict_index_snapshot": "1" * 64,
                    "paused_head_sha": "c" * 40,
                    "base_sha": "b" * 40,
                    "expected_remote_sha": "a" * 40,
                    "conflict_resolution": "resolved_content",
                },
            ),
            ctx,
        )
        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONTINUE_WAIT")
        assert item.payload["rebase_conflict_validation_result"] == "resolved_content"

        item.state = "REBASE_CONTINUE_WAIT"
        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, GitJob)
        assert request.job.workspace == binding
        assert request.job.op == "continue_rebase"
        assert request.job.kwargs["expected_remote_sha"] == "a" * 40
        assert request.job.kwargs["conflict_index_snapshot"] == "1" * 64
        assert request.job.kwargs["paused_head_sha"] == "c" * 40

    def test_noop_conflict_agent_is_not_marked_complete_before_host_validation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A successful no-op turn must wait for host edit validation."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("tests/test_gateway_lifecycle.py",),
                "rebase_conflict_hunks": {
                    "tests/test_gateway_lifecycle.py": (
                        "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                    )
                },
            }
        )

        stage.on_job_done(item, JobResult(ok=True, value="No files changed."), ctx)

        assert item.attempts["rebase_conflict"] == 1
        assert "rebase_conflict_agent_complete" not in item.payload
        assert item.payload["rebase_conflict_agent_summary"] == "No files changed."

    def test_missing_conflict_context_uses_host_refresh_before_agent(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A legacy receipt cannot send placeholder context to an agent."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("conflict.py",),
                "rebase_conflict_snapshot": {"conflict.py": "before"},
                "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )
        binding = _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "validate_rebase_conflict"
        assert result.job.workspace == binding
        assert result.on_done_state == "REBASE_CONFLICT_REFRESH_WAIT"
        assert item.attempts.get("rebase_conflict", 0) == 0

    def test_legacy_conflict_refresh_supplies_context_without_consuming_turn(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A valid legacy receipt gets current host context before the first turn."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("conflict.py",),
                "rebase_conflict_snapshot": {"conflict.py": "before"},
                "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )
        _prepared_writer(item)
        refresh = stage.step(item, ctx)
        assert isinstance(refresh, JobRequest)

        item.state = refresh.on_done_state
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="rebase conflict resolution required: agent made no file changes",
                value={
                    "conflict_paths": ("conflict.py",),
                    "conflict_snapshot": {"conflict.py": "before"},
                    "content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                    "conflict_context_version": 1,
                    "conflict_hunks": {
                        "conflict.py": "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> topic\n"
                    },
                    "conflict_index_snapshot": "1" * 64,
                    "paused_head_sha": "c" * 40,
                    "base_sha": "b" * 40,
                    "expected_remote_sha": "a" * 40,
                    "conflict_resolution": "no_edit",
                },
            ),
            ctx,
        )

        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONFLICT_WAIT")
        assert item.attempts.get("rebase_conflict", 0) == 0
        item.state = "REBASE_CONFLICT_WAIT"
        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        prompt = request.job.prompt_builder(**request.job.prompt_kwargs)
        assert "<<<<<<< HEAD" in prompt

    def test_unsafe_conflict_refresh_fails_before_agent(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An unsafe legacy context terminates before an agent gets source text."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("conflict.py",),
                "rebase_conflict_snapshot": {"conflict.py": "before"},
                "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )
        _prepared_writer(item)
        refresh = stage.step(item, ctx)
        assert isinstance(refresh, JobRequest)

        item.state = refresh.on_done_state
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="rebase conflict context unavailable: conflict source requires redaction",
                value={"failure_kind": "rebase_conflict_context_unavailable"},
            ),
            ctx,
        )

        outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert item.attempts.get("rebase_conflict", 0) == 0

    def test_noop_conflict_turn_retries_with_diagnosis_and_then_exhausts(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """No-op turns use distinct feedback and never submit host continuation."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_paths": ("conflict.py",),
                "rebase_conflict_context_version": 1,
                "rebase_conflict_hunks": {
                    "conflict.py": "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
                },
                "rebase_conflict_snapshot": {"conflict.py": "before"},
                "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )
        binding = _prepared_writer(item)

        first = stage.step(item, ctx)
        assert isinstance(first, JobRequest)
        first_prompt = first.job.prompt_builder(**first.job.prompt_kwargs)
        stage.on_job_done(item, JobResult(ok=True, value="No files changed."), ctx)
        item.state = first.on_done_state
        validation = stage.step(item, ctx)
        assert isinstance(validation, JobRequest)
        assert isinstance(validation.job, GitJob)
        assert validation.job.op == "validate_rebase_conflict"
        assert validation.job.workspace == binding
        assert validation.job.expected_repository == f"{ctx.org}/{item.repo}"
        assert validation.job.kwargs["repo_root"] == str(ctx.paths.repo_root)
        assert validation.job.kwargs["issue_number"] == item.issue
        assert validation.job.kwargs["agent_summary"] == "No files changed."

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="rebase conflict resolution required: agent made no file changes",
                value={
                    "conflict_paths": ("conflict.py",),
                    "conflict_snapshot": {"conflict.py": "before"},
                    "content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                    "conflict_context_version": 1,
                    "conflict_hunks": {
                        "conflict.py": ("<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n")
                    },
                    "conflict_index_snapshot": "1" * 64,
                    "paused_head_sha": "c" * 40,
                    "base_sha": "b" * 40,
                    "expected_remote_sha": "a" * 40,
                    "conflict_resolution": "no_edit",
                },
            ),
            ctx,
        )
        item.session_ids[AGENT_IMPLEMENTER] = "conflict-session"
        item.state = validation.on_done_state
        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONFLICT_WAIT")

        item.state = "REBASE_CONFLICT_WAIT"
        second = stage.step(item, ctx)
        assert isinstance(second, JobRequest)
        second_prompt = second.job.prompt_builder(**second.job.prompt_kwargs)
        assert second_prompt != first_prompt
        assert "classification=no_edit" in second_prompt
        assert second.on_done_state == "REBASE_CONFLICT_VALIDATE_WAIT"

        stage.on_job_done(item, JobResult(ok=True, value="Still unchanged."), ctx)
        item.state = second.on_done_state
        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="rebase conflict resolution required: agent made no file changes",
                value={
                    "conflict_paths": ("conflict.py",),
                    "conflict_snapshot": {"conflict.py": "before"},
                    "content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                    "conflict_context_version": 1,
                    "conflict_hunks": {
                        "conflict.py": ("<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n")
                    },
                    "conflict_index_snapshot": "1" * 64,
                    "paused_head_sha": "c" * 40,
                    "base_sha": "b" * 40,
                    "expected_remote_sha": "a" * 40,
                    "conflict_resolution": "no_edit",
                },
            ),
            ctx,
        )
        item.state = "REBASE_CONFLICT_VALIDATE_WAIT"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "rebase_conflict_exhausted"
        )

    def test_retryable_conflict_without_session_fails_closed(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A retry cannot start a new conversation after a no-edit classification."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_VALIDATE_WAIT")
        item.payload["rebase_conflict_validation_result"] = "no_edit"
        item.attempts["rebase_conflict"] = 1

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "rebase_conflict_session_unavailable"
        )

    def test_retryable_review_conflict_uses_merge_wait_session_availability(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A saved merge-wait session authorizes a review-conflict retry."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONFLICT_VALIDATE_WAIT")
        item.payload["rebase_reason"] = "review_conflict"
        item.payload["rebase_conflict_validation_result"] = "no_edit"
        item.attempts["rebase_conflict"] = 1
        item.session_ids["merge-wait"] = "merge-wait-session"

        assert stage.step(item, ctx) == Continue(next_state="REBASE_CONFLICT_WAIT")

    def test_host_completed_conflict_rebase_clears_receipt_and_requires_fresh_review(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Only host publication clears conflict state and advances to PR review."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")
        item.payload.update(
            {
                "post_review_rebase_required": True,
                "rebase_reason": "manual",
                "rebase_complete": True,
                "rebase_conflict": True,
                "rebase_conflict_paths": ("hephaestus/example.py",),
                "rebase_conflict_snapshot": {"hephaestus/example.py": "before"},
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )

        assert stage.step(item, ctx) == Continue(next_state="ADOPTED")
        assert "post_review_rebase_required" not in item.payload
        assert "rebase_conflict" not in item.payload
        assert "rebase_conflict_index_snapshot" not in item.payload
        assert "rebase_paused_head_sha" not in item.payload

    def test_legacy_conflict_completion_cannot_continue_without_host_proof(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A restart cannot continue from an unproven agent-complete flag."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")
        item.payload.update(
            {
                "rebase_conflict": True,
                "rebase_conflict_agent_complete": True,
                "rebase_conflict_paths": ("conflict.py",),
                "rebase_conflict_snapshot": {"conflict.py": "before"},
                "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "rebase_conflict_index_snapshot": "1" * 64,
                "rebase_paused_head_sha": "c" * 40,
                "rebase_base_sha": "b" * 40,
                "rebase_expected_remote_sha": "a" * 40,
            }
        )
        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert result == Continue(next_state="REBASE_CONFLICT_WAIT")
        assert "rebase_conflict_agent_complete" not in item.payload

    def test_failed_host_rebase_retains_structured_diagnostics(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A semantic rebase failure remains actionable when the stage fails."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="rebase semantic validation failed: duplicate ADR number 0027",
                value={
                    "failure_kind": "semantic_validation",
                    "rebase_policy": "hephaestus-adr-v1",
                },
                stdout_tail="duplicate ADR number 0027",
                stderr_tail="pytest diagnostics",
            ),
            ctx,
        )

        assert item.payload["rebase_error"] is True
        assert item.payload["rebase_error_kind"] == "semantic_validation"
        assert item.payload["rebase_error_policy"] == "hephaestus-adr-v1"
        assert item.payload["rebase_error_detail"] == (
            "rebase semantic validation failed: duplicate ADR number 0027"
        )
        assert "rebase_policy" not in item.payload["rebase_error_detail"]
        assert item.payload["rebase_stdout_tail"] == "duplicate ADR number 0027"
        assert item.payload["rebase_stderr_tail"] == "pytest diagnostics"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL,
            "rebase semantic validation failed: duplicate ADR number 0027",
        )

    @pytest.mark.parametrize(
        "policy",
        ["", "-invalid", "contains space", "x" * 65],
    )
    def test_failed_host_rebase_rejects_invalid_policy_diagnostic(
        self,
        make_ctx: Any,
        make_work_item: Any,
        policy: str,
    ) -> None:
        """The stage does not retain an invalid or unbounded policy name."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="host rebase failed",
                value={"failure_kind": "semantic_validation", "rebase_policy": policy},
            ),
            ctx,
        )

        assert "rebase_error_policy" not in item.payload

    def test_failed_host_rebase_redacts_secret_like_tails(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Item payload rebase tails never retain secret-like content."""
        gh_token = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyzABCDE"
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_CONTINUE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="rebase semantic validation failed: duplicate ADR number 0027",
                value={"failure_kind": "semantic_validation"},
                stdout_tail=f"git remote add origin https://x-access-token:{gh_token}@github.com/o/r.git",
                stderr_tail="pytest error\nAuthorization: Basic dXNlcjpwYXNz",
            ),
            ctx,
        )

        assert item.payload["rebase_error"] is True
        assert item.payload["rebase_error_kind"] == "semantic_validation"
        assert gh_token not in item.payload["rebase_stdout_tail"]
        assert "dXNlcjpwYXNz" not in item.payload["rebase_stderr_tail"]
        assert "<redacted>" in item.payload["rebase_stdout_tail"]
        assert "<redacted>" in item.payload["rebase_stderr_tail"]


class TestImplementationStateSkipGate:
    """GATE checks state:skip before either the existing-PR or plan-go path (#1835)."""

    def test_skip_with_existing_pr_skips_without_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """state:skip on an issue with an open PR skips before any adoption write."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=[STATE_SKIP], open_pr=42)
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.SKIP
        assert result.note == "state:skip"
        assert github.mutation_log == []  # no defer_auto_merge call

    def test_skip_with_plan_go_skips_and_warns(
        self, make_ctx: Any, make_work_item: Any, caplog: Any
    ) -> None:
        """state:skip + state:plan-go, no existing PR -> SKIP with a loud WARN."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=[STATE_SKIP, STATE_PLAN_GO])
        ctx = make_ctx(github=github)
        item = make_work_item(issue=2, state="GATE")

        with caplog.at_level("WARNING"):
            result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.SKIP
        assert result.note == "state:skip"
        assert github.mutation_log == []
        assert any("state:skip AND state:plan-go" in record.message for record in caplog.records)


class TestAgentErrorPingPongBound:
    """M1: pr_review agent_error fail-backs consume the implement budget."""

    def test_reentry_flag_consumes_budget_at_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A flagged re-entry that adopts a PR consumes attempts["implement"]."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=[STATE_PLAN_GO], open_pr=1001, pr_head_branch="1-real")
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")
        item.payload["agent_error_failback"] = True

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)  # 1 < budget 2: still adopted
        assert result.next_state == "WORKTREE_WAIT"
        assert item.attempts["implement"] == 1  # the bound moved
        assert "agent_error_failback" not in item.payload  # flag consumed

    def test_reentry_exhaustion_finishes_failed_with_plan_go(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """At the implement budget the re-adoption terminates, labels untouched."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=[STATE_PLAN_GO], open_pr=1001, pr_head_branch="1-real")
        ctx = make_ctx(github=github)
        item = make_work_item(issue=1, state="GATE")
        item.attempts["implement"] = 1  # one fail-back round trip already
        item.payload["agent_error_failback"] = True

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FINISH_FAIL
        assert result.note == "agent_error_exhausted"
        assert github.mutation_log == []

    def test_flag_never_survives_the_fresh_implement_path(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Without an existing PR the flag is dropped (implement job counts)."""
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=["state:plan-go"])  # no PR
        ctx = make_ctx(github=github)
        item = make_work_item(issue=7, state="GATE")
        item.payload["agent_error_failback"] = True

        result = _step_after_publication_discovery(stage, item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "WORKTREE_WAIT"
        assert item.attempts["implement"] == 0  # the implement job itself counts
        assert "agent_error_failback" not in item.payload


class TestGitErrorRetryCap:
    """M5: transient git RETRYs are bounded by GIT_ERROR_RETRY_CAP."""

    def test_branch_worktree_owner_supersedes_without_retry(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A second issue finishes without retrying or starting implementation."""
        stage = ImplementationStage()
        item = make_work_item(issue=2269, state="WORKTREE_WAIT")
        item.branch = "shared-head"

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=BRANCH_WORKTREE_OWNED,
                value={
                    "branch": "shared-head",
                    "owner_path": "/repo/build/.worktrees/issue-2268",
                },
            ),
            make_ctx(),
        )
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(
            item,
            make_ctx(branch_worktree_owner_status=lambda _item, _branch, _path: "verified"),
        )

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_PASS
        assert "superseded" in outcome.note
        assert item.worktree == ""
        assert item.attempts["implement"] == 0
        assert "git_error_retries" not in item.payload

    def test_external_branch_worktree_holder_fails_closed(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Git holder data without coordinator ownership proof cannot supersede work."""
        stage = ImplementationStage()
        item = make_work_item(issue=2269, state="WORKTREE_WAIT")
        item.branch = "shared-head"

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=BRANCH_WORKTREE_OWNED,
                value={
                    "branch": "shared-head",
                    "owner_path": "/external/manual-worktree",
                },
            ),
            make_ctx(),
        )
        item.state = "DIRTY_DECISION_WAIT"

        outcome = stage.step(
            item,
            make_ctx(branch_worktree_owner_status=lambda _item, _branch, _path: "unverified"),
        )

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note == "branch_worktree_owner_unverified"
        assert item.worktree == ""
        assert item.attempts["implement"] == 0

    def test_pending_branch_worktree_owner_retries_without_losing_the_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A collision waits for the candidate owner completion without spending budget."""
        stage = ImplementationStage()
        item = make_work_item(issue=2269, state="WORKTREE_WAIT")
        item.branch = "shared-head"
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=BRANCH_WORKTREE_OWNED,
                value={
                    "branch": "shared-head",
                    "owner_path": "/repo/build/.worktrees/issue-2268",
                },
            ),
            make_ctx(),
        )
        item.state = "DIRTY_DECISION_WAIT"

        outcome = stage.step(
            item,
            make_ctx(branch_worktree_owner_status=lambda _item, _branch, _path: "pending"),
        )

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.RETRY
        assert outcome.note == "branch_worktree_owner_pending"
        assert item.payload["retry_delay_s"] == BRANCH_WORKTREE_OWNER_PENDING_DELAY_S
        assert item.payload["branch_worktree_owner"] == {
            "branch": "shared-head",
            "owner_path": "/repo/build/.worktrees/issue-2268",
        }
        assert item.attempts["implement"] == 0
        assert "git_error_retries" not in item.payload

    def test_worktree_failures_retry_to_the_cap_then_fail(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Consecutive worktree failures RETRY twice, then finish failed."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")

        for expected_retry in range(1, GIT_ERROR_RETRY_CAP + 1):
            stage.on_job_done(item, JobResult(ok=False, error="disk full"), ctx)
            item.state = "DIRTY_DECISION_WAIT"
            outcome = stage.step(item, ctx)
            assert isinstance(outcome, StageOutcome)
            assert outcome.disposition == Disposition.RETRY
            assert item.payload["git_error_retries"] == expected_retry
            item.state = "WORKTREE_WAIT"  # coordinator RETRY re-enters

        stage.on_job_done(item, JobResult(ok=False, error="disk full"), ctx)
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FINISH_FAIL
        assert outcome.note == "git_error"
        assert item.attempts["implement"] == 0  # git failures never burn implement

    @pytest.mark.parametrize("error", ["lock_timeout", "lock_metadata_error"])
    def test_worktree_lock_failure_finishes_without_git_retry(
        self,
        error: str,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """An exhausted separate lock wait does not enter Git retries."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")

        stage.on_job_done(item, JobResult(ok=False, error=error), ctx)
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(Disposition.FINISH_FAIL, error)
        assert "git_error_retries" not in item.payload

    def test_source_workspace_ownership_failure_is_terminal(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A rejected writer handoff does not spend the Git retry budget."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: writer mismatch",
                value={
                    "path": "/tmp/auto-1-impl",
                    WORKTREE_MATERIALIZED_KEY: True,
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DECISION_WAIT"

        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            "source_workspace_ownership_unavailable",
        )
        assert "git_error_retries" not in item.payload
        assert item.worktree == "/tmp/auto-1-impl"
        assert item.payload[WORKTREE_MATERIALIZED_KEY] is True

    def test_source_workspace_ownership_failure_is_terminal_and_actionable(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A structured ownership failure keeps its exact recovery action."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        action = "Commit or stash the changes in /tmp/auto-1-impl. Then rerun issue #1."

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: source workspace is dirty",
                value={
                    "failure_kind": "source_workspace_ownership",
                    "path": "/tmp/auto-1-impl",
                    WORKTREE_MATERIALIZED_KEY: True,
                    "source_workspace_recovery": {
                        "kind": "dirty_worktree",
                        "item_number": 1,
                        "path": "/tmp/auto-1-impl",
                        "receipt_path": "/tmp/receipts/1-impl.json",
                        "manual_action": action,
                    },
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DECISION_WAIT"

        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note == f"source_workspace_ownership:dirty_worktree: {action}"
        assert item.attempts["implement"] == 0

    def test_deterministic_receipt_failure_is_terminal_with_safe_diagnostic(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A validated receipt defect stops without another creation attempt."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload["git_error_retries"] = 2
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="worktree creation failed: writer_receipt",
                value={
                    "failure_kind": "writer_receipt",
                    "path": "/tmp/auto-1-impl",
                    WORKTREE_MATERIALIZED_KEY: True,
                    "receipt_disposition": "deterministic",
                    "receipt_diagnostic": {
                        "field": "receipt.content",
                        "expected": "utf8_json_object",
                        "actual": "invalid",
                    },
                },
            ),
            make_ctx(),
        )

        assert item.payload["source_workspace_ownership_unavailable"] is True
        assert "git_error_retries" not in item.payload
        assert item.worktree == "/tmp/auto-1-impl"
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, make_ctx())

        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            "writer_receipt: receipt.content; expected utf8_json_object; actual invalid",
        )
        assert item.attempts["implement"] == 0

    def test_deterministic_receipt_recovery_keeps_manual_action_and_diagnostic(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Receipt evidence retains its bounded recovery and exact diagnostic."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40
        action = "Commit or stash the changes in /tmp/auto-1-impl. Then rerun issue #1."
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="worktree creation failed: writer_receipt",
                value={
                    "failure_kind": "writer_receipt",
                    "path": "/tmp/auto-1-impl",
                    WORKTREE_MATERIALIZED_KEY: True,
                    "receipt_disposition": "deterministic",
                    "receipt_diagnostic": {
                        "field": "transition.journal_digest",
                        "expected": "content_digest",
                        "actual": "mismatch",
                    },
                    "source_workspace_recovery": {
                        "kind": "dirty_worktree",
                        "item_number": 1,
                        "path": "/tmp/auto-1-impl",
                        "receipt_path": "/tmp/receipts/1-impl.json",
                        "manual_action": action,
                    },
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl",
                        "base_sha": "a" * 40,
                    },
                },
            ),
            make_ctx(),
        )

        assert item.payload["_direct_scope_reservation"]["created_by_this_attempt"] is False
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, make_ctx())

        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            f"source_workspace_ownership:dirty_worktree: {action}; "
            "writer_receipt: transition.journal_digest; expected content_digest; actual mismatch",
        )
        assert item.payload["source_workspace_recovery"]["manual_action"] == action
        assert item.payload[WORKTREE_MATERIALIZED_KEY] is True

    def test_receipt_terminal_note_is_bounded_with_valid_metadata(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Valid metadata and recovery text cannot exceed the terminal note bound."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="worktree creation failed: writer_receipt",
                value={
                    "failure_kind": "writer_receipt",
                    "path": "/tmp/auto-1-impl",
                    WORKTREE_MATERIALIZED_KEY: True,
                    "receipt_disposition": "deterministic",
                    "receipt_diagnostic": {
                        "field": "writer.branch",
                        "expected": "a" * 40,
                        "actual": "feature/" + "b" * 240,
                    },
                    "source_workspace_recovery": {
                        "kind": "dirty_worktree",
                        "item_number": 1,
                        "path": "/tmp/auto-1-impl",
                        "receipt_path": "/tmp/receipts/1-impl.json",
                        "manual_action": "x" * 500,
                    },
                },
            ),
            make_ctx(),
        )
        item.state = "DIRTY_DECISION_WAIT"

        outcome = stage.step(item, make_ctx())

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note is not None
        assert len(outcome.note) <= 500
        assert outcome.note.startswith("source_workspace_ownership:dirty_worktree: ")

    def test_operational_receipt_recovery_does_not_arm_ownership_terminal(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Recovery evidence cannot make an operational receipt failure terminal."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="worktree creation failed: writer_receipt",
                value={
                    "failure_kind": "source_workspace_ownership",
                    "source_workspace_creation_failure": "writer_receipt",
                    "receipt_disposition": "operational",
                    "receipt_diagnostic": None,
                    "source_workspace_recovery": {
                        "kind": "dirty_worktree",
                        "item_number": 1,
                        "path": "/tmp/auto-1-impl",
                        "receipt_path": "/tmp/receipts/1-impl.json",
                        "manual_action": "Preserve the writer. Then rerun issue #1.",
                    },
                },
            ),
            make_ctx(),
        )

        assert item.payload["git_error"] is True
        assert "source_workspace_ownership_unavailable" not in item.payload
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, make_ctx())

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.RETRY
        assert item.payload["git_error_retries"] == 1

    @pytest.mark.parametrize(
        ("disposition", "diagnostic"),
        [
            ("operational", None),
            (
                "deterministic",
                {"field": "receipt.content", "expected": "../secret", "actual": "invalid"},
            ),
            ("deterministic", None),
        ],
    )
    def test_operational_or_invalid_receipt_metadata_uses_git_retry(
        self,
        disposition: str,
        diagnostic: dict[str, str] | None,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """Operational and invalid metadata cannot bypass bounded Git retries."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="worktree creation failed: writer_receipt",
                value={
                    "failure_kind": "writer_receipt",
                    "receipt_disposition": disposition,
                    "receipt_diagnostic": diagnostic,
                    "source_workspace_recovery": {"kind": "dirty_worktree"},
                },
            ),
            make_ctx(),
        )

        assert item.payload["git_error"] is True
        assert "source_workspace_ownership_unavailable" not in item.payload
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, make_ctx())

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.RETRY
        assert item.payload["git_error_retries"] == 1

    def test_source_workspace_ownership_failure_clears_stale_worktree_state(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A terminal ownership failure cannot expose a prior writer snapshot."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        stale = {
            "worktree_dirty": True,
            "worktree_status": " M stale.py",
            "worktree_diff": "stale diff",
            "worktree_content_snapshot": {"stale": True},
            "worktree_branch": "stale-branch",
            "worktree_head_sha": "b" * 40,
            "_impl_source_revision": "c" * 40,
        }
        item.payload.update(stale)
        detail = "source_workspace_ownership_unavailable: " + ("x" * 700)

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=detail,
                value={"path": "/tmp/auto-1-impl", WORKTREE_MATERIALIZED_KEY: True},
            ),
            make_ctx(),
        )

        assert item.payload["source_workspace_ownership_unavailable"] is True
        assert item.payload["source_workspace_ownership_error"] == detail[:500]
        assert len(item.payload["source_workspace_ownership_error"]) == 500
        for key in stale:
            assert key not in item.payload

        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, make_ctx())
        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            "source_workspace_ownership_unavailable",
        )

    def test_source_workspace_ownership_failure_clears_stale_materialization_and_reservation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A non-materialized ownership result cannot retain prior cleanup state."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload[WORKTREE_MATERIALIZED_KEY] = True
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
        }

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: no handoff",
                value={"path": "/tmp/auto-1-impl", WORKTREE_MATERIALIZED_KEY: False},
            ),
            make_ctx(),
        )

        assert WORKTREE_MATERIALIZED_KEY not in item.payload
        assert "_direct_scope_reservation" not in item.payload

    def test_adopted_impl_go_worktree_failure_retries_worktree_not_ci(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A failed adopted worktree sync must not bypass the adopted path."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        item.branch = "1-real-branch"
        item.worktree = "/tmp/stale-worktree"
        item.payload["existing_pr"] = True
        item.payload["existing_pr_impl_go"] = True
        item.payload["worktree_dirty"] = False

        stage.on_job_done(item, JobResult(ok=False, error="missing remote ref"), ctx)
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert outcome.note == "worktree creation failed: missing remote ref"
        assert item.state == "WORKTREE_WAIT"
        assert item.worktree == ""
        assert "worktree_dirty" not in item.payload

        retry = stage.step(item, ctx)

        assert isinstance(retry, JobRequest)
        assert isinstance(retry.job, GitJob)
        assert retry.job.op == "create_worktree"
        assert retry.on_done_state == "DIRTY_DECISION_WAIT"

    def test_push_failures_share_the_same_cap(self, make_ctx: Any, make_work_item: Any) -> None:
        """Consecutive push failures hit the same bounded-RETRY path."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload["git_error_retries"] = GIT_ERROR_RETRY_CAP  # at the cap

        stage.on_job_done(item, JobResult(ok=False, error="remote hung up"), ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FINISH_FAIL
        assert outcome.note == "git_error: remote hung up"

    def test_plan_scope_metadata_does_not_create_a_special_failure_route(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Plan-path diagnostics use the ordinary bounded Git retry policy."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload["git_error_retries"] = 1
        result = JobResult(
            ok=False,
            error="commit paths outside approved scope: docs/adr/9999.md",
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert outcome.note == (
            "commit_push failed: commit paths outside approved scope: docs/adr/9999.md"
        )
        assert "scope_violation" not in item.payload
        assert "scope_violation_summary" not in item.payload
        assert "scope_correction_paths" not in item.payload
        assert item.payload["git_error_retries"] == 2

    def test_transient_push_failure_retries_without_scope_violation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A transient push failure stays on the bounded Git RETRY path."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")

        stage.on_job_done(item, JobResult(ok=False, error="connection reset by peer"), ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert "scope_violation" not in item.payload
        assert item.payload["git_error_retries"] == 1

    def test_plan_scope_diagnostic_uses_the_shared_redacted_fallback(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The generic Git failure path retains its bounded redacted summary."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload["git_error_retries"] = GIT_ERROR_RETRY_CAP
        result = JobResult(
            ok=False,
            error="commit paths outside approved scope: " + "x" * 1000,
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FINISH_FAIL
        assert outcome.note.startswith("git_error: commit paths outside approved scope: ")
        assert item.payload["git_failure_summary"] == _git_failure_fallback(result)
        assert len(item.payload["git_failure_summary"]) <= 500

    def test_out_of_plan_diagnostic_does_not_route_a_scope_correction(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Out-of-plan evidence never creates another agent correction turn."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        _prepared_writer(item)
        item.attempts["implement"] = 1
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value={"scope_violation_unexpected_paths": ["docs/adr/9999.md"]},
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert item.state == "COMMIT_PUSH_WAIT"
        assert item.attempts["implement"] == 1
        assert item.payload["git_error_retries"] == 1
        assert "scope_correction_paths" not in item.payload
        assert "scope_violation_unexpected_paths" not in item.payload

    def test_repeated_plan_scope_diagnostic_uses_the_git_retry_cap(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Repeated diagnostics never bypass the ordinary retry budget."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        _prepared_writer(item)
        item.attempts["implement"] = 1
        item.payload["git_error_retries"] = GIT_ERROR_RETRY_CAP
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value={"scope_violation_unexpected_paths": ["docs/adr/9999.md"]},
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FINISH_FAIL
        assert outcome.note == "git_error: implementation changed paths outside approved scope"
        assert "implement_exhausted" not in outcome.note
        assert "scope_correction_paths" not in item.payload

    def test_out_of_plan_diagnostic_does_not_consume_implement_budget(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An exhausted implement budget does not create a scope gate."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        _prepared_writer(item)
        item.attempts["implement"] = ctx.budget("implement")
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value={"scope_violation_unexpected_paths": ["docs/adr/9999.md"]},
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert outcome.note.startswith("commit_push failed:")
        assert "implement_exhausted" not in outcome.note
        assert "scope_correction_paths" not in item.payload

    def test_out_of_plan_diagnostic_does_not_require_a_workspace(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Plan metadata has no separate correction or workspace gate."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.attempts["implement"] = 1
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value={"scope_violation_unexpected_paths": ["docs/adr/9999.md"]},
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert outcome.note.startswith("commit_push failed:")
        assert "scope_correction_paths" not in item.payload

    def test_remediation_plan_diagnostic_uses_the_generic_git_retry(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The address-review lane has no terminal plan-scope route."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="COMMIT_PUSH_WAIT")
        _prepared_writer(item)
        item.payload["implementation_remediation"] = True
        item.payload["remediation_threads"] = [{"thread_id": "t1", "body": "fix this"}]
        item.attempts["implement"] = 1
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value={"scope_violation_unexpected_paths": ["docs/adr/9999.md"]},
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert outcome.note.startswith("commit_push failed:")
        assert "scope_correction_paths" not in item.payload

    @pytest.mark.parametrize(
        "value",
        [
            {},
            {"scope_violation_unexpected_paths": []},
            {"scope_violation_unexpected_paths": "docs/adr/9999.md"},
            {"scope_violation_unexpected_paths": ["../escape.py"]},
            {"scope_violation_unexpected_paths": ["/etc/passwd"]},
            {"scope_violation_unexpected_paths": ["docs/adr/9999.md", 7]},
            {"scope_violation_unexpected_paths": [f"src/file_{index}.py" for index in range(51)]},
        ],
    )
    def test_out_of_plan_result_shape_never_routes_a_correction(
        self, value: object, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Every result shape uses the same generic retry without scope state."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        _prepared_writer(item)
        item.attempts["implement"] = 1
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value=value,
        )

        stage.on_job_done(item, result, ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.RETRY
        assert outcome.note.startswith("commit_push failed:")
        assert "scope_correction_paths" not in item.payload

    def test_out_of_plan_evidence_does_not_create_scope_payload(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Out-of-plan evidence stays diagnostic instead of creating scope state."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        _prepared_writer(item)
        result = JobResult(
            ok=False,
            error="implementation changed paths outside approved scope",
            value={
                "scope_violation_unexpected_paths": [
                    "src/b.py",
                    "src/a.py",
                    "src/a.py",
                ]
            },
        )

        stage.on_job_done(item, result, ctx)

        assert "scope_violation_unexpected_paths" not in item.payload
        assert item.payload["git_error"] is True
        assert "scope_correction_paths" not in item.payload

    @pytest.mark.parametrize("error", ["lock_timeout", "lock_metadata_error"])
    def test_push_lock_failure_finishes_without_git_retry(
        self,
        error: str,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """A push lock failure keeps its class and does not enter Git retries."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")

        stage.on_job_done(item, JobResult(ok=False, error=error), ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(Disposition.FINISH_FAIL, error)
        assert "git_error_retries" not in item.payload

    def test_worktree_success_resets_the_counter(self, make_ctx: Any, make_work_item: Any) -> None:
        """A successful worktree job ends the consecutive-failure streak."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload["git_error_retries"] = GIT_ERROR_RETRY_CAP

        stage.on_job_done(
            item, JobResult(ok=True, value=_worktree_receipt(item, path="/tmp/wt")), ctx
        )

        assert "git_error_retries" not in item.payload

    def test_push_success_resets_the_counter(self, make_ctx: Any, make_work_item: Any) -> None:
        """A successful commit+push ends the consecutive-failure streak."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload["git_error_retries"] = 1

        stage.on_job_done(item, JobResult(ok=True, value=True), ctx)

        assert "git_error_retries" not in item.payload


class TestReviewDecisionHandoff:
    """The implementation stage sends agent decisions through the host boundary."""

    def test_remediation_agent_output_builds_one_host_apply_job(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Submit stable finding decisions before the normal test state."""
        from hephaestus.automation.pipeline.github_jobs import ApplyPrReviewDecisionsRequest

        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=7, pr=70, state="REVIEW_DECISIONS_WAIT")
        item.payload["remediation_threads"] = [
            {"thread_id": "a" * 64, "path": "a.py", "line": 3, "body": "Fix this"}
        ]
        item.payload["_remediation_agent_response"] = (
            '{"review_decisions":[{"finding_id":"'
            + "a" * 64
            + '","reply":"Fixed.","resolved":true}]}'
        )

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitHubJob)
        assert result.job.descr == "apply_pr_review_decisions"
        assert result.on_done_state == "TEST_WAIT"
        assert isinstance(result.job.request, ApplyPrReviewDecisionsRequest)
        assert result.job.request.pr_number == 70
        assert result.job.request.remediation_threads.thaw() == item.payload["remediation_threads"]
        assert item.payload[PENDING_GITHUB_REQUEST] == result.job.request


class TestPlanScopeReadRetry:
    """A transient current-plan read retries before the stage holds."""

    @staticmethod
    def _request(issue: int = 7) -> ReadCurrentPlanScopeRequest:
        """Return a plan-scope request for the test repository."""
        return ReadCurrentPlanScopeRequest("test-org/test-repo", issue, 9999999999.0)

    def test_transient_failure_retries_with_the_worker_delay(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A journal read failure parks and then queues one fresh read."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=7, state="TESTFIX_WAIT")
        request = self._request()
        item.payload[PENDING_GITHUB_REQUEST] = request

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="comment_journal_read_error",
                value={
                    "failure_kind": "comment_journal_read_error",
                    "retry_delay_s": 5.0,
                },
            ),
            ctx,
        )
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.RETRY
        assert outcome.note == (
            "plan scope read failed due to comment_journal_read_error; "
            f"retrying within {implementation_module.PLAN_SCOPE_RETRY_CAP} attempts"
        )
        assert item.state == "TESTFIX_WAIT"
        assert item.payload["retry_delay_s"] == 5.0
        assert item.payload[implementation_module._PLAN_SCOPE_RETRIES] == 1
        assert implementation_module._PLAN_SCOPE_FAILURE not in item.payload

        retry = stage.step(item, ctx)

        assert isinstance(retry, JobRequest)
        assert isinstance(retry.job, GitHubJob)
        assert isinstance(retry.job.request, ReadCurrentPlanScopeRequest)
        assert retry.job.request != request
        assert item.payload[PENDING_GITHUB_REQUEST] == retry.job.request

    def test_success_clears_retry_markers(self, make_ctx: Any, make_work_item: Any) -> None:
        """A recovered read removes every stale retry marker."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=7, state="TESTFIX_WAIT")
        request = self._request()
        item.payload[PENDING_GITHUB_REQUEST] = request
        item.payload[implementation_module._PLAN_SCOPE_RETRIES] = 1
        item.payload[implementation_module._PLAN_SCOPE_FAILURE_CAUSE] = "github_timeout"
        receipt = CurrentPlanScopeRead(
            request=request,
            paths=("a.py",),
            plan_sha256="a" * 64,
        )

        stage.on_job_done(item, JobResult(ok=True, value=receipt), ctx)

        assert item.payload[implementation_module._PLAN_SCOPE_RECEIPT] == receipt
        assert item.payload[implementation_module._PLAN_SCOPE_STATE] == "TESTFIX_WAIT"
        assert implementation_module._PLAN_SCOPE_RETRIES not in item.payload
        assert implementation_module._PLAN_SCOPE_FAILURE_CAUSE not in item.payload
        assert not item.payload.get(implementation_module._PLAN_SCOPE_FAILURE)

    def test_exhausted_transient_failure_holds_with_its_bounded_cause(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Exhaustion keeps the closed failure kind for the operator."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=7, state="TESTFIX_WAIT")
        item.payload[PENDING_GITHUB_REQUEST] = self._request()
        item.payload[implementation_module._PLAN_SCOPE_RETRIES] = (
            implementation_module.PLAN_SCOPE_RETRY_CAP
        )

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="github_timeout",
                value={"failure_kind": "github_timeout", "retry_delay_s": 1.0},
            ),
            ctx,
        )
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note == "implementation_plan_scope_unavailable: github_timeout"
        assert item.payload[implementation_module._PLAN_SCOPE_FAILURE] is True
        assert item.payload[implementation_module._PLAN_SCOPE_FAILURE_CAUSE] == "github_timeout"
        assert "retry_delay_s" not in item.payload

    def test_unclassified_read_failure_stays_terminal(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A missing plan or identity conflict does not retry as a transport error."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=7, state="TESTFIX_WAIT")
        item.payload[PENDING_GITHUB_REQUEST] = self._request()

        stage.on_job_done(
            item,
            JobResult(ok=False, error="ValueError: current plan scope is unavailable"),
            ctx,
        )
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note == (
            "implementation_plan_scope_unavailable: ValueError: current plan scope is unavailable"
        )
        assert implementation_module._PLAN_SCOPE_RETRIES not in item.payload
        assert "retry_delay_s" not in item.payload


class TestWorktreeAndAdvise:
    """WORKTREE_WAIT / DIRTY_DECISION_WAIT / ADVISE_WAIT."""

    def test_promoted_direct_writer_result_binds_the_implementer_workspace(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The worktree receipt carries its promoted revision into implementation."""
        stage = ImplementationStage()
        promoted_path = Path("/tmp/promoted-direct-writer")
        source_revision = "b" * 40
        branch = "1-auto-impl-direct-abcdef"

        def prepare(
            item_number: int,
            lane: SourceLane,
            revision: str,
            *,
            branch: str | None = None,
            deadline: object = None,
        ) -> WorkspaceBinding:
            raise AssertionError("The stage must use its accepted source receipt.")

        paths = SimpleNamespace(
            repo_root="/tmp/repo",
            worktree="/tmp/repo/worktree",
            source_workspaces=SimpleNamespace(prepare_bounded=prepare),
        )
        ctx = make_ctx(paths=paths)
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = branch
        item.payload["_direct_scope_base_sha"] = source_revision

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(
                    item,
                    path=str(promoted_path),
                    revision=source_revision,
                    direct_scope_reservation={
                        "branch": branch,
                        "base_sha": source_revision,
                    },
                ),
            ),
            ctx,
        )
        item.state = "IMPLEMENT_WAIT"

        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, AgentJob)
        assert request.job.cwd == promoted_path
        assert request.job.workspace is not None
        assert request.job.workspace.revision == source_revision
        assert item.payload["_impl_source_receipt"].revision == source_revision
        assert item.payload["_impl_source_revision"] == source_revision

    def test_worktree_wait_dispatches_to_handler(self, make_ctx: Any, make_work_item: Any) -> None:
        """WORKTREE_WAIT routes through the dedicated state handler."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        expected = StageOutcome(Disposition.ADVANCE, "dispatched")

        with patch.object(stage, "_worktree_wait", create=True, return_value=expected) as mock:
            result = stage.step(item, ctx)

        assert result == expected
        mock.assert_called_once_with(item, ctx)

    def test_worktree_wait_requests_refreshed_worktree(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """WORKTREE_WAIT submits a create_worktree GitJob with refresh_base."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"

        result = _create_after_empty_probe(stage, item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "create_worktree"
        # The short repository key remains the scheduler identity, while Git
        # transport must authenticate against the canonical GitHub owner/name.
        assert result.job.repo == "test-repo"
        assert result.job.expected_repository == "test-org/test-repo"
        assert result.job.kwargs == {
            "issue_number": 1,
            "branch_name": "1-auto-impl",
            "refresh_base": True,
            "repo_root": "/tmp/repo",
            "source_lane": "impl",
            "record_initial_creation": True,
        }
        assert result.on_done_state == "DIRTY_DECISION_WAIT"

    def test_normal_clean_review_failback_reenters_writable_remediation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A normal review failback does not enter reply-only inspection."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/implementation-writer"
        item.payload.update(
            {
                "existing_pr": True,
                "implementation_remediation": True,
                "implementation_writer_restored": True,
                "_impl_source_revision": "a" * 40,
            }
        )

        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "create_worktree"
        assert result.job.kwargs["sync_to_remote"] is True

    def test_post_review_rebase_reuses_the_writer_stowed_for_read_only_review(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Merge-wait re-entry must reuse the same-run writer checkout."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/implementation-writer"
        item.payload.update(
            {
                "post_review_rebase_required": True,
                "rebase_reason": "manual",
                "implementation_writer_restored": True,
            }
        )

        binding = _prepared_writer(item)
        result = stage.step(item, make_ctx())

        assert result == Continue(next_state="DIRTY_DECISION_WAIT")
        assert item.payload["worktree_dirty"] is False
        assert item.payload["sync_restored_writer_before_rebase"] is True
        assert "implementation_writer_restored" not in item.payload

        item.state = result.next_state
        dirty = stage.step(item, make_ctx())
        assert dirty == Continue(next_state="REBASE_WAIT")

        item.state = dirty.next_state
        _consume_rebase_discovery(stage, item, make_ctx())
        rebase = stage.step(item, make_ctx())
        assert isinstance(rebase, JobRequest)
        assert isinstance(rebase.job, GitJob)
        assert rebase.job.workspace == binding
        assert rebase.job.kwargs["sync_to_expected_remote_head"] is True
        assert rebase.job.kwargs["pr_number"] == 1001

    def test_restored_writer_head_drift_returns_to_fresh_review(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A restored writer that syncs past its rebase proof is never published."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
        item.payload["rebase_reason"] = "manual"
        item.payload.update(
            {
                "post_review_rebase_required": True,
                "sync_restored_writer_before_rebase": True,
            }
        )

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value={
                    "rebased": False,
                    "published": False,
                    "head_drift": True,
                    "head_sha": "b" * 40,
                },
            ),
            ctx,
        )
        result = stage.step(item, ctx)

        assert result == Continue(next_state="ADOPTED")
        assert "post_review_rebase_required" not in item.payload
        assert "sync_restored_writer_before_rebase" not in item.payload
        assert "rebase_complete" not in item.payload

    def test_started_worktree_preserves_its_stable_lane(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A started stable branch resumes at its lane head after origin moves."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload.update({"implementation_started": True, "dirty_direct_checked": True})

        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.kwargs == {
            "issue_number": 1,
            "branch_name": "1-auto-impl",
            "refresh_base": False,
            "repo_root": "/tmp/repo",
            "source_lane": "impl",
            "preserve_started_lane": True,
        }

    def test_direct_scope_worktree_uses_its_bootstrap_pin_without_refresh(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A direct fresh implementation is cut only from the synchronized SHA."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        result = _create_after_empty_probe(stage, item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.kwargs == {
            "issue_number": 1,
            "branch_name": "1-auto-impl",
            "refresh_base": False,
            "repo_root": "/tmp/repo",
            "source_lane": "impl",
            "record_initial_creation": True,
            "base_sha": "a" * 40,
        }

    @pytest.mark.parametrize("base_sha", [None, "a" * 40], ids=["ordinary", "direct"])
    def test_started_worktree_continues_from_its_lane_without_a_base_refresh(
        self, base_sha: str | None, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A continuation keeps its lane head instead of rechecking the origin base."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload.update({"dirty_direct_checked": True, "implementation_started": True})
        if base_sha is not None:
            item.payload["_direct_scope_base_sha"] = base_sha

        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.kwargs == {
            "issue_number": 1,
            "branch_name": "1-auto-impl",
            "refresh_base": False,
            "preserve_started_lane": True,
            "repo_root": "/tmp/repo",
            "source_lane": "impl",
        }

    def test_started_direct_worktree_does_not_require_a_new_reservation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A started lane keeps its existing reservation and accepted writer."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload.update(
            {
                "dirty_direct_checked": True,
                "implementation_started": True,
                "_direct_scope_base_sha": "a" * 40,
            }
        )

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(item, path="/tmp/lane", revision="b" * 40),
            ),
            make_ctx(),
        )

        assert item.worktree == "/tmp/lane"
        assert "git_error" not in item.payload

    def test_direct_scope_worktree_forwards_branch_nonce(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A direct branch nonce also selects the matching worktree path."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        run_nonce = "d" * 32
        item.branch = f"1-auto-impl-direct-{run_nonce}"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        result = _create_after_empty_probe(stage, item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.kwargs["direct_worktree_nonce"] == run_nonce

    def test_adopted_direct_pr_reuses_the_nonce_encoded_in_its_branch(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An existing direct PR returns to its original managed writer path."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        run_nonce = "d" * 32
        item.branch = f"1-auto-impl-direct-{run_nonce}"
        item.payload["existing_pr"] = True

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.kwargs == {
            "issue_number": 1,
            "branch_name": f"1-auto-impl-direct-{run_nonce}",
            "refresh_base": False,
            "repo_root": "/tmp/repo",
            "source_lane": "impl",
            "direct_worktree_nonce": run_nonce,
            "sync_to_remote": True,
            "pr_number": 1001,
            "implementation_adoption_head": "a" * 40,
        }

    def test_adopted_direct_pr_rejects_a_malformed_writer_identity(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An external lookalike branch cannot claim a managed direct path."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-not-a-trusted-nonce"
        item.payload["existing_pr"] = True

        assert stage.step(item, make_ctx()) == StageOutcome(
            Disposition.FINISH_FAIL,
            "direct_scope_worktree_nonce_invalid",
        )

    def test_worktree_result_stores_path_and_dirty_state(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A dict worktree result stores path, dirty flag, status, and diff."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        result = JobResult(
            ok=True,
            value=_worktree_receipt(
                item,
                path="/tmp/wt",
                dirty=True,
                status="M x.py",
                diff="+x",
                content_snapshot=_DIRTY_CONTENT_SNAPSHOT,
            ),
        )

        stage.on_job_done(item, result, ctx)

        assert item.worktree == "/tmp/wt"
        assert item.payload["worktree_dirty"] is True
        assert item.payload["worktree_status"] == "M x.py"
        assert item.payload["worktree_diff"] == "+x"
        assert item.payload["worktree_content_snapshot"] == _DIRTY_CONTENT_SNAPSHOT

    def test_failed_worktree_result_clears_all_stale_dirty_identity_metadata(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A failed retry cannot reuse a prior dirty snapshot or its identity."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload.update(
            {
                "worktree_dirty": True,
                "worktree_status": "M old.py",
                "worktree_diff": "+old",
                "worktree_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "worktree_branch": "old-branch",
                "worktree_head_sha": "a" * 40,
            }
        )

        stage.on_job_done(item, JobResult(ok=False, error="checkout failed"), make_ctx())

        for key in (
            "worktree_dirty",
            "worktree_status",
            "worktree_diff",
            "worktree_content_snapshot",
            "worktree_branch",
            "worktree_head_sha",
        ):
            assert key not in item.payload

    def test_direct_worktree_result_stores_remote_reservation_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Finished can release a failed direct run only from this exact receipt."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40
        result = JobResult(
            ok=True,
            value=_worktree_receipt(
                item,
                path="/tmp/wt",
                direct_scope_reservation={
                    "branch": "1-auto-impl",
                    "base_sha": "a" * 40,
                },
            ),
        )

        stage.on_job_done(item, result, ctx)

        assert item.worktree == "/tmp/wt"
        assert item.payload["_direct_scope_reservation"] == {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": False,
        }

    def test_stable_worktree_accepts_the_validated_resumed_source_head(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A stable resume advances the coordinator base with its source receipt."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40
        reservation = {
            "branch": "1-auto-impl",
            "base_sha": "b" * 40,
            "created_by_this_attempt": False,
        }

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(
                    item,
                    path="/tmp/wt",
                    revision="b" * 40,
                    direct_scope_reservation=reservation,
                ),
            ),
            make_ctx(),
        )

        assert item.worktree == "/tmp/wt"
        assert "git_error" not in item.payload
        assert item.payload["_direct_scope_base_sha"] == "b" * 40
        assert item.payload["_direct_scope_reservation"] == reservation

    def test_legacy_nonce_worktree_requires_its_original_reservation_base(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A legacy nonce reservation cannot move its original base pin."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-" + "c" * 32
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(
                    item,
                    path="/tmp/wt",
                    revision="b" * 40,
                    direct_scope_reservation={
                        "branch": item.branch,
                        "base_sha": "b" * 40,
                        "created_by_this_attempt": True,
                    },
                ),
            ),
            make_ctx(),
        )

        assert item.worktree == ""
        assert item.payload["git_error"] is True
        assert item.payload["_direct_scope_base_sha"] == "a" * 40

    def test_direct_ownership_failure_preserves_remote_reservation_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Finished can release a direct reservation after an ownership failure."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: receipt unavailable",
                value={
                    "path": "/tmp/wt",
                    WORKTREE_MATERIALIZED_KEY: True,
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl",
                        "base_sha": "a" * 40,
                    },
                },
            ),
            make_ctx(),
        )

        assert item.worktree == "/tmp/wt"
        assert item.payload["_direct_scope_reservation"] == {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": False,
        }

    def test_writer_receipt_result_persists_final_source_revision(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Advice binds the writer to the final receipt revision after refresh."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(item, path="/tmp/wt", revision="b" * 40),
            ),
            make_ctx(),
        )

        assert item.worktree == "/tmp/wt"
        assert item.payload["_impl_source_revision"] == "b" * 40

    def test_direct_worktree_rejects_missing_remote_reservation_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A fresh direct agent cannot run without its creation lease receipt."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item, JobResult(ok=True, value=_worktree_receipt(item, path="/tmp/wt")), ctx
        )

        assert item.worktree == ""
        assert item.payload["git_error"] is True

    def test_adopted_direct_worktree_does_not_require_a_fresh_reservation_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An existing direct PR reuses its writer without creating a new lease."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-" + "b" * 32
        item.payload["existing_pr"] = True
        # The new direct cursor's bootstrap pin is still present, but it does
        # not authorize or require a replacement reservation for this PR.
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=_worktree_receipt(item, path="/tmp/wt", dirty=False, status="", diff=""),
            ),
            ctx,
        )

        assert item.worktree == "/tmp/wt"
        assert "git_error" not in item.payload
        assert "_direct_scope_reservation" not in item.payload
        item.state = "DIRTY_DECISION_WAIT"
        assert stage.step(item, ctx) == Continue(next_state="ADOPTED")

    def test_worktree_string_result_cannot_authorize_a_writer(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A path without source authority cannot start a writer job."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")

        stage.on_job_done(item, JobResult(ok=True, value="/tmp/wt2"), ctx)

        assert item.worktree == ""
        assert item.payload["git_error"] is True

    def test_clean_worktree_retry_clears_a_prior_dirty_snapshot(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A clean retry cannot reuse dirty metadata from an earlier attempt."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload.update(
            {
                "worktree_dirty": True,
                "worktree_status": " M changed.py",
                "worktree_diff": "+changed",
                "worktree_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
                "worktree_branch": "1-auto-impl",
                "worktree_head_sha": "a" * 40,
            }
        )

        stage.on_job_done(
            item,
            JobResult(ok=True, value=_worktree_receipt(item, path="/tmp/clean-wt")),
            make_ctx(),
        )

        assert item.worktree == "/tmp/clean-wt"
        assert item.payload["worktree_dirty"] is False
        assert item.payload["worktree_status"] == ""
        assert item.payload["worktree_diff"] == ""
        assert "worktree_content_snapshot" not in item.payload
        assert "worktree_branch" not in item.payload
        assert "worktree_head_sha" not in item.payload

    def test_worktree_failure_retries_without_burning_budget(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A failed worktree job RETRYs; the implement budget is untouched."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")

        stage.on_job_done(item, JobResult(ok=False, error="disk full"), ctx)
        item.state = "DIRTY_DECISION_WAIT"
        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.RETRY
        assert item.attempts["implement"] == 0  # transient: no budget burned

    def test_confirmed_direct_reservation_collision_finishes_without_retry(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A confirmed branch collision stops before an agent or generic retry can run."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-abc123"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="direct_scope_reservation_collision",
                value={
                    "direct_scope_reservation_collision": {"branch": "1-auto-impl-direct-abc123"}
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            "direct_scope_reservation_collision",
        )
        assert item.attempts["implement"] == 0
        assert "git_error_retries" not in item.payload

    def test_direct_scope_stale_state_stops_without_a_git_retry(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Deterministic stale state stops the item with its predicate (#2905)."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-abc123"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="direct_scope_stale_state:local_ref",
                value={
                    "direct_scope_stale_state": {
                        "predicate": "local_ref",
                        "branch": "1-auto-impl-direct-abc123",
                        "detail": "local branch reference",
                    },
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl-direct-abc123",
                        "base_sha": "a" * 40,
                    },
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DECISION_WAIT"
        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            "direct_scope_stale_state: local_ref",
        )
        assert item.attempts["implement"] == 0
        assert "git_error" not in item.payload
        assert "git_error_retries" not in item.payload
        # The rollback may have left the server reservation, so Finished keeps
        # its receipt for the bounded conditional release.
        assert item.payload["_direct_scope_reservation"] == {
            "branch": "1-auto-impl-direct-abc123",
            "base_sha": "a" * 40,
        }

    def test_direct_scope_checkout_pin_mismatch_continues_from_the_lane(
        self, make_ctx: Any, make_work_item: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A moved trunk pin is diagnostic after the implementation lane starts."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-" + "d" * 32
        item.payload.update(
            {
                "_direct_scope_base_sha": "a" * 40,
                "dirty_direct_checked": True,
                "implementation_started": True,
            }
        )
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="direct_scope_stale_state:checkout_pin_mismatch",
                value={
                    "direct_scope_stale_state": {
                        "predicate": "checkout_pin_mismatch",
                        "branch": item.branch,
                        "detail": "checkout b; lane a",
                    }
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DECISION_WAIT"

        with caplog.at_level("WARNING"):
            outcome = stage.step(item, ctx)

        assert outcome == Continue(next_state="WORKTREE_WAIT")
        assert item.attempts["implement"] == 0
        assert "git_error_retries" not in item.payload
        assert "_direct_scope_reservation" not in item.payload
        assert "continuing from the managed lane" in caplog.text
        item.state = outcome.next_state
        retry = stage.step(item, ctx)
        assert isinstance(retry, JobRequest)
        assert isinstance(retry.job, GitJob)
        assert "base_sha" not in retry.job.kwargs
        assert retry.job.kwargs["refresh_base"] is False

    def test_checkout_pin_mismatch_before_start_finishes_without_releasing_a_branch(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An unstarted lane stops and leaves no reservation for Finished to release."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40
        detail = f"expected checkout pin {'a' * 40}, observed checkout HEAD {'b' * 40}"
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="direct_scope_stale_state:checkout_pin_mismatch",
                value={
                    "direct_scope_stale_state": {
                        "predicate": "checkout_pin_mismatch",
                        "branch": item.branch,
                        "detail": detail,
                    }
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DECISION_WAIT"

        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(
            Disposition.FINISH_FAIL,
            "direct_scope_stale_state: checkout_pin_mismatch",
        )
        assert item.attempts["implement"] == 0
        assert "git_error_retries" not in item.payload
        assert "_direct_scope_reservation" not in item.payload

        item.state = "CLEANUP"
        item.result = ItemResult(
            passed=False,
            reason="direct_scope_stale_state: checkout_pin_mismatch",
            final_stage=StageName.IMPLEMENTATION,
        )
        cleanup = FinishedStage([], [], []).step(item, ctx)
        assert not (
            isinstance(cleanup, JobRequest)
            and isinstance(cleanup.job, GitJob)
            and cleanup.job.op == "release_branch_reservation"
        )

    def test_worktree_rollback_failure_preserves_direct_reservation_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Finished can clean an early remote lease after the retry budget is exhausted."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                value={
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl",
                        "base_sha": "a" * 40,
                    }
                },
                error="worktree creation failed; reservation rollback failed",
            ),
            ctx,
        )

        assert item.payload["_direct_scope_reservation"] == {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": False,
        }
        assert item.payload["git_error"] is True

    def test_clean_worktree_skips_dirty_decision(self, make_ctx: Any, make_work_item: Any) -> None:
        """A clean worktree continues straight to ADVISE_WAIT."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="DIRTY_DECISION_WAIT")

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "REBASE_WAIT"

    def test_dirty_worktree_requests_decision_job(self, make_ctx: Any, make_work_item: Any) -> None:
        """A dirty reused worktree submits the COMMIT/STASH decision job."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="DIRTY_DECISION_WAIT")
        item.branch = "1-auto-impl"
        item.payload["worktree_dirty"] = True
        item.payload["worktree_status"] = "M x.py"

        _prepared_writer(item)
        item.payload["worktree_content_snapshot"] = _DIRTY_CONTENT_SNAPSHOT
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)  # narrow the job union
        assert result.job.descr == "dirty_decision"
        assert result.on_done_state == "DIRTY_DECISION_WAIT"
        assert result.job.prompt_kwargs["branch_name"] == "1-auto-impl"
        assert result.job.prompt_kwargs["status_text"] == "M x.py"

    def test_dirty_decision_result_stored(self, make_ctx: Any, make_work_item: Any) -> None:
        """The COMMIT/STASH decision lands in the payload."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="DIRTY_DECISION_WAIT")

        stage.on_job_done(item, JobResult(ok=True, value="COMMIT"), ctx)

        assert item.payload["dirty_decision"] == "COMMIT"

    def test_dirty_decision_uses_exact_final_action_then_requests_host_recovery(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Agent prose cannot bypass the host-owned dirty recovery boundary."""
        stage = ImplementationStage()
        ctx = make_ctx(
            config_overrides={"pi_dir": "/tmp/operator-pi"},
            github=FakeStageGitHub(
                pr_head_branch="1-auto-impl",
                pr_state={
                    "state": "OPEN",
                    "headRefOid": "a" * 40,
                    "headRefName": "1-auto-impl",
                    "autoMergeRequest": None,
                },
            ),
        )
        item = make_work_item(issue=1, pr=1001, state="DIRTY_DECISION_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"
        item.payload.update(
            {
                "existing_pr": True,
                "worktree_dirty": True,
                "worktree_branch": "1-auto-impl",
                "worktree_head_sha": "a" * 40,
                "worktree_status": " M x.py",
                "worktree_diff": "+x",
                "worktree_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
            }
        )

        binding = _prepared_writer(item)
        stage.on_job_done(
            item,
            JobResult(ok=True, value="Inspecting the changes.\n\nCOMMIT\n"),
            ctx,
        )
        recovery = stage.step(item, ctx)

        assert item.payload["dirty_decision"] == "COMMIT"
        assert isinstance(recovery, JobRequest)
        assert isinstance(recovery.job, GitJob)
        assert recovery.job.workspace == binding
        assert recovery.job.op == "recover_dirty_worktree"
        assert recovery.on_done_state == "DIRTY_RECOVERY_WAIT"
        assert recovery.job.kwargs["pre_action_head"] == "a" * 40
        assert recovery.job.kwargs["expected_remote_head"] == "a" * 40
        assert recovery.job.kwargs["content_snapshot"] == _DIRTY_CONTENT_SNAPSHOT
        assert recovery.job.kwargs["pi_dir"] == "/tmp/operator-pi"

    @pytest.mark.parametrize("output", ["commit", "COMMIT now", "STASH\nextra", ""])
    def test_dirty_decision_rejects_any_nonexact_final_action(
        self,
        output: str,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """Only an exact final COMMIT or STASH line can authorize recovery."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="DIRTY_DECISION_WAIT")
        item.payload["worktree_dirty"] = True

        stage.on_job_done(item, JobResult(ok=True, value=output), make_ctx())

        assert stage.step(item, make_ctx()) == StageOutcome(
            Disposition.FINISH_FAIL,
            "dirty_worktree_decision_invalid",
        )

    def test_dirty_recovery_success_rebinds_source_only_after_fresh_pr_check(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A durable recovery receipt binds the new source after a fresh PR read."""
        recovered_head = "b" * 40
        github = FakeStageGitHub(
            pr_head_branch="1-auto-impl",
            pr_state={
                "state": "OPEN",
                "headRefOid": recovered_head,
                "headRefName": "1-auto-impl",
                "autoMergeRequest": None,
            },
        )
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="DIRTY_RECOVERY_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/issue-1"
        item.payload.update(
            {
                "worktree_dirty": True,
                "worktree_head_sha": "a" * 40,
                "dirty_decision": "COMMIT",
                "dirty_recovery_next_state": "REBASE_WAIT",
                "dirty_recovery_receipt": {
                    "outcome": "recovered",
                    "failure_kind": None,
                    "action": "COMMIT",
                    "branch": "1-auto-impl",
                    "worktree_path": "/tmp/issue-1",
                    "pre_action_head": "a" * 40,
                    "current_head": recovered_head,
                    "expected_remote_head": "a" * 40,
                    "remote_head": recovered_head,
                    "published": True,
                    "stash_object": None,
                    "action_applied": True,
                    "final_clean": True,
                    "cause": "",
                },
            }
        )

        result = stage.step(item, make_ctx(github=github))

        assert result == Continue(next_state="REBASE_WAIT")
        assert item.payload["_impl_source_revision"] == recovered_head
        assert item.payload["rebase_expected_remote_sha"] == recovered_head
        assert item.payload["worktree_dirty"] is False

    def test_stash_recovery_hands_unchanged_lease_to_noop_adoption(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A stash recovery keeps the exact lease for the no-rebase handoff."""
        head = "a" * 40
        github = FakeStageGitHub(
            pr_head_branch="1-auto-impl",
            pr_state={
                "state": "OPEN",
                "headRefOid": head,
                "headRefName": "1-auto-impl",
                "autoMergeRequest": None,
            },
        )
        item = make_work_item(issue=1, pr=1001, state="DIRTY_RECOVERY_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/issue-1"
        item.payload.update(
            {
                "worktree_dirty": True,
                "worktree_head_sha": head,
                "dirty_decision": "STASH",
                "dirty_recovery_next_state": "ADOPTED",
                "dirty_recovery_receipt": {
                    "outcome": "recovered",
                    "failure_kind": None,
                    "action": "STASH",
                    "branch": "1-auto-impl",
                    "worktree_path": "/tmp/issue-1",
                    "pre_action_head": head,
                    "current_head": head,
                    "expected_remote_head": head,
                    "remote_head": head,
                    "published": False,
                    "stash_object": "d" * 40,
                    "action_applied": True,
                    "final_clean": True,
                    "cause": "",
                },
            }
        )

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == Continue(next_state="ADOPTED")
        assert item.payload["_impl_source_revision"] == head
        assert item.payload["rebase_expected_remote_sha"] == head

    def test_dirty_recovery_failure_keeps_source_unbound(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A partial recovery failure cannot bind source or continue implementation."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, pr=1001, state="DIRTY_RECOVERY_WAIT")
        item.worktree = "/tmp/preserved-dirty-worktree"
        item.payload["dirty_recovery_receipt"] = {
            "outcome": "failed",
            "failure_kind": "remote_postflight_drift",
            "action_applied": True,
            "current_head": "b" * 40,
        }

        result = stage.step(item, make_ctx())

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "dirty_recovery_remote_postflight_drift",
        )
        assert item.worktree == "/tmp/preserved-dirty-worktree"
        assert "_impl_source_revision" not in item.payload

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("action", "DELETE"),
            ("branch", "other-branch"),
            ("worktree_path", "/tmp/other-worktree"),
            ("pre_action_head", "c" * 40),
            ("expected_remote_head", "c" * 40),
            ("published", False),
            ("action_applied", False),
            ("final_clean", False),
        ],
    )
    def test_dirty_recovery_rejects_malformed_or_unpublished_commit_receipt(
        self,
        field: str,
        value: object,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """A success label cannot replace complete identity and durability proof."""
        old_head = "a" * 40
        new_head = "b" * 40
        github = FakeStageGitHub(
            pr_head_branch="1-auto-impl",
            pr_state={
                "state": "OPEN",
                "headRefOid": new_head,
                "headRefName": "1-auto-impl",
                "autoMergeRequest": None,
            },
        )
        item = make_work_item(issue=1, pr=1001, state="DIRTY_RECOVERY_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/issue-1"
        item.payload.update(
            {
                "worktree_head_sha": old_head,
                "dirty_decision": "COMMIT",
                "dirty_recovery_next_state": "REBASE_WAIT",
                "dirty_recovery_receipt": {
                    "outcome": "recovered",
                    "failure_kind": None,
                    "action": "COMMIT",
                    "branch": "1-auto-impl",
                    "worktree_path": "/tmp/issue-1",
                    "pre_action_head": old_head,
                    "current_head": new_head,
                    "expected_remote_head": old_head,
                    "remote_head": new_head,
                    "published": True,
                    "stash_object": None,
                    "action_applied": True,
                    "final_clean": True,
                    "cause": "",
                },
            }
        )
        item.payload["dirty_recovery_receipt"][field] = value

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "dirty_recovery_receipt_invalid",
        )
        assert "_impl_source_revision" not in item.payload

    @pytest.mark.parametrize(
        ("pr_branch", "pr_head"),
        [("other-branch", "b" * 40), ("1-auto-impl", "c" * 40)],
    )
    def test_dirty_recovery_rejects_fresh_pr_branch_or_head_drift(
        self,
        pr_branch: str,
        pr_head: str,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """A fresh PR identity change blocks source rebinding."""
        item = make_work_item(issue=1, pr=1001, state="DIRTY_RECOVERY_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/issue-1"
        item.payload.update(
            {
                "worktree_head_sha": "a" * 40,
                "dirty_decision": "COMMIT",
                "dirty_recovery_next_state": "REBASE_WAIT",
                "dirty_recovery_receipt": {
                    "outcome": "recovered",
                    "failure_kind": None,
                    "action": "COMMIT",
                    "branch": "1-auto-impl",
                    "worktree_path": "/tmp/issue-1",
                    "pre_action_head": "a" * 40,
                    "current_head": "b" * 40,
                    "expected_remote_head": "a" * 40,
                    "remote_head": "b" * 40,
                    "published": True,
                    "stash_object": None,
                    "action_applied": True,
                    "final_clean": True,
                    "cause": "",
                },
            }
        )
        github = FakeStageGitHub(
            pr_head_branch=pr_branch,
            pr_state={
                "state": "OPEN",
                "headRefOid": pr_head,
                "headRefName": pr_branch,
                "autoMergeRequest": None,
            },
        )

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "dirty_recovery_postflight_invalid",
        )
        assert "_impl_source_revision" not in item.payload

    def test_advise_disabled_skips_to_implement(self, make_ctx: Any, make_work_item: Any) -> None:
        """Advise disabled continues straight to IMPLEMENT_WAIT."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"no_advise": True})
        item = make_work_item(issue=1, state="ADVISE_WAIT")

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "IMPLEMENT_WAIT"

    def test_advise_enabled_requests_advise_job(self, make_ctx: Any, make_work_item: Any) -> None:
        """Advise enabled submits the advise job, findings land in payload."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="ADVISE_WAIT")

        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AthenaSkillJob)
        assert result.job.descr == "advise"
        assert result.job.request.kind == "advise"
        assert result.on_done_state == "IMPLEMENT_WAIT"

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value=AthenaSkillResult(
                    kind="advise",
                    context="prior learnings",
                    receipt={"binding": "ok"},
                ),
            ),
            ctx,
        )
        assert item.payload["advise_findings"] == "prior learnings"
        assert item.payload["athena_advise_receipt"] == {"binding": "ok"}

    def test_advise_uses_global_agent_selection(self, make_ctx: Any, make_work_item: Any) -> None:
        """Advise keeps the global provider and model when implementer differs."""
        stage = ImplementationStage()
        ctx = make_ctx(
            config_overrides={
                "agent": "opencode",
                "global_spec": AgentSpec(agent="opencode", model="Global", thinking="max"),
                "implementer_spec": AgentSpec(
                    agent="codex", model="Implementer", thinking="medium"
                ),
            }
        )
        item = make_work_item(issue=1, state="ADVISE_WAIT")
        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AthenaSkillJob)
        assert result.job.request.agent == "opencode"
        assert result.job.request.model == "Global:max"


def test_implementation_summary_retains_safe_athena_failure_class(
    make_ctx: Any, make_work_item: Any
) -> None:
    """The terminal implementation reason keeps the safe host failure class."""
    item = make_work_item(issue=2924, state="IMPLEMENT_WAIT")
    item.payload["athena_advise_error"] = (
        "remote_git_transport: fetch failed: remote Git transport unavailable"
    )

    result = ImplementationStage().step(item, make_ctx())

    assert result == StageOutcome(
        Disposition.FINISH_FAIL,
        "athena_advise_failed:remote_git_transport",
    )


class TestImplementBudget:
    """IMPLEMENT_WAIT budget semantics: agent_error consumes the budget."""

    def test_implement_requests_job_with_advise_findings(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """IMPLEMENT_WAIT submits the composed implement prompt job."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.branch = "1-auto-impl"
        item.payload["advise_findings"] = "use helpers"

        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)  # narrow the job union
        assert result.job.descr == "implement"
        assert result.job.prompt_builder is build_implementation_prompt
        assert result.on_done_state == "TEST_WAIT"
        assert result.job.prompt_kwargs["advise_findings"] == "use helpers"
        assert result.job.prompt_kwargs["branch_name"] == "1-auto-impl"
        prompt = result.job.prompt_builder(**result.job.prompt_kwargs)
        assert "use helpers" in prompt
        sandbox, codex_tools, workspace_write = _codex_implementation_grants(result.job)
        assert sandbox == "workspace-write"
        assert codex_tools == ("Bash", "Edit", "Glob", "Grep", "Read", "Write")
        assert workspace_write
        assert item.attempts["implement"] == 0  # submission burns nothing

    def test_implement_resumes_the_saved_direct_agent_session(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A retried direct implementation keeps its prior working context."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"agent": "codex"})
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.session_ids["implementer"] = "implement-session-id"

        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)
        assert result.job.resume_session_id == "implement-session-id"
        assert result.job.execution_request is not None
        assert result.job.execution_request.lifecycle is SessionLifecycle.RESUME_REQUIRED

    def test_codex_implement_job_carries_only_explicit_isolation_selection(
        self, make_ctx: Any, make_work_item: Any, tmp_path: Path
    ) -> None:
        """A Codex implement job carries the trusted inputs for worker admission."""
        lock = tmp_path / "deployment-lock.json"
        ctx = make_ctx(
            config_overrides={
                "agent": "codex",
                "codex_isolation_adapter": "production",
                "codex_isolation_deployment_lock": lock,
                "codex_isolation_deployment_lock_sha256": "a" * 64,
            }
        )
        item = make_work_item(issue=3019, state="IMPLEMENT_WAIT")

        _prepared_writer(item)

        result = ImplementationStage().step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)
        assert result.job.codex_isolation_adapter == "production"
        assert result.job.codex_isolation_deployment_lock == lock
        assert result.job.codex_isolation_deployment_lock_sha256 == "a" * 64
        assert result.job.codex_isolation_request is None

    def test_codex_gate_keeps_plan_scope_without_adapter(
        self, make_ctx: Any, make_work_item: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Native Codex on an unsupported platform keeps its approved publication scope."""
        monkeypatch.setattr(
            "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
            lambda *_args, **_kwargs: False,
        )

        class PlannedGitHub(FakeStageGitHub):
            def discover_plan(self, issue_number: int) -> Any:
                return PlanDiscoveryResult.found(
                    "# Implementation Plan\n\n## Files to Modify\n\n- `src/change.py`\n"
                )

        github = PlannedGitHub(labels=[STATE_PLAN_GO], has_plan=True)
        ctx = make_ctx(config_overrides={"agent": "codex"}, github=github)
        item = make_work_item(issue=3019, state="GATE")

        result = _step_after_plan_scope(ImplementationStage(), item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "WORKTREE_WAIT"
        scope = implementation_module._codex_publication_kwargs(item, ctx, "a" * 40)
        assert isinstance(scope, dict)
        assert scope["allowed_paths"] == ("src/change.py",)

    def test_non_codex_implement_job_has_no_codex_isolation_inputs(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A non-Codex implement job cannot receive Codex adapter authority."""
        ctx = make_ctx(config_overrides={"agent": "claude"})
        item = make_work_item(issue=3019, state="IMPLEMENT_WAIT")

        _prepared_writer(item)

        result = ImplementationStage().step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)
        assert result.job.codex_isolation_adapter is None
        assert result.job.codex_isolation_deployment_lock is None
        assert result.job.codex_isolation_deployment_lock_sha256 is None
        assert result.job.codex_isolation_request is None

    def test_implement_submission_clears_stale_results(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Submission clears any stale error/summary from a prior attempt."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.payload["implement_error"] = True  # stale attempt-1 failure
        item.payload["implement_summary"] = "old summary"

        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert "implement_error" not in item.payload
        assert "implement_summary" not in item.payload

    def test_implement_success_counts_attempt_and_stores_safe_status(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A completed implement job retains safe status, not agent output."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.payload["implement_summary"] = "stale private agent output"

        stage.on_job_done(item, JobResult(ok=True, value="Implemented the helper"), ctx)

        assert item.attempts["implement"] == 1
        assert "implement_summary" not in item.payload
        assert item.payload["implement_agent_ok"] is True
        assert item.payload["implement_agent_returncode"] is None
        assert item.payload["implement_summary_available"] is True

    def test_implement_failure_counts_attempt_and_retries(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """agent_error consumes the implement budget then RETRYs (doc rule)."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")

        stage.on_job_done(item, JobResult(ok=False, error="claude crashed"), ctx)
        item.state = "TEST_WAIT"
        result = stage.step(item, ctx)

        assert item.attempts["implement"] == 1  # budget consumed
        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.RETRY
        assert result.note == "agent_error"
        assert item.state == "WORKTREE_WAIT"

        retry = stage.step(item, ctx)

        assert isinstance(retry, JobRequest)
        assert isinstance(retry.job, GitJob)
        assert retry.job.descr == "claim_dirty_direct_continuation"
        assert item.attempts["implement"] == 1

    def test_codex_inventory_uncertainty_finishes_without_reusing_the_worktree(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A quarantined Codex worktree cannot enter another implementation turn."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")

        stage.on_job_done(
            item,
            JobResult(ok=False, error="codex_adapter_inventory_uncertain"),
            ctx,
        )
        item.state = "TEST_WAIT"
        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.FINISH_FAIL, "codex_isolation_quarantined")
        assert item.attempts["implement"] == 1

    def test_agent_tool_failure_with_no_diff_never_enters_no_commit_cleanup(
        self,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """A failed tool session cannot reach commit, skip, or branch cleanup."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=2634, state="IMPLEMENT_WAIT")
        reservation = {"branch": "2634-auto-impl", "base_sha": "a" * 40}
        item.payload["_direct_scope_reservation"] = reservation

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=(
                    "agent_error: codex_nested_sandbox_unsupported: "
                    "run the outer loop outside the enclosing API sandbox"
                ),
                stdout_tail="No edits were made; no diff exists.",
            ),
            ctx,
        )
        item.state = "TEST_WAIT"

        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(Disposition.RETRY, "agent_error")
        assert item.payload["_direct_scope_reservation"] == reservation
        assert "no_commits" not in item.payload
        assert "_direct_scope_local_branch_cleanup" not in item.payload
        assert github.mutation_log == []

    def test_implement_budget_exhaustion_finishes_failed(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """At the ROUTES implement budget (2) the stage finishes failed."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.attempts["implement"] = 2  # ROUTES budget consumed

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FINISH_FAIL
        assert result.note == "implement_exhausted"

    def test_implement_budget_comes_from_routes(self, make_ctx: Any) -> None:
        """The implement/test_fix budgets are ROUTES data, not stage constants."""
        ctx = make_ctx()

        assert ctx.budget("implement") == 2
        assert ctx.budget("test_fix") == 1

    def test_budget_override_changes_the_cap(self, make_ctx: Any, make_work_item: Any) -> None:
        """An injected budget_fn (ROUTES stand-in) moves the exhaustion point."""
        from dataclasses import replace

        stage = ImplementationStage()
        ctx = replace(make_ctx(), budget_fn=lambda name: 5)
        item = make_work_item(issue=1, state="IMPLEMENT_WAIT")
        item.attempts["implement"] = 2  # would exhaust under the default budget

        _prepared_writer(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)  # 2 < 5: still admitted


class TestTestsAndFix:
    """TEST_WAIT / TESTFIX_WAIT: repository validation bounded by test_fix."""

    def test_hephaestus_runs_required_checks_without_opt_in(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Hephaestus always runs its repository-owned required-check suite."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(
            issue=1,
            repo="Hephaestus",
            state="TEST_WAIT",
        )

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        assert result.job.argv == implementation_module.HEPHAESTUS_REQUIRED_CHECK_ARGV
        assert result.job.verified_runner_source_revision == ""
        assert result.job.timeout_s == 7200
        assert item.payload["test_command"] == "bash scripts/run_ci_local.sh all --rebuild"

    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_failed_podman_preflight_starts_with_native_fallback(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A failed selected-machine preflight retains the macOS native gate."""
        stage = ImplementationStage()
        ctx = make_ctx(
            org="HomericIntelligence",
            config_overrides={"podman_machine_preflight_failed": True},
        )
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        assert result.job.argv == PRE_PR_TEST_ARGV
        assert result.job.verified_runner_source_revision is None
        assert item.payload["pre_pr_runner_mode"] == "native"
        assert item.payload["pre_pr_fallback_reason"] == "container-engine-unavailable"

    def test_hephaestus_required_checks_cannot_be_replaced_by_generic_override(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Programmatic generic-test overrides cannot weaken Hephaestus's gate."""
        stage = ImplementationStage()
        ctx = make_ctx(
            org="HomericIntelligence",
            config_overrides={
                "run_pre_pr_tests": True,
                "pre_pr_test_argv": ("pytest", "tests/custom", "-q"),
            },
        )
        item = make_work_item(
            issue=1,
            repo="Hephaestus",
            state="TEST_WAIT",
        )

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        assert result.job.argv == implementation_module.HEPHAESTUS_REQUIRED_CHECK_ARGV
        assert result.job.verified_runner_source_revision == ""

    @pytest.mark.parametrize("candidate_kind", ["modified", "symlink"])
    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_candidate_runner_protocol_cannot_authorize_native_fallback(
        self,
        make_ctx: Any,
        make_work_item: Any,
        tmp_path: Path,
        candidate_kind: str,
    ) -> None:
        """Candidate runner bytes cannot authorize the Darwin fallback."""
        repo, trusted_revision = _committed_runner_fixture(
            tmp_path,
            "#!/bin/bash\nexit 0\n",
        )
        runner = repo / "scripts" / "run_ci_local.sh"
        candidate_source = (
            "#!/bin/bash\n"
            "printf '%s\\n' "
            "'HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent' >&2\n"
            "exit 75\n"
        )
        if candidate_kind == "modified":
            runner.write_text(candidate_source, encoding="utf-8")
            runner.chmod(0o755)
        else:
            candidate_runner = repo / "candidate-runner.sh"
            candidate_runner.write_text(candidate_source, encoding="utf-8")
            candidate_runner.chmod(0o755)
            runner.unlink()
            runner.symlink_to(candidate_runner)

        direct = subprocess.run(
            ["bash", str(runner)],
            cwd=repo,
            text=True,
            capture_output=True,
            check=False,
        )
        assert direct.returncode == 75
        assert direct.stderr == ("HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n")

        github = FakeStageGitHub(labels=["state:plan-go"])
        ctx = make_ctx(org="HomericIntelligence", github=github)
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        item.payload.update({"issue_title": "Repair tests", "issue_body": ""})
        item.worktree = str(repo)
        item.payload["_impl_source_revision"] = trusted_revision
        stage = ImplementationStage()

        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        assert request.job.verified_runner_source_revision == trusted_revision
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            result = pool._run(request.job)
        finally:
            pool.shutdown(mark_interrupted=False)

        assert result.error == "rc=1"
        assert result.stderr_tail.endswith(
            "The candidate CI runner cannot authorize native fallback.\n"
        )
        stage.on_job_done(item, result, ctx)
        item.state = "COMMIT_PUSH_WAIT"

        assert stage.step(item, ctx) == Continue(next_state="TESTFIX_WAIT")
        assert item.payload["tests_failed"] is True
        assert item.payload["pre_pr_runner_mode"] == "container"
        assert github.mutation_log == []

    @pytest.mark.parametrize(
        "swap_kind",
        ["rename", "ancestor-symlink", "helper-ancestor-symlink"],
    )
    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_runner_swap_cannot_authorize_or_publish(
        self,
        make_ctx: Any,
        make_work_item: Any,
        tmp_path: Path,
        swap_kind: str,
    ) -> None:
        """A runner path swap cannot authorize fallback or publication."""
        trusted_source = "#!/bin/bash\nexit 23\n"
        if swap_kind == "helper-ancestor-symlink":
            trusted_source = (
                "#!/bin/bash\n"
                'if [[ -n "${HEPHAESTUS_VERIFIED_INSTALL_HELPERS_FD:-}" ]]; then\n'
                '  source "/dev/fd/${HEPHAESTUS_VERIFIED_INSTALL_HELPERS_FD}"\n'
                "else\n"
                "  source scripts/shell/lib/install_helpers.sh\n"
                "fi\n"
                "exit 23\n"
            )
        repo, trusted_revision = _committed_runner_fixture(tmp_path, trusted_source)
        fake_bin, swap_marker = _write_runner_swap_git(
            tmp_path,
            repo,
            swap_kind=swap_kind,
        )
        github = FakeStageGitHub(labels=["state:plan-go"])
        ctx = make_ctx(org="HomericIntelligence", github=github)
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        item.worktree = str(repo)
        item.payload["_impl_source_revision"] = trusted_revision
        stage = ImplementationStage()
        host_bash = shutil.which("bash", path=os.defpath)
        assert host_bash is not None

        def host_executable(name: str) -> str:
            return str(fake_bin / "git") if name == "git" else host_bash

        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            with patch(
                "hephaestus.automation.verified_runner._trusted_host_executable",
                side_effect=host_executable,
            ):
                result = pool._run(request.job)
        finally:
            pool.shutdown(mark_interrupted=False)

        assert swap_marker.is_file()
        assert result.error == "rc=23"
        assert "HEPHAESTUS_CI_RUNNER_FAILURE" not in result.stderr_tail
        stage.on_job_done(item, result, ctx)
        item.state = "COMMIT_PUSH_WAIT"

        next_step = stage.step(item, ctx)
        assert next_step == Continue(next_state="TESTFIX_WAIT")
        assert not isinstance(next_step, JobRequest)
        assert item.payload["tests_failed"] is True
        assert item.payload["pre_pr_runner_mode"] == "container"
        assert item.payload.get("pre_pr_fallback_reason") is None
        assert item.pr is None
        assert github.mutation_log == []

    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_candidate_python_module_cannot_bypass_runner_snapshot(
        self,
        make_ctx: Any,
        make_work_item: Any,
        tmp_path: Path,
    ) -> None:
        """Candidate Python imports cannot bypass the trusted launcher."""
        repo, trusted_revision = _committed_runner_fixture(
            tmp_path,
            "#!/bin/bash\nexit 23\n",
        )
        (repo / "hashlib.py").write_text(
            (
                "import sys\n"
                'print("HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent", '
                "file=sys.stderr)\n"
                "raise SystemExit(75)\n"
            ),
            encoding="utf-8",
        )
        github = FakeStageGitHub(labels=["state:plan-go"])
        ctx = make_ctx(org="HomericIntelligence", github=github)
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        item.worktree = str(repo)
        item.payload["_impl_source_revision"] = trusted_revision
        stage = ImplementationStage()

        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            result = pool._run(request.job)
        finally:
            pool.shutdown(mark_interrupted=False)

        assert result.error == "rc=23"
        assert "HEPHAESTUS_CI_RUNNER_FAILURE" not in result.stderr_tail
        stage.on_job_done(item, result, ctx)
        item.state = "COMMIT_PUSH_WAIT"

        next_step = stage.step(item, ctx)
        assert next_step == Continue(next_state="TESTFIX_WAIT")
        assert not isinstance(next_step, JobRequest)
        assert item.payload["pre_pr_runner_mode"] == "container"
        assert item.pr is None
        assert github.mutation_log == []

    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_trusted_runner_protocol_preserves_native_fallback(
        self, make_ctx: Any, make_work_item: Any, tmp_path: Path
    ) -> None:
        """An unchanged trusted runner can request the Darwin fallback."""
        repo, trusted_revision = _committed_runner_fixture(
            tmp_path,
            (
                "#!/bin/bash\n"
                "printf '%s\\n' "
                "'HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent' >&2\n"
                "exit 75\n"
            ),
        )
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        item.worktree = str(repo)
        item.payload["_impl_source_revision"] = trusted_revision
        stage = ImplementationStage()
        host_git = shutil.which("git")
        host_bash = shutil.which("bash", path=os.defpath)
        assert host_git is not None
        assert host_bash is not None

        def host_executable(name: str) -> str:
            return host_git if name == "git" else host_bash

        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            with patch(
                "hephaestus.automation.verified_runner._trusted_host_executable",
                side_effect=host_executable,
            ):
                result = pool._run(request.job)
        finally:
            pool.shutdown(mark_interrupted=False)

        assert result.error == "rc=75", (result.stdout_tail, result.stderr_tail)
        stage.on_job_done(item, result, ctx)
        item.state = "COMMIT_PUSH_WAIT"

        assert stage.step(item, ctx) == Continue(next_state="TEST_WAIT")
        assert item.payload["pre_pr_runner_mode"] == "native"

    def test_hephaestus_required_checks_honor_explicit_timeout_override(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An operator-provided timeout takes precedence over the required-suite default."""
        stage = ImplementationStage()
        ctx = make_ctx(
            org="HomericIntelligence",
            config_overrides={"pre_pr_test_timeout": 9000},
        )
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        assert result.job.timeout_s == 9000

    def test_same_named_repo_in_another_org_preserves_configurable_gate(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Only the configured canonical Hephaestus repo gets its fixed gate."""
        stage = ImplementationStage()
        ctx = make_ctx(
            org="OtherOrg",
            config_overrides={
                "run_pre_pr_tests": True,
                "pre_pr_test_argv": ("pytest", "tests/custom", "-q"),
            },
        )
        item = make_work_item(
            issue=1,
            repo="Hephaestus",
            state="TEST_WAIT",
        )

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        assert result.job.argv == ("pytest", "tests/custom", "-q")

    def test_hephaestus_existing_pr_remediation_does_not_repeat_full_local_gate(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An ordinary existing PR does not repeat the full local gate."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(
            issue=1,
            pr=1001,
            repo="Hephaestus",
            state="TEST_WAIT",
        )
        item.payload["existing_pr"] = True

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "COMMIT_PUSH_WAIT"

    def test_tests_disabled_skip_to_commit_push(self, make_ctx: Any, make_work_item: Any) -> None:
        """run_pre_pr_tests=False (the default) skips the test leg."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="TEST_WAIT")

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "COMMIT_PUSH_WAIT"

    def test_tests_enabled_request_build_test_job(self, make_ctx: Any, make_work_item: Any) -> None:
        """run_pre_pr_tests=True submits the vetted pytest BuildTestJob."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"run_pre_pr_tests": True})
        item = make_work_item(issue=1, state="TEST_WAIT")
        item.payload["tests_failed"] = True  # stale prior round result

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        expected_argv = ("uv", "run", "pytest", "tests", "-q", "--tb=short")
        assert expected_argv == PRE_PR_TEST_ARGV
        assert result.job.argv == expected_argv
        assert result.on_done_state == "COMMIT_PUSH_WAIT"
        assert "tests_failed" not in item.payload  # stale result cleared at submit

    def test_tests_enabled_use_configured_argv(self, make_ctx: Any, make_work_item: Any) -> None:
        """The pre-PR test command comes from config when overridden."""
        stage = ImplementationStage()
        ctx = make_ctx(
            config_overrides={
                "run_pre_pr_tests": True,
                "pre_pr_test_argv": ("pytest", "tests/custom", "-q"),
            }
        )
        item = make_work_item(issue=1, state="TEST_WAIT")

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, BuildTestJob)
        assert result.job.argv == ("pytest", "tests/custom", "-q")

    def test_failed_tests_route_to_testfix(self, make_ctx: Any, make_work_item: Any) -> None:
        """A red test run stores the output and routes to TESTFIX_WAIT."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="TEST_WAIT")

        stage.on_job_done(
            item, JobResult(ok=False, value=1, stdout_tail="FAILED test_x", error="exit 1"), ctx
        )
        item.state = "COMMIT_PUSH_WAIT"
        result = stage.step(item, ctx)

        assert item.payload["tests_failed"] is True
        assert "FAILED test_x" in item.payload["test_output"]
        assert isinstance(result, Continue)
        assert result.next_state == "TESTFIX_WAIT"

    @pytest.mark.parametrize(
        "reason",
        [
            "container-engine-absent",
            "container-engine-unavailable",
            "container-start-failed",
        ],
    )
    def test_exact_container_handoff_uses_fixed_native_command(
        self, make_ctx: Any, make_work_item: Any, reason: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The exact Darwin protocol selects and reports the fixed native command."""
        stage = ImplementationStage()
        ctx = make_ctx(
            org="HomericIntelligence",
            config_overrides={"pre_pr_test_argv": ("pytest", "tests/custom", "-q")},
        )
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")

        initial = stage.step(item, ctx)
        assert isinstance(initial, JobRequest)
        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    stderr_tail=(
                        "[CI] Container engine is unavailable.\n"
                        f"HEPHAESTUS_CI_RUNNER_FAILURE: {reason}\n"
                    ),
                    error="rc=75",
                ),
                ctx,
            )
            item.state = "COMMIT_PUSH_WAIT"
            transition = stage.step(item, ctx)
            assert transition == Continue(next_state="TEST_WAIT")
            item.state = transition.next_state
            native = stage.step(item, ctx)

        assert isinstance(native, JobRequest)
        assert isinstance(native.job, BuildTestJob)
        assert native.job.argv == PRE_PR_TEST_ARGV
        assert native.job.descr == "pre_pr_tests_native_fallback"
        assert item.payload["pre_pr_runner_mode"] == "native"
        assert item.payload["pre_pr_fallback_reason"] == reason
        assert f"runner failure={reason}" in caplog.text
        assert "platform=darwin" in caplog.text
        assert f"command={shlex.join(PRE_PR_TEST_ARGV)}" in caplog.text

    def test_native_mode_remains_transition_authority_after_restart(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Durable native mode requests its test after a process restart."""
        item = make_work_item(issue=1, repo="Hephaestus", state="COMMIT_PUSH_WAIT")
        item.payload["pre_pr_runner_mode"] = "native"
        item.payload["pre_pr_fallback_reason"] = "container-start-failed"

        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            result = ImplementationStage().step(item, make_ctx(org="HomericIntelligence"))

        assert result == Continue(next_state="TEST_WAIT")

    @pytest.mark.parametrize("state", ["COMMIT_PUSH_WAIT", "TEST_WAIT"])
    def test_persisted_native_mode_is_rejected_on_non_darwin(
        self, make_ctx: Any, make_work_item: Any, state: str
    ) -> None:
        """A different platform cannot reuse a Darwin fallback decision."""
        item = make_work_item(issue=1, repo="Hephaestus", state=state)
        item.payload["pre_pr_runner_mode"] = "native"
        item.payload["pre_pr_fallback_reason"] = "container-start-failed"

        with patch(_IMPLEMENTATION_PLATFORM, "linux"):
            result = ImplementationStage().step(item, make_ctx(org="HomericIntelligence"))

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "pre_pr_runner_unavailable",
        )

    @pytest.mark.parametrize(
        ("stderr_tail", "error", "value"),
        [
            ("", "rc=75", None),
            ("HEPHAESTUS_CI_RUNNER_FAILURE: unknown\n", "rc=75", None),
            (
                "HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n"
                "HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n",
                "rc=75",
                None,
            ),
            (
                "HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent",
                "rc=75",
                None,
            ),
            ("HEPHAESTUS_CI_RUNNER_FAIL", "rc=75", None),
            (
                "embedded HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n",
                "rc=75",
                None,
            ),
            (
                "HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\nlater diagnostic\n",
                "rc=75",
                None,
            ),
            (
                "HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n",
                "rc=1",
                None,
            ),
            ("", "timeout", None),
            ("", "FileNotFoundError: runner executable is absent", None),
            ("", "host_verification_failed", {"failure_kind": "runner"}),
        ],
    )
    def test_malformed_and_worker_failures_cannot_authorize_native_mode(
        self,
        make_ctx: Any,
        make_work_item: Any,
        stderr_tail: str,
        error: str,
        value: object,
    ) -> None:
        """Malformed output, timeouts, and worker errors stay blocking."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        stage.step(item, ctx)

        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            stage.on_job_done(
                item,
                JobResult(ok=False, value=value, stderr_tail=stderr_tail, error=error),
                ctx,
            )
        item.state = "COMMIT_PUSH_WAIT"

        assert stage.step(item, ctx) == Continue(next_state="TESTFIX_WAIT")
        assert item.payload["tests_failed"] is True
        assert item.payload["pre_pr_runner_mode"] == "container"

    def test_stdout_marker_cannot_authorize_or_forge_a_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Process output cannot create a transition or receipt."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        stage.step(item, ctx)
        marker = "HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent"

        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    stdout_tail=marker,
                    stderr_tail=f"{marker}\n",
                    error="rc=75",
                ),
                ctx,
            )

        assert item.payload["tests_failed"] is True

        item = make_work_item(issue=2, repo="Hephaestus", state="TEST_WAIT")
        stage.step(item, ctx)
        item.payload["test_command"] = "attacker-controlled command"
        stage.on_job_done(
            item,
            JobResult(ok=True, stdout_tail=f"HEPHAESTUS_CI_RUNNER_FALLBACK: {marker}"),
            ctx,
        )
        assert item.payload["test_receipt"] == (
            "`bash scripts/run_ci_local.sh all --rebuild` — passed"
        )

    def test_linux_exact_handoff_skips_pre_pr_checks_and_relies_on_ci(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A valid Linux signal skips the local checks and lets CI verify.

        The container runner is absent on this host, and Linux has no native
        fallback. Failing the item would discard completed implementation
        work; the required CI checks on the pull request verify it instead
        (#3629).
        """
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        item.payload["test_command"] = "bash scripts/run_ci_local.sh all --rebuild"
        stage.step(item, ctx)
        with (
            patch(_IMPLEMENTATION_PLATFORM, "linux"),
            patch(
                "hephaestus.automation.pipeline.stages.implementation"
                ".implementation._commit_push_request",
                return_value="proceeded",
            ) as push,
        ):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    stderr_tail=("HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n"),
                    error="rc=75",
                ),
                ctx,
            )

            item.state = "COMMIT_PUSH_WAIT"
            result = stage.step(item, ctx)

        assert result == "proceeded"
        push.assert_called_once()
        assert "pre_pr_runner_unavailable" not in item.payload
        assert "test_command" not in item.payload
        assert "tests_failed" not in item.payload
        assert item.payload["pre_pr_runner_mode"] == "container"

    def test_configured_non_container_command_cannot_authorize_native_mode(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Only the canonical container command can request native mode."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"run_pre_pr_tests": True})
        item = make_work_item(issue=1, state="TEST_WAIT")
        stage.step(item, ctx)
        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    stderr_tail=("HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-absent\n"),
                    error="rc=75",
                ),
                ctx,
            )

        assert item.payload["tests_failed"] is True

    def test_worker_subprocess_start_failure_is_blocking(
        self, make_ctx: Any, make_work_item: Any, tmp_path: Path
    ) -> None:
        """The production worker start-error result cannot authorize native mode."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path,
        )
        try:
            with patch(
                "hephaestus.automation.pipeline.worker_pool.run_subprocess",
                side_effect=FileNotFoundError("runner executable is absent"),
            ):
                result = pool._run(request.job)
        finally:
            pool.shutdown(mark_interrupted=False)

        assert result.error == "FileNotFoundError: runner executable is absent"
        stage.on_job_done(item, result, ctx)
        assert item.payload["tests_failed"] is True
        assert item.payload["pre_pr_runner_mode"] == "container"

    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_native_fallback_failure_blocks_commit_and_pr(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A native fallback failure still routes to test repair."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")

        initial = stage.step(item, ctx)
        assert isinstance(initial, JobRequest)

        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    stderr_tail=("HEPHAESTUS_CI_RUNNER_FAILURE: container-engine-unavailable\n"),
                    error="rc=75",
                ),
                ctx,
            )
        item.state = "COMMIT_PUSH_WAIT"
        transition = stage.step(item, ctx)
        assert transition == Continue(next_state="TEST_WAIT")
        item.state = "TEST_WAIT"
        fallback = stage.step(item, ctx)
        assert isinstance(fallback, JobRequest)

        item.state = "TEST_WAIT"
        stage.on_job_done(
            item,
            JobResult(ok=False, value=23, stdout_tail="FAILED native check"),
            ctx,
        )
        item.state = "COMMIT_PUSH_WAIT"
        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "TESTFIX_WAIT"
        assert item.payload["tests_failed"] is True

    @patch(_IMPLEMENTATION_PLATFORM, "darwin")
    def test_native_mode_persists_through_test_fix_rerun(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A test fix reruns the fixed native command, not the container command."""
        stage = ImplementationStage()
        ctx = make_ctx(github=_PlannedWriterGitHub(), org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        _prepared_writer(item)
        stage.step(item, ctx)
        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    stderr_tail=("HEPHAESTUS_CI_RUNNER_FAILURE: container-start-failed\n"),
                    error="rc=75",
                ),
                ctx,
            )
        item.state = "COMMIT_PUSH_WAIT"
        assert stage.step(item, ctx) == Continue(next_state="TEST_WAIT")
        item.state = "TEST_WAIT"
        first_native = stage.step(item, ctx)
        assert isinstance(first_native, JobRequest)
        stage.on_job_done(
            item,
            JobResult(ok=False, stdout_tail="FAILED native verification", error="rc=23"),
            ctx,
        )
        item.state = "COMMIT_PUSH_WAIT"
        assert stage.step(item, ctx) == Continue(next_state="TESTFIX_WAIT")
        item.state = "TESTFIX_WAIT"
        fix = _step_after_plan_scope(stage, item, ctx)
        assert isinstance(fix, JobRequest)
        stage.on_job_done(item, JobResult(ok=True, value="fixed"), ctx)
        item.state = "TEST_WAIT"

        second_native = stage.step(item, ctx)
        assert isinstance(second_native, JobRequest)
        assert second_native.job.argv == PRE_PR_TEST_ARGV
        assert second_native.job.descr == "pre_pr_tests_native_fallback"

    def test_green_tests_clear_failure_state(self, make_ctx: Any, make_work_item: Any) -> None:
        """A green run clears any prior failure payload."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="TEST_WAIT")
        item.payload["tests_failed"] = True
        item.payload["test_output"] = "old"

        stage.on_job_done(item, JobResult(ok=True, value=0), ctx)

        assert "tests_failed" not in item.payload
        assert "test_output" not in item.payload

    def test_green_tests_record_command_receipt_for_pr(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A passing host test run leaves its exact command and outcome for the PR."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"run_pre_pr_tests": True})
        item = make_work_item(issue=1, state="TEST_WAIT")

        stage.step(item, ctx)
        stage.on_job_done(item, JobResult(ok=True, value=0), ctx)

        assert item.payload["test_receipt"] == "`uv run pytest tests -q --tb=short` — passed"

    def test_green_tests_quote_the_pytest_summary(self, make_ctx: Any, make_work_item: Any) -> None:
        """A passing run reports what its retained output says ran."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"run_pre_pr_tests": True})
        item = make_work_item(issue=1, state="TEST_WAIT")

        stage.step(item, ctx)
        stage.on_job_done(
            item,
            JobResult(ok=True, value=0, stdout_tail="....\n\n1 passed in 0.12s\n"),
            ctx,
        )

        assert item.payload["test_receipt"] == (
            "`uv run pytest tests -q --tb=short` — passed; last pytest summary: 1 passed in 0.12s"
        )

    def test_green_tests_mark_a_summary_with_no_executed_test(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An all-skip run reports that no test body executed."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"run_pre_pr_tests": True})
        item = make_work_item(issue=1, state="TEST_WAIT")

        stage.step(item, ctx)
        stage.on_job_done(
            item,
            JobResult(ok=True, value=0, stdout_tail="ss\n1 skipped in 0.02s\n"),
            ctx,
        )

        assert item.payload["test_receipt"] == (
            "`uv run pytest tests -q --tb=short` — passed; "
            "last pytest summary: 1 skipped in 0.02s (no test executed)"
        )

    def test_green_tests_make_no_claim_for_an_unreadable_tail(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A tail with no summary keeps the command-only receipt."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"run_pre_pr_tests": True})
        item = make_work_item(issue=1, state="TEST_WAIT")

        stage.step(item, ctx)
        stage.on_job_done(
            item,
            JobResult(ok=True, value=0, stdout_tail="collected 0 items\n"),
            ctx,
        )

        assert item.payload["test_receipt"] == "`uv run pytest tests -q --tb=short` — passed"

    def test_container_green_tests_quote_the_pytest_summary(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The container receipt quotes the summary too."""
        stage = ImplementationStage()
        ctx = make_ctx(org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")

        stage.step(item, ctx)
        stage.on_job_done(
            item,
            JobResult(ok=True, value=0, stdout_tail="7 passed, 1 warning in 4.20s\n"),
            ctx,
        )

        assert item.payload["test_receipt"] == (
            f"`{shlex.join(implementation_module.HEPHAESTUS_REQUIRED_CHECK_ARGV)}` — passed; "
            "last pytest summary: 7 passed, 1 warning in 4.20s"
        )

    def test_testfix_requests_drive_green_job(self, make_ctx: Any, make_work_item: Any) -> None:
        """The first test repair starts a drive-green session, not an implementer resume."""
        stage = ImplementationStage()
        ctx = make_ctx(
            github=_PlannedWriterGitHub(),
            config_overrides={
                "implementer_spec": AgentSpec(agent="claude", model="implementer-model"),
                "drive_green_spec": AgentSpec(agent="codex", model="drive-green-model"),
                "codex_isolation_adapter": "test-adapter",
                "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
                "codex_isolation_deployment_lock_sha256": "a" * 64,
            },
        )
        item = make_work_item(issue=1, state="TESTFIX_WAIT")
        _prepared_writer(item)
        item.payload["test_output"] = "FAILED test_y"
        item.session_ids[AGENT_IMPLEMENTER] = "implementer-session"

        result = _step_after_plan_scope(stage, item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)  # narrow the job union
        assert result.job.descr == "test_fix"
        assert result.job.agent == "codex"
        assert result.job.model == "drive-green-model"
        assert result.job.session_agent == AGENT_IMPLEMENTER
        assert result.job.session_key == "drive-green"
        assert result.job.resume_session_id is None
        assert result.job.resume_binding is None
        assert result.job.execution_request is not None
        assert result.job.execution_request.lifecycle == SessionLifecycle.START_NEW
        assert result.job.codex_isolation_adapter == "test-adapter"
        assert result.job.codex_isolation_deployment_lock == Path("/deployment/lock.json")
        assert result.job.codex_isolation_deployment_lock_sha256 == "a" * 64
        assert result.job.prompt_builder is build_test_fix_prompt
        assert result.job.prompt_kwargs["test_output"] == "FAILED test_y"
        sandbox, codex_tools, workspace_write = _codex_implementation_grants(result.job)
        assert sandbox == "workspace-write"
        assert codex_tools == ("Bash", "Edit", "Glob", "Grep", "Read", "Write")
        assert workspace_write
        assert result.on_done_state == "TEST_WAIT"

        stage.on_job_done(item, JobResult(ok=True, value="fixed"), ctx)
        assert item.attempts["test_fix"] == 1

    def test_hephaestus_red_gate_returns_to_implementer_then_gates_pr_creation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A red one-shot gate is fixed and rerun before commit, push, or PR creation."""
        stage = ImplementationStage()
        ctx = make_ctx(github=_PlannedWriterGitHub(), org="HomericIntelligence")
        item = make_work_item(issue=1, repo="Hephaestus", state="TEST_WAIT")
        _prepared_writer(item)
        item.payload.update({"issue_title": "Repair tests", "issue_body": ""})

        first_gate = stage.step(item, ctx)
        assert isinstance(first_gate, JobRequest)
        assert isinstance(first_gate.job, BuildTestJob)

        stage.on_job_done(
            item,
            JobResult(ok=False, value=1, stderr_tail="required checks failed"),
            ctx,
        )
        item.state = first_gate.on_done_state
        failed_gate = stage.step(item, ctx)
        assert isinstance(failed_gate, Continue)
        assert failed_gate.next_state == "TESTFIX_WAIT"

        item.state = failed_gate.next_state
        fixer = _step_after_plan_scope(stage, item, ctx)
        assert isinstance(fixer, JobRequest)
        assert isinstance(fixer.job, AgentJob)
        assert fixer.job.descr == "test_fix"
        assert fixer.on_done_state == "TEST_WAIT"

        stage.on_job_done(item, JobResult(ok=True, value="fixed"), ctx)
        item.state = fixer.on_done_state
        second_gate = stage.step(item, ctx)
        assert isinstance(second_gate, JobRequest)
        assert isinstance(second_gate.job, BuildTestJob)

        stage.on_job_done(item, JobResult(ok=True, value=0), ctx)
        item.state = second_gate.on_done_state
        commit_push = stage.step(item, ctx)
        assert isinstance(commit_push, JobRequest)
        assert isinstance(commit_push.job, GitJob)
        assert commit_push.on_done_state == "PR_CREATE"

    def test_testfix_resumes_the_saved_drive_green_session(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A later test repair resumes only the drive-green conversation."""
        stage = ImplementationStage()
        ctx = make_ctx(github=_PlannedWriterGitHub(), config_overrides={"agent": "codex"})
        item = make_work_item(issue=1, state="TESTFIX_WAIT")
        _prepared_writer(item)
        item.session_ids[AGENT_IMPLEMENTER] = "implementer-session"
        item.session_ids["drive-green"] = "drive-green-session"
        drive_green_binding = object()
        item.session_bindings["drive-green"] = drive_green_binding

        result = _step_after_plan_scope(stage, item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, AgentJob)
        assert result.job.session_key == "drive-green"
        assert result.job.resume_session_id == "drive-green-session"
        assert result.job.resume_binding is drive_green_binding
        assert result.job.execution_request is not None
        assert result.job.execution_request.lifecycle == SessionLifecycle.RESUME_REQUIRED

    def test_testfix_budget_exhaustion_finishes_failed(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """At the test_fix budget (1) still-red tests finish failed."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="TESTFIX_WAIT")
        item.attempts["test_fix"] = 1

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FINISH_FAIL
        assert result.note == "tests_red"


class TestCommitPushAndPrCreate:
    """COMMIT_PUSH_WAIT / PR_CREATE: durable journal entry + deferral order."""

    def test_commit_push_requests_git_job(self, make_ctx: Any, make_work_item: Any) -> None:
        """COMMIT_PUSH_WAIT submits the commit_push GitJob."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"
        item.payload.update(
            {
                "issue_title": "Keep commit metadata closed",
                "issue_body": "Do not fetch issue data from a Git worker.",
            }
        )

        _prepared_writer(item)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "commit_push"
        assert result.job.kwargs == {
            "source_lane": "impl",
            "publish_base_sha": "a" * 40,
            "issue_number": 1,
            "issue_title": "Keep commit metadata closed",
            "issue_body": "Do not fetch issue data from a Git worker.",
            "repo_root": "/tmp/repo",
            "worktree_path": "/tmp/wt",
            "branch": "1-auto-impl",
            "agent": "claude",
            "agent_model": "",
            "git_message_timeout": 1200,
        }
        assert result.on_done_state == "PR_CREATE"

    def test_commit_push_rejects_missing_issue_metadata(
        self,
        make_ctx: Any,
        make_work_item: Any,
    ) -> None:
        """A Git worker job cannot fetch issue metadata after enqueue."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload.pop("issue_title")

        assert stage.step(item, make_ctx()) == StageOutcome(
            Disposition.FINISH_FAIL,
            "implementation_issue_metadata_invalid",
        )

    def test_commit_push_includes_configured_pi_dir(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """COMMIT_PUSH_WAIT supplies the trusted Pi configuration directory."""
        stage = ImplementationStage()
        ctx = make_ctx(config_overrides={"agent": "pi", "pi_dir": "/tmp/operator-pi"})
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"

        binding = _prepared_writer(item)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert result.job.kwargs["pi_dir"] == "/tmp/operator-pi"

    @pytest.mark.parametrize(
        "implementer_spec",
        [
            AgentSpec(agent="opencode"),
            AgentSpec(agent="opencode", model="Literal", thinking="medium"),
        ],
        ids=["default", "Literal:medium"],
    )
    def test_commit_push_uses_implementation_tool_and_model(
        self, make_ctx: Any, make_work_item: Any, implementer_spec: AgentSpec
    ) -> None:
        """Commit messages use the role tool and provider defaults."""
        stage = ImplementationStage()
        ctx = make_ctx(
            config_overrides={
                "agent": "codex",
                "global_spec": AgentSpec(agent="codex", model="Global", thinking="max"),
                "implementer_spec": implementer_spec,
            }
        )
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"

        binding = _prepared_writer(item)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert result.job.kwargs["agent"] == "opencode"
        assert result.job.kwargs["agent_model"] == implementer_spec.model_reference()

    def test_commit_push_uses_configured_codex_implementer_model(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Commit-message generation inherits the CLI-selected Codex tier and effort."""
        stage = ImplementationStage()
        ctx = make_ctx(
            config_overrides={
                "agent": "codex",
                "implementer_spec": AgentSpec(agent="codex", model="sol", thinking="medium"),
                "codex_isolation_adapter": "test-adapter",
                "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
                "codex_isolation_deployment_lock_sha256": "a" * 64,
            }
        )
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"
        item.payload["_impl_source_revision"] = "a" * 40
        plan = (
            "## Files to Modify\n"
            "- `hephaestus/agents/runtime.py`\n"
            "- `tests/unit/agents/test_runtime.py`\n"
        )
        with patch.object(
            ctx.github, "discover_plan", return_value=PlanDiscoveryResult.found(plan)
        ):
            scope_read = implementation_module._capture_codex_publication_scope(item, ctx)
            assert isinstance(scope_read, JobRequest)
            _complete_plan_scope_read(stage, item, ctx, scope_read)
            assert implementation_module._capture_codex_publication_scope(item, ctx) is None

        binding = _prepared_writer(item)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert result.job.kwargs["agent_model"] == "sol:medium"
        assert result.job.kwargs["scope_history_base_sha"] == "a" * 40
        assert result.job.kwargs["allowed_paths"] == (
            "hephaestus/agents/runtime.py",
            "tests/unit/agents/test_runtime.py",
        )

    def test_commit_push_carries_the_sealed_implementation_base(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A new branch can prove whether a clean local head needs publication."""
        stage = ImplementationStage()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"
        item.payload["_impl_source_revision"] = "a" * 40

        binding = _prepared_writer(item)
        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert result.job.kwargs["publish_base_sha"] == "a" * 40

    def test_direct_scope_commit_push_carries_its_remote_reservation_pin(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The publish job can reject a remote writer that changed the reservation."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = "/tmp/wt"
        item.payload["_direct_scope_base_sha"] = "a" * 40

        binding = _prepared_writer(item)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert result.job.kwargs["expected_remote_sha"] == "a" * 40

    def test_adopted_direct_commit_push_uses_its_pr_branch_without_a_fresh_pin(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An adopted PR must not lease-push against its cursor's trunk SHA."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, pr=1001, state="COMMIT_PUSH_WAIT")
        item.branch = "1-auto-impl-direct-" + "b" * 32
        item.worktree = "/tmp/wt"
        item.payload["existing_pr"] = True
        item.payload["_direct_scope_base_sha"] = "a" * 40

        binding = _prepared_writer(item)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.workspace == binding
        assert "expected_remote_sha" not in result.job.kwargs

    def test_commit_push_no_commit_sets_skip_payload(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A successful commit_push with value=False skips PR creation."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")

        stage.on_job_done(item, JobResult(ok=True, value=False), ctx)

        assert item.payload["no_commits"] is True

    def test_direct_no_commit_transfers_receipt_to_local_branch_cleanup(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Removing the remote no-op reservation must not strand its local ref."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
        }

        stage.on_job_done(item, JobResult(ok=True, value=False), ctx)

        assert item.payload["no_commits"] is True
        assert "_direct_scope_reservation" not in item.payload
        assert item.payload["_direct_scope_local_branch_cleanup"] == {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
        }

    def test_commit_push_success_consumes_direct_reservation_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A published branch must not be released by the terminal cleanup."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="COMMIT_PUSH_WAIT")
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": "a" * 40,
        }

        stage.on_job_done(item, JobResult(ok=True, value=True), ctx)

        assert "_direct_scope_reservation" not in item.payload

    def test_pr_create_journals_pr_without_auto_merge_mutation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """PR creation journals only the PR; merge authority is external."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, state="PR_CREATE")
        item.branch = "9-auto-impl"
        item.payload["issue_title"] = "Add the widget"
        item.payload["implement_summary"] = (
            "Added the widget.\n\n"
            "Full suite: 7,000 passed. Changes remain uncommitted at "
            "/private/tmp/issue-9."
        )

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.ADVANCE
        assert item.pr == 1001
        assert [name for name, _ in github.mutation_log] == ["gh_pr_create"]
        # The PR body is a get_pr_description body carrying the closing line.
        assert "Closes #9" in github.prs[1001]["body"]
        assert "Not run by the automation pipeline" in github.prs[1001]["body"]
        assert "7,000 passed" not in github.prs[1001]["body"]
        assert "remain uncommitted" not in github.prs[1001]["body"]
        assert "/private/tmp" not in github.prs[1001]["body"]
        assert github.prs[1001]["title"] == "chore: Add the widget"

    @pytest.mark.parametrize(
        ("issue_title", "expected_title"),
        [
            ("fix(ci): align commit enforcement", "fix(ci): align commit enforcement"),
            ("fix(): repair title normalization", "fix: repair title normalization"),
            ("fix: ", "fix: update"),
        ],
    )
    def test_pr_create_normalizes_issue_title_to_strict_conventional_form(
        self,
        make_ctx: Any,
        make_work_item: Any,
        issue_title: str,
        expected_title: str,
    ) -> None:
        """The created PR title always satisfies the strict squash-title gate."""
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, state="PR_CREATE")
        item.branch = "9-auto-impl"
        item.payload["issue_title"] = issue_title

        ImplementationStage().step(item, ctx)

        assert github.prs[1001]["title"] == expected_title

    def test_pr_create_includes_passing_host_test_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """PR testing metadata identifies the command the host actually ran."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, state="PR_CREATE")
        item.branch = "9-auto-impl"
        item.payload["test_receipt"] = "`uv run pytest tests/unit/example.py -q` — passed"

        stage.step(item, ctx)

        assert item.pr == 1001
        assert "`uv run pytest tests/unit/example.py -q` — passed" in github.prs[1001]["body"]

    def test_pr_create_does_not_call_the_removed_auto_merge_mutator(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A legacy mutator override cannot affect PR creation."""

        class DeferFailsGitHub(FakeStageGitHub):
            def defer_auto_merge(self, pr_number: int) -> None:
                raise RuntimeError(f"PR #{pr_number} remains armed")

        stage = ImplementationStage()
        ctx = make_ctx(github=DeferFailsGitHub())
        item = make_work_item(issue=9, state="PR_CREATE")
        item.branch = "9-auto-impl"

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.ADVANCE, "PR #1001 ready for review"
        )
        assert item.pr == 1001

    def test_pr_create_is_idempotent_for_existing_pr(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An item that already has a PR advances without a merge mutation."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, pr=777, state="PR_CREATE")

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.ADVANCE
        assert github.mutation_log == []

    def test_no_commits_advances_agent_opened_pr_to_review(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A verified PR opened by the agent advances instead of retrying."""
        stage = ImplementationStage()
        github = FakeStageGitHub(open_pr=1001, pr_head_branch="9-auto-impl")
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, state="PR_CREATE", payload={"no_commits": True})
        item.branch = "9-auto-impl"

        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.ADVANCE, "PR #1001 ready for review")
        assert item.pr == 1001
        assert "no_commits" not in item.payload
        assert github.mutation_log == []

    @pytest.mark.parametrize(
        ("open_pr", "state", "base_ref", "head_branch", "writable"),
        [
            pytest.param(None, "OPEN", "main", "9-auto-impl", True, id="no-open-pr"),
            pytest.param(1001, None, "main", "9-auto-impl", True, id="state-unavailable"),
            pytest.param(1001, "CLOSED", "main", "9-auto-impl", True, id="not-open"),
            pytest.param(1001, "OPEN", "develop", "9-auto-impl", True, id="wrong-base"),
            pytest.param(1001, "OPEN", "main", None, True, id="missing-head-branch"),
            pytest.param(1001, "OPEN", "main", "other-branch", True, id="wrong-head-branch"),
            pytest.param(1001, "OPEN", "main", "9-auto-impl", False, id="unwritable-head"),
        ],
    )
    def test_no_commits_rejects_ineligible_agent_opened_pr(
        self,
        make_ctx: Any,
        make_work_item: Any,
        open_pr: int | None,
        state: str | None,
        base_ref: str,
        head_branch: str | None,
        writable: bool,
    ) -> None:
        """An absent or ineligible PR retains the bounded no-work retry."""
        pr_state = (
            None
            if state is None
            else {
                "state": state,
                "headRefOid": "a" * 40,
                "autoMergeRequest": None,
                "baseRefName": base_ref,
            }
        )
        github = FakeStageGitHub(
            open_pr=open_pr,
            pr_head_branch=head_branch,
            pr_head_writable=writable,
            pr_state=pr_state,
        )
        item = make_work_item(issue=9, state="PR_CREATE", payload={"no_commits": True})
        item.branch = "9-auto-impl"

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "no_commit: agent_ok=unavailable; agent_returncode=unavailable; "
            "summary_available=false",
        )
        assert item.pr is None
        assert item.state == "PR_CREATE"
        assert item.payload["no_commits"]
        assert github.mutation_log == [
            ("gh_issue_upsert_comment", (9, "<!-- hephaestus:implementation-no-commit -->")),
            ("edit_labels", (9, (STATE_BLOCKED,), ())),
        ]

    @pytest.mark.parametrize(
        ("local_head", "remote_head", "expected"),
        [
            pytest.param(
                "b" * 40,
                "b" * 40,
                StageOutcome(Disposition.ADVANCE, "PR #1001 ready for review"),
                id="matching-head",
            ),
            pytest.param(
                "b" * 40,
                "c" * 40,
                StageOutcome(
                    Disposition.FINISH_FAIL,
                    "no_commit: agent_ok=unavailable; agent_returncode=unavailable; "
                    "summary_available=false",
                ),
                id="mismatching-head",
            ),
            pytest.param(
                "not-a-sha",
                "c" * 40,
                StageOutcome(Disposition.ADVANCE, "PR #1001 ready for review"),
                id="unusable-local-head",
            ),
        ],
    )
    def test_no_commits_pr_head_guard(
        self,
        make_ctx: Any,
        make_work_item: Any,
        local_head: str,
        remote_head: str,
        expected: StageOutcome,
    ) -> None:
        """A usable local head pins the candidate PR to the same revision."""
        github = FakeStageGitHub(
            open_pr=1001,
            pr_head_branch="9-auto-impl",
            pr_state={
                "state": "OPEN",
                "headRefOid": remote_head,
                "autoMergeRequest": None,
                "baseRefName": "main",
            },
        )
        item = make_work_item(
            issue=9,
            state="PR_CREATE",
            payload={"no_commits": True, "_worktree_cleanup_head_sha": local_head},
        )
        item.branch = "9-auto-impl"

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == expected
        assert item.pr == (1001 if expected.disposition is Disposition.ADVANCE else None)
        if expected.disposition is Disposition.ADVANCE:
            assert "no_commits" not in item.payload
            assert github.mutation_log == []
        else:
            assert item.payload["no_commits"]
            assert github.mutation_log == [
                ("gh_issue_upsert_comment", (9, "<!-- hephaestus:implementation-no-commit -->")),
                ("edit_labels", (9, (STATE_BLOCKED,), ())),
            ]

    @pytest.mark.parametrize(
        ("pr_state", "expected"),
        [
            pytest.param(
                {
                    "state": "OPEN",
                    "headRefOid": "a" * 40,
                    "autoMergeRequest": {"enabledAt": "2026-07-24T00:00:00Z"},
                    "baseRefName": "main",
                },
                StageOutcome(Disposition.BLOCKED, "auto_merge_already_armed"),
                id="externally-armed",
            ),
            pytest.param(
                {"state": "OPEN", "headRefOid": "a" * 40, "baseRefName": "main"},
                StageOutcome(Disposition.FINISH_FAIL, "pr_state_unverified"),
                id="incomplete-open-record",
            ),
        ],
    )
    def test_no_commits_adopted_pr_preserves_external_arm_gate(
        self,
        make_ctx: Any,
        make_work_item: Any,
        pr_state: dict[str, Any],
        expected: StageOutcome,
    ) -> None:
        """Adoption cannot bypass an armed or unverified external merge gate."""
        github = FakeStageGitHub(
            open_pr=1001,
            pr_head_branch="9-auto-impl",
            pr_state=pr_state,
        )
        item = make_work_item(issue=9, state="PR_CREATE", payload={"no_commits": True})
        item.branch = "9-auto-impl"

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == expected
        assert item.pr == 1001
        assert item.payload["no_commits"] is True
        assert github.mutation_log == []

    def test_no_commits_with_externally_armed_pr_blocks_without_skip_label(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A late external arm owns the PR and forbids the skip-label mutation."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            pr_state={
                "state": "OPEN",
                "headRefOid": "a" * 40,
                "autoMergeRequest": {"enabledAt": "2026-07-24T00:00:00Z"},
            }
        )
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, pr=1001, state="PR_CREATE", payload={"no_commits": True})

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.BLOCKED, "auto_merge_already_armed"
        )
        assert item.payload["no_commits"] is True
        assert github.mutation_log == []

    def test_no_commits_with_partial_pr_state_fails_without_skip_label(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An incomplete PR read cannot authorize the skip-label mutation."""
        stage = ImplementationStage()
        github = FakeStageGitHub(pr_state={"state": "OPEN", "headRefOid": "a" * 40})
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, pr=1001, state="PR_CREATE", payload={"no_commits": True})

        assert stage.step(item, ctx) == StageOutcome(Disposition.FINISH_FAIL, "pr_state_unverified")
        assert item.payload["no_commits"] is True
        assert github.mutation_log == []

    def test_unreadable_dependencies_keep_no_commit_result_resumable(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An unreadable dependency cannot become a terminal no-work result."""
        github = FakeStageGitHub(
            issue_body="Depends on #10",
            dependency_fact_batches=[RuntimeError("dependency read failed")],
        )
        item = make_work_item(
            issue=9,
            state="PR_CREATE",
            payload={"no_commits": True, "implement_summary": "Waiting."},
        )

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert isinstance(result, StageOutcome)
        assert result.disposition is Disposition.RETRY
        assert item.state == "PR_CREATE"
        assert item.payload["no_commits"] is True
        assert item.payload["retry_delay_s"] == 1.0
        assert github.dependency_fact_requests == [(10,)]
        assert github.mutation_log == []

    def test_dirty_direct_pr_creation_re_raises_transient_github_failure(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A transient GitHub failure does not mark the dirty-direct item blocked."""
        from hephaestus.git.gh.client import GitHubUnavailableError

        class FailingCreateGitHub(FakeStageGitHub):
            def create_pr(
                self,
                issue_number: int,
                branch: str,
                title: str,
                body: str,
                *,
                strict_absence: bool = False,
            ) -> int:
                del issue_number, branch, title, body, strict_absence
                raise GitHubUnavailableError("GitHub unavailable")

        github = FailingCreateGitHub()
        stage = ImplementationStage()
        item = make_work_item(issue=9, state="PR_CREATE")
        binding = _writer_binding(item)
        item.payload.update(
            {
                "dirty_direct_active": True,
                "dirty_direct_publication_result": {
                    "ok": True,
                    "value": {"pushed": True, "head_sha": "a" * 40},
                },
                "dirty_direct_binding": binding.to_dict(),
                "issue_title": "Fix the issue",
            }
        )

        with pytest.raises(GitHubUnavailableError):
            stage._create_dirty_direct_pr(item, make_ctx(github=github))

        assert item.pr is None
        assert STATE_BLOCKED not in github.labels.get(9, set())
        assert github.mutation_log == []

    def test_dirty_direct_pr_missing_head_branch_blocks_after_confirmation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A persistent missing head branch becomes a visible blocked outcome."""
        from hephaestus.git.gh.client import GitHubUnavailableError

        class MissingHeadGitHub(FakeStageGitHub):
            def create_pr(
                self,
                issue_number: int,
                branch: str,
                title: str,
                body: str,
                *,
                strict_absence: bool = False,
            ) -> int:
                del issue_number, branch, title, body, strict_absence
                return 1001

            def get_pr_head_branch(self, pr_number: int) -> str | None:
                del pr_number
                return None

        github = MissingHeadGitHub(
            pr_state={
                "state": "OPEN",
                "headRefOid": "a" * 40,
                "autoMergeRequest": None,
                "baseRefName": "main",
            }
        )
        stage = ImplementationStage()
        item = make_work_item(issue=9, state="PR_CREATE")
        binding = _writer_binding(item)
        item.payload.update(
            {
                "dirty_direct_active": True,
                "dirty_direct_publication_result": {
                    "ok": True,
                    "value": {"pushed": True, "head_sha": "a" * 40},
                },
                "dirty_direct_binding": binding.to_dict(),
                "issue_title": "Fix the issue",
            }
        )
        ctx = make_ctx(github=github)

        with pytest.raises(GitHubUnavailableError):
            stage._create_dirty_direct_pr(item, ctx)

        outcome = stage._create_dirty_direct_pr(item, ctx)

        assert outcome == StageOutcome(Disposition.FINISH_FAIL, "dirty_direct_pr_identity_invalid")
        assert STATE_BLOCKED in github.labels[9]

    def test_no_commit_publication_failure_is_not_silently_swallowed(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A failed visible-outcome write propagates for coordinator recovery."""
        from hephaestus.git.gh.client import GitHubUnavailableError

        class FailingGitHub(FakeStageGitHub):
            def upsert_issue_comment(
                self,
                issue_number: int,
                marker: str,
                body: str,
                *,
                legacy_marker: str | None = None,
            ) -> None:
                del issue_number, marker, body, legacy_marker
                raise GitHubUnavailableError("GitHub unavailable")

        github = FailingGitHub()
        item = make_work_item(issue=9, state="PR_CREATE", payload={"no_commits": True})
        item.branch = "9-auto-impl"

        with pytest.raises(GitHubUnavailableError):
            ImplementationStage().step(item, make_ctx(github=github))

    def test_no_commit_blocked_outcome_comment_starts_with_marker(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The blocked-outcome comment obeys the canonical marker contract."""

        class MarkerCheckingGitHub(FakeStageGitHub):
            def upsert_issue_comment(
                self,
                issue_number: int,
                marker: str,
                body: str,
                *,
                legacy_marker: str | None = None,
            ) -> None:
                assert body.startswith(f"{marker}\n")
                super().upsert_issue_comment(
                    issue_number,
                    marker,
                    body,
                    legacy_marker=legacy_marker,
                )

        github = MarkerCheckingGitHub()
        item = make_work_item(issue=9, state="PR_CREATE", payload={"no_commits": True})
        item.branch = "9-auto-impl"

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            "no_commit: agent_ok=unavailable; agent_returncode=unavailable; "
            "summary_available=false",
        )
        assert STATE_BLOCKED in github.labels[9]

    def test_no_commit_unconfirmed_blocked_label_retries(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An unconfirmed blocked label keeps the item retrying publication."""

        class IgnoringLabelGitHub(FakeStageGitHub):
            def edit_labels(self, issue_number: int, *, add: list[str], remove: list[str]) -> None:
                self._log("edit_labels", issue_number, tuple(add), tuple(remove))

        github = IgnoringLabelGitHub()
        item = make_work_item(issue=9, state="PR_CREATE", payload={"no_commits": True})
        item.branch = "9-auto-impl"

        result = ImplementationStage().step(item, make_ctx(github=github))

        assert isinstance(result, StageOutcome)
        assert result.disposition is Disposition.RETRY
        assert item.payload["retry_delay_s"] == 1.0
        assert STATE_BLOCKED not in github.labels.get(9, set())

    @pytest.mark.parametrize(
        ("agent_ok", "returncode", "summary", "expected_status"),
        [
            pytest.param(
                True,
                None,
                "Agent summary.",
                "agent_ok=true; agent_returncode=unavailable; summary_available=true",
                id="success-without-exit-code",
            ),
            pytest.param(
                True,
                0,
                None,
                "agent_ok=true; agent_returncode=0; summary_available=false",
                id="success-with-exit-code",
            ),
            pytest.param(
                True,
                17,
                "Raw agent output must stay private.",
                "agent_ok=true; agent_returncode=17; summary_available=true",
                id="observed-nonzero-exit-code",
            ),
            pytest.param(
                "malformed",
                True,
                None,
                "agent_ok=unavailable; agent_returncode=unavailable; summary_available=false",
                id="malformed-status",
            ),
        ],
    )
    def test_no_commit_terminal_preserves_agent_status_without_git_retry(
        self,
        make_ctx: Any,
        make_work_item: Any,
        agent_ok: object,
        returncode: object,
        summary: object,
        expected_status: str,
    ) -> None:
        """A no-work result stops once and reports only closed agent status."""
        github = FakeStageGitHub()
        item = make_work_item(issue=9, state="IMPLEMENT_WAIT")
        stage = ImplementationStage()
        process_failure = ProcessFailureMetadata(
            exception_class="CalledProcessError",
            returncode=returncode,  # type: ignore[arg-type]
        )
        stage.on_job_done(
            item,
            JobResult(
                ok=agent_ok,  # type: ignore[arg-type]
                value=summary,
                process_failure=process_failure,
            ),
            make_ctx(github=github),
        )
        item.state = "COMMIT_PUSH_WAIT"
        stage.on_job_done(
            item,
            JobResult(ok=True, value={"pushed": False}),
            make_ctx(github=github),
        )
        item.state = "PR_CREATE"

        with patch.object(stage, "_worktree_wait") as worktree_wait:
            result = stage.step(item, make_ctx(github=github))

        assert result == StageOutcome(
            Disposition.FINISH_FAIL,
            f"no_commit: {expected_status}",
        )
        worktree_wait.assert_not_called()
        assert item.attempts["implement"] == 1
        assert item.state == "PR_CREATE"
        assert item.payload["no_commits"] is True
        assert "git_error_retries" not in item.payload
        assert github.labels.get(9, set()) == {STATE_BLOCKED}
        assert github.mutation_log == [
            ("gh_issue_upsert_comment", (9, "<!-- hephaestus:implementation-no-commit -->")),
            ("edit_labels", (9, (STATE_BLOCKED,), ())),
        ]
        assert "Raw agent output" not in result.note

    def test_push_failure_retries_without_pr(self, make_ctx: Any, make_work_item: Any) -> None:
        """A non-"no commits" push failure RETRYs with no PR created."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")

        stage.on_job_done(item, JobResult(ok=False, error="remote hung up"), ctx)
        item.state = "PR_CREATE"
        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.RETRY
        assert github.mutation_log == []

    def test_push_failure_retry_reenters_commit_push_without_pr_mutation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A retried failed push must resubmit commit_push before creating a PR."""
        stage = ImplementationStage()
        github = FakeStageGitHub()
        ctx = make_ctx(github=github)
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"

        binding = _prepared_writer(item)
        stage.on_job_done(item, JobResult(ok=False, error="remote hung up"), ctx)
        item.state = "PR_CREATE"
        retry = stage.step(item, ctx)

        assert retry == StageOutcome(Disposition.RETRY, "commit_push failed: remote hung up")
        assert item.state == "COMMIT_PUSH_WAIT"
        assert github.mutation_log == []

        retry_job = stage.step(item, ctx)

        assert isinstance(retry_job, JobRequest)
        assert isinstance(retry_job.job, GitJob)
        assert retry_job.job.workspace == binding
        assert retry_job.job.op == "commit_push"
        assert github.mutation_log == []

    def test_unknown_state_fails(self, make_ctx: Any, make_work_item: Any) -> None:
        """An unknown state finishes failed instead of looping silently."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="BOGUS")

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FINISH_FAIL

    def test_no_issue_number_fails(self, make_ctx: Any, make_work_item: Any) -> None:
        """Step without an issue number finishes failed."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=None, state="ENTER")

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition == Disposition.FINISH_FAIL


class TestDirectPublicationRace:
    """A direct writer tracks the remote base it published itself (issue #3379)."""

    def test_initial_rebase_reservation_advances_direct_publication_base(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The writer's own published head becomes the recorded direct base."""
        stage = ImplementationStage()
        ctx = make_ctx()
        original = "a" * 40
        rebased = "b" * 40
        item = make_work_item(issue=1, state="REBASE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = original
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": original,
        }
        item.payload["rebase_reason"] = "implementation_start"

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value={
                    "head_sha": rebased,
                    "rebased": True,
                    "published": True,
                    "implementation_started": True,
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl",
                        "base_sha": rebased,
                    },
                },
            ),
            ctx,
        )

        assert original != rebased
        assert item.payload["_direct_scope_base_sha"] == rebased
        assert item.payload["_direct_scope_reservation"] == {
            "branch": "1-auto-impl",
            "base_sha": rebased,
        }
        assert item.payload["rebase_complete"] is True

    def test_initial_rebase_reservation_receipt_mismatch_keeps_original_base(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An invalid start receipt never advances the recorded direct base."""
        stage = ImplementationStage()
        original = "a" * 40
        item = make_work_item(issue=1, state="REBASE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = original
        reservation = {"branch": "1-auto-impl", "base_sha": original}
        item.payload["_direct_scope_reservation"] = reservation
        item.payload["rebase_reason"] = "implementation_start"

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value={
                    "head_sha": "c" * 40,
                    "rebased": True,
                    "published": True,
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl",
                        "base_sha": "b" * 40,
                    },
                },
            ),
            make_ctx(),
        )

        assert item.payload["_direct_scope_base_sha"] == original
        assert item.payload["_direct_scope_reservation"] == reservation
        assert "rebase_complete" not in item.payload
        assert item.payload["rebase_error"] is True

    def test_commit_push_pins_the_advanced_direct_publication_base(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The publish job leases against the base the writer published."""
        stage = ImplementationStage()
        ctx = make_ctx()
        original = "a" * 40
        rebased = "b" * 40
        item = make_work_item(issue=1, state="REBASE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = original
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": original,
        }
        item.payload["rebase_reason"] = "implementation_start"
        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value={
                    "head_sha": rebased,
                    "rebased": True,
                    "published": True,
                    "implementation_started": True,
                    "direct_scope_reservation": {
                        "branch": "1-auto-impl",
                        "base_sha": rebased,
                    },
                },
            ),
            ctx,
        )

        item.state = "COMMIT_PUSH_WAIT"
        item.payload.update({"issue_title": "A task", "issue_body": ""})
        binding = _prepared_writer(item, revision=rebased)
        request = stage.step(item, ctx)

        assert original != rebased
        assert isinstance(request, JobRequest)
        assert isinstance(request.job, GitJob)
        assert request.job.workspace == binding
        assert request.job.kwargs["expected_remote_sha"] == rebased

    def test_direct_implement_error_resets_dirty_direct_probe_latch(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A hard-failed direct writer re-attempts lane adoption before re-reserving."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="TEST_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "b" * 40
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": "b" * 40,
        }
        item.payload["dirty_direct_checked"] = True
        item.payload["implement_error"] = True

        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(Disposition.RETRY, "agent_error")
        assert item.state == "WORKTREE_WAIT"
        assert item.payload["dirty_direct_checked"] is False

    @pytest.mark.parametrize("shape", ["non_direct", "active"])
    def test_implement_error_keeps_probe_latch_outside_a_plain_direct_retry(
        self, make_ctx: Any, make_work_item: Any, shape: str
    ) -> None:
        """Non-direct items and adopted lanes never re-run the adoption probe."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="TEST_WAIT")
        item.branch = "1-auto-impl"
        item.payload["dirty_direct_checked"] = True
        item.payload["implement_error"] = True
        if shape == "non_direct":
            item.payload.pop("_direct_scope_base_sha", None)
        else:
            item.payload["dirty_direct_active"] = True

        outcome = stage.step(item, ctx)

        if shape == "active":
            # An adopted lane fails terminally before its retry branch runs.
            assert outcome == StageOutcome(Disposition.FINISH_FAIL, "dirty_direct_turn_failed")
        else:
            assert outcome == StageOutcome(Disposition.RETRY, "agent_error")
            assert item.state == "WORKTREE_WAIT"
        assert item.payload["dirty_direct_checked"] is True

    def test_worktree_reentry_after_implement_failure_emits_dirty_direct_probe(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Re-entry probes the lane the writer published instead of re-reserving it."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "b" * 40
        item.payload["_direct_scope_reservation"] = {
            "branch": "1-auto-impl",
            "base_sha": "b" * 40,
        }
        item.payload["implementation_started"] = True
        item.payload["dirty_direct_checked"] = False

        request = stage.step(item, ctx)

        assert isinstance(request, JobRequest)
        assert isinstance(request.job, GitJob)
        assert request.job.op == "claim_dirty_direct_continuation"
        assert request.job.kwargs["probe"] is True
        assert request.on_done_state == "DIRTY_DIRECT_CLAIM_WAIT"

    def test_worktree_reentry_resumes_verified_clean_preserved_writer_lane(
        self, tmp_path: Path, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Only a clean lane that matches its durable receipt is resumed."""
        from hephaestus.git.source_worktree import SourceWorkspaceManager
        from tests.unit.automation.test_source_worktree import _repository

        repo, _, head = _repository(tmp_path)
        manager = SourceWorkspaceManager(repo, repository="test-repo")
        binding = manager.prepare(1, SourceLane.IMPLEMENTATION, head, branch="1-auto-impl")
        receipt = manager._require_receipt(1, SourceLane.IMPLEMENTATION)
        stage = ImplementationStage()
        ctx = make_ctx(paths=SimpleNamespace(repo_root=repo, source_workspaces=manager))
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = str(binding.cwd)
        item.payload.update(
            {
                "implementation_started": True,
                "dirty_direct_checked": True,
                "_impl_source_workspace": binding.to_dict(),
                "_impl_source_revision": binding.revision,
                "_impl_source_receipt": receipt,
            }
        )

        result = stage.step(item, ctx)

        assert result == Continue(next_state="DIRTY_DECISION_WAIT")

    def test_worktree_reentry_resumes_verified_dirty_preserved_writer_lane(
        self, tmp_path: Path, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A dirty lane that still matches its receipt resumes without data loss."""
        from hephaestus.git.source_worktree import SourceWorkspaceManager
        from tests.unit.automation.test_source_worktree import _repository

        repo, _, head = _repository(tmp_path)
        manager = SourceWorkspaceManager(repo, repository="test-repo")
        binding = manager.prepare(1, SourceLane.IMPLEMENTATION, head, branch="1-auto-impl")
        (binding.cwd / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        receipt = manager._require_receipt(1, SourceLane.IMPLEMENTATION)
        stage = ImplementationStage()
        ctx = make_ctx(paths=SimpleNamespace(repo_root=repo, source_workspaces=manager))
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.worktree = str(binding.cwd)
        item.payload.update(
            {
                "implementation_started": True,
                "dirty_direct_checked": True,
                "_impl_source_workspace": binding.to_dict(),
                "_impl_source_revision": binding.revision,
                "_impl_source_receipt": receipt,
            }
        )

        result = stage.step(item, ctx)

        assert result == Continue(next_state="DIRTY_DECISION_WAIT")
        assert (binding.cwd / "tracked.txt").read_text(encoding="utf-8") == "dirty\n"

    def test_worktree_reentry_rejects_unmatched_dirty_preserved_writer_lane(
        self, tmp_path: Path, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A dirty lane that does not match the requested branch is not resumed."""
        from hephaestus.git.source_worktree import SourceWorkspaceManager
        from tests.unit.automation.test_source_worktree import _repository

        repo, _, head = _repository(tmp_path)
        manager = SourceWorkspaceManager(repo, repository="test-repo")
        binding = manager.prepare(1, SourceLane.IMPLEMENTATION, head, branch="1-auto-impl")
        (binding.cwd / "tracked.txt").write_text("dirty\n", encoding="utf-8")
        receipt = manager._require_receipt(1, SourceLane.IMPLEMENTATION)
        stage = ImplementationStage()
        ctx = make_ctx(paths=SimpleNamespace(repo_root=repo, source_workspaces=manager))
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "other-branch"
        item.worktree = str(binding.cwd)
        item.payload.update(
            {
                "implementation_started": True,
                "dirty_direct_checked": True,
                "_impl_source_workspace": binding.to_dict(),
                "_impl_source_revision": binding.revision,
                "_impl_source_receipt": receipt,
            }
        )

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "create_worktree"

    def test_dirty_direct_claim_adoption_routes_to_implement(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The armed claim from a completed start resumes the preserved lane."""
        from dataclasses import replace

        from hephaestus.agents.workspace import DirtyDirectClaim
        from hephaestus.automation.pipeline.jobs import DirtyDirectPlanInput

        stage = ImplementationStage()
        ctx = make_ctx()
        published = "b" * 40
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-" + "c" * 32
        item.payload["_direct_scope_base_sha"] = published
        item.payload["implementation_started"] = True
        claim = DirtyDirectClaim(
            branch=item.branch,
            reservation_base_sha=published,
            plan_revision=5,
            plan_fingerprint="4" * 64,
            review_fingerprint="5" * 64,
            allowed_paths=("tracked.txt",),
            index_sha256="6" * 64,
            worktree_sha256="7" * 64,
            untracked_sha256="8" * 64,
            nonce="9" * 32,
            state="armed",
        )
        binding = replace(
            _writer_binding(item, revision=published),
            schema_version=2,
            dirty_claim=claim,
        )
        plan = DirtyDirectPlanInput(
            5,
            "## Files to Modify\n- `tracked.txt`\n",
            5,
            "state:plan-go",
            ("tracked.txt",),
        )
        value = {
            "branch": claim.branch,
            "implementation_started": True,
            "source_workspace": binding.to_dict(),
            "dirty_plan": {**plan.__dict__, "allowed_paths": ["tracked.txt"]},
            "direct_scope_reservation": {"branch": claim.branch, "base_sha": published},
            "preserved_worktree": str(binding.cwd),
        }
        item.payload["dirty_direct_claim_inflight"] = True

        stage.on_job_done(item, JobResult(ok=True, value=value), ctx)
        item.state = "DIRTY_DIRECT_CLAIM_WAIT"
        route = stage.step(item, ctx)

        assert route == Continue(next_state="IMPLEMENT_WAIT")
        assert item.payload["dirty_direct_active"] is True
        assert item.payload["_direct_scope_base_sha"] == published
        assert item.payload["_direct_scope_reservation"] == {
            "branch": claim.branch,
            "base_sha": published,
        }
        assert "direct_scope_reservation_collision" not in item.payload

    @pytest.mark.parametrize(
        "error",
        [
            "dirty direct reservation changed",
            "dirty direct predecessor branch is not the direct issue writer",
            "cannot verify remote writer head",
        ],
    )
    def test_dirty_direct_claim_failure_retries_are_bounded(
        self,
        make_ctx: Any,
        make_work_item: Any,
        caplog: pytest.LogCaptureFixture,
        error: str,
    ) -> None:
        """A completed non-timeout claim failure uses the bounded shared budget."""
        import logging

        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "b" * 40
        item.payload["implementation_started"] = True

        def fail_claim() -> Any:
            item.payload["dirty_direct_claim_inflight"] = True
            stage.on_job_done(item, JobResult(ok=False, error=error), ctx)
            item.state = "DIRTY_DIRECT_CLAIM_WAIT"
            return stage.step(item, ctx)

        with caplog.at_level(
            logging.WARNING,
            logger="hephaestus.automation.pipeline.stages.implementation.implementation",
        ):
            for attempt in range(1, ImplementationStage._DIRTY_CLAIM_TIMEOUT_RETRIES + 1):
                assert fail_claim() == Continue(next_state="WORKTREE_WAIT")
                assert item.payload["_dirty_direct_claim_timeouts"] == attempt
                assert "dirty_direct_claim_inflight" not in item.payload
                item.state = "WORKTREE_WAIT"
                retry_request = stage.step(item, ctx)
                assert isinstance(retry_request, JobRequest)
                assert isinstance(retry_request.job, GitJob)
                assert retry_request.job.op == "claim_dirty_direct_continuation"
                assert item.payload["dirty_direct_claim_inflight"] is True
            outcome = fail_claim()

        assert error in caplog.text
        assert "retry 1/2" in caplog.text
        assert outcome == StageOutcome(Disposition.FINISH_FAIL, "dirty_direct_claim_failed")
        assert item.payload["_dirty_direct_claim_timeouts"] == (
            ImplementationStage._DIRTY_CLAIM_TIMEOUT_RETRIES
        )

    @pytest.mark.parametrize(
        ("errors", "expected"),
        [
            (
                [
                    "timeout",
                    "dirty direct predecessor branch is not the direct issue writer",
                    "timeout",
                ],
                "dirty_direct_claim_timeout",
            ),
            (
                [
                    "dirty direct predecessor branch is not the direct issue writer",
                    "timeout",
                    "dirty direct reservation changed",
                ],
                "dirty_direct_claim_failed",
            ),
        ],
    )
    def test_dirty_direct_claim_retry_budget_is_shared_by_failure_kinds(
        self,
        make_ctx: Any,
        make_work_item: Any,
        errors: list[str],
        expected: str,
    ) -> None:
        """Timeout and other completed claim failures consume one retry budget."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "b" * 40
        item.payload["implementation_started"] = True

        for attempt, error in enumerate(errors, start=1):
            item.payload["dirty_direct_claim_inflight"] = True
            stage.on_job_done(item, JobResult(ok=False, error=error), ctx)
            item.state = "DIRTY_DIRECT_CLAIM_WAIT"
            outcome = stage.step(item, ctx)
            if attempt <= ImplementationStage._DIRTY_CLAIM_TIMEOUT_RETRIES:
                assert outcome == Continue(next_state="WORKTREE_WAIT")
                assert item.payload["_dirty_direct_claim_timeouts"] == attempt
            else:
                assert outcome == StageOutcome(Disposition.FINISH_FAIL, expected)

    @pytest.mark.parametrize("shape", ["interrupted", "malformed"])
    def test_dirty_direct_claim_failure_without_completed_result_is_not_retried(
        self, make_ctx: Any, make_work_item: Any, shape: str
    ) -> None:
        """Interrupted and malformed results keep their non-retry terminal path."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.payload["dirty_direct_preserve"] = True
        if shape == "interrupted":
            item.payload["dirty_direct_claim_inflight"] = True
            stage.on_job_done(item, JobResult(ok=False, error="timeout", interrupted=True), ctx)
            assert item.payload["dirty_direct_claim_result"]["interrupted"] is True
        else:
            item.payload["dirty_direct_claim_result"] = None
        item.state = "DIRTY_DIRECT_CLAIM_WAIT"

        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(Disposition.FINISH_FAIL, "dirty_direct_claim_failed")
        assert "_dirty_direct_claim_timeouts" not in item.payload

    def test_dirty_direct_not_applicable_legacy_stage_contract(
        self, make_ctx: Any, make_work_item: Any, tmp_path: Path
    ) -> None:
        """Legacy not-applicable results adopt the lane and keep the retry budget."""
        from hephaestus.git.source_worktree import SourceWorkspaceManager
        from tests.unit.automation.test_source_worktree import _repository

        repo, _, _ = _repository(tmp_path)
        manager = SourceWorkspaceManager(repo, repository="test-repo")
        lane_path = manager.path_for(1, SourceLane.IMPLEMENTATION)
        lane_path.mkdir(parents=True)
        stage = ImplementationStage()
        ctx = make_ctx(paths=SimpleNamespace(repo_root=repo, source_workspaces=manager))
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl-direct-" + "a" * 32
        item.payload["dirty_direct_preserve"] = True
        item.payload["_dirty_direct_claim_timeouts"] = 1
        item.payload["dirty_direct_claim_inflight"] = True
        stage.on_job_done(item, JobResult(ok=False, error="timeout"), ctx)
        item.state = "DIRTY_DIRECT_CLAIM_WAIT"

        assert stage.step(item, ctx) == Continue(next_state="WORKTREE_WAIT")
        assert item.payload["_dirty_direct_claim_timeouts"] == 2
        item.state = "WORKTREE_WAIT"
        retry_request = stage.step(item, ctx)
        assert isinstance(retry_request, JobRequest)
        assert retry_request.job.op == "claim_dirty_direct_continuation"
        assert retry_request.job.kwargs["probe"] is True

        stage.on_job_done(
            item,
            JobResult(
                ok=True,
                value={
                    "dirty_direct_not_applicable": True,
                    "preserved_worktree": str(lane_path),
                },
            ),
            ctx,
        )
        item.state = "DIRTY_DIRECT_CLAIM_WAIT"
        assert stage.step(item, ctx) == Continue(next_state="WORKTREE_WAIT")
        assert item.worktree == str(lane_path)
        assert "dirty_direct_preserve" not in item.payload
        assert item.payload["_dirty_direct_claim_timeouts"] == 2
        item.state = "WORKTREE_WAIT"
        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest) and isinstance(request.job, GitJob)
        assert request.job.op == "create_worktree"
        assert request.job.kwargs["branch_name"] == item.branch
        assert request.job.kwargs.get("preserve_started_lane", False) is False

    def test_dirty_direct_claim_timeout_is_retried_not_terminal(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A timed-out claim re-requests the probe instead of failing (#3649).

        The claim holds writer locks and reads remote evidence; contention
        can push it past its deadline without any permanent state change.
        The stage stores the error class, routes back to WORKTREE_WAIT, and
        the submit path re-arms the claim.
        """
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "b" * 40
        item.payload["implementation_started"] = True
        item.payload["dirty_direct_claim_inflight"] = True

        stage.on_job_done(item, JobResult(ok=False, error="timeout"), ctx)
        item.state = "DIRTY_DIRECT_CLAIM_WAIT"

        result = stage.step(item, ctx)

        assert result == Continue(next_state="WORKTREE_WAIT")
        assert item.payload["_dirty_direct_claim_timeouts"] == 1
        assert "dirty_direct_claim_inflight" not in item.payload

    def test_dirty_direct_claim_timeout_retries_are_bounded(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Repeated claim timeouts finish with the real cause, not a loop."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=1, state="WORKTREE_WAIT")
        item.branch = "1-auto-impl"
        item.payload["_direct_scope_base_sha"] = "b" * 40
        item.payload["implementation_started"] = True
        item.payload["dirty_direct_claim_inflight"] = True
        item.payload["_dirty_direct_claim_timeouts"] = (
            ImplementationStage._DIRTY_CLAIM_TIMEOUT_RETRIES
        )

        stage.on_job_done(item, JobResult(ok=False, error="timeout"), ctx)
        item.state = "DIRTY_DIRECT_CLAIM_WAIT"

        outcome = stage.step(item, ctx)

        assert outcome == StageOutcome(Disposition.FINISH_FAIL, "dirty_direct_claim_timeout")


class TestFullWalks:
    """Full pool-driven walks of the whole stage (canonical FakeWorkerPool)."""

    def test_happy_path_walk(self, make_ctx: Any, make_work_item: Any) -> None:
        """Initial rebase precedes advice, implementation, tests, and publication."""
        stage = ImplementationStage()
        github = _PlannedWriterGitHub(labels=["state:plan-go"])
        ctx = make_ctx(
            github=github,
            config_overrides={"run_pre_pr_tests": True},
        )
        item = make_work_item(issue=5, state="ENTER")
        item.payload["issue_title"] = "Add the widget"
        item.payload["issue_body"] = ""

        pool = FakeWorkerPool()
        pool.script(
            JobResult(ok=True, value={"dirty_direct_not_applicable": True}),
            JobResult(ok=True, value=_worktree_receipt(item)),  # worktree
            JobResult(
                ok=True,
                value=_worktree_receipt(
                    item,
                    head_sha="a" * 40,
                    implementation_started=True,
                    rebased=False,
                    published=False,
                ),
            ),  # initial rebase
            JobResult(
                ok=True,
                value=AthenaSkillResult(
                    kind="advise", context="prior learnings", receipt={"binding": "ok"}
                ),
            ),  # advise
            JobResult(ok=True, value="Implemented the widget."),  # implement
            JobResult(ok=True, value=0),  # pre-PR tests green
            JobResult(ok=True, value=True),  # commit_push
        )

        outcome = _drive(stage, item, ctx, pool)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert [h.job.descr for h in pool.submitted] == [
            "discover_first_publication",
            "claim_dirty_direct_continuation",
            "create_worktree",
            "discover_pending_rebase",
            "rebase_implementation_writer",
            "advise",
            "implement",
            "pre_pr_tests",
            "commit_push",
        ]
        assert item.worktree == "/tmp/repo/build/.worktrees/auto-5-impl"
        assert item.attempts["implement"] == 1
        assert item.pr == 1001
        assert [name for name, _ in github.mutation_log] == ["gh_pr_create"]

    def test_walk_with_red_tests_and_one_fix(self, make_ctx: Any, make_work_item: Any) -> None:
        """A red test run earns exactly one test_fix attempt, then converges."""
        stage = ImplementationStage()
        github = _PlannedWriterGitHub(labels=["state:plan-go"])
        ctx = make_ctx(
            github=github,
            config_overrides={"no_advise": True, "run_pre_pr_tests": True},
        )
        item = make_work_item(issue=6, state="ENTER")
        item.payload.update({"issue_title": "Repair tests", "issue_body": ""})

        pool = FakeWorkerPool()
        pool.script(
            JobResult(ok=True, value={"dirty_direct_not_applicable": True}),
            JobResult(ok=True, value=_worktree_receipt(item)),  # worktree
            JobResult(
                ok=True,
                value=_worktree_receipt(
                    item,
                    head_sha="a" * 40,
                    implementation_started=True,
                    rebased=False,
                    published=False,
                ),
            ),  # initial rebase
            JobResult(ok=True, value="done"),  # implement
            JobResult(ok=False, value=1, stdout_tail="FAILED test_z"),  # tests red
            JobResult(ok=True, value="fixed"),  # test_fix resume
            JobResult(ok=True, value=0),  # tests green
            JobResult(ok=True, value=True),  # commit_push
        )

        outcome = _drive(stage, item, ctx, pool)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert [h.job.descr for h in pool.submitted] == [
            "discover_first_publication",
            "claim_dirty_direct_continuation",
            "create_worktree",
            "discover_pending_rebase",
            "rebase_implementation_writer",
            "implement",
            "pre_pr_tests",
            "read_current_plan_scope",
            "test_fix",
            "pre_pr_tests",
            "commit_push",
        ]
        assert item.attempts["test_fix"] == 1

    def test_macos_handoff_walk_publishes_host_owned_native_receipt(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A complete handoff uses native checks before commit and PR creation."""
        stage = ImplementationStage()
        github = _PlannedWriterGitHub(labels=["state:plan-go"])
        ctx = make_ctx(
            org="HomericIntelligence",
            paths=SimpleNamespace(
                repo_root="/tmp/repo",
                worktree="/tmp/repo/worktree",
                source_workspaces=FakeSourceWorkspaceManager(repository="Hephaestus"),
            ),
            github=github,
            config_overrides={
                "no_advise": True,
                "pre_pr_test_argv": ("pytest", "tests/unsafe-override", "-q"),
            },
        )
        item = make_work_item(issue=7, repo="Hephaestus", state="ENTER")
        item.payload.update({"issue_title": "Repair publication", "issue_body": ""})
        pool = FakeWorkerPool()
        pool.script(
            JobResult(ok=True, value={"dirty_direct_not_applicable": True}),
            JobResult(ok=True, value=_worktree_receipt(item)),
            JobResult(
                ok=True,
                value=_worktree_receipt(
                    item,
                    head_sha="a" * 40,
                    implementation_started=True,
                    rebased=False,
                    published=False,
                ),
            ),
            JobResult(ok=True, value="implemented"),
            JobResult(
                ok=False,
                stderr_tail=("HEPHAESTUS_CI_RUNNER_FAILURE: container-start-failed\n"),
                error="rc=75",
            ),
            JobResult(
                ok=True,
                stdout_tail=("HEPHAESTUS_CI_RUNNER_FALLBACK: attacker-controlled-reason"),
            ),
            JobResult(ok=True, value=True),
        )

        with patch(_IMPLEMENTATION_PLATFORM, "darwin"):
            outcome = _drive(stage, item, ctx, pool)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert [handle.job.descr for handle in pool.submitted] == [
            "discover_first_publication",
            "claim_dirty_direct_continuation",
            "create_worktree",
            "discover_pending_rebase",
            "rebase_implementation_writer",
            "implement",
            "pre_pr_tests",
            "pre_pr_tests_native_fallback",
            "commit_push",
        ]
        assert pool.submitted[6].job.argv == implementation_module.HEPHAESTUS_REQUIRED_CHECK_ARGV
        assert pool.submitted[6].job.verified_runner_source_revision == "a" * 40
        assert pool.submitted[7].job.argv == PRE_PR_TEST_ARGV
        assert item.pr == 1001
        assert (
            "`uv run pytest tests -q --tb=short` — passed "
            "(native fallback after container-start-failed)" in github.prs[1001]["body"]
        )

    def test_walk_agent_error_retry_then_exhaustion(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """Two agent_error implement runs consume the budget; the third entry fails.

        Doc rule: agent_error -> RETRY consumes the implement budget (2);
        exhaustion -> finished(fail).
        """
        stage = ImplementationStage()
        github = FakeStageGitHub(labels=["state:plan-go"])
        ctx = make_ctx(github=github, config_overrides={"no_advise": True})
        item = make_work_item(issue=8, state="ENTER")

        for expected_attempts in (1, 2):
            pool = FakeWorkerPool()
            if not item.payload.get("dirty_direct_checked"):
                pool.script(JobResult(ok=True, value={"dirty_direct_not_applicable": True}))
            pool.script(JobResult(ok=True, value=_worktree_receipt(item)))
            if expected_attempts == 1:
                pool.script(
                    JobResult(
                        ok=True,
                        value=_worktree_receipt(
                            item,
                            head_sha="a" * 40,
                            implementation_started=True,
                            rebased=False,
                            published=False,
                        ),
                    )
                )
            pool.script(JobResult(ok=False, error="529 overload"))
            outcome = _drive(stage, item, ctx, pool)
            assert isinstance(outcome, StageOutcome)
            assert outcome.disposition == Disposition.RETRY
            assert outcome.note == "agent_error"
            assert item.attempts["implement"] == expected_attempts
            item.state = "ENTER"  # coordinator RETRY re-enters the stage

        pool = FakeWorkerPool()
        pool.script(JobResult(ok=True, value=_worktree_receipt(item)))  # worktree
        outcome = _drive(stage, item, ctx, pool)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.FINISH_FAIL
        assert outcome.note == "implement_exhausted"
        assert github.mutation_log == []  # exhaustion here owns no labels


class TestWriterPublicationRefresh:
    """Ordinary publication permits one exact writer refresh."""

    @staticmethod
    def receipt(state: str, *, phase: str | None = None, head: str = "b" * 40) -> dict[str, Any]:
        """Build publication facts without their source ownership metadata."""
        return {
            "publication_state": state,
            "head_sha": head,
            "baseline_remote_sha": "a" * 40,
            "observed_remote_sha": head if state in {"published", "remote_at_source"} else "c" * 40,
            "pushed": state in {"published", "remote_at_source"},
            "refresh_phase": phase,
        }

    def test_commit_push_failure_stores_publication_diagnostic(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The stage stores one validated publication failure and safe summary."""
        stage = ImplementationStage()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        receipt = self.receipt("remote_unchanged")
        receipt["observed_remote_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="writer publication unavailable",
                value=receipt,
                stdout_tail="hook stdout",
                stderr_tail="hook stderr",
            ),
            make_ctx(),
        )

        assert item.payload["publication_failure_diagnostic"] == {
            "failure_kind": "publication",
            "phase": "push",
            "head_sha": "b" * 40,
            "remote_state": "unchanged",
            "stdout_tail": "hook stdout",
            "stderr_tail": "hook stderr",
        }
        assert item.payload["git_failure_summary"] == (
            "failure_kind=publication; phase=push; remote_state=unchanged; "
            "stderr=hook stderr; stdout=hook stdout"
        )

    def test_ordinary_timeout_keeps_metadata_and_exact_publication_receipt(
        self,
        make_ctx: Any,
        make_work_item: Any,
        tmp_path: Path,
    ) -> None:
        """A timeout keeps bounded failure facts and the exact publication receipt."""
        source = "b" * 40
        baseline = "a" * 40
        timeout = subprocess.TimeoutExpired(
            ["git", "push"],
            60,
            output="",
            stderr="",
        )
        pool = WorkerPool(
            size=1,
            shutdown=threading.Event(),
            completion_q=queue.Queue(),
            lock_dir=tmp_path / "locks",
        )
        try:
            with (
                patch.object(pool, "_writer_tracking_head", return_value=baseline),
                patch.object(pool, "_read_remote_branch_head", return_value=baseline),
                patch(
                    "hephaestus.automation.pipeline.worker_pool.git_utils.push_branch",
                    side_effect=timeout,
                ),
            ):
                result = pool._publish_ordinary_writer(
                    GitJob("test/repo", "commit_push", 60),
                    "writer",
                    tmp_path,
                    source,
                    {},
                    (),
                )
        finally:
            pool.shutdown()

        assert result.ok is False
        assert result.stdout_tail == ""
        assert result.stderr_tail == ""
        assert result.value == {
            "publication_state": "remote_unchanged",
            "head_sha": source,
            "baseline_remote_sha": baseline,
            "observed_remote_sha": baseline,
            "pushed": False,
            "refresh_phase": None,
        }

        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        ImplementationStage().on_job_done(item, result, make_ctx())

        diagnostic = item.payload["publication_failure_diagnostic"]
        assert diagnostic == {
            "failure_kind": "publication",
            "phase": "push",
            "head_sha": source,
            "exception_class": "TimeoutExpired",
            "remote_state": "unchanged",
        }
        assert len(diagnostic["exception_class"]) <= 100
        assert "returncode" not in diagnostic
        assert item.payload["git_error"] is True

    def test_push_retry_exhaustion_includes_publication_diagnostic(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The last ordinary publication retry keeps its safe failure summary."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.payload["git_error_retries"] = GIT_ERROR_RETRY_CAP
        receipt = self.receipt("remote_unchanged")
        receipt["observed_remote_sha"] = "a" * 40

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="writer publication unavailable",
                value=receipt,
                stderr_tail="hook rejected the commit",
            ),
            ctx,
        )
        item.state = "PR_CREATE"

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL,
            "git_error: failure_kind=publication; phase=push; remote_state=unchanged; "
            "stderr=hook rejected the commit",
        )

    def test_commit_push_success_clears_stale_failure_diagnostics(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A successful publication retires diagnostics from the prior attempt."""
        stage = ImplementationStage()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.payload.update(
            {
                "publication_failure_diagnostic": {"failure_kind": "publication"},
                "git_failure_summary": "stale",
            }
        )

        stage.on_job_done(
            item,
            JobResult(ok=True, value=self.receipt("published")),
            make_ctx(),
        )

        assert "publication_failure_diagnostic" not in item.payload
        assert "git_failure_summary" not in item.payload

    def test_malformed_publication_diagnostic_uses_safe_fallback(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """An invalid receipt cannot publish arbitrary fields in the summary."""
        secret = "sk" + "-live_12345678901234567890"
        stage = ImplementationStage()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")

        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error=f"writer failed token={secret}",
                value={
                    "publication_failure_diagnostic": {
                        "failure_kind": "publication",
                        "phase": "unknown",
                        "head_sha": "b" * 40,
                        "exception_class": "CalledProcessError",
                        "remote_state": "unchanged",
                        "untrusted": secret,
                    }
                },
            ),
            make_ctx(),
        )

        assert "publication_failure_diagnostic" not in item.payload
        assert secret not in item.payload["git_failure_summary"]
        assert "<redacted>" in item.payload["git_failure_summary"]
        assert len(item.payload["git_failure_summary"]) <= 500

    @pytest.mark.parametrize("state", ["published", "remote_at_source", "remote_changed"])
    def test_complete_worker_result_preserves_publication_and_source_identity(
        self, make_ctx: Any, make_work_item: Any, state: str
    ) -> None:
        """Completion accepts source metadata before the coordinator changes state."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        binding = _writer_binding(item, revision="b" * 40)
        source_receipt = _writer_receipt(item, binding)
        value = {
            **self.receipt(state),
            "source_workspace": binding.to_dict(),
            "source_receipt": source_receipt.to_dict(),
        }

        stage.on_job_done(item, JobResult(ok=state != "remote_changed", value=value), ctx)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        if state == "remote_changed":
            assert outcome.disposition is Disposition.RETRY
            request = stage.step(item, ctx)
            assert isinstance(request, JobRequest)
            assert isinstance(request.job, GitJob)
            assert request.job.workspace == binding
            assert request.job.kwargs["writer_refresh"] == {
                "phase": "rebase",
                "source_sha": "b" * 40,
                "expected_remote_sha": "c" * 40,
            }
            assert ctx.github.mutation_log == []
        else:
            assert outcome.disposition is Disposition.ADVANCE
            assert item.pr == 1001
        assert item.payload["_impl_source_revision"] == "b" * 40
        assert item.payload["_impl_source_receipt"] == source_receipt
        assert item.payload["_impl_source_workspace"] == binding.to_dict()
        assert "source_workspace" in value
        assert "source_receipt" in value

    @pytest.mark.parametrize("invalid", ["source_receipt", "publication_field"])
    def test_complete_worker_result_rejects_invalid_ownership_or_publication(
        self, make_ctx: Any, make_work_item: Any, invalid: str
    ) -> None:
        """Source metadata cannot hide invalid ownership or extra publication fields."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        binding = _writer_binding(item, revision="b" * 40)
        value = {
            **self.receipt("published"),
            "source_workspace": binding.to_dict(),
            "source_receipt": _writer_receipt(item, binding).to_dict(),
        }
        if invalid == "source_receipt":
            value["source_receipt"]["revision"] = "c" * 40
        else:
            value["unexpected"] = True

        stage.on_job_done(item, JobResult(ok=True, value=value), ctx)
        item.state = "PR_CREATE"

        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert ctx.github.mutation_log == []

    def test_first_remote_change_schedules_exact_writer_refresh(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The first confirmed change permits one exact refresh job."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        binding = _prepared_writer(item)
        stage.on_job_done(item, JobResult(ok=False, value=self.receipt("remote_changed")), ctx)
        expected = {"phase": "rebase", "source_sha": "b" * 40, "expected_remote_sha": "c" * 40}
        assert item.payload["_commit_push_refresh"] == expected
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.RETRY,
            "commit_push failed: failure_kind=publication; phase=push; remote_state=changed",
        )
        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        assert isinstance(request.job, GitJob)
        assert request.job.workspace == binding
        assert request.job.kwargs["writer_refresh"] == expected
        assert ctx.github.mutation_log == []

    def test_remote_at_source_clears_refresh_without_retry(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A lost push result cannot cause another publication."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.payload["_commit_push_refresh"] = {
            "phase": "publish",
            "source_sha": "b" * 40,
            "expected_remote_sha": "a" * 40,
        }
        receipt = self.receipt("remote_at_source", phase="publish")
        receipt["observed_remote_sha"] = "b" * 40
        stage.on_job_done(item, JobResult(ok=True, value=receipt), ctx)
        assert "_commit_push_refresh" not in item.payload
        assert "git_error" not in item.payload
        assert item.payload["_worktree_cleanup_head_sha"] == "b" * 40

    def test_push_landed_after_ownership_failure_routes_onward(
        self, make_ctx: Any, make_work_item: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A push that landed after an ownership failure is treated as published."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        with caplog.at_level("INFO", logger=implementation_module.__name__):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    error="source_workspace_ownership_unavailable: publication binding invalid",
                    value={
                        "ownership_probe": {
                            "local_head_sha": "b" * 40,
                            "remote_head_sha": "b" * 40,
                        }
                    },
                ),
                ctx,
            )
        assert "_commit_push_terminal" not in item.payload
        assert "_commit_push_refresh" not in item.payload
        assert item.payload["_worktree_cleanup_head_sha"] == "b" * 40
        assert any(
            "push landed after ownership failure" in message
            and "implementation:9:" in message
            and "b" * 40 in message
            for message in caplog.messages
        )
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.ADVANCE
        assert item.pr == 1001

    def test_first_direct_landed_push_names_pr_and_rerun(
        self,
        make_ctx: Any,
        make_work_item: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A rejected first direct publication names the open PR and rerun action."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001,
            pr_head_branch="9-auto-impl",
            pr_state={
                "state": "OPEN",
                "headRefOid": "b" * 40,
                "autoMergeRequest": None,
                "baseRefName": "main",
            },
        )
        ctx = make_ctx(github=github)
        item = make_work_item(
            issue=9,
            state="COMMIT_PUSH_WAIT",
            payload={"_direct_scope_base_sha": "c" * 40},
        )
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        with caplog.at_level("INFO", logger=implementation_module.__name__):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    error="source_workspace_ownership_unavailable: probe",
                    value={
                        "ownership_probe": {
                            "local_head_sha": "b" * 40,
                            "remote_head_sha": "b" * 40,
                        }
                    },
                ),
                ctx,
            )
        assert item.payload["_commit_push_terminal"] == "commit_push_refresh_invalid"
        assert not any("treated as published" in message for message in caplog.messages)
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note == (
            "commit_push_refresh_invalid: push landed at "
            + "b" * 40
            + " and PR #1001 is open; rerun issue #9 to adopt it"
        )
        assert item.pr is None
        assert "_direct_first_landed_head" not in item.payload
        assert github.mutation_log == []

    def test_rejected_direct_landed_push_does_not_log_success(
        self,
        make_ctx: Any,
        make_work_item: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A rejected direct publication logs the rejection, never a false success."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(
            issue=9,
            state="COMMIT_PUSH_WAIT",
            payload={"_direct_scope_base_sha": "c" * 40},
        )
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        with caplog.at_level("INFO", logger=implementation_module.__name__):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    error="source_workspace_ownership_unavailable: probe",
                    value={
                        "ownership_probe": {
                            "local_head_sha": "b" * 40,
                            "remote_head_sha": "b" * 40,
                        }
                    },
                ),
                ctx,
            )
        assert not any("treated as published" in message for message in caplog.messages)
        warnings = [record for record in caplog.records if record.levelname == "WARNING"]
        assert any(
            "direct-scope publication was not accepted" in record.getMessage()
            for record in warnings
        )

    @pytest.mark.parametrize(
        ("error_factory", "expected_cause"),
        [
            pytest.param(
                lambda: RuntimeError("PR read failed"),
                "PR read failed",
                id="runtime-error",
            ),
            pytest.param(
                lambda: subprocess.CalledProcessError(1, ["gh", "pr", "list"], stderr="gh failed"),
                "returned non-zero exit status 1",
                id="called-process-error",
            ),
            pytest.param(
                lambda: subprocess.TimeoutExpired(["gh", "pr", "list"], 10),
                "timed out after 10 seconds",
                id="timeout-expired",
            ),
        ],
    )
    def test_landed_push_pr_read_failure_reports_branch_and_rerun(
        self,
        make_ctx: Any,
        make_work_item: Any,
        caplog: pytest.LogCaptureFixture,
        error_factory: Any,
        expected_cause: str,
    ) -> None:
        """A PR read failure keeps the cause and names the landed branch and rerun."""
        error = error_factory()

        class PRReadFailsGitHub(FakeStageGitHub):
            def find_pr_for_issue(self, issue_number: int) -> int | None:
                raise error

        stage = ImplementationStage()
        ctx = make_ctx(github=PRReadFailsGitHub(open_pr=1001))
        item = make_work_item(
            issue=9,
            state="COMMIT_PUSH_WAIT",
            payload={"_direct_scope_base_sha": "c" * 40},
        )
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: probe",
                value={
                    "ownership_probe": {
                        "local_head_sha": "b" * 40,
                        "remote_head_sha": "b" * 40,
                    }
                },
            ),
            ctx,
        )
        item.state = "PR_CREATE"
        with caplog.at_level("WARNING", logger=implementation_module.__name__):
            outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note.startswith("commit_push_refresh_invalid:")
        assert "9-auto-impl" in outcome.note
        assert "b" * 40 in outcome.note
        assert "rerun issue #9" in outcome.note
        assert "PR #" not in outcome.note
        assert "1001" not in outcome.note
        assert item.pr is None
        assert ctx.github.mutation_log == []
        warnings = [
            record.getMessage() for record in caplog.records if record.levelname == "WARNING"
        ]
        assert any(
            "could not verify an open PR" in message
            and type(error).__name__ in message
            and expected_cause in message
            for message in warnings
        )

    def test_landed_push_pr_head_mismatch_does_not_name_pr(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A PR at a different head cannot be named as the landed publication."""
        stage = ImplementationStage()
        github = FakeStageGitHub(
            open_pr=1001,
            pr_head_branch="9-auto-impl",
            pr_state={
                "state": "OPEN",
                "headRefOid": "a" * 40,
                "autoMergeRequest": None,
                "baseRefName": "main",
            },
        )
        ctx = make_ctx(github=github)
        item = make_work_item(
            issue=9,
            state="COMMIT_PUSH_WAIT",
            payload={"_direct_scope_base_sha": "c" * 40},
        )
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: probe",
                value={
                    "ownership_probe": {
                        "local_head_sha": "b" * 40,
                        "remote_head_sha": "b" * 40,
                    }
                },
            ),
            ctx,
        )
        item.state = "PR_CREATE"
        outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.FINISH_FAIL
        assert outcome.note.startswith("commit_push_refresh_invalid:")
        assert "PR #1001" not in outcome.note
        assert "9-auto-impl" in outcome.note
        assert "b" * 40 in outcome.note
        assert "rerun issue #9" in outcome.note
        assert item.pr is None
        assert github.mutation_log == []

    def test_push_absent_after_ownership_failure_stays_terminal(
        self, make_ctx: Any, make_work_item: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A confirmed absent remote stays terminal at commit_push_refresh_invalid."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        with caplog.at_level("WARNING", logger=implementation_module.__name__):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    error="source_workspace_ownership_unavailable: publication binding invalid",
                    value={
                        "ownership_probe": {
                            "local_head_sha": "b" * 40,
                            "remote_head_sha": None,
                        }
                    },
                ),
                ctx,
            )
        assert item.payload["_commit_push_terminal"] == "commit_push_refresh_invalid"
        assert "_worktree_cleanup_head_sha" not in item.payload
        assert any("ownership failure did not land" in message for message in caplog.messages)
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert ctx.github.mutation_log == []

    def test_push_mismatch_after_ownership_failure_stays_terminal(
        self, make_ctx: Any, make_work_item: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A confirmed different remote head stays terminal."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        with caplog.at_level("WARNING", logger=implementation_module.__name__):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    error="source_workspace_ownership_unavailable: publication binding invalid",
                    value={
                        "ownership_probe": {
                            "local_head_sha": "b" * 40,
                            "remote_head_sha": "c" * 40,
                        }
                    },
                ),
                ctx,
            )
        assert item.payload["_commit_push_terminal"] == "commit_push_refresh_invalid"
        assert "_worktree_cleanup_head_sha" not in item.payload
        assert any("ownership failure did not land" in message for message in caplog.messages)
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert ctx.github.mutation_log == []

    def test_push_probe_unavailable_after_ownership_failure_stays_terminal(
        self, make_ctx: Any, make_work_item: Any, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An unavailable probe stays terminal."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        with caplog.at_level("WARNING", logger=implementation_module.__name__):
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    error="source_workspace_ownership_unavailable: publication binding invalid",
                    value={"ownership_probe": None},
                ),
                ctx,
            )
        assert item.payload["_commit_push_terminal"] == "commit_push_refresh_invalid"
        assert "_worktree_cleanup_head_sha" not in item.payload
        assert any("ownership failure did not land" in message for message in caplog.messages)
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert ctx.github.mutation_log == []

    def test_landed_probe_with_pending_refresh_stays_terminal(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A pending refresh is never synthesized into a published receipt."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "9-auto-impl"
        item.worktree = "/tmp/wt"
        _prepared_writer(item)
        item.payload["_commit_push_refresh"] = {
            "phase": "rebase",
            "source_sha": "b" * 40,
            "expected_remote_sha": "a" * 40,
        }
        stage.on_job_done(
            item,
            JobResult(
                ok=False,
                error="source_workspace_ownership_unavailable: publication binding invalid",
                value={
                    "ownership_probe": {
                        "local_head_sha": "b" * 40,
                        "remote_head_sha": "b" * 40,
                    }
                },
            ),
            ctx,
        )
        assert item.payload["_commit_push_terminal"] == "commit_push_refresh_invalid"
        assert "_worktree_cleanup_head_sha" not in item.payload
        assert "_commit_push_refresh" in item.payload
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert "_commit_push_refresh" not in item.payload
        assert ctx.github.mutation_log == []

    def test_second_remote_advance_is_terminal_before_pr_creation(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A second change stops the item without another job or PR write."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.payload["_commit_push_refresh"] = {
            "phase": "rebase",
            "source_sha": "d" * 40,
            "expected_remote_sha": "a" * 40,
        }
        stage.on_job_done(
            item, JobResult(ok=False, value=self.receipt("remote_changed", phase="publish")), ctx
        )
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_remote_changed_again"
        )
        assert "_commit_push_refresh" not in item.payload
        assert ctx.github.mutation_log == []

    @pytest.mark.parametrize("state", ["remote_unchanged", "probe_failed"])
    def test_refresh_transient_failure_permits_only_same_head_publication(
        self, make_ctx: Any, make_work_item: Any, state: str
    ) -> None:
        """A transient failure cannot cause a second rebase."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        item.branch = "writer"
        item.worktree = "/tmp/wt"
        item.payload["_commit_push_refresh"] = {
            "phase": "rebase",
            "source_sha": "d" * 40,
            "expected_remote_sha": "a" * 40,
        }
        receipt = self.receipt(state, phase="publish")
        receipt["observed_remote_sha"] = "a" * 40 if state == "remote_unchanged" else None
        binding = _prepared_writer(item)
        stage.on_job_done(item, JobResult(ok=False, value=receipt), ctx)
        assert item.payload["_commit_push_refresh"] == {
            "phase": "publish",
            "source_sha": "b" * 40,
            "expected_remote_sha": "a" * 40,
        }
        item.state = "PR_CREATE"
        retry = stage.step(item, ctx)
        assert isinstance(retry, StageOutcome)
        assert retry.disposition is Disposition.RETRY
        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        assert isinstance(request.job, GitJob)
        assert request.job.workspace == binding
        assert request.job.kwargs["writer_refresh"]["phase"] == "publish"

    @pytest.mark.parametrize("failure", ["conflict", "invalid"])
    def test_refresh_failure_stops_before_pr_creation(
        self, make_ctx: Any, make_work_item: Any, failure: str
    ) -> None:
        """A failed refresh has no publication or PR retry."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        stage.on_job_done(item, JobResult(ok=False, value={"writer_refresh_failure": failure}), ctx)
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, f"commit_push_refresh_{failure}"
        )
        assert ctx.github.mutation_log == []

    @pytest.mark.parametrize(
        "field,value",
        [
            ("publication_state", []),
            ("head_sha", "bad"),
            ("pushed", 1),
            ("unexpected", True),
            ("refresh_phase", "rebase"),
        ],
    )
    def test_invalid_publication_receipt_cannot_create_pr(
        self, make_ctx: Any, make_work_item: Any, field: str, value: Any
    ) -> None:
        """Malformed worker facts cannot authorize publication success."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        receipt = self.receipt("published")
        receipt[field] = value
        stage.on_job_done(item, JobResult(ok=True, value=receipt), ctx)
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert ctx.github.mutation_log == []

    @pytest.mark.parametrize("error", ["evidence_receipt_failed", "interrupted"])
    def test_host_failure_after_publication_cannot_create_pr(
        self, make_ctx: Any, make_work_item: Any, error: str
    ) -> None:
        """Publication facts cannot replace a later host failure."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = make_work_item(issue=9, state="COMMIT_PUSH_WAIT")
        receipt = self.receipt("published")
        receipt["observed_remote_sha"] = receipt["head_sha"]
        stage.on_job_done(item, JobResult(ok=False, value=receipt, error=error), ctx)
        item.state = "PR_CREATE"
        assert stage.step(item, ctx) == StageOutcome(
            Disposition.FINISH_FAIL, "commit_push_refresh_invalid"
        )
        assert ctx.github.mutation_log == []


@pytest.mark.parametrize("operation", ["inspect", "rebase-conflict", "test-fix"])
def test_dirty_agent_job_keeps_current_source_authority(
    tmp_path: Path, make_ctx: Any, make_work_item: Any, operation: str
) -> None:
    """Each dirty agent job carries its source binding and closed operation."""
    from hephaestus.agents.workspace import WorkspaceBinding

    states = {
        "inspect": "DIRTY_DECISION_WAIT",
        "rebase-conflict": "REBASE_CONFLICT_WAIT",
        "test-fix": "TESTFIX_WAIT",
    }
    item = make_work_item(issue=1, pr=1001, state=states[operation])
    item.worktree = str(tmp_path / "build" / ".worktrees" / "auto-1-impl")
    item.branch = "fixture-branch"
    binding = WorkspaceBinding.source(
        cwd=Path(item.worktree),
        reusable_root=tmp_path,
        repository=item.repo,
        ownership_key="fixture:1:impl",
        item_number=1,
        lane=SourceLane.IMPLEMENTATION,
        revision="a" * 40,
        generation=7,
        detached=False,
    )
    item.payload.update(
        {
            "_impl_source_workspace": binding.to_dict(),
            "_impl_source_revision": binding.revision,
            "_impl_source_receipt": _writer_receipt(item, binding),
            "worktree_dirty": True,
            "worktree_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
            "rebase_conflict": operation == "rebase-conflict",
            "rebase_conflict_paths": ("a.py",),
            "rebase_conflict_context_version": 1,
            "rebase_conflict_hunks": {
                "a.py": "<<<<<<< HEAD\nours\n=======\ntheirs\n>>>>>>> commit\n"
            },
            "rebase_content_snapshot": _DIRTY_CONTENT_SNAPSHOT,
            "rebase_paused_head_sha": "b" * 40,
        }
    )
    stage = ImplementationStage()
    ctx = make_ctx(github=_PlannedWriterGitHub())
    result = (
        _step_after_plan_scope(stage, item, ctx)
        if operation == "test-fix"
        else stage.step(item, ctx)
    )
    assert isinstance(result, JobRequest) and isinstance(result.job, AgentJob)
    assert result.job.workspace == binding
    assert result.job.source_operation is not None
    assert result.job.source_operation.kind == operation
    if operation == "rebase-conflict":
        assert result.job.source_operation.allowed_paths == ("a.py",)
    elif operation == "test-fix":
        assert result.job.source_operation.allowed_paths == ()
    _validate_source_operation_job(result.job)


def test_test_fix_admits_an_empty_plan_path_manifest(
    tmp_path: Path, make_ctx: Any, make_work_item: Any
) -> None:
    """An approved plan without file entries cannot block test repair."""
    from hephaestus.agents.workspace import WorkspaceBinding

    class EmptyPlanGitHub(_PlannedWriterGitHub):
        def discover_plan(self, issue_number: int) -> PlanDiscoveryResult:
            return PlanDiscoveryResult.found("No file section is necessary.\n")

    item = make_work_item(issue=1, pr=1001, state="TESTFIX_WAIT")
    item.worktree = str(tmp_path / "build" / ".worktrees" / "auto-1-impl")
    item.branch = "fixture-branch"
    binding = WorkspaceBinding.source(
        cwd=Path(item.worktree),
        reusable_root=tmp_path,
        repository=item.repo,
        ownership_key="fixture:1:impl",
        item_number=1,
        lane=SourceLane.IMPLEMENTATION,
        revision="a" * 40,
        generation=7,
        detached=False,
    )
    item.payload.update(
        {
            "_impl_source_workspace": binding.to_dict(),
            "_impl_source_revision": binding.revision,
            "_impl_source_receipt": _writer_receipt(item, binding),
        }
    )
    stage = ImplementationStage()

    result = _step_after_plan_scope(stage, item, make_ctx(github=EmptyPlanGitHub()))

    assert isinstance(result, JobRequest) and isinstance(result.job, AgentJob)
    assert result.job.workspace == binding
    assert result.job.source_operation is not None
    assert result.job.source_operation.kind == "test-fix"
    assert result.job.source_operation.allowed_paths == ()
    _validate_source_operation_job(result.job)


class _LiveDependencyGitHub(FakeStageGitHub):
    """Return a current dependency declaration and record each issue read."""

    def __init__(self, *, malformed_dependency: bool = False) -> None:
        super().__init__()
        self.issue_reads: list[int] = []
        self.batch_requests: list[tuple[int, ...]] = []
        self.malformed_dependency = malformed_dependency

    def gh_issue_json(self, issue_number: int) -> dict[str, Any]:
        """Return current issue data for the dependent and its prerequisite."""
        self.issue_reads.append(issue_number)
        if issue_number == 1:
            return {
                "number": 1,
                "title": "Dependent task",
                "body": "Depends on #10",
                "state": "OPEN",
                "labels": [],
            }
        if issue_number == 10:
            return {
                "number": "10" if self.malformed_dependency else 10,
                "title": "Prerequisite",
                "body": "",
                "state": "OPEN",
                "labels": [],
            }
        raise AssertionError(f"unexpected issue read: {issue_number}")

    def batch_dependency_facts(
        self,
        issue_numbers: Sequence[int],
        *,
        deadline_s: float,
        shutdown: threading.Event | None = None,
    ) -> tuple[SimpleNamespace, ...]:
        """Return one scripted prerequisite fact through the batch boundary."""
        del deadline_s, shutdown
        self.batch_requests.append(tuple(issue_numbers))
        return (
            SimpleNamespace(
                number="10" if self.malformed_dependency else 10,
                typename="Issue",
                state="OPEN",
                merged=None,
            ),
        )


@pytest.mark.parametrize(
    ("operation", "state", "handler_name"),
    [
        ("dirty inspection", "DIRTY_DECISION_WAIT", "_dirty_decision_wait"),
        ("existing PR remediation", "IMPLEMENT_WAIT", "_implement_wait"),
        ("ordinary implementation", "IMPLEMENT_WAIT", "_implement_wait"),
        ("dirty direct continuation", "IMPLEMENT_WAIT", "_implement_wait"),
        ("rebase conflict", "REBASE_CONFLICT_WAIT", "_rebase_conflict_wait"),
        ("test repair", "TESTFIX_WAIT", "_testfix_wait"),
    ],
)
@pytest.mark.parametrize("malformed_dependency", [False, True], ids=["open", "malformed"])
def test_live_dependency_blocks_every_agent_dispatch(
    tmp_path: Path,
    make_ctx: Any,
    make_work_item: Any,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    state: str,
    handler_name: str,
    malformed_dependency: bool,
) -> None:
    """A current unmet or invalid dependency stops each implementation turn."""
    github = _LiveDependencyGitHub(malformed_dependency=malformed_dependency)
    ctx = make_ctx(github=github)
    item = make_work_item(issue=1, state=state)
    item.payload.update({"issue_body": "No dependencies", "dependencies": []})
    attempts_before = dict(item.attempts)

    def agent_request(_stage: Any, current: Any, _ctx: Any) -> JobRequest:
        return JobRequest(
            AgentJob(
                repo=current.repo,
                issue=current.issue,
                agent="test-agent",
                model="test-model",
                prompt_builder=lambda **_kwargs: "test prompt",
                cwd=tmp_path,
                timeout_s=1,
                descr=operation,
            ),
            on_done_state=current.state,
        )

    monkeypatch.setattr(ImplementationStage, handler_name, agent_request)

    result = ImplementationStage().step(item, ctx)

    assert isinstance(result, StageOutcome)
    assert result.disposition is Disposition.RETRY
    assert item.state == state
    assert item.attempts == attempts_before
    assert github.issue_reads == [1]
    assert github.batch_requests == [(10,)]


class _BatchDependencyGitHub(FakeStageGitHub):
    """Expose only the repository-scoped dependency-facts read to admission."""

    def __init__(self) -> None:
        super().__init__(labels=[STATE_PLAN_GO])
        self._issue_labels(1)
        self.issue_reads: list[int] = []
        self.batch_requests: list[tuple[int, ...]] = []
        self.serial_probe_calls: list[tuple[str, int]] = []

    def gh_issue_json(self, issue_number: int) -> dict[str, Any]:
        """Serve the dependent body, then reject dependency-by-dependency reads."""
        self.issue_reads.append(issue_number)
        if issue_number != 1:
            self.serial_probe_calls.append(("issue", issue_number))
            raise AssertionError("dependency admission must use one batch read")
        return {
            "number": 1,
            "title": "Dependent task",
            "body": "Depends on #20\nDepends on #10",
            "state": "OPEN",
            "labels": [{"name": STATE_PLAN_GO}],
        }

    def batch_dependency_facts(
        self,
        issue_numbers: Sequence[int],
        *,
        deadline_s: float,
        shutdown: threading.Event | None = None,
    ) -> tuple[SimpleNamespace, ...]:
        """Return one pending typed fact and record the repository batch."""
        del deadline_s, shutdown
        self.batch_requests.append(tuple(issue_numbers))
        return (
            SimpleNamespace(
                number=10,
                typename="Issue",
                state="CLOSED",
                merged=None,
            ),
            SimpleNamespace(
                number=20,
                typename="Issue",
                state="OPEN",
                merged=None,
            ),
        )

    def find_pr_for_issue(self, issue_number: int) -> int | None:
        """Fail if admission falls back to a serial open-PR probe."""
        if issue_number == 1:
            return None
        self.serial_probe_calls.append(("open_pr", issue_number))
        raise AssertionError("dependency admission must not probe open PRs serially")

    def find_merged_pr_for_issue(self, issue_number: int) -> int | None:
        """Fail if admission falls back to a serial merged-PR probe."""
        self.serial_probe_calls.append(("merged_pr", issue_number))
        raise AssertionError("dependency admission must not probe merged PRs serially")


def test_dependency_guard_uses_one_batch_and_preserves_inflight_state(
    tmp_path: Path,
    make_ctx: Any,
    make_work_item: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pending batch fact parks an agent turn without consuming item state."""
    github = _BatchDependencyGitHub()
    ctx = make_ctx(github=github)
    item = make_work_item(
        issue=1,
        state="IMPLEMENT_WAIT",
        payload={
            "issue_body": "Depends on #20\nDepends on #10",
            "dependencies": [20, 10],
            "implementation_receipt": {"attempt": 4, "head": "a" * 40},
            "retry_delay_s": 99.0,
        },
    )
    attempts_before = dict(item.attempts)
    payload_before = dict(item.payload)

    def agent_request(_stage: Any, current: Any, _ctx: Any) -> JobRequest:
        return JobRequest(
            AgentJob(
                repo=current.repo,
                issue=current.issue,
                agent="test-agent",
                model="test-model",
                prompt_builder=lambda **_kwargs: "test prompt",
                cwd=tmp_path,
                timeout_s=1,
                descr="ordinary implementation",
            ),
            on_done_state=current.state,
        )

    monkeypatch.setattr(ImplementationStage, "_implement_wait", agent_request)

    result = ImplementationStage().step(item, ctx)

    assert isinstance(result, StageOutcome)
    assert result.disposition is Disposition.RETRY
    assert item.state == "IMPLEMENT_WAIT"
    assert item.attempts == attempts_before
    assert item.payload["implementation_receipt"] == payload_before["implementation_receipt"]
    assert github.issue_reads == [1]
    assert github.batch_requests == [(10, 20)]
    assert github.serial_probe_calls == []
    assert github.labels[1] == {STATE_PLAN_GO}
    assert github.mutation_log == []


def test_dependency_guard_does_not_read_when_handler_returns_no_agent(
    make_ctx: Any,
    make_work_item: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-agent step result does not perform implementation admission."""
    github = _LiveDependencyGitHub()
    item = make_work_item(issue=1, state="IMPLEMENT_WAIT")

    monkeypatch.setattr(
        ImplementationStage,
        "_implement_wait",
        lambda _stage, _item, _ctx: Continue(next_state="TEST_WAIT"),
    )

    assert ImplementationStage().step(item, make_ctx(github=github)) == Continue(
        next_state="TEST_WAIT"
    )
    assert github.issue_reads == []
    assert github.batch_requests == []


def test_pending_dependency_blocks_fresh_path_before_worktree(
    make_ctx: Any,
    make_work_item: Any,
) -> None:
    """A fresh approved item stays at GATE while a dependency is pending."""
    github = _BatchDependencyGitHub()
    item = make_work_item(issue=1, state="GATE")
    branch_before = item.branch

    result = ImplementationStage().step(item, make_ctx(github=github))

    assert isinstance(result, StageOutcome)
    assert result.disposition is Disposition.RETRY
    assert item.state == "GATE"
    assert item.branch == branch_before
    assert item.payload["retry_delay_s"] == 1.0
    assert github.issue_reads == [1, 1]
    assert github.batch_requests == [(10, 20)]
    assert github.mutation_log == []


def test_pending_dependency_keeps_no_commit_result_resumable(
    make_ctx: Any,
    make_work_item: Any,
) -> None:
    """A pending dependency prevents terminal no-change classification."""
    github = _BatchDependencyGitHub()
    item = make_work_item(
        issue=1,
        state="PR_CREATE",
        payload={
            "no_commits": True,
            "implement_summary": "Waiting for the prerequisite.",
            "commit_push_receipt": {"head": "a" * 40},
        },
    )
    receipt_before = deepcopy(item.payload["commit_push_receipt"])

    result = ImplementationStage().step(item, make_ctx(github=github))

    assert isinstance(result, StageOutcome)
    assert result.disposition is Disposition.RETRY
    assert item.state == "PR_CREATE"
    assert item.payload["no_commits"] is True
    assert item.payload["commit_push_receipt"] == receipt_before
    assert github.issue_reads == [1]
    assert github.batch_requests == [(10, 20)]
    assert github.mutation_log == []


def test_failed_implementation_reconciles_source_before_another_turn(
    make_ctx: Any, make_work_item: Any
) -> None:
    """A failed turn returns to host source inspection before provider retry."""
    item = make_work_item(issue=1, state="TEST_WAIT")
    item.payload["implement_error"] = True
    item.attempts["implement"] = 1
    result = ImplementationStage().step(item, make_ctx())
    assert isinstance(result, StageOutcome)
    assert result.disposition is Disposition.RETRY
    assert item.state == "WORKTREE_WAIT"
    assert item.attempts["implement"] == 1


def test_verified_runner_snapshot_retains_selected_podman_connection(tmp_path: Path) -> None:
    """The verified shell snapshot receives the host-selected connection."""
    source = '#!/bin/bash\nprintf "%s:%s" "$CONTAINER_ENGINE" "$CONTAINER_CONNECTION"\n'
    repo, revision = _committed_runner_fixture(tmp_path, source)
    pool = WorkerPool(
        size=1,
        shutdown=threading.Event(),
        completion_q=queue.Queue(),
        lock_dir=tmp_path / "locks",
        podman_machine="hephaestus-ci",
    )
    job = BuildTestJob(
        repo="Hephaestus",
        cwd=repo,
        argv=("bash", "scripts/run_ci_local.sh", "all", "--rebuild"),
        timeout_s=30,
        verified_runner_source_revision=revision,
    )
    try:
        result = pool._run_build_test(job)
    finally:
        pool.shutdown(mark_interrupted=False)
    assert result.ok, result.stderr_tail
    assert result.stdout_tail == "podman:hephaestus-ci"


@pytest.mark.parametrize("failure", ["validation", "transport"])
def test_adopted_head_fetch_failure_stops_without_git_retry(
    make_ctx: Any, make_work_item: Any, failure: str
) -> None:
    """A failed prerequisite stops before implementation or a generic retry."""
    stage = ImplementationStage()
    item = make_work_item(issue=602, state="WORKTREE_WAIT")
    ctx = make_ctx()
    error = f"adopted_head_{failure}_failed"
    stage.on_job_done(
        item,
        JobResult(
            ok=False,
            error=error,
            value={
                "failure_kind": "adopted_head_fetch",
                "source_workspace_creation_failure": "remote_refresh",
            },
        ),
        ctx,
    )
    item.state = "DIRTY_DECISION_WAIT"
    outcome = stage.step(item, ctx)
    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition == Disposition.FINISH_FAIL
    assert error in outcome.note
    assert not item.payload.get("git_error_retries")
    assert not item.payload.get("source_workspace_terminal")
    assert ctx.github.mutation_log == []


@pytest.mark.parametrize(
    "case", ["missing_id", "none_workspace", "list_workspace", "foreign_id", "interrupted"]
)
def test_rebase_discovery_callback_cannot_enter_generic_completion(
    make_ctx: Any, make_work_item: Any, case: str
) -> None:
    """Malformed or foreign reads cannot complete a rebase or replace its source."""
    stage, ctx = ImplementationStage(), make_ctx()
    item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
    item.branch = "1-repair"
    item.payload["rebase_reason"] = "manual"
    request = stage.step(item, ctx)
    assert isinstance(request, JobRequest)
    assert isinstance(request.job, GitJob)
    assert request.job.op == "discover_pending_rebase"
    owner = request.job
    value: dict[str, Any] = {
        "discovery_request_id": owner.kwargs["discovery_request_id"],
        "source_workspace": None,
        "source_receipt": None,
        "rebase_recovery_candidate": None,
        "head_sha": "b" * 40,
        "rebased": True,
    }
    if case == "missing_id":
        value.pop("discovery_request_id")
    elif case == "list_workspace":
        value["source_workspace"] = []
    elif case == "foreign_id":
        value["discovery_request_id"] = "f" * 32
    stage.on_job_done(item, JobResult(ok=True, value=value, interrupted=case == "interrupted"), ctx)
    assert not item.payload.get("rebase_complete")
    assert "_impl_source_workspace" not in item.payload
    assert "_impl_source_revision" not in item.payload
    assert "rebase_error" not in item.payload
    if case == "foreign_id":
        assert item.payload["rebase_discovery_pending"] == owner
    else:
        outcome = stage.step(item, ctx)
        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition is Disposition.BLOCKED
    assert ctx.github.mutation_log == []


@pytest.mark.parametrize("prior", ["pending", "checked", "failed"])
def test_rebase_discovery_entry_clears_only_transient_read_ownership(
    make_ctx: Any, make_work_item: Any, prior: str
) -> None:
    """A new stage entry repeats discovery and rejects the old callback."""
    stage, ctx = ImplementationStage(), make_ctx()
    item = make_work_item(issue=1, pr=1001, state="REBASE_WAIT")
    item.branch = "1-repair"
    item.payload["rebase_reason"] = "manual"
    first = stage.step(item, ctx)
    assert isinstance(first, JobRequest)
    assert isinstance(first.job, GitJob)
    old_id = first.job.kwargs["discovery_request_id"]
    if prior != "pending":
        item.payload.pop("rebase_discovery_pending")
        item.payload[f"rebase_discovery_{prior}"] = True
    item.payload["rebase_failure_diagnostic"] = {"cause": "quota unavailable"}
    restarted = ImplementationStage()
    assert restarted.on_enter(item, ctx) is None
    following = restarted.step(item, ctx)
    assert isinstance(following, JobRequest), following
    assert isinstance(following.job, GitJob)
    assert following.job.op == "discover_pending_rebase"
    assert following.job.kwargs["discovery_request_id"] != old_id
    snapshot = deepcopy(item.payload)
    restarted.on_job_done(item, JobResult(ok=True, value={"discovery_request_id": old_id}), ctx)
    assert item.payload == snapshot
    assert item.payload["rebase_failure_diagnostic"] == {"cause": "quota unavailable"}
    assert ctx.github.mutation_log == []


@pytest.mark.parametrize("continued", [False, True], ids=["initial", "continued"])
@pytest.mark.parametrize("pr_number", [None, 1001], ids=["before-pr", "with-pr"])
def test_rebase_submission_binds_fresh_capability_attempt(
    make_ctx: Any, make_work_item: Any, continued: bool, pr_number: int | None
) -> None:
    """Each rebase request retains the accepted input source and a fresh attempt."""
    from hephaestus.automation.pipeline.host_capabilities import CapabilityRequestTarget

    stage = ImplementationStage()
    ctx = make_ctx()
    item = make_work_item(
        issue=1,
        pr=pr_number,
        state="REBASE_CONTINUE_WAIT" if continued else "REBASE_WAIT",
    )
    item.payload["rebase_reason"] = "implementation_start" if pr_number is None else "manual"
    input_head = "c" * 40 if continued else "a" * 40
    binding = _prepared_writer(item, revision=input_head)
    if continued:
        item.payload.update(
            {
                "rebase_conflict_agent_complete": True,
                "rebase_conflict_validation_result": "resolved_content",
                "rebase_expected_remote_sha": "a" * 40,
                "rebase_paused_head_sha": input_head,
                "rebase_base_sha": "b" * 40,
                "rebase_conflict_paths": ("file.py",),
                "rebase_conflict_snapshot": {"file.py": "before"},
                "rebase_conflict_index_snapshot": "1" * 64,
            }
        )
    else:
        _consume_rebase_discovery(stage, item, ctx)

    first = stage.step(item, ctx)
    assert isinstance(first, JobRequest)
    assert isinstance(first.job, GitJob)
    target = first.job.capability_target
    assert isinstance(target, CapabilityRequestTarget)
    assert target.workspace == binding
    assert target.expected_head_sha == input_head
    assert target.pr_number == pr_number
    assert target.issue_number == item.issue
    assert target.repository == f"{ctx.org}/{item.repo}"
    assert target.repository_root == Path(ctx.paths.repo_root)
    assert target.checkout_path == binding.cwd
    assert target.phase == "rebase"
    assert target.purpose == "scratch"
    if continued:
        assert first.job.kwargs["expected_remote_sha"] == "a" * 40
        assert target.expected_head_sha != first.job.kwargs["expected_remote_sha"]
        item.payload["rebase_conflict_agent_complete"] = True
    second = stage.step(item, ctx)
    assert isinstance(second, JobRequest)
    assert isinstance(second.job, GitJob)
    following = second.job.capability_target
    assert isinstance(following, CapabilityRequestTarget)
    assert following.request_id != target.request_id
    assert following.generation > target.generation
    assert following.workspace == binding


@pytest.mark.parametrize(
    "comment_fails", [False, True], ids=["comment-published", "comment-failed"]
)
@pytest.mark.parametrize("pr_number", [None, 1001], ids=["issue", "pr"])
@pytest.mark.parametrize("state", ["REBASE_WAIT", "REBASE_CONTINUE_WAIT"])
@pytest.mark.parametrize(
    "failure_kind",
    [
        "signing_configuration",
        "validation_runner",
        "validation",
        "semantic_validation",
        "publication",
    ],
)
def test_rebase_runner_failure_blocks_without_a_source_verdict(
    make_ctx: Any,
    make_work_item: Any,
    state: str,
    failure_kind: str,
    comment_fails: bool,
    pr_number: int | None,
) -> None:
    """Host setup failures block recovery without changing source verdicts or budgets."""
    from hephaestus.automation.pipeline.host_capabilities import (
        CapabilityReceiptTarget,
        CapabilityRequestTarget,
        HostCapabilityReceipt,
    )

    stage = ImplementationStage()
    ctx = make_ctx()
    item = make_work_item(issue=1, pr=pr_number, state=state)
    item.payload["rebase_reason"] = "manual"
    binding = _prepared_writer(item)
    attempts = dict(item.attempts)
    result_head = "b" * 40 if failure_kind == "validation_runner" else "a" * 40
    value = _worktree_receipt(item, revision=result_head, failure_kind=failure_kind)
    if failure_kind == "validation_runner":
        request = CapabilityRequestTarget(
            f"{ctx.org}/{item.repo}",
            1,
            pr_number,
            Path("/tmp/repo"),
            binding.cwd,
            "a" * 40,
            "rebase",
            "scratch",
            "b" * 32,
            workspace=binding,
            generation=1,
        )
        target = CapabilityReceiptTarget(
            request,
            Path("/tmp/repo"),
            1,
            "test-boundary",
            result_head,
            backend="hdiutil-v1",
        )
        value["capability_receipt"] = HostCapabilityReceipt(
            False,
            "host_verification_quota_detach_failed",
            "detach",
            "scratch",
            "c" * 32,
            target=target,
            cleanup_state="retained",
            retained_root="/tmp/repo/build/.host-verification/retained",
        )
    with patch.object(
        ctx.github,
        "upsert_issue_comment",
        wraps=ctx.github.upsert_issue_comment,
        side_effect=RuntimeError("Comment publication failed.") if comment_fails else None,
    ) as publish:
        stage.on_job_done(
            item,
            JobResult(ok=False, value=value, error="Host operation failed.", stderr_tail="cause"),
            ctx,
        )
        assert item.payload["_impl_source_revision"] == result_head
        outcome = stage.step(item, ctx)
    assert isinstance(outcome, StageOutcome)
    recoverable = failure_kind in {"signing_configuration", "validation_runner"}
    assert outcome.disposition == (Disposition.BLOCKED if recoverable else Disposition.FINISH_FAIL)
    assert item.attempts == attempts
    assert all(name == "gh_issue_upsert_comment" for name, _args in ctx.github.mutation_log)
    assert "review_audit" not in item.payload
    if recoverable:
        publish.assert_called_once()
        number, marker, body = publish.call_args.args
        assert number == (item.pr or item.issue)
        assert result_head in marker
        assert "Host operation failed." in body
        assert result_head in body
        assert item.payload["rebase_diagnostic_published"] is (not comment_fails)
        if failure_kind == "validation_runner":
            for evidence in (
                "detach",
                "retained",
                "scratch",
                "c" * 32,
                "/tmp/repo/build/.host-verification/retained",
            ):
                assert evidence in body
    else:
        publish.assert_not_called()
    if failure_kind == "validation_runner":
        diagnostic = item.payload["rebase_failure_diagnostic"]
        assert diagnostic["failed_step"] == "detach"
        assert diagnostic["cleanup_state"] == "retained"
        assert diagnostic["retained_root"] == "/tmp/repo/build/.host-verification/retained"
        assert diagnostic["source_head_sha"] == result_head


class TestRemediationTestingRefresh:
    """A remediation cycle states the receipt that belongs to the reviewed head."""

    @staticmethod
    def _item(make_work_item: Any, body: str) -> Any:
        """Build a remediated work item whose PR holds *body*."""
        item = make_work_item(issue=1, pr=1001, state="PR_CREATE")
        item.payload["implementation_remediation"] = True
        item.payload["remediation_threads"] = [{"thread_id": "t1", "body": "fix this"}]
        item.payload["test_receipt"] = "`bash scripts/run_ci_local.sh all` — passed"
        return item

    @staticmethod
    def _body(testing: str) -> str:
        """Return a canonical PR body holding *testing* as its Testing text."""
        return (
            "## Summary\nS\n\n## Changes\nC\n\n"
            f"## Testing\n{testing}\n\n## Closes\nCloses #1\n\n"
            "Generated by Hephaestus automation\n"
        )

    def test_remediation_rewrites_the_testing_section(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The reviewed PR states the new receipt and keeps every other section."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = self._item(make_work_item, self._body("`uv run pytest tests` — passed"))
        ctx.github.prs[1001] = {
            "branch": item.branch,
            "title": "fix(automation): a change",
            "body": self._body("`uv run pytest tests` — passed"),
            "state": "OPEN",
        }

        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        body = ctx.github.prs[1001]["body"]
        assert "## Testing\n`bash scripts/run_ci_local.sh all` — passed\n\n## Closes\n" in body
        assert "`uv run pytest tests` — passed" not in body
        assert body.startswith("## Summary\nS\n\n## Changes\nC\n\n")
        assert body.endswith("Generated by Hephaestus automation\n")
        assert ("update_pr_body", (1001,)) in ctx.github.mutation_log
        assert "implementation_remediation" not in item.payload

    def test_repeated_receipt_makes_no_github_write(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A body that already states the receipt is left untouched."""
        stage = ImplementationStage()
        ctx = make_ctx()
        receipt = "`bash scripts/run_ci_local.sh all` — passed"
        item = self._item(make_work_item, self._body(receipt))
        item.payload["test_receipt"] = receipt
        ctx.github.prs[1001] = {
            "branch": item.branch,
            "title": "fix(automation): a change",
            "body": self._body(receipt),
            "state": "OPEN",
        }

        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert [entry for entry in ctx.github.mutation_log if entry[0] == "update_pr_body"] == []

    def test_body_read_failure_warns_and_advances(
        self,
        make_ctx: Any,
        make_work_item: Any,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An unreachable body read is evidence loss, not a stage failure."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = self._item(make_work_item, self._body("`uv run pytest tests` — passed"))

        def unavailable(pr_number: int) -> str:
            raise RuntimeError("gh pr view failed")

        monkeypatch.setattr(ctx.github, "get_pr_body", unavailable)

        with caplog.at_level("WARNING"):
            outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert any("Testing refresh failed" in record.message for record in caplog.records)
        assert "implementation_remediation" not in item.payload

    def test_missing_receipt_makes_no_github_write(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A cycle that ran no test states nothing about tests."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = self._item(make_work_item, self._body("`uv run pytest tests` — passed"))
        item.payload.pop("test_receipt")
        ctx.github.prs[1001] = {
            "branch": item.branch,
            "title": "fix(automation): a change",
            "body": self._body("`uv run pytest tests` — passed"),
            "state": "OPEN",
        }

        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert [entry for entry in ctx.github.mutation_log if entry[0] == "update_pr_body"] == []

    def test_remediation_without_a_commit_still_refreshes_the_section(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A resolved-thread cycle ran the tests, so its receipt is current."""
        stage = ImplementationStage()
        ctx = make_ctx()
        item = self._item(make_work_item, self._body("`uv run pytest tests` — passed"))
        item.payload["no_commits"] = True
        ctx.github.prs[1001] = {
            "branch": item.branch,
            "title": "fix(automation): a change",
            "body": self._body("`uv run pytest tests` — passed"),
            "state": "OPEN",
        }

        outcome = stage.step(item, ctx)

        assert isinstance(outcome, StageOutcome)
        assert outcome.disposition == Disposition.ADVANCE
        assert "fresh review after address-review" in outcome.note
        body = ctx.github.prs[1001]["body"]
        assert "## Testing\n`bash scripts/run_ci_local.sh all` — passed\n\n## Closes\n" in body
        assert "no_commits" not in item.payload
        assert "implementation_remediation" not in item.payload


def test_stale_plan_recheck_reads_through_the_selected_artifact_journal() -> None:
    """A stale accepted plan rechecks through the artifact journal, not native GitHub."""

    class _Journal:
        def __init__(self) -> None:
            self.calls = 0

        def issue_comments(self, issue_number: int) -> list[IssueComment]:
            self.calls += 1
            return [
                IssueComment(
                    body="<!-- HomericIntelligence:plan-issue -->\nStale plan body",
                    created_at="2026-01-01T00:00:00Z",
                    updated_at="2026-01-02T00:00:00Z",
                )
            ]

    class _GitHub:
        def issue_comments(self, issue_number: int) -> list[IssueComment]:
            raise AssertionError("native github must not be read")

    class _Ctx:
        artifact_journal: _Journal
        github: _GitHub

        def __init__(self) -> None:
            self.artifact_journal = _Journal()
            self.github = _GitHub()

    ctx = _Ctx()
    item = WorkItem(repo="test-repo", kind=ItemKind.ISSUE, issue=1)

    outcome = implementation_module._stale_plan_recheck_outcome(item, cast(StageContext, ctx))

    assert outcome is not None
    assert outcome.disposition is Disposition.FAIL_BACK
    assert outcome.note == "stale_plan_recheck"
    assert item.payload["stale_plan_recheck"]["updated_at"] == "2026-01-02T00:00:00Z"
    assert item.payload["stale_plan_recheck"]["age_days"] >= 7
    assert ctx.artifact_journal.calls == 1


def test_incomplete_deterministic_receipt_metadata_uses_git_retry(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Invalid deterministic metadata keeps the operational retry route."""
    TestGitErrorRetryCap().test_operational_or_invalid_receipt_metadata_uses_git_retry(
        "deterministic",
        {"field": "receipt.content", "expected": "../secret", "actual": "invalid"},
        make_ctx,
        make_work_item,
    )


def test_deterministic_receipt_recovery_keeps_manual_action_and_diagnostic(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Run deterministic recovery through the real stage routing contract."""
    TestGitErrorRetryCap().test_deterministic_receipt_recovery_keeps_manual_action_and_diagnostic(
        make_ctx, make_work_item
    )


def test_operational_receipt_recovery_does_not_arm_ownership_terminal(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Run operational recovery through bounded Git retry rather than terminal ownership."""
    TestGitErrorRetryCap().test_operational_receipt_recovery_does_not_arm_ownership_terminal(
        make_ctx, make_work_item
    )


@pytest.mark.parametrize(
    ("agent_ok", "returncode", "summary", "expected_status"),
    [
        pytest.param(
            True,
            None,
            "Agent summary.",
            "agent_ok=true; agent_returncode=unavailable; summary_available=true",
            id="success-without-exit-code",
        ),
        pytest.param(
            True,
            0,
            None,
            "agent_ok=true; agent_returncode=0; summary_available=false",
            id="success-with-exit-code",
        ),
        pytest.param(
            True,
            17,
            "Raw agent output must stay private.",
            "agent_ok=true; agent_returncode=17; summary_available=true",
            id="observed-nonzero-exit-code",
        ),
        pytest.param(
            "malformed",
            True,
            None,
            "agent_ok=unavailable; agent_returncode=unavailable; summary_available=false",
            id="malformed-status",
        ),
    ],
)
def test_no_commit_terminal_preserves_agent_status_without_git_retry(
    make_ctx: Any,
    make_work_item: Any,
    agent_ok: object,
    returncode: object,
    summary: object,
    expected_status: str,
) -> None:
    """Run the accepted no-commit status matrix through the real stage."""
    TestCommitPushAndPrCreate().test_no_commit_terminal_preserves_agent_status_without_git_retry(
        make_ctx,
        make_work_item,
        agent_ok,
        returncode,
        summary,
        expected_status,
    )
