"""Check the canonical review-panel values and builders."""

from __future__ import annotations

from argparse import Namespace
from typing import Any

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.panels import (
    PANEL_MAX_REVIEWERS,
    PANEL_MIN_REVIEWERS,
    PanelConfigError,
    build_panels,
    default_panel,
    parse_panel_member,
)
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.review_contracts import (
    ReviewerSlot,
    ReviewPanelPolicy,
    ReviewSourceSnapshot,
)
from hephaestus.automation.review_panel import ReviewPanel, ReviewPanelError


def test_parse_panel_member_accepts_supported_forms() -> None:
    """The shared member grammar stores agent, model, and thinking."""
    assert parse_panel_member("claude", stage="plan-review") == AgentSpec(agent="claude")
    assert parse_panel_member("claude:sol", stage="plan-review") == AgentSpec(
        agent="claude", model="sol"
    )
    assert parse_panel_member("claude:sol:high", stage="pr-review") == AgentSpec(
        agent="claude", model="sol", thinking="high"
    )
    assert parse_panel_member("codex:grok:low", stage="pr-review") == AgentSpec(
        agent="codex", model="grok", thinking="low"
    )


def test_parse_panel_member_accepts_thinking_only_specs() -> None:
    """Thinking-only specs parse through the shared grammar."""
    spec = parse_panel_member("codex::high", stage="pr-review")
    assert spec == AgentSpec(agent="codex", model="", thinking="high")
    assert spec.model_reference() == ":high"


def test_parse_panel_member_rejects_non_string_values() -> None:
    """Non-string values are rejected."""
    with pytest.raises(TypeError):
        parse_panel_member(None, stage="plan-review")


def test_parse_panel_member_rejects_control_characters() -> None:
    """Control characters are rejected."""
    with pytest.raises(ValueError, match="control characters"):
        parse_panel_member("claude\n", stage="plan-review")


def test_parse_panel_member_rejects_empty_values() -> None:
    """Empty values are rejected."""
    for value in ("", "   "):
        with pytest.raises(PanelConfigError):
            parse_panel_member(value, stage="plan-review")


def test_parse_panel_member_rejects_unknown_agent() -> None:
    """Unknown agents are rejected."""
    for value in ("ghost", "ghost:sol:high"):
        with pytest.raises(PanelConfigError, match="unknown agent"):
            parse_panel_member(value, stage="plan-review")


def test_parse_panel_member_rejects_unknown_stage() -> None:
    """Unknown stages are rejected."""
    with pytest.raises(PanelConfigError, match="stage"):
        parse_panel_member("claude", stage="plan_review")


def test_default_panel_builds_two_reviewers_and_aggregator_from_one_spec() -> None:
    """Default panel mirrors the resolved spec."""
    spec = AgentSpec(agent="codex", model="sol", thinking="med")
    policy = default_panel(spec)
    assert isinstance(policy, ReviewPanelPolicy)
    assert len(policy.reviewers) == PANEL_MIN_REVIEWERS
    assert len(policy.reviewers) == 2
    for slot in policy.reviewers:
        assert isinstance(slot, ReviewerSlot)
        assert isinstance(slot.selection, AgentSpec)
        assert slot.selection == spec
    assert policy.reviewers[0].slot_key != policy.reviewers[1].slot_key
    assert policy.aggregator == spec


def test_default_panel_rejects_unset_spec() -> None:
    """An unset spec is rejected."""
    with pytest.raises(PanelConfigError, match="unset"):
        default_panel(AgentSpec())
    with pytest.raises(PanelConfigError, match="unset"):
        default_panel("claude")  # type: ignore[arg-type]


def test_build_panels_derives_both_panels_from_resolved_selections() -> None:
    """Derived panels map to the stage specs."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=None,
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    plan, pr = build_panels(
        args,
        {
            "plan-reviewer": AgentSpec(agent="codex"),
            "implementation-reviewer": AgentSpec(agent="claude"),
        },
    )
    assert isinstance(plan, ReviewPanelPolicy)
    assert isinstance(pr, ReviewPanelPolicy)
    assert plan.aggregator.agent == "codex"
    assert pr.aggregator.agent == "claude"
    assert plan.reviewers[0].selection == AgentSpec(agent="codex")
    assert pr.reviewers[0].selection == AgentSpec(agent="claude")


def test_build_panels_leaves_inactive_stages_unset() -> None:
    """A stage-scoped invocation builds only the active stage's panel."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=None,
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    plan, pr = build_panels(
        args,
        {"implementation-reviewer": AgentSpec(agent="claude")},
        active_stages={"pr-review"},
    )
    assert pr is not None
    assert pr.aggregator.agent == "claude"
    assert plan is None


