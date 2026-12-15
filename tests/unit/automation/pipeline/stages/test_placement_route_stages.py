"""Placement-route stage behavior: no host-A workspace is required.

The cross-host placement route admits a worker-owned worker. The control
host must not require a local checkout, source receipt, or resume checkpoint
for the implementation stage. The legacy local-source route keeps every
local-source requirement unchanged.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hephaestus.automation.pipeline.routing import Disposition, StageOutcome
from hephaestus.automation.pipeline.stage_results import Continue, JobRequest
from hephaestus.automation.pipeline.stages.implementation import ImplementationStage
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub


def _placement_payload(item: Any) -> None:
    item.payload["_stage_placement"] = object()  # marker only; presence is the signal
    item.payload["_fleet_attempt_digest"] = "digest"


class TestPlacementModeSkipLocalSourceChecks:
    """Placement mode skips every local-source requirement."""

    def test_worktree_wait_skips_local_source_requirement(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A placement item never requires the local source receipt."""
        stage = ImplementationStage()
        ctx = make_ctx(github=FakeStageGitHub())
        item = make_work_item(issue=7, stage="IMPLEMENTATION", state="WORKTREE_WAIT")
        _placement_payload(item)

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "ADVISE_WAIT"

    def test_advise_wait_skips_workspace_resolution(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """A placement item skips the advise workspace read."""
        stage = ImplementationStage()
        ctx = make_ctx(
            github=FakeStageGitHub(),
            config_overrides={"no_advise": False},
        )
        item = make_work_item(issue=7, stage="IMPLEMENTATION", state="ADVISE_WAIT")
        _placement_payload(item)

        result = stage.step(item, ctx)

        assert isinstance(result, Continue)
        assert result.next_state == "IMPLEMENT_WAIT"

    def test_test_wait_advances_to_pr_review(self, make_ctx: Any, make_work_item: Any) -> None:
        """The worker owns publication; the control advances past pre-PR flow."""
        stage = ImplementationStage()
        ctx = make_ctx(
            github=FakeStageGitHub(),
            config_overrides={"no_advise": True, "run_pre_pr_tests": True},
        )
        item = make_work_item(issue=7, stage="IMPLEMENTATION", state="TEST_WAIT")
        _placement_payload(item)

        result = stage.step(item, ctx)

        assert isinstance(result, StageOutcome)
        assert result.disposition is Disposition.ADVANCE
        assert "worker-owned implementation published" in result.note


class TestPlacementModeMintJobWithoutLocalWorkspace:
    """The implementation job is minted with no host-A workspace."""

    def test_implement_job_is_built_without_a_local_workspace(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The placement route mints the job with no host-A workspace."""
        stage = ImplementationStage()
        ctx = make_ctx(
            github=FakeStageGitHub(),
            config_overrides={"no_advise": True, "run_pre_pr_tests": True},
        )
        item = make_work_item(issue=7, stage="IMPLEMENTATION", state="IMPLEMENT_WAIT")
        item.payload["issue_body"] = "The sealed plan body."
        _placement_payload(item)

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        job = result.job
        assert job.descr == "implement"
        assert job.workspace is None
        assert job.cwd == Path(str(ctx.paths.repo_root))
        assert job.prompt_kwargs["issue_body"]
        assert job.prompt_kwargs["resume_context"] == ""
        assert job.prompt_kwargs["worktree_path"] == ""


class TestLocalSourceCompatibility:
    """The legacy local-source route keeps its local behavior."""

    def test_local_source_worktree_wait_keeps_source_requirement(
        self, make_ctx: Any, make_work_item: Any
    ) -> None:
        """The local-source route keeps its local-source behavior unchanged."""
        stage = ImplementationStage()
        ctx = make_ctx(github=FakeStageGitHub())
        item = make_work_item(issue=7, stage="IMPLEMENTATION", state="WORKTREE_WAIT")
        item.payload["_fleet_attempt_digest"] = "digest"

        result = stage.step(item, ctx)

        # The local-source route blocks without the local source metadata.
        assert isinstance(result, StageOutcome)
        assert result.disposition is Disposition.BLOCKED
        assert "fleet_source_unconfirmed" in result.note
