"""Coordinator edge-path tests: wiring, accounting, stalls, fatal errors (#1817).

Complements test_coordinator.py with the seams a happy-path run never hits:
default pool construction, unknown-handle completions, agent-time
accounting, on_enter routing, runaway-Continue guards, the phase-timeout ->
AgentJob.timeout_s mapping, the stall liveness guard, seeding's epic-tag
chokepoint, grace-window expiry, and run_pipeline's production wiring.
"""

from __future__ import annotations

import ast
import inspect
import subprocess
import textwrap
from pathlib import Path
from typing import Any, get_type_hints
from unittest.mock import MagicMock

import pytest
from jinja2 import TemplateSyntaxError

import hephaestus.automation.pipeline.coordinator as coordinator_mod
import hephaestus.automation.pipeline.coordinator_types as coordinator_types_mod
import hephaestus.automation.pipeline.jobs as jobs_mod
import hephaestus.automation.pipeline.routing as routing_mod
import hephaestus.automation.pipeline.seeding as seeding_mod
import hephaestus.automation.pipeline.stages.pr_review as pr_review_mod
import hephaestus.automation.pipeline.work_item as work_item_mod
import hephaestus.prompts.catalog as prompt_catalog_mod
from hephaestus.automation import pipeline as pipeline_pkg
from hephaestus.automation.pipeline import stage_base as stage_base_mod
from hephaestus.automation.pipeline.stage_base import Stage
from hephaestus.automation.state_labels import STATE_IMPLEMENTATION_NO_GO, STATE_PLAN_GO
from hephaestus.prompts import PromptCatalog
from tests.unit.automation.pipeline.conftest import (
    FakeWorkerPool,
    claim_test_item,
    fake_worker_factories,
    script_source_passes,
)
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

Coordinator = coordinator_mod.Coordinator
PipelineConfig = coordinator_types_mod.PipelineConfig
_budget_lookup = coordinator_types_mod._budget_lookup
run_pipeline = coordinator_mod.run_pipeline

AgentJob = jobs_mod.AgentJob
CompactJob = jobs_mod.CompactJob
GitJob = jobs_mod.GitJob
JobResult = jobs_mod.JobResult

Disposition = routing_mod.Disposition
StageName = routing_mod.StageName
StageOutcome = routing_mod.StageOutcome

SeedEntry = seeding_mod.SeedEntry

Continue = stage_base_mod.Continue
JobRequest = stage_base_mod.JobRequest
PrReviewStage = pr_review_mod.PrReviewStage

ItemKind = work_item_mod.ItemKind
WorkItem = work_item_mod.WorkItem


def _agent_job(descr: str = "stub") -> AgentJob:
    return AgentJob(
        repo="repo-a",
        issue=1,
        agent="claude",
        model="m",
        prompt_builder=lambda **kwargs: "p",
        cwd=Path("/tmp"),
        timeout_s=10,
        descr=descr,
    )


def _coordinator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    seed: list[SeedEntry] | None = None,
    coordinator_kwargs: dict[str, Any] | None = None,
    **config_overrides: Any,
) -> Coordinator:
    config_overrides.setdefault("rate_guard_enabled", False)
    config = PipelineConfig(
        org="org",
        repos=["repo-a"],
        projects_dir=tmp_path,
        **config_overrides,
    )
    coordinator_kwargs = coordinator_kwargs or {}
    coordinator = Coordinator(
        config,
        github=FakeStageGitHub(),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
        **coordinator_kwargs,
    )
    script_source_passes(coordinator, monkeypatch, [seed or []])
    return coordinator


def _item(issue: int = 1, stage: StageName = StageName.PLANNING) -> WorkItem:
    return WorkItem(repo="repo-a", kind=ItemKind.ISSUE, issue=issue, stage=stage, state="ENTER")


def _complete_direct_scope_bootstrap(coordinator: Coordinator) -> None:
    """Advance the clone-plus-sync gate before inspecting direct entries."""
    coordinator._seed_pass()
    coordinator._drain_queues()
    coordinator._drain_completions()
    coordinator._drain_completions()
    coordinator._drain_direct_pr_source()
    coordinator._drain_direct_issue_source()


