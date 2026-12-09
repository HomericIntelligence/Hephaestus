"""Check the transport-neutral review-panel values and builders."""

from __future__ import annotations

from argparse import Namespace
from dataclasses import FrozenInstanceError

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.panels import (
    PANEL_MAX_REVIEWERS,
    PANEL_MIN_REVIEWERS,
    PanelConfigError,
    PanelMember,
    ReviewPanel,
    build_panels,
    default_panel,
    panel_aggregate_session_key,
    panel_session_key,
    parse_panel_member,
    resolve_panel,
    validate_panel_session_key,
)
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig


def test_parse_panel_member_accepts_supported_forms() -> None:
    """The member grammar stores agent, model, and thinking."""
    assert parse_panel_member("claude", stage="plan-review") == PanelMember("claude")
    assert parse_panel_member("claude:sol", stage="plan-review") == PanelMember("claude", "sol")
    assert parse_panel_member("claude:sol:high", stage="pr-review") == PanelMember(
        "claude", "sol", "high"
    )
    assert parse_panel_member("codex:grok:low", stage="pr-review") == PanelMember(
        "codex", "grok", "low"
    )


def test_parse_panel_member_rejects_non_string_values() -> None:
    """A non-string value is a type error, not a config error."""
    with pytest.raises(TypeError):
        parse_panel_member(42, stage="plan-review")


def test_parse_panel_member_rejects_control_characters() -> None:
    """Control characters in a member value are a value error."""
    with pytest.raises(ValueError):
        parse_panel_member("claude\n", stage="plan-review")


@pytest.mark.parametrize(
    "value",
    ["", "   ", "claude:", "claude:sol:", "ghost", "claude:sol:thinking:extra", ":sol:high"],
)
def test_parse_panel_member_rejects_invalid_values(value: str) -> None:
    """Blank, empty-segment, unknown-agent, and oversized values are rejected."""
    with pytest.raises(PanelConfigError):
        parse_panel_member(value, stage="plan-review")


def test_parse_panel_member_rejects_an_unknown_stage() -> None:
    """The member is bound to an exact supported stage."""
    with pytest.raises(PanelConfigError):
        parse_panel_member("claude", stage="implementation")


def test_review_panel_rejects_fewer_than_minimum_reviewers() -> None:
    """The milestone minimum is two independent reviewers."""
    reviewers = (PanelMember("claude"),)
    with pytest.raises(PanelConfigError):
        ReviewPanel(stage="plan-review", reviewers=reviewers, aggregator=PanelMember("claude"))


def test_review_panel_accepts_the_two_to_four_reviewer_range() -> None:
    """Two and four reviewers are both valid."""
    reviewer = PanelMember("claude")
    for count in (PANEL_MIN_REVIEWERS, PANEL_MAX_REVIEWERS):
        panel = ReviewPanel(
            stage="pr-review",
            reviewers=tuple(reviewer for _ in range(count)),
            aggregator=PanelMember("claude"),
        )
        assert len(panel.reviewers) == count


def test_review_panel_rejects_more_than_the_maximum_reviewers() -> None:
    """An oversized panel is rejected."""
    reviewer = PanelMember("claude")
    with pytest.raises(PanelConfigError):
        ReviewPanel(
            stage="plan-review",
            reviewers=tuple(reviewer for _ in range(PANEL_MAX_REVIEWERS + 1)),
            aggregator=PanelMember("claude"),
        )


def test_review_panel_rejects_a_non_reviewer_aggregate_member() -> None:
    """The aggregator must be a PanelMember, not an arbitrary object."""
    with pytest.raises(PanelConfigError):
        ReviewPanel(
            stage="plan-review",
            reviewers=(PanelMember("claude"), PanelMember("codex")),
            aggregator="claude",  # type: ignore[arg-type]
        )


def test_review_panel_rejects_an_invalid_stage() -> None:
    """The stage must be one of plan-review or pr-review."""
    with pytest.raises(PanelConfigError):
        ReviewPanel(
            stage="plan_review",
            reviewers=(PanelMember("claude"), PanelMember("codex")),
            aggregator=PanelMember("claude"),
        )


def test_review_panel_rejects_boolean_and_non_positive_bounds() -> None:
    """Bounds, when present, must be positive integers."""
    with pytest.raises(PanelConfigError):
        _review_panel(max_output_bytes=0)
    with pytest.raises(PanelConfigError):
        _review_panel(max_output_bytes=True)
    with pytest.raises(PanelConfigError):
        _review_panel(deadline_timeout_s=-3)
    with pytest.raises(PanelConfigError):
        _review_panel(deadline_timeout_s="30")  # type: ignore[arg-type]


def test_review_panel_is_frozen() -> None:
    """A panel cannot be mutated after construction."""
    panel = _review_panel()
    with pytest.raises(FrozenInstanceError):
        panel.stage = "pr-review"  # type: ignore[misc]