def test_build_panels_rejects_explicit_flags_for_inactive_stage() -> None:
    """Explicit flags for an inactive stage are rejected."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=["claude"],
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    with pytest.raises(PanelConfigError, match="inactive stage"):
        build_panels(
            args,
            {"implementation-reviewer": AgentSpec(agent="claude")},
            active_stages={"pr-review"},
        )


def test_build_panels_raises_for_active_stage_without_selection() -> None:
    """An active stage with no selection is rejected."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=None,
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    with pytest.raises(PanelConfigError, match="plan-review"):
        build_panels(args, {"implementation-reviewer": AgentSpec(agent="claude")})


def test_build_panels_explicit_flags_use_the_shared_parser_and_resolver() -> None:
    """Explicit members use the shared parser and resolver."""
    seen: list[Any] = []

    def fake_resolver(agent: str, **kwargs: Any) -> str:
        seen.append((agent, kwargs.get("model_references")))
        return agent

    args = Namespace(
        agent_spec=None,
        plan_review_panel=["codex::high", "claude"],
        plan_review_aggregator="claude",
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    plan, pr = build_panels(
        args,
        {},
        active_stages={"plan-review"},
        resolver=fake_resolver,
    )
    assert pr is None
    assert plan is not None
    assert plan.reviewers[0].selection == AgentSpec(agent="codex", thinking="high")
    assert plan.reviewers[1].selection == AgentSpec(agent="claude")
    assert plan.aggregator == AgentSpec(agent="claude")
    assert seen[0][1] == (":high",)
    assert seen[1][1] is None
    assert seen[2][1] is None


def test_build_panels_explicit_flags_reject_unknown_agents() -> None:
    """Unknown explicit agents are rejected."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=["ghost", "claude"],
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    with pytest.raises(PanelConfigError, match="unknown agent"):
        build_panels(args, {}, active_stages={"plan-review"})


def test_build_panels_explicit_flags_reject_too_few_reviewers() -> None:
    """Too few explicit reviewers are rejected."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=["claude"],
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    with pytest.raises(PanelConfigError, match="reviewers"):
        build_panels(args, {}, active_stages={"plan-review"})


def test_build_panels_falls_back_to_the_global_selection() -> None:
    """The global selection is used when a slot is unset."""
    args = Namespace(
        agent_spec=AgentSpec(agent="claude"),
        plan_review_panel=None,
        plan_review_aggregator=None,
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    plan, pr = build_panels(args, {})
    assert plan is not None
    assert pr is not None
    assert plan.aggregator.agent == "claude"
    assert pr.aggregator.agent == "claude"


def test_build_panels_explicit_aggregator_wins_over_the_spec() -> None:
    """An explicit aggregator wins over the stage spec."""
    args = Namespace(
        agent_spec=None,
        plan_review_panel=None,
        plan_review_aggregator="opencode:mimo",
        pr_review_panel=None,
        pr_review_aggregator=None,
    )
    plan, _ = build_panels(
        args,
        {"plan-reviewer": AgentSpec(agent="claude")},
        active_stages={"plan-review"},
    )
    assert plan is not None
    assert plan.aggregator == AgentSpec(agent="opencode", model="mimo")
    assert plan.reviewers[0].selection == AgentSpec(agent="claude")


def test_build_panels_inert_data_carries_no_verdict_or_merge_authority() -> None:
    """Panels carry no verdict or merge authority."""
    policy = default_panel(AgentSpec(agent="claude"))
    for field_name in ("sha", "head", "merge", "verdict", "grade", "verdict_token"):
        assert not hasattr(policy, field_name)


def _config_with(**kwargs: Any) -> PipelineConfig:
    return PipelineConfig(org="acme", repos=["widget"], **kwargs)


def test_pipeline_config_defaults_panels_to_none() -> None:
    """Panels default to unset."""
    config = _config_with()
    assert config.plan_review_panel is None
    assert config.pr_review_panel is None


def test_pipeline_config_carries_explicit_panels() -> None:
    """Panels are retained on the config."""
    policy = default_panel(AgentSpec(agent="codex"))
    config = _config_with(plan_review_panel=policy)
    assert config.plan_review_panel is policy
    assert config.pr_review_panel is None


def test_controller_policy_from_pipeline_config_drives_the_controller() -> None:
    """The configured panel drives the merged review-panel controller."""
    policy = default_panel(AgentSpec(agent="codex"))
    config = _config_with(plan_review_panel=policy)
    assert isinstance(config.plan_review_panel, ReviewPanelPolicy)

    review = ReviewPanel.start(
        round_id="round-1",
        policy=policy,
        source=ReviewSourceSnapshot(
            source_kind="plan",
            snapshot_id="plan-7",
            content_digest="a" * 64,
            plan_revision=7,
        ),
        context="ctx",
        now_epoch_seconds=1000,
    )
    expected_reviewer_key = review.reviewer_session_key(policy.reviewers[0].slot_key)
    expected_aggregator_key = review.aggregator_session_key()
    assert expected_reviewer_key == (
        f"review-panel:round-1.{review.session_epoch}:reviewer:{policy.reviewers[0].slot_key}"
    )
    assert expected_aggregator_key == f"review-panel:round-1.{review.session_epoch}:aggregator"

    job = review.next_job(now_epoch_seconds=1000)
    assert job is not None
    assert job.session_key == expected_reviewer_key


def test_controller_policy_roster_uses_unique_slot_keys_and_agent_spec_selections() -> None:
    """The roster uses unique slot keys and AgentSpec selections."""
    policy = default_panel(AgentSpec(agent="codex", model="sol", thinking="med"))
    slot_keys = [slot.slot_key for slot in policy.reviewers]
    assert len(slot_keys) == len(set(slot_keys))
    assert 2 <= len(policy.reviewers) <= PANEL_MAX_REVIEWERS
    for slot in policy.reviewers:
        assert isinstance(slot.selection, AgentSpec)
        assert slot.selection.agent == "codex"
    assert isinstance(policy.aggregator, AgentSpec)
    assert policy.aggregator.agent == "codex"


def test_fresh_panel_rounds_get_distinct_session_epochs() -> None:
    """A cleared journal starts a new provider conversation per panel round."""
    policy = default_panel(AgentSpec(agent="codex"))
    source = ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-7",
        content_digest="a" * 64,
        plan_revision=7,
    )
    slot_key = policy.reviewers[0].slot_key
    first = ReviewPanel.start(
        round_id="round-2",
        policy=policy,
        source=source,
        context="ctx",
        now_epoch_seconds=1000,
    )
    second = ReviewPanel.start(
        round_id="round-2",
        policy=policy,
        source=source,
        context="ctx",
        now_epoch_seconds=1000,
    )

    assert first.session_epoch
    assert second.session_epoch
    assert first.session_epoch != second.session_epoch
    assert first.reviewer_session_key(slot_key) != second.reviewer_session_key(slot_key)

    restored = ReviewPanel.from_dict(first.to_dict())

    assert restored.session_epoch == first.session_epoch
    assert restored.reviewer_session_key(slot_key) == first.reviewer_session_key(slot_key)


def test_panel_start_rejects_an_empty_session_epoch() -> None:
    """An explicit blank epoch is an error, not a silent fresh identity."""
    policy = default_panel(AgentSpec(agent="codex"))
    source = ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-7",
        content_digest="a" * 64,
        plan_revision=7,
    )

    with pytest.raises(ReviewPanelError, match="session epoch"):
        ReviewPanel.start(
            round_id="round-3",
            policy=policy,
            source=source,
            context="ctx",
            now_epoch_seconds=1000,
            session_epoch="   ",
        )


@pytest.mark.parametrize("invalid", ["epoch:1", "epoch/1", "epoch 1"])
def test_panel_start_rejects_a_malformed_session_epoch(invalid: str) -> None:
    """An epoch character outside [A-Za-z0-9._-] cannot build a valid key."""
    policy = default_panel(AgentSpec(agent="codex"))
    source = ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-7",
        content_digest="a" * 64,
        plan_revision=7,
    )

    with pytest.raises(ReviewPanelError, match="session epoch"):
        ReviewPanel.start(
            round_id="round-3",
            policy=policy,
            source=source,
            context="ctx",
            now_epoch_seconds=1000,
            session_epoch=invalid,
        )
