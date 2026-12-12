"""Versioned, transport-neutral review-panel configuration values.

The panel values defined here are data only. They describe the reviewers and
the aggregator for one review stage; they do not execute a review, publish a
result, or record a verdict. The queue-owned pipeline is the reference
composition that consumes the values; external compositions use the same
canonical contracts without importing coordinator internals.

Panels carry the canonical merged :class:`ReviewPanelPolicy` type so a panel
built here drives the merged review-panel controller and its session keys.
Bounds are global to the milestone: a panel has 2 to 4 reviewers. The module
does not introduce per-role or per-stage min/max bounds.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from hephaestus.agents.selection import AgentSpec, parse_agent_spec
from hephaestus.automation.review_contracts import (
    REVIEW_PANEL_MAX_REVIEWERS,
    REVIEW_PANEL_MIN_REVIEWERS,
    ReviewerSlot,
    ReviewPanelPolicy,
)

if TYPE_CHECKING:
    from argparse import Namespace

__all__ = [
    "PANEL_MAX_REVIEWERS",
    "PANEL_MIN_REVIEWERS",
    "PANEL_STAGES",
    "PANEL_STAGE_PLAN_REVIEW",
    "PANEL_STAGE_PR_REVIEW",
    "PanelConfigError",
    "ReviewPanelPolicy",
    "build_panels",
    "default_panel",
    "parse_panel_member",
]

PANEL_STAGE_PLAN_REVIEW = "plan-review"
PANEL_STAGE_PR_REVIEW = "pr-review"
PANEL_STAGES: tuple[str, ...] = (PANEL_STAGE_PLAN_REVIEW, PANEL_STAGE_PR_REVIEW)

PANEL_MIN_REVIEWERS = REVIEW_PANEL_MIN_REVIEWERS
PANEL_MAX_REVIEWERS = REVIEW_PANEL_MAX_REVIEWERS

_STAGE_FLAGS = (
    (PANEL_STAGE_PLAN_REVIEW, "plan_review_panel", "plan_review_aggregator", "plan-reviewer"),
    (PANEL_STAGE_PR_REVIEW, "pr_review_panel", "pr_review_aggregator", "implementation-reviewer"),
)


class PanelConfigError(ValueError):
    """One review-panel value violates its bounded contract."""


def _validate_stage(stage: object) -> str:
    if not isinstance(stage, str) or stage not in PANEL_STAGES:
        raise PanelConfigError(f"stage must be one of {PANEL_STAGES!r}; got {stage!r}")
    return stage


def _reject_control_chars(value: str, label: str) -> None:
    for char in value:
        if ord(char) < 32 or ord(char) == 127:
            raise ValueError(f"{label} carries control characters")


def parse_panel_member(value: object, *, stage: str) -> AgentSpec:
    """Parse one ``<agent>[:<model>[:<thinking>]]`` member string.

    Args:
        value: The raw member flag value. Must be a string.
        stage: The review stage the member will be selected for.

    Returns:
        A frozen :class:`AgentSpec` parsed with the shared agent-selection
        grammar, so ``codex::high`` (provider default model plus explicit
        thinking) is accepted.

    Raises:
        TypeError: When ``value`` is not a string.
        ValueError: When ``value`` carries control characters.
        PanelConfigError: When ``value`` names an unknown agent or is empty.

    """
    if not isinstance(value, str):
        raise TypeError("panel member value must be a string")
    _validate_stage(stage)
    _reject_control_chars(value, "panel member value")
    try:
        spec = parse_agent_spec(value)
    except ValueError as exc:
        raise PanelConfigError(str(exc)) from exc
    if spec.is_unset:
        raise PanelConfigError("panel member value must name an agent")
    return spec


def default_panel(spec: AgentSpec) -> ReviewPanelPolicy:
    """Build the default two-reviewer + aggregator panel from one spec.

    Args:
        spec: The resolved reviewer selection. Must not be unset.

    Returns:
        A frozen :class:`ReviewPanelPolicy` with two identical reviewer
        slots and the same selection as aggregator.

    Raises:
        PanelConfigError: When ``spec`` is not a resolvable AgentSpec.

    """
    if not isinstance(spec, AgentSpec) or spec.is_unset:
        raise PanelConfigError("the resolved stage selection is unset")
    reviewers = tuple(
        ReviewerSlot(slot_key=f"slot-{index}", selection=spec)
        for index in range(PANEL_MIN_REVIEWERS)
    )
    return ReviewPanelPolicy(reviewers=reviewers, aggregator=spec)


def _stage_spec(
    resolved: dict[str, AgentSpec],
    global_spec: AgentSpec | None,
    slot: str,
) -> AgentSpec | None:
    spec = resolved.get(slot)
    if isinstance(spec, AgentSpec) and not spec.is_unset:
        return spec
    if global_spec is not None and not global_spec.is_unset:
        return global_spec
    return None


def _parse_member(args: Namespace, raw: str, stage: str, resolver: object | None) -> AgentSpec:
    spec = parse_panel_member(raw, stage=stage)
    if resolver is None:
        return spec
    try:
        resolver(  # type: ignore[operator]
            spec.agent,
            disable_pi_automation=getattr(args, "disable_pi_automation", False),
            auth_status_timeout=getattr(args, "auth_status_timeout", 10),
            pi_isolation_adapter=getattr(args, "pi_isolation_adapter", None),
            pi_dir=getattr(args, "pi_dir", None),
            model_references=(spec.model_reference(),) if (spec.model or spec.thinking) else None,
        )
    except Exception as exc:
        raise PanelConfigError(f"panel member {raw!r} is rejected: {exc}") from exc
    return spec


def _stage_panel(
    args: Namespace,
    resolved: dict[str, AgentSpec],
    global_spec: AgentSpec | None,
    *,
    stage: str,
    panel_flag: str,
    aggregator_flag: str,
    slot: str,
    active: set[str],
    resolver: object | None,
    strict: bool,
) -> ReviewPanelPolicy | None:
    explicit_reviewers = tuple(getattr(args, panel_flag, None) or ())
    explicit_aggregator = getattr(args, aggregator_flag, None)
    # Strictness is stage-local: a stage with explicit flags is strict even
    # when the direct builder requests a tolerant inert default, while a
    # derived unconfigured stage stays inert. Inactive-stage flags fail below.
    stage_strict = strict or bool(explicit_reviewers or explicit_aggregator is not None)
    if stage not in active:
        if explicit_reviewers or explicit_aggregator is not None:
            raise PanelConfigError(f"panel flags were supplied for inactive stage {stage!r}")
        return None
    spec = _stage_spec(resolved, global_spec, slot)
    if explicit_reviewers:
        members = tuple(_parse_member(args, raw, stage, resolver) for raw in explicit_reviewers)
    elif spec is not None:
        members = (spec, spec)
    elif not stage_strict:
        return None
    else:
        raise PanelConfigError(
            f"no panel is configured for {stage!r} and the stage selection is unset"
        )
    if len(members) < PANEL_MIN_REVIEWERS or len(members) > PANEL_MAX_REVIEWERS:
        raise PanelConfigError(
            f"the {stage!r} panel must have between {PANEL_MIN_REVIEWERS} and "
            f"{PANEL_MAX_REVIEWERS} reviewers; got {len(members)}"
        )
    if explicit_aggregator is not None:
        aggregator = _parse_member(args, explicit_aggregator, stage, resolver)
    elif spec is not None:
        aggregator = spec
    elif not stage_strict:
        return None
    else:
        raise PanelConfigError(
            f"no panel is configured for {stage!r} and the stage selection is unset"
        )
    reviewers = tuple(
        ReviewerSlot(slot_key=f"slot-{index}", selection=member)
        for index, member in enumerate(members)
    )
    return ReviewPanelPolicy(reviewers=reviewers, aggregator=aggregator)


def build_panels(
    args: Namespace,
    role_agents: dict[str, AgentSpec] | None,
    *,
    active_stages: tuple[str, ...] | set[str] | None = None,
    resolver: object = None,
    strict: bool = True,
) -> tuple[ReviewPanelPolicy | None, ReviewPanelPolicy | None]:
    """Build the configured panel for each active stage.

    Args:
        args: Parsed command arguments carrying the panel flags and the
            resolved ``agent_spec``.
        role_agents: The resolved per-slot selections from
            :func:`hephaestus.automation.role_selection.resolve_role_agents`,
            or ``None`` when it could not be called.
        active_stages: The stages this invocation is allowed to configure.
            Inactive stages are left unset unless explicit flags were supplied,
            in which case the flags are rejected. ``None`` means both stages
            are active.
        resolver: Optional resolver callable. When provided, explicit member
            specs are validated through it, so provider model validation and
            Pi admission run for every explicit member.
        strict: When true (the console default), raise when a stage has no
            resolvable selection and no explicit panel flags. When false,
            return ``None`` for the unconfigured stage instead. A stage with
            explicit flags is always strict.

    Returns:
        ``(plan_review_panel, pr_review_panel)``. Each entry is ``None`` when
        its stage is inactive or its selection is unset. Panels are inert
        data and never execute review work or decide verdicts.

    Raises:
        PanelConfigError: When a stage is active but has no resolvable
            selection and no explicit panel flags, or when panel flags are
            supplied for an inactive stage.

    """
    active = set(active_stages) if active_stages is not None else set(PANEL_STAGES)
    resolved = role_agents if isinstance(role_agents, dict) else {}
    global_spec = getattr(args, "agent_spec", None)
    if not isinstance(global_spec, AgentSpec):
        global_spec = None
    panels = {}
    for stage, panel_flag, aggregator_flag, slot in _STAGE_FLAGS:
        panels[stage] = _stage_panel(
            args,
            resolved,
            global_spec,
            stage=stage,
            panel_flag=panel_flag,
            aggregator_flag=aggregator_flag,
            slot=slot,
            active=active,
            resolver=resolver,
            strict=strict,
        )
    return panels[PANEL_STAGE_PLAN_REVIEW], panels[PANEL_STAGE_PR_REVIEW]