def _review_panel(
    *,
    max_output_bytes: int | None = None,
    deadline_timeout_s: int | None = None,
) -> ReviewPanel:
    return ReviewPanel(
        stage="plan-review",
        reviewers=(PanelMember("claude"), PanelMember("claude")),
        aggregator=PanelMember("claude"),
        max_output_bytes=max_output_bytes,
        deadline_timeout_s=deadline_timeout_s,
    )


def test_panel_session_key_round_trips_through_validation() -> None:
    """A built participant key round-trips through validation identically."""
    key = panel_session_key("plan-review", "cycle-9", "12")
    assert key == "plan-review:cycle-9:participant:12"
    assert validate_panel_session_key(key) == ("plan-review", "cycle-9", "participant", "12")


def test_aggregate_session_key_round_trips_through_validation() -> None:
    """A built aggregate key round-trips through validation identically."""
    key = panel_aggregate_session_key("pr-review", "cycle-abc", "7")
    assert key == "pr-review:cycle-abc:round:7:aggregate"
    assert validate_panel_session_key(key) == ("pr-review", "cycle-abc", "aggregate", "7")


@pytest.mark.parametrize(
    "key",
    [
        "plan-review",
        "plan-review:cycle:participant",
        "plan-review:invalid cycle:participant:1",
        "plan-review:cycle:participant:1234",
        "plan-review:cycle:participant:one",
        "plan-review:cycle:boguskind:1",
        "plan-review:cycle:round:1:not-aggregate",
        "implementation:cycle:participant:1",
        "plan-review:cycle:participant:1:extra",
        "plan-review:cycle:round:1:aggregate:extra",
    ],
)
def test_validate_panel_session_key_rejects_non_exact_forms(key: str) -> None:
    """Every malformed or non-exact key form is rejected."""
    with pytest.raises(PanelConfigError):
        validate_panel_session_key(key)


def test_panel_session_key_rejects_an_unknown_stage() -> None:
    """The participant key is bound to a supported stage."""
    with pytest.raises(PanelConfigError):
        panel_session_key("merge-wait", "cycle-1", "1")


def test_default_panel_uses_the_same_member_twice_and_for_the_aggregator() -> None:
    """The default panel is two identical reviewers plus a fresh aggregator."""
    panel = default_panel("pr-review", agent="claude", model="sol", thinking="high")
    assert len(panel.reviewers) == PANEL_MIN_REVIEWERS
    assert panel.reviewers[0] == panel.reviewers[1]
    assert panel.aggregator == panel.reviewers[0]
    assert panel.stage == "pr-review"
    assert panel.max_output_bytes is None
    assert panel.deadline_timeout_s is None


def test_default_panel_rejects_an_empty_agent() -> None:
    """An empty agent cannot produce a panel."""
    with pytest.raises(PanelConfigError):
        default_panel("plan-review", agent="")
    with pytest.raises(PanelConfigError):
        default_panel("plan-review", agent="   ")


def test_default_panel_rejects_an_unknown_agent() -> None:
    """A value the runtime cannot name is not a default member."""
    with pytest.raises(PanelConfigError):
        default_panel("plan-review", agent="ghost")


def test_default_panel_rejects_non_string_agent() -> None:
    """A non-string agent is a type error."""
    with pytest.raises(TypeError):
        default_panel("plan-review", agent=7)  # type: ignore[arg-type]


def _config_with(**kwargs: object) -> PipelineConfig:
    return PipelineConfig(
        org="acme",
        repos=["widget"],
        **kwargs,  # type: ignore[arg-type]
    )


def test_pipeline_config_defaults_panels_to_none() -> None:
    """Panels default to unset so old construction keeps working."""
    config = _config_with()
    assert config.plan_review_panel is None
    assert config.pr_review_panel is None


def test_pipeline_config_carries_explicit_panels() -> None:
    """A configured panel reaches the config fields."""
    plan_panel = default_panel("plan-review", agent="claude")
    pr_panel = default_panel("pr-review", agent="codex")
    config = _config_with(plan_review_panel=plan_panel, pr_review_panel=pr_panel)
    assert config.plan_review_panel is plan_panel
    assert config.pr_review_panel is pr_panel


def test_resolve_panel_returns_the_explicit_panel() -> None:
    """An explicit panel wins over the derived default."""
    explicit = default_panel("plan-review", agent="opencode")
    config = _config_with(
        plan_reviewer_spec=AgentSpec("claude"),
        plan_review_panel=explicit,
    )
    assert resolve_panel(config, "plan-review") is explicit


def test_resolve_panel_derives_default_from_the_resolved_stage_spec() -> None:
    """A unset panel derives the default from the stage reviewer selection."""
    config = _config_with(
        plan_reviewer_spec=AgentSpec("codex", "gpt-6-astra", "max"),
        implementation_reviewer_spec=AgentSpec("claude", "sol", "high"),
    )
    plan_panel = resolve_panel(config, "plan-review")
    assert plan_panel.stage == "plan-review"
    assert plan_panel.reviewers[0].agent == "codex"
    assert plan_panel.aggregator.agent == "codex"


