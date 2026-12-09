"""Check fully-specified agent selection for pipeline stage slots."""

from pathlib import Path
from types import SimpleNamespace
from typing import cast

from hephaestus.automation.pipeline.stage_base import StageContext, agent_provider, stage_model


def test_explicit_stage_selection_replaces_the_global_selection() -> None:
    """A stage-specific selection replaces the global one outright."""
    from hephaestus.agents.selection import AgentSpec

    context = cast(
        StageContext,
        SimpleNamespace(
            config=SimpleNamespace(
                agent="codex",
                global_spec=AgentSpec(agent="codex", model="gpt-6-astra", thinking="max"),
                planner_spec=AgentSpec(),
                plan_reviewer_spec=AgentSpec(agent="claude"),
                implementer_spec=AgentSpec(),
            )
        ),
    )
    assert agent_provider(context, "plan-reviewer") == "claude"
    assert agent_provider(context, "planner") == "codex"
    assert stage_model(context, "plan-reviewer", lambda: "legacy") == ""
    assert stage_model(context, "planner", lambda: "legacy") == "gpt-6-astra:max"


def test_role_admission_receives_only_that_roles_model() -> None:
    """Tool admission does not receive a different role's model."""
    from argparse import Namespace
    from unittest.mock import Mock

    from hephaestus.automation.role_selection import resolve_role_agents

    args = Namespace(
        agent="codex:Global:max",
        planner="codex:Plan",
        plan_reviewer="claude:Review",
        plan_agent=None,
        impl_agent=None,
        cicd_agent=None,
    )
    resolver = Mock(side_effect=lambda agent, **kwargs: agent)
    global_spec, roles = resolve_role_agents(args, ("planner", "plan-reviewer"), resolver=resolver)
    assert global_spec.agent == "codex"
    assert global_spec.model == "Global"
    assert roles["planner"].agent == "codex"
    assert roles["planner"].model == "Plan"
    assert roles["plan-reviewer"].agent == "claude"
    assert roles["plan-reviewer"].model == "Review"
    assert resolver.call_args_list[0].kwargs["model_references"] == ("Plan",)
    assert resolver.call_args_list[1].kwargs["model_references"] == ("Review",)


def test_session_selection_rejects_changed_tool_and_model(tmp_path: Path) -> None:
    """An opaque session cannot cross a tool or model boundary."""
    from dataclasses import replace

    from hephaestus.automation.pipeline.coordinator_sessions import (
        session_selection_error,
        store_agent_session_result,
    )
    from hephaestus.automation.pipeline.jobs import AgentJob, JobResult
    from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem

    item = WorkItem(repo="test", kind=ItemKind.ISSUE, issue=1)
    job = AgentJob(
        repo="test",
        issue=1,
        agent="codex",
        model="gpt-6-astra:max",
        prompt_builder=lambda: "",
        cwd=tmp_path,
        timeout_s=1,
        session_agent="reviewer",
    )
    assert store_agent_session_result(item, job, JobResult(ok=True, session_id="opaque")) is None
    assert session_selection_error(item, replace(job, agent="opencode")) is None
    job = replace(job, resume_session_id="opaque")
    assert session_selection_error(item, job) is None
    assert session_selection_error(item, replace(job, agent="claude")) is not None
    assert session_selection_error(item, replace(job, model="gpt-6-astra:low")) is not None


def test_legacy_session_requires_selection_identity(tmp_path: Path) -> None:
    """An old opaque ID must not select a different tool by accident."""
    from hephaestus.automation.pipeline.coordinator_sessions import session_selection_error
    from hephaestus.automation.pipeline.jobs import AgentJob
    from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem

    item = WorkItem(repo="test", kind=ItemKind.ISSUE, issue=1)
    job = AgentJob(
        repo="test",
        issue=1,
        agent="opencode",
        model="New",
        prompt_builder=lambda: "",
        cwd=tmp_path,
        timeout_s=1,
        session_agent="reviewer",
        resume_session_id="old-codex-session",
    )
    assert session_selection_error(item, job) == "session selection is missing; start a new session"


def test_all_role_overrides_do_not_detect_an_unused_global_tool() -> None:
    """Explicit role selections do not require another installed tool."""
    from argparse import Namespace
    from unittest.mock import Mock

    from hephaestus.agents.selection import AgentSpec
    from hephaestus.automation.role_selection import resolve_role_agents

    args = Namespace(
        agent=None,
        planner="codex",
        plan_reviewer="opencode",
        implementer="pi",
        plan_agent=None,
        impl_agent=None,
        cicd_agent=None,
    )
    resolver = Mock(side_effect=lambda agent, **kwargs: agent)
    global_spec, roles = resolve_role_agents(
        args, ("planner", "implementer", "plan-reviewer"), resolver=resolver
    )
    assert global_spec == AgentSpec()
    assert roles == {
        "planner": AgentSpec(agent="codex"),
        "implementer": AgentSpec(agent="pi"),
        "plan-reviewer": AgentSpec(agent="opencode"),
    }
    assert all(call.args[0] is not None for call in resolver.call_args_list)
