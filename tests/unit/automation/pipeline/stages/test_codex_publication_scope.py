"""Keep publication authority separate from coordinator overlap reservations."""

from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.pipeline.github_jobs import (
    CurrentPlanScopeRead,
    GitHubJob,
    ReadCurrentPlanScopeRequest,
)
from hephaestus.automation.pipeline.jobs import JobResult
from hephaestus.automation.pipeline.stages import JobRequest, StageContext
from hephaestus.automation.pipeline.stages.implementation import (
    ImplementationStage,
    _capture_codex_publication_scope,
    _codex_isolation_job_kwargs,
    _codex_publication_kwargs,
)
from hephaestus.automation.pipeline.work_item import WorkItem
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.automation.review_journal import PlanDiscoveryResult


def _queue_scope_read(item: WorkItem, ctx: StageContext) -> JobRequest:
    """Request plan facts without a live read in the coordinator."""
    with patch.object(ctx.github, "discover_plan") as discover_plan:
        request = _capture_codex_publication_scope(item, ctx)
    discover_plan.assert_not_called()
    assert isinstance(request, JobRequest)
    assert isinstance(request.job, GitHubJob)
    assert isinstance(request.job.request, ReadCurrentPlanScopeRequest)
    assert request.on_done_state == item.state
    return request


def _read_scope_job(request: JobRequest, ctx: StageContext, plan: str) -> CurrentPlanScopeRead:
    """Parse fixture plan facts through the typed GitHub runner."""
    assert isinstance(request.job, GitHubJob)
    assert isinstance(request.job.request, ReadCurrentPlanScopeRequest)
    with (
        patch.object(ctx.github, "discover_plan", return_value=PlanDiscoveryResult.found(plan)),
        patch("hephaestus.automation.pipeline_github_jobs.PipelineGitHub", return_value=ctx.github),
    ):
        receipt = PipelineGitHubJobRunner(ctx.org, dry_run=ctx.dry_run).run(request.job)
    assert isinstance(receipt, CurrentPlanScopeRead)
    assert receipt.request == request.job.request
    return receipt


def _complete_publication_scope(item: WorkItem, ctx: StageContext, plan: str) -> None:
    """Accept the correlated worker receipt before freezing publication paths."""
    request = _queue_scope_read(item, ctx)
    receipt = _read_scope_job(request, ctx, plan)
    ImplementationStage().on_job_done(item, JobResult(ok=True, value=receipt), ctx)
    assert _capture_codex_publication_scope(item, ctx) is None


@pytest.mark.parametrize("unusable_path", ["../outside.py", "/absolute/file.py"])
def test_unusable_plan_path_keeps_the_usable_publication_scope(
    make_ctx: Callable[..., Any], make_work_item: Callable[..., Any], unusable_path: str
) -> None:
    """An unusable declaration cannot discard the usable path in the same manifest."""
    ctx = make_ctx(
        config_overrides={
            "agent": "codex",
            "codex_isolation_adapter": "test-adapter",
            "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
            "codex_isolation_deployment_lock_sha256": "a" * 64,
        }
    )
    item = make_work_item()
    plan = f"## Files to Modify\n- `hephaestus/example.py`\n- `{unusable_path}`\n"
    _complete_publication_scope(item, ctx, plan)
    publication = _codex_publication_kwargs(item, ctx, "b" * 40)
    assert isinstance(publication, dict)
    assert publication["allowed_paths"] == ("hephaestus/example.py",)


def test_empty_publication_scope_is_valid_plan_metadata(
    make_ctx: Callable[..., Any], make_work_item: Callable[..., Any]
) -> None:
    """An approved plan without path entries does not block Codex publication."""
    ctx = make_ctx(
        config_overrides={
            "agent": "codex",
            "codex_isolation_adapter": "test-adapter",
            "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
            "codex_isolation_deployment_lock_sha256": "a" * 64,
        }
    )
    item = make_work_item()
    _complete_publication_scope(item, ctx, "No file section is necessary for this plan.\n")

    publication = _codex_publication_kwargs(item, ctx, "b" * 40)

    assert publication == {"allowed_paths": (), "scope_history_base_sha": "b" * 40}