def test_resolve_panel_uses_the_pr_reviewer_spec_for_pr_review() -> None:
    """The PR-review panel derives from the implementation reviewer selection."""
    config = _config_with(implementation_reviewer_spec=AgentSpec("opencode", "mimo", "max"))
    panel = resolve_panel(config, "pr-review")
    assert panel.reviewers[0].agent == "opencode"
    assert panel.aggregator.model == "mimo"


def test_resolve_panel_rejects_an_unset_spec() -> None:
    """An unset stage spec cannot produce a default panel."""
    config = _config_with(plan_reviewer_spec=AgentSpec())
    with pytest.raises(PanelConfigError):
        resolve_panel(config, "plan-review")


def _args_with_specs(
    plan_review_panel: list[str] | None = None,
    pr_review_panel: list[str] | None = None,
    plan_review_aggregator: str | None = None,
    pr_review_aggregator: str | None = None,
    agent_spec: AgentSpec | None = None,
) -> Namespace:
    return Namespace(
        agent_spec=agent_spec if agent_spec is not None else AgentSpec("claude"),
        plan_review_panel=plan_review_panel or [],
        pr_review_panel=pr_review_panel or [],
        plan_review_aggregator=plan_review_aggregator,
        pr_review_aggregator=pr_review_aggregator,
    )


def test_build_panels_derives_defaults_from_the_resolved_selections() -> None:
    """With no explicit flags, both panels derive from the resolved specs."""
    args = _args_with_specs()
    plan_panel, pr_panel = build_panels(
        args,
        {
            "plan-reviewer": AgentSpec("codex", "gpt-6-astra", "max"),
            "implementation-reviewer": AgentSpec("claude", "sol"),
        },
    )
    assert plan_panel.stage == "plan-review"
    assert plan_panel.reviewers[0].agent == "codex"
    assert plan_panel.aggregator.agent == "codex"
    assert pr_panel.stage == "pr-review"
    assert pr_panel.reviewers[0].model == "sol"
    assert pr_panel.aggregator.agent == "claude"


def test_build_panels_builds_an_explicit_panel_and_aggregator() -> None:
    """Explicit flags override the default reviewer selection."""
    args = _args_with_specs(
        plan_review_panel=["claude:sol", "codex:grok:low"],
        plan_review_aggregator="opencode",
    )
    plan_panel, _pr_panel = build_panels(
        args,
        {"plan-reviewer": AgentSpec("codex"), "implementation-reviewer": AgentSpec("claude")},
    )
    assert [member.agent for member in plan_panel.reviewers] == ["claude", "codex"]
    assert plan_panel.reviewers[1].thinking == "low"
    assert plan_panel.aggregator.agent == "opencode"


def test_build_panels_rejects_unset_specs_without_explicit_flags() -> None:
    """A stage with no selection cannot produce a panel."""
    args = Namespace(
        agent_spec=AgentSpec(),
        plan_review_panel=[],
        pr_review_panel=[],
        plan_review_aggregator=None,
        pr_review_aggregator=None,
    )
    with pytest.raises(PanelConfigError):
        build_panels(args, {"plan-reviewer": AgentSpec(), "implementation-reviewer": AgentSpec()})


def test_build_panels_treats_an_empty_explicit_reviewer_list_as_absent() -> None:
    """Empty append lists do not select zero reviewers."""
    args = _args_with_specs(plan_review_panel=[])
    plan_panel, _pr_panel = build_panels(
        args,
        {"plan-reviewer": AgentSpec("codex"), "implementation-reviewer": AgentSpec("claude")},
    )
    assert plan_panel.reviewers[0].agent == "codex"


def test_build_panels_rejects_an_explicit_reviewer_with_a_bad_agent() -> None:
    """An explicit bad-agent reviewer exits through the same validation path."""
    args = _args_with_specs(plan_review_panel=["ghost", "codex"])
    with pytest.raises(PanelConfigError):
        build_panels(
            args,
            {"plan-reviewer": AgentSpec("claude"), "implementation-reviewer": AgentSpec("claude")},
        )


def test_build_panels_derives_the_pr_panel_when_only_one_stage_is_active() -> None:
    """An inactive stage falls back to the global selection, so planning CLI works."""
    args = _args_with_specs()
    plan_panel, pr_panel = build_panels(args, {"plan-reviewer": AgentSpec("codex")})
    assert plan_panel.reviewers[0].agent == "codex"
    assert pr_panel.reviewers[0].agent == "claude"


def test_panel_member_never_holds_an_execution_verdict_or_merge_authority() -> None:
    """A panel is inert data; it carries no merge or verdict authority."""
    panel = default_panel("plan-review", agent="claude")
    for field_name in ("sha", "head", "merge", "verdict", "grade", "verdict_token"):
        assert not hasattr(panel, field_name)