class TestWiring:
    """Constructor and run_pipeline production wiring."""

    def test_package_binds_public_coordinator_exports(self) -> None:
        """Public coordinator exports resolve lazily without eager package imports."""
        assert "PipelineConfig" not in vars(pipeline_pkg)
        assert "run_pipeline" not in vars(pipeline_pkg)
        assert pipeline_pkg.PipelineConfig is PipelineConfig
        assert pipeline_pkg.run_pipeline is run_pipeline

    def test_run_has_single_exit_code_assignment(self) -> None:
        """The run loop has one authoritative exit-code assignment in ``finally``."""
        tree = ast.parse(textwrap.dedent(inspect.getsource(Coordinator.run)))
        assignments = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "exit_code" for target in node.targets
            )
        ]
        assert len(assignments) == 1

    @pytest.mark.parametrize(
        ("platform", "configured", "backend_id"),
        [
            ("darwin", False, "hdiutil-v1"),
            ("linux", True, "pyxis-v1"),
            ("linux", False, None),
            ("unsupported", False, None),
        ],
    )
    def test_default_pool_constructed_with_product_size(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        platform: str,
        configured: bool,
        backend_id: str | None,
    ) -> None:
        """Pool size = parallel_repos x max_workers (epic contract)."""
        created: dict[str, Any] = {}

        class SpyAthenaHost:
            def __init__(self, *, gh_extra_path_root: Path | None = None) -> None:
                created["athena_gh_extra_path_root"] = gh_extra_path_root

        class SpyPool(FakeWorkerPool):
            def __init__(
                self,
                size: int,
                shutdown: Any,
                completion_q: Any,
                gh_extra_path_root: Path | None = None,
                github_job_runner: Any = None,
                athena_skill_executor: Any = None,
                rebase_policy_selector: Any = None,
                evidence_receipt_dir: Path | None = None,
                host_verification_pyxis_image: Path | None = None,
                host_verification_pyxis_quota_root: Path | None = None,
                host_capabilities: Any = None,
                podman_machine: str | None = None,
                git_lock_timeout: int = 7200,
            ) -> None:
                super().__init__(size=size, shutdown=shutdown, completion_q=completion_q)
                created["size"] = size
                created["shutdown"] = shutdown
                created["completion_q"] = completion_q
                created["gh_extra_path_root"] = gh_extra_path_root
                created["github_job_runner"] = github_job_runner
                created["athena_skill_executor"] = athena_skill_executor
                created["rebase_policy_selector"] = rebase_policy_selector
                created["evidence_receipt_dir"] = evidence_receipt_dir
                created["host_verification_pyxis_image"] = host_verification_pyxis_image
                created["host_verification_pyxis_quota_root"] = host_verification_pyxis_quota_root
                created["host_capabilities"] = host_capabilities
                created["podman_machine"] = podman_machine
                created["git_lock_timeout"] = git_lock_timeout

        monkeypatch.setattr("hephaestus.automation.pipeline.worker_pool.WorkerPool", SpyPool)
        monkeypatch.setattr(
            "hephaestus.automation.mnemosyne.skill_host.MnemosyneSkillHost", SpyAthenaHost
        )
        gh_root = tmp_path / "custom-gh"
        monkeypatch.setattr("hephaestus.automation.host_capabilities.sys.platform", platform)
        config = PipelineConfig(
            org="HomericIntelligence",
            repos=["r"],
            parallel_repos=3,
            max_workers=4,
            projects_dir=tmp_path,
            gh_extra_path_root=gh_root,
            rate_guard_enabled=False,
            git_lock_timeout=7201,
            host_verification_pyxis_quota_root=tmp_path / "quota" if configured else None,
        )
        coordinator = Coordinator(config, github=FakeStageGitHub(), install_signals=False)

        assert created["size"] == 12
        assert created["shutdown"] is coordinator.worker_shutdown_event
        assert created["completion_q"] is coordinator.completion_q
        assert created["gh_extra_path_root"] == gh_root
        assert created["github_job_runner"] is not None
        assert created["athena_skill_executor"] is not None
        assert created["athena_gh_extra_path_root"] == gh_root
        selected_policy = created["rebase_policy_selector"]("Hephaestus")
        assert selected_policy is not None
        assert selected_policy.name == "hephaestus-adr-v1"
        assert created["rebase_policy_selector"]("Ledger") is None
        assert created["evidence_receipt_dir"] is None
        assert created["host_verification_pyxis_image"] == config.host_verification_pyxis_image
        assert (
            created["host_verification_pyxis_quota_root"]
            == config.host_verification_pyxis_quota_root
        )
        capabilities = created["host_capabilities"]
        assert capabilities.execution_boundary_id == config.run_identity
        assert getattr(capabilities.quota_backend, "backend_id", None) == backend_id
        assert created["podman_machine"] is None
        assert created["git_lock_timeout"] == 7201

    def test_run_pipeline_wires_accessor_and_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        accessor = MagicMock()
        github_factory = MagicMock(return_value=accessor)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline_github.PipelineGitHub",
            github_factory,
        )
        monkeypatch.setattr(coordinator_mod.Coordinator, "run", lambda self: 7)
        checkout = tmp_path / "intake" / "worktree"
        state_root = tmp_path / "intake"
        config = PipelineConfig(
            org="org",
            repos=["r"],
            dry_run=True,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
            repo_roots={"r": checkout},
            repo_state_roots={"r": state_root},
        )

        assert run_pipeline(config) == 7
        github_factory.assert_called_once_with(
            "org",
            repo="r",
            dry_run=True,
            repo_root=checkout,
            state_root=state_root,
            gh_timeout=config.gh_timeout,
        )

    @staticmethod
    def _stub_pipeline_runtime(
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[MagicMock, MagicMock]:
        """Prevent pipeline construction while asserting preflight ordering."""
        coordinator_factory = MagicMock()
        coordinator_factory.return_value.run.return_value = 0
        github_factory = MagicMock()
        monkeypatch.setattr(coordinator_mod, "Coordinator", coordinator_factory)
        monkeypatch.setattr(
            "hephaestus.automation.pipeline_github.PipelineGitHub",
            github_factory,
        )
        return coordinator_factory, github_factory

    def test_run_pipeline_prompt_preflight_rejects_empty_template_tree(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Absent packaged prompts abort before GitHub or coordinator setup."""
        coordinator_factory, github_factory = self._stub_pipeline_runtime(monkeypatch)
        monkeypatch.setattr(prompt_catalog_mod, "_DEFAULT_TEMPLATES_DIR", tmp_path)
        PromptCatalog.clear_current()

        try:
            with pytest.raises(SystemExit) as exc_info:
                run_pipeline(
                    PipelineConfig(
                        org="org", repos=["repo"], projects_dir=tmp_path, rate_guard_enabled=False
                    )
                )
        finally:
            PromptCatalog.clear_current()

        assert exc_info.value.code != 0
        assert "Prompt templates missing" in str(exc_info.value)
        assert "`uv sync`" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, FileNotFoundError)
        github_factory.assert_not_called()
        coordinator_factory.assert_not_called()

    def test_run_pipeline_prompt_preflight_requires_writing_standard(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The pipeline fails before work when the immutable directive is absent."""
        notice = tmp_path / "shared" / "untrusted_notice.j2"
        notice.parent.mkdir()
        notice.write_text("Untrusted content follows.\n", encoding="utf-8")
        coordinator_factory, github_factory = self._stub_pipeline_runtime(monkeypatch)
        monkeypatch.setattr(prompt_catalog_mod, "_DEFAULT_TEMPLATES_DIR", tmp_path)
        PromptCatalog.clear_current()

        try:
            with pytest.raises(SystemExit) as exc_info:
                run_pipeline(
                    PipelineConfig(
                        org="org", repos=["repo"], projects_dir=tmp_path, rate_guard_enabled=False
                    )
                )
        finally:
            PromptCatalog.clear_current()

        assert "Prompt templates missing" in str(exc_info.value)
        assert isinstance(exc_info.value.__cause__, FileNotFoundError)
        github_factory.assert_not_called()
        coordinator_factory.assert_not_called()

    def test_run_pipeline_prompt_preflight_translates_loader_value_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The observed catalog loader failure gives operators remediation."""
        failure = ValueError(
            "PackageLoader could not find a 'templates/default' directory "
            "in the 'hephaestus.prompts' package."
        )
        monkeypatch.setattr(PromptCatalog, "current", MagicMock(side_effect=failure))
        coordinator_factory, github_factory = self._stub_pipeline_runtime(monkeypatch)

        with pytest.raises(SystemExit, match="uv sync") as exc_info:
            run_pipeline(
                PipelineConfig(
                    org="org", repos=["repo"], projects_dir=tmp_path, rate_guard_enabled=False
                )
            )

        assert exc_info.value.__cause__ is failure
        github_factory.assert_not_called()
        coordinator_factory.assert_not_called()

    def test_run_pipeline_prompt_preflight_preserves_template_syntax_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Template defects remain distinguishable from missing resources."""
        failure = TemplateSyntaxError("unexpected template token", 1)
        catalog = MagicMock()
        catalog.render.side_effect = failure
        monkeypatch.setattr(PromptCatalog, "current", MagicMock(return_value=catalog))
        coordinator_factory, github_factory = self._stub_pipeline_runtime(monkeypatch)

        with pytest.raises(TemplateSyntaxError) as exc_info:
            run_pipeline(
                PipelineConfig(
                    org="org", repos=["repo"], projects_dir=tmp_path, rate_guard_enabled=False
                )
            )

        assert exc_info.value is failure
        github_factory.assert_not_called()
        coordinator_factory.assert_not_called()

    def test_explicit_repo_root_reaches_context_and_scoped_accessor(self, tmp_path: Path) -> None:
        """A noncanonical checkout stays authoritative throughout coordinator wiring."""
        checkout = tmp_path / "isolated" / "target-repo-worktree"
        scoped_github = FakeStageGitHub()
        created: list[tuple[str, Path]] = []

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            created.append((repo, repo_root))
            return scoped_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            projects_dir=tmp_path / "projects",
            repo_roots={"target-repo": checkout},
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        ctx = coordinator._ctx_for_repo("target-repo")

        assert created == [("target-repo", checkout)]
        assert ctx.github is scoped_github
        assert ctx.paths.repo_root == checkout
        assert ctx.paths.worktree == checkout
        assert ctx.paths.projects_dir == tmp_path / "projects"

    def test_budget_lookup_known_and_default(self) -> None:
        assert _budget_lookup("clone") == 2
        assert _budget_lookup("nonexistent") == 1

    def test_step_with_watchdog_uses_stage_step_result_contract(self) -> None:
        """The watchdog wrapper should preserve the stage step result union."""
        assert hasattr(coordinator_types_mod, "StageStepResult")
        hints = get_type_hints(Coordinator._step_with_watchdog)
        assert hints["return"] is coordinator_types_mod.StageStepResult


class TestExitCode:
    """Exit-code precedence contract."""

    def test_exit_code_documents_interrupt_priority(self) -> None:
        """The interrupt branch should explain why it wins over prior failures."""
        source = inspect.getsource(Coordinator._exit_code)

        assert "Interrupt deliberately takes priority" in source
        assert "earlier work had already failed" in source

    @pytest.mark.parametrize(
        ("reason"),
        [
            "fail: stage crash",
            "skip: state:skip",
            "blocked: unresolved review",
        ],
    )
    def test_shutdown_takes_priority_over_recorded_nonpassing_result(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        reason: str,
    ) -> None:
        """Interrupts should still exit 130 when the ledger already has failures."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        coordinator.ledger.append(
            work_item_mod.ItemResult(
                passed=False,
                reason=reason,
                final_stage=StageName.FINISHED,
            )
        )
        coordinator.shutdown.set()

        assert coordinator._exit_code() == 130

    def test_later_pass_supersedes_earlier_failed_logical_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A retry loop that later passes must not exit failed due to stale ledger rows."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        failed = _item(2009, StageName.FINISHED)
        failed.pr = 2010
        failed.result = work_item_mod.ItemResult(
            passed=False, reason="git_error", final_stage=StageName.FINISHED
        )
        passed = _item(2009, StageName.FINISHED)
        passed.pr = 2010
        passed.result = work_item_mod.ItemResult(
            passed=True, reason="merged", final_stage=StageName.FINISHED
        )
        coordinator.items = [failed, passed]
        coordinator.ledger.extend([failed.result, passed.result])

        assert coordinator._exit_code() == 0

    def test_preserved_worktrees_ignore_superseded_passed_items(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stale preserved path from an earlier failed attempt should not be reported."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        preserved_path = tmp_path / "issue-2009"
        preserved_path.mkdir()
        failed = _item(2009, StageName.FINISHED)
        failed.pr = 2010
        failed.result = work_item_mod.ItemResult(
            passed=False, reason="git_error", final_stage=StageName.FINISHED
        )
        passed = _item(2009, StageName.FINISHED)
        passed.pr = 2010
        passed.result = work_item_mod.ItemResult(
            passed=True, reason="merged", final_stage=StageName.FINISHED
        )
        coordinator.items = [failed, passed]
        coordinator.preserved.append(("repo-a", 2009, str(preserved_path)))

        assert coordinator._active_preserved_worktrees() == []

    def test_recovery_worktrees_remain_reported_after_a_later_pass(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A passed fresh review must still surface its retained recovery checkout."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        recovery_path = tmp_path / "review-pr-2009"
        recovery_path.mkdir()
        passed = _item(2009, StageName.FINISHED)
        passed.pr = 2010
        passed.result = work_item_mod.ItemResult(
            passed=True, reason="merged", final_stage=StageName.FINISHED
        )
        coordinator.items = [passed]
        entry = ("repo-a", 2009, str(recovery_path))
        coordinator.recovery_preserved.append(entry)

        assert coordinator._active_preserved_worktrees() == []
        assert coordinator._active_recovery_worktrees() == [entry]

    def test_preserved_worktrees_ignore_missing_paths_for_failed_items(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing preserved path for the latest failed item should not be reported."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        missing_path = tmp_path / "issue-2009"
        failed = _item(2009, StageName.FINISHED)
        failed.pr = 2010
        failed.result = work_item_mod.ItemResult(
            passed=False, reason="git_error", final_stage=StageName.FINISHED
        )
        coordinator.items = [failed]
        coordinator.preserved.append(("repo-a", 2009, str(missing_path)))

        assert coordinator._active_preserved_worktrees() == []

    def test_preserved_worktrees_keep_repository_identity_for_colliding_numbers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed item in one repo must not preserve a passed repo's worktree."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        preserved_path = tmp_path / "repo-b-issue-2009"
        preserved_path.mkdir()
        failed = _item(2009, StageName.FINISHED)
        failed.result = work_item_mod.ItemResult(
            passed=False, reason="git_error", final_stage=StageName.FINISHED
        )
        passed = _item(2009, StageName.FINISHED)
        passed.repo = "repo-b"
        passed.result = work_item_mod.ItemResult(
            passed=True, reason="merged", final_stage=StageName.FINISHED
        )
        coordinator.items = [failed, passed]
        coordinator.preserved.append(("repo-b", 2009, str(preserved_path)))

        assert coordinator._active_preserved_worktrees() == []

    def test_preserved_worktrees_deduplicate_duplicate_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A preserved worktree recorded more than once is reported once."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        preserved_path = tmp_path / "issue-2009"
        preserved_path.mkdir()
        failed = _item(2009, StageName.FINISHED)
        failed.result = work_item_mod.ItemResult(
            passed=False, reason="git_error", final_stage=StageName.FINISHED
        )
        coordinator.items = [failed]
        entry = ("repo-a", 2009, str(preserved_path))
        coordinator.preserved.extend([entry, entry])

        assert coordinator._active_preserved_worktrees() == [entry]


class TestCompletionEdges:
    """_handle_completion bookkeeping branches."""

    def test_unknown_handle_is_ignored_with_warning(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        coordinator = _coordinator(tmp_path, monkeypatch)
        pool = FakeWorkerPool()
        handle = pool.submit(_agent_job(), StageName.PLANNING)  # never registered

        with caplog.at_level("WARNING"):
            coordinator._handle_completion(handle, JobResult(ok=True))

        assert any("unknown handle" in record.message for record in caplog.records)

    def test_agent_job_time_accounting(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Agent completions accrue count + duration for the summary."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        pool.queue_result(JobResult(ok=True, value="out", duration_s=2.5))
        item = _item()
        item.state = "PLAN_WAIT"
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class RecordStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "done")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                i.payload["value"] = result.value

        coordinator.stages[StageName.PLANNING] = RecordStage()
        coordinator._drain_completions()

        assert coordinator._agent_job_count == 1
        assert coordinator._agent_job_time_s == pytest.approx(2.5)
        assert item.payload["value"] == "out"
        assert item.state == "VERIFY" or item.stage is StageName.FINISHED
        assert coordinator.inflight_per_repo["repo-a"] == 0

    def test_on_job_done_exception_poisons_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coordinator = _coordinator(tmp_path, monkeypatch)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        item = _item()
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class PoisonStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "unreached")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                raise ValueError("bad parse")

        coordinator.stages[StageName.PLANNING] = PoisonStage()
        coordinator._drain_completions()

        assert item.result is not None
        assert "poisoned" in item.result.reason
        assert item.stage is StageName.FINISHED
        assert len(pool.submitted) == 1  # nothing new was submitted

    def test_wrapped_comment_journal_failure_in_on_job_done_parks_not_poisons(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A wrapped GitHub read failure in on_job_done retries the item."""
        from hephaestus.automation.review_journal import CommentJournalReadError

        coordinator = _coordinator(tmp_path, monkeypatch)
        item = _item()
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class WrappedGithubStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "unreached")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                failure = CommentJournalReadError("failed to read issue comments")
                failure.__cause__ = subprocess.CalledProcessError(1, ("gh", "api"))
                raise failure

        coordinator.stages[StageName.PLANNING] = WrappedGithubStage()
        coordinator._drain_completions()

        assert item.result is None
        assert item.stage is StageName.PLANNING
        assert item.payload["_recoverable_github_retries"] == 1
        assert len(coordinator.timers) == 1

    def test_wrapped_github_cli_failure_in_on_job_done_parks_not_poisons(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A wrapped gh CLI failure in on_job_done retries the item."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        item = _item()
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class WrappedCliStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "unreached")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                failure = RuntimeError("failed to edit labels")
                failure.__cause__ = subprocess.CalledProcessError(1, ("gh", "issue", "edit"))
                raise failure

        coordinator.stages[StageName.PLANNING] = WrappedCliStage()
        coordinator._drain_completions()

        assert item.result is None
        assert item.stage is StageName.PLANNING
        assert item.payload["_recoverable_github_retries"] == 1
        assert len(coordinator.timers) == 1

    def test_recoverable_on_job_done_error_preserves_result_for_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An on_job_done GitHub failure retries the same result after wake."""
        from hephaestus.git.gh.client import GitHubUnavailableError

        coordinator = _coordinator(tmp_path, monkeypatch)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        item = _item()
        item.state = "PLAN_WAIT"
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class FlakyDoneStage(Stage):
            def __init__(self) -> None:
                self.calls = 0
                self.results: list[object] = []

            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "done")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                self.calls += 1
                self.results.append(result.value)
                if self.calls == 1:
                    raise GitHubUnavailableError("GitHub unavailable")
                i.payload["retry_result"] = result.value

        stage = FlakyDoneStage()
        coordinator.stages[StageName.PLANNING] = stage
        pool.queue_result(JobResult(ok=True, value="completed"))
        coordinator._drain_completions()

        assert stage.calls == 1
        assert item.result is None
        assert "_pending_job_done" in item.payload

        _deadline, sequence, parked = coordinator.timers[0]
        coordinator.timers[0] = (0.0, sequence, parked)
        coordinator._wake_timers()
        claimed = coordinator._claim_item(StageName.PLANNING)
        assert claimed is item
        coordinator._run_item(claim_test_item(coordinator, item))

        assert stage.calls == 2
        assert stage.results[0] == stage.results[1]
        assert item.payload["retry_result"] == stage.results[1]
        assert "_pending_job_done" not in item.payload

    def test_transient_subprocess_failure_parks_resumable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A transient subprocess fault parks the item; it does not poison it."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        item = _item()
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class TransientStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "unreached")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                raise subprocess.CalledProcessError(
                    56, ("curl",), stderr="curl 56: connection reset by peer"
                )

        coordinator.stages[StageName.PLANNING] = TransientStage()
        coordinator._drain_completions()

        assert item.result is not None
        assert item.result.reason == "resumable at planning"
        assert item.stage is StageName.PLANNING

    def test_timeout_expired_poisons_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An intentional timeout is not transient: it poisons the item."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        item = _item()
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class TimeoutStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "unreached")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                raise subprocess.TimeoutExpired(("gh",), 30)

        coordinator.stages[StageName.PLANNING] = TimeoutStage()
        coordinator._drain_completions()

        assert item.result is not None
        assert "poisoned" in item.result.reason
        assert item.stage is StageName.FINISHED

    def test_deterministic_oserror_poisons_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An OSError without a transient signature still poisons the item."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        item = _item()
        coordinator._submit(
            claim_test_item(coordinator, item), JobRequest(_agent_job(), on_done_state="VERIFY")
        )

        class DiskStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "unreached")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                raise OSError("no space left on device")

        coordinator.stages[StageName.PLANNING] = DiskStage()
        coordinator._drain_completions()

        assert item.result is not None
        assert "poisoned" in item.result.reason
        assert item.stage is StageName.FINISHED


class TestRunItemEdges:
    """on_enter routing, runaway Continue, dry-run descr fallback."""

    def test_on_enter_outcome_routes_immediately(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coordinator = _coordinator(tmp_path, monkeypatch)

        class FastForwardStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.ADVANCE, "already plan-go")

            def step(self, i: WorkItem, ctx: Any) -> Any:  # pragma: no cover
                raise AssertionError("step must not run")

            def on_job_done(self, i: WorkItem, result: Any, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.PLANNING] = FastForwardStage()
        item = _item()
        coordinator._push_item(item, StageName.PLANNING, enter=True)

        coordinator._drain_queues()

        assert item.stage is StageName.PLAN_REVIEW

    def test_transient_step_failure_parks_resumable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A transient provider fault in step parks the item for a restart."""
        coordinator = _coordinator(tmp_path, monkeypatch)

        class DropStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                raise ConnectionError("connection refused")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.PLANNING] = DropStage()
        item = _item()
        coordinator._push_item(item, StageName.PLANNING, enter=True)

        coordinator._drain_queues()

        assert item.result is not None
        assert item.result.reason == "resumable at planning"
        assert item.stage is StageName.PLANNING

    def test_strict_pr_ambiguity_step_failure_parks_not_poisons(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A strict PR wrapper failure enters bounded GitHub recovery."""
        coordinator = _coordinator(tmp_path, monkeypatch)

        class AmbiguousPrStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                raise RuntimeError("strict PR creation outcome is ambiguous")

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.PLANNING] = AmbiguousPrStage()
        item = _item()
        coordinator._push_item(item, StageName.PLANNING, enter=True)

        coordinator._drain_queues()

        assert item.result is None
        assert item.stage is StageName.PLANNING
        assert item.payload["_recoverable_github_retries"] == 1
        assert len(coordinator.timers) == 1

    def test_timeout_expired_step_poisons_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An intentional timeout in step is not transient: it poisons the item."""
        coordinator = _coordinator(tmp_path, monkeypatch)

        class SlowStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                raise subprocess.TimeoutExpired(("gh",), 30)

            def on_job_done(self, i: WorkItem, result: JobResult, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.PLANNING] = SlowStage()
        item = _item()
        coordinator._push_item(item, StageName.PLANNING, enter=True)

        coordinator._drain_queues()

        assert item.result is not None
        assert "poisoned" in item.result.reason
        assert item.stage is StageName.FINISHED

    def test_runaway_continue_is_poisoned(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A stage that only ever Continues trips the per-tick step bound."""
        coordinator = _coordinator(tmp_path, monkeypatch)

        class SpinStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return Continue(next_state="LOOP")

            def on_job_done(self, i: WorkItem, result: Any, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.PLANNING] = SpinStage()
        item = _item()

        coordinator._run_item(claim_test_item(coordinator, item))

        assert item.result is not None
        assert "exceeded" in item.result.reason

    def test_dry_run_descr_falls_back_to_job_type(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        coordinator = _coordinator(tmp_path, monkeypatch, dry_run=True)
        job = GitJob(repo="repo-a", op="rebase", timeout_s=5)  # no descr

        class GitRequestingStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return JobRequest(job, on_done_state="DONE")

            def on_job_done(self, i: WorkItem, result: Any, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.PR_REVIEW] = GitRequestingStage()

        with caplog.at_level("INFO"):
            coordinator._run_item(claim_test_item(coordinator, _item(stage=StageName.PR_REVIEW)))

        assert any("[dry-run] would submit GitJob: GitJob" in r.message for r in caplog.records)


class TestSubmitEdges:
    """phase-timeout mapping and non-agent jobs bypassing the rate gate."""

    def test_phase_timeout_maps_onto_agent_job(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """M4: --phase-timeout bounds each queue-pipeline AGENT JOB."""
        coordinator = _coordinator(tmp_path, monkeypatch, phase_timeout_s=1234.0)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)

        coordinator._submit(
            claim_test_item(coordinator, _item()), JobRequest(_agent_job(), on_done_state="V")
        )

        submitted = pool.submitted[0].job
        assert isinstance(submitted, AgentJob)
        assert submitted.timeout_s == 10
        assert submitted.deadline_s is not None

    def test_phase_timeout_bounds_larger_reviewer_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """--phase-timeout still bounds a job sized by the raised reviewer default (#3185)."""
        from dataclasses import replace

        from hephaestus.constants import AGENT_REVIEW_TIMEOUT

        coordinator = _coordinator(tmp_path, monkeypatch, phase_timeout_s=1473.0)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        job = replace(_agent_job(), timeout_s=AGENT_REVIEW_TIMEOUT)

        coordinator._submit(
            claim_test_item(coordinator, _item()), JobRequest(job, on_done_state="V")
        )

        submitted = pool.submitted[0].job
        assert isinstance(submitted, AgentJob)
        assert AGENT_REVIEW_TIMEOUT > 1473  # the default must exceed the phase budget
        assert submitted.timeout_s == 1473
        assert submitted.deadline_s is not None

    def test_submit_preserves_implementation_codex_isolation_inputs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Execution keeps the isolation inputs that the stage supplied."""
        lock_path = (tmp_path / "deployment-lock.json").absolute()
        digest = "d" * 64
        coordinator = _coordinator(tmp_path, monkeypatch)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        job = AgentJob(
            repo="repo-a",
            issue=1,
            agent="codex",
            model="m",
            prompt_builder=lambda **kwargs: "p",
            cwd=tmp_path,
            timeout_s=10,
            codex_isolation_adapter="production",
            codex_isolation_deployment_lock=lock_path,
            codex_isolation_deployment_lock_sha256=digest,
        )

        coordinator._submit(
            claim_test_item(coordinator, _item()), JobRequest(job, on_done_state="V")
        )

        submitted = pool.submitted[0].job
        assert isinstance(submitted, AgentJob)
        assert submitted.codex_isolation_adapter == "production"
        assert submitted.codex_isolation_deployment_lock == lock_path
        assert submitted.codex_isolation_deployment_lock_sha256 == digest

    def test_git_job_bypasses_rate_gate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Only agent jobs are rate-gated; git jobs always submit."""
        coordinator = _coordinator(tmp_path, monkeypatch, rate_guard_enabled=True)
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        job = GitJob(
            repo="repo-a",
            op="clone",
            timeout_s=5,
            kwargs={"repo": "o/r", "dest": str(tmp_path / "clone")},
        )

        coordinator._submit(
            claim_test_item(coordinator, _item()), JobRequest(job, on_done_state="D")
        )

        assert len(pool.submitted) == 1
        assert pool.submitted[0].job is job
        assert coordinator.timers == []

    def test_compact_job_receives_pi_execution_configuration(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Session compaction must retain the admitted Pi configuration."""
        pi_dir = tmp_path / "pi-agent"
        coordinator = _coordinator(
            tmp_path,
            monkeypatch,
            pi_dir=pi_dir,
            pi_isolation_adapter="package:factory",
        )
        pool = coordinator.pool
        assert isinstance(pool, FakeWorkerPool)
        job = CompactJob(
            repo="repo-a",
            issue=1,
            agent="pi",
            session_agent="reviewer",
            model="IFM/K2-Horizon-0.9B",
            cwd=tmp_path,
            timeout_s=10,
        )

        coordinator._submit(
            claim_test_item(coordinator, _item()), JobRequest(job, on_done_state="V")
        )

        submitted = pool.submitted[0].job
        assert isinstance(submitted, CompactJob)
        assert submitted.pi_dir == pi_dir
        assert submitted.pi_isolation_adapter == "package:factory"


class TestSeedingEdges:
    """CLI-scope seeding: epic chokepoint, --prs entries, finished entries."""

    def test_plain_exclusion_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed = [SeedEntry(kind="issue", identifier=45, stage=None, reason="state:skip")]
        coordinator = _coordinator(tmp_path, monkeypatch, seed=seed)
        gh = coordinator.github
        assert isinstance(gh, FakeStageGitHub)

        assert coordinator._seed_pass() == 0
        assert gh.mutation_log == []

    def test_pr_entry_becomes_pr_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seed = [
            SeedEntry(
                kind="pr",
                identifier=88,
                stage=StageName.MERGE_WAIT,
                reason="impl-go",
            )
        ]
        coordinator = _coordinator(tmp_path, monkeypatch, seed=seed)

        coordinator._seed_pass()
        coordinator._drain_repo_issue_sources()

        item = coordinator.queues[StageName.MERGE_WAIT].snapshot()[0]
        assert item.kind is ItemKind.PR and item.pr == 88 and item.repo == "repo-a"

    def test_issue_entry_with_pr_preserves_pr_number(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct --issues entries with open PRs must enter PR stages with item.pr set."""
        seed = [
            SeedEntry(
                kind="issue",
                identifier=1818,
                stage=StageName.PR_REVIEW,
                reason="open PR awaiting review",
                pr_number=1854,
            )
        ]
        coordinator = _coordinator(tmp_path, monkeypatch, seed=seed)

        coordinator._seed_pass()
        coordinator._drain_repo_issue_sources()

        item = coordinator.queues[StageName.PR_REVIEW].snapshot()[0]
        assert item.kind is ItemKind.ISSUE
        assert item.issue == 1818
        assert item.pr == 1854

    def test_explicit_review_intent_reaches_open_pr_item(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An explicit review request reaches the direct open-PR item."""
        github = FakeStageGitHub(
            labels=[STATE_PLAN_GO, STATE_IMPLEMENTATION_NO_GO],
            open_pr=1854,
            pr_impl_state=(False, True),
        )
        coordinator = Coordinator(
            PipelineConfig(
                org="org",
                repos=["repo-a"],
                issues=[1818],
                projects_dir=tmp_path,
                explicit_pr_review=True,
                rate_guard_enabled=False,
            ),
            github=github,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )

        _complete_direct_scope_bootstrap(coordinator)

        item = coordinator.queues[StageName.PR_REVIEW].snapshot()[0]
        assert item.payload["explicit_pr_review"] is True
        assert item.payload["existing_pr"] is True

    def test_direct_issue_scope_uses_repo_scoped_github_accessor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct --issues seeding must read the target repo, not ambient cwd state."""
        monkeypatch.setattr(
            "hephaestus.automation.pipeline.admission._filter_open_issues",
            lambda _repo, issues, **_kwargs: list(issues),
        )
        target_github = FakeStageGitHub(
            labels=[STATE_PLAN_GO],
            open_pr=1854,
            pr_impl_state=(True, False),
        )
        created: list[tuple[str, Path]] = []

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            created.append((repo, repo_root))
            return target_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            issues=[1818],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        _complete_direct_scope_bootstrap(coordinator)

        assert created == [("target-repo", tmp_path / "target-repo")]
        item = coordinator.queues[StageName.MERGE_WAIT].snapshot()[0]
        assert item.repo == "target-repo"
        assert item.kind is ItemKind.ISSUE
        assert item.issue == 1818
        assert item.pr == 1854

    def test_direct_pr_scope_uses_repo_scoped_github_accessor(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct --prs seeding must read PR labels through the target repo accessor."""
        target_github = FakeStageGitHub(
            pr_impl_state=(True, False),
            pr_issue=1818,
            pr_state={"state": "OPEN", "headRefOid": "a" * 40},
        )
        created: list[tuple[str, Path]] = []

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            created.append((repo, repo_root))
            return target_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            prs=[1854],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        _complete_direct_scope_bootstrap(coordinator)

        assert created == [("target-repo", tmp_path / "target-repo")]
        item = coordinator.queues[StageName.MERGE_WAIT].snapshot()[0]
        assert item.repo == "target-repo"
        assert item.kind is ItemKind.PR
        assert item.issue == 1818
        assert item.pr == 1854

    def test_direct_pr_scope_hydrates_issue_for_pr_review_route(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct --prs seeding preserves linked issue context for PR review."""
        target_github = FakeStageGitHub(pr_impl_state=(False, False), pr_issue=1818)

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            return target_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            prs=[1854],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        _complete_direct_scope_bootstrap(coordinator)

        item = coordinator.queues[StageName.PR_REVIEW].snapshot()[0]
        assert item.repo == "target-repo"
        assert item.kind is ItemKind.PR
        assert item.issue == 1818
        assert item.pr == 1854

    def test_direct_pr_scope_finishes_already_merged_pr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct --prs seeding must not adopt a deleted branch for a merged PR."""

        class MergedPrGitHub(FakeStageGitHub):
            def pr_has_implementation_state_label(self, pr_number: int) -> tuple[bool, bool]:
                raise AssertionError("merged PRs should finish before label routing")

        target_github = MergedPrGitHub(
            pr_issue=1912,
            pr_state={"state": "MERGED", "headRefOid": "abc123"},
        )

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            return target_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            prs=[2004],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator.run() == 0

        assert not coordinator.queues[StageName.PR_REVIEW].snapshot()
        assert not coordinator.queues[StageName.PR_REVIEW].snapshot()
        assert len(coordinator.ledger) == 1
        assert coordinator.ledger[0].passed
        assert coordinator.ledger[0].final_stage is StageName.FINISHED
        assert "already merged" in coordinator.ledger[0].reason

    def test_direct_pr_scope_finishes_already_closed_pr(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Direct --prs seeding must not adopt a deleted branch for a closed PR."""

        class ClosedPrGitHub(FakeStageGitHub):
            def pr_has_implementation_state_label(self, pr_number: int) -> tuple[bool, bool]:
                raise AssertionError("closed PRs should finish before label routing")

        target_github = ClosedPrGitHub(
            pr_issue=1912,
            pr_state={"state": "CLOSED", "headRefOid": "abc123"},
        )

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            return target_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            prs=[2004],
            projects_dir=tmp_path,
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator.run() == 1

        assert not coordinator.queues[StageName.PR_REVIEW].snapshot()
        assert not coordinator.queues[StageName.PR_REVIEW].snapshot()
        assert len(coordinator.ledger) == 1
        assert not coordinator.ledger[0].passed
        assert coordinator.ledger[0].final_stage is StageName.FINISHED
        assert "already closed" in coordinator.ledger[0].reason

    def test_direct_pr_scope_respects_drive_green_phase_scope(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-implementation-go direct PR must not enter review/merge scope."""
        target_github = FakeStageGitHub(pr_impl_state=(False, False), pr_issue=1818)

        def github_factory(repo: str, repo_root: Path) -> FakeStageGitHub:
            return target_github

        config = PipelineConfig(
            org="org",
            repos=["target-repo"],
            prs=[1854],
            projects_dir=tmp_path,
            scope=routing_mod.PipelineScope(frozenset({StageName.MERGE_WAIT})),
            rate_guard_enabled=False,
        )
        coordinator = Coordinator(
            config,
            github=FakeStageGitHub(),
            github_factory=github_factory,
            **fake_worker_factories(FakeWorkerPool(), None),
            install_signals=False,
        )

        assert coordinator.run() == 1

        assert not coordinator.queues[StageName.PR_REVIEW].snapshot()
        assert len(coordinator.ledger) == 1
        assert not coordinator.ledger[0].passed
        assert "not ready for selected scope" in coordinator.ledger[0].reason


class TestLivenessAndFatal:
    """Stall guard, grace expiry, fatal seeding errors."""

    def test_stall_guard_retries_normal_downstream_admission(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coordinator = _coordinator(tmp_path, monkeypatch)
        ran: list[int] = []

        class SinkStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                ran.append(i.issue or 0)
                return StageOutcome(Disposition.SKIP, "forced")

            def on_job_done(self, i: WorkItem, result: Any, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.MERGE_WAIT] = SinkStage()
        coordinator._push_item(_item(1, StageName.MERGE_WAIT), StageName.MERGE_WAIT, enter=False)
        coordinator._progress = False
        coordinator._stalled_ticks = 2  # third stalled tick triggers the guard

        coordinator._idle_wait()

        assert ran == [1]

    def test_idle_wait_uses_named_poll_interval_constant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The coordinator's idle sleep should come from the module constant."""
        coordinator = _coordinator(
            tmp_path,
            monkeypatch,
            coordinator_kwargs={"idle_poll_s": 0.25},
        )
        delays: list[float] = []

        assert coordinator._idle_poll_s == 0.25

        def capture_wait(timeout: float) -> None:
            delays.append(timeout)

        coordinator._wait_for_completion = capture_wait  # type: ignore[method-assign]

        coordinator._idle_wait()

        assert delays == [0.25]

    def test_idle_wait_uses_named_stall_threshold_constant(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stall escape hatch should honor the module constant."""
        coordinator = _coordinator(
            tmp_path,
            monkeypatch,
            coordinator_kwargs={"stall_ticks_before_retry": 1},
        )
        ran: list[int] = []

        assert coordinator._stall_ticks_before_retry == 1

        class SinkStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                ran.append(i.issue or 0)
                return StageOutcome(Disposition.SKIP, "forced")

            def on_job_done(self, i: WorkItem, result: Any, ctx: Any) -> None:
                pass

        def unexpected_wait(timeout: float) -> None:
            pytest.fail(f"unexpected wait with timeout={timeout}")

        coordinator.stages[StageName.MERGE_WAIT] = SinkStage()
        coordinator._push_item(_item(1, StageName.MERGE_WAIT), StageName.MERGE_WAIT, enter=False)
        coordinator._progress = False
        coordinator._stalled_ticks = 0
        coordinator._wait_for_completion = unexpected_wait  # type: ignore[method-assign]

        coordinator._idle_wait()

        assert ran == [1]

    def test_retry_stalled_queues_asserts_no_in_flight_work(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stall escape hatch must only run after the event loop is truly idle."""
        coordinator = _coordinator(tmp_path, monkeypatch)
        item = _item(1, StageName.MERGE_WAIT)
        coordinator._push_item(item, StageName.MERGE_WAIT, enter=False)
        coordinator.in_flight[object()] = _item(2)  # type: ignore[index]

        with pytest.raises(AssertionError, match="stalled retry requires no in-flight work"):
            coordinator._retry_stalled_queues()

        assert coordinator.queues[StageName.MERGE_WAIT].snapshot() == [item]

    def test_retry_stalled_queues_logs_inflight_per_repo_snapshot(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A forced run should expose leaked per-repo slots in its diagnostic log."""
        coordinator = _coordinator(tmp_path, monkeypatch)

        class SinkStage(Stage):
            def on_enter(self, i: WorkItem, ctx: Any) -> Any:
                return None

            def step(self, i: WorkItem, ctx: Any) -> Any:
                return StageOutcome(Disposition.SKIP, "forced")

            def on_job_done(self, i: WorkItem, result: Any, ctx: Any) -> None:
                pass

        coordinator.stages[StageName.MERGE_WAIT] = SinkStage()
        coordinator.inflight_per_repo["repo-a"] = 1
        coordinator._push_item(_item(1, StageName.MERGE_WAIT), StageName.MERGE_WAIT, enter=False)

        with caplog.at_level("ERROR"):
            coordinator._retry_stalled_queues()

        assert any("inflight_per_repo={'repo-a': 1}" in record.message for record in caplog.records)

    def test_idle_wait_resets_stall_counter_on_progress(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        coordinator = _coordinator(tmp_path, monkeypatch)
        coordinator._progress = True
        coordinator._stalled_ticks = 2
        coordinator._timer_park(
            claim_test_item(coordinator, _item()), 0.01
        )  # bounds the blocking wait

        coordinator._idle_wait()

        assert coordinator._stalled_ticks == 0

    def test_grace_window_expiry_forces_teardown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A graceful shutdown that outlives its grace window tears down."""
        coordinator = _coordinator(tmp_path, monkeypatch, grace_s=0.0)
        item = _item()
        claim_test_item(coordinator, item)
        coordinator.in_flight[object()] = item  # type: ignore[index]
        coordinator.shutdown.set()
        coordinator._grace_deadline = 0.0  # already expired

        exit_code = coordinator.run()

        assert exit_code == 130
        assert item.result is not None
        assert item.result.reason.startswith("resumable")

    def test_fatal_seeding_error_exits_1_with_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A seeding crash fails the run (exit 1) but still prints the summary."""
        coordinator = _coordinator(tmp_path, monkeypatch)

        def boom(r: Any, i: Any, p: Any) -> Any:
            raise RuntimeError("gh exploded")

        monkeypatch.setattr(
            coordinator, "_begin_repo_entry_source", lambda _repos: boom(None, None, None)
        )

        with caplog.at_level("INFO"):
            exit_code = coordinator.run()

        assert exit_code == 1
        assert "Pipeline summary" in caplog.text