def test_publication_scope_preserves_hidden_and_extensionless_paths(
    make_ctx: Callable[..., Any], make_work_item: Callable[..., Any]
) -> None:
    """Keep complete repository paths from the approved plan."""
    ctx = make_ctx(
        config_overrides={
            "agent": "codex",
            "codex_isolation_adapter": "test-adapter",
            "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
            "codex_isolation_deployment_lock_sha256": "a" * 64,
        }
    )
    item = make_work_item()
    plan = "## Files to Modify\n- `.github/workflows/ci.yml`\n- `justfile`\n"
    _complete_publication_scope(item, ctx, plan)
    scope = _codex_publication_kwargs(item, ctx, "b" * 40)
    assert isinstance(scope, dict)
    assert scope["allowed_paths"] == (".github/workflows/ci.yml", "justfile")


@pytest.mark.parametrize("global_agent", ["claude", ""])
def test_codex_implementation_role_retains_isolation_and_publication_scope(
    make_ctx: Callable[..., Any], make_work_item: Callable[..., Any], global_agent: str
) -> None:
    """The writer tool controls isolation independently of the global tool."""
    isolation = {
        "codex_isolation_adapter": "test-adapter",
        "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
        "codex_isolation_deployment_lock_sha256": "a" * 64,
    }
    ctx = make_ctx(
        config_overrides={
            "agent": global_agent,
            "implementer_spec": AgentSpec(agent="codex"),
            **isolation,
        }
    )
    item = make_work_item()
    plan = "## Files to Modify\n- `src/writer.py`\n"
    assert _codex_isolation_job_kwargs(ctx, "implementer") == isolation
    _complete_publication_scope(item, ctx, plan)
    assert _codex_publication_kwargs(item, ctx, "b" * 40) == {
        "allowed_paths": ("src/writer.py",),
        "scope_history_base_sha": "b" * 40,
    }


@pytest.mark.parametrize(
    ("slot", "spec_field"),
    [("merge-wait", "merge_wait_spec"), ("drive-green", "drive_green_spec")],
)
def test_codex_repair_slot_retains_isolation_with_claude_implementer(
    make_ctx: Callable[..., Any], slot: str, spec_field: str
) -> None:
    """Codex repair jobs use their own slot instead of the implementer provider."""
    isolation = {
        "codex_isolation_adapter": "test-adapter",
        "codex_isolation_deployment_lock": Path("/deployment/lock.json"),
        "codex_isolation_deployment_lock_sha256": "a" * 64,
    }
    ctx = make_ctx(
        config_overrides={
            "agent": "claude",
            "implementer_spec": AgentSpec(agent="claude"),
            spec_field: AgentSpec(agent="codex"),
            **isolation,
        }
    )

    assert _codex_isolation_job_kwargs(ctx, slot) == isolation


def test_claude_implementation_role_does_not_require_global_codex_isolation(
    make_ctx: Callable[..., Any], make_work_item: Callable[..., Any]
) -> None:
    """A global Codex tool does not impose its writer contract on Claude."""
    ctx = make_ctx(
        config_overrides={"agent": "codex", "implementer_spec": AgentSpec(agent="claude")}
    )
    item = make_work_item()
    assert _codex_isolation_job_kwargs(ctx, "implementer") == {
        "codex_isolation_adapter": None,
        "codex_isolation_deployment_lock": None,
        "codex_isolation_deployment_lock_sha256": None,
    }
    with patch.object(ctx.github, "discover_plan") as discover_plan:
        assert _capture_codex_publication_scope(item, ctx) is None
    discover_plan.assert_not_called()
    assert _codex_publication_kwargs(item, ctx, None) == {}
