"""Versioned, transport-neutral review-panel configuration values.

The panel values defined here are data only. They describe the reviewers,
the aggregator, the review stage, and the optional resource bounds for one
review panel; they do not execute a review, publish a result, or record a
verdict. The queue-owned pipeline is the reference composition that consumes
the values; external compositions use the same contracts without importing
coordinator internals.

Bounds are global to the milestone: a panel has 2 to 4 reviewers. The module
does not introduce per-role or per-stage min/max bounds.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hephaestus.agents.runtime import AGENT_CHOICES
from hephaestus.agents.selection import AgentSpec

if TYPE_CHECKING:
    from argparse import Namespace

__all__ = [
    "PANEL_CYCLE_MAX_CHARS",
    "PANEL_MAX_REVIEWERS",
    "PANEL_MIN_REVIEWERS",
    "PANEL_ROUND_MAX_CHARS",
    "PANEL_STAGES",
    "PanelConfigError",
    "PanelMember",
    "ReviewPanel",
    "build_panels",
    "default_panel",
    "panel_aggregate_session_key",
    "panel_session_key",
    "parse_panel_member",
    "resolve_panel",
    "validate_panel_session_key",
]

PANEL_STAGE_PLAN_REVIEW = "plan-review"
PANEL_STAGE_PR_REVIEW = "pr-review"
PANEL_STAGES: tuple[str, ...] = (PANEL_STAGE_PLAN_REVIEW, PANEL_STAGE_PR_REVIEW)

PANEL_MIN_REVIEWERS = 2
PANEL_MAX_REVIEWERS = 4
PANEL_CYCLE_MAX_CHARS = 64
PANEL_ROUND_MAX_CHARS = 3

_STAGE_FLAGS = (
    (PANEL_STAGE_PLAN_REVIEW, "plan_review_panel", "plan_review_aggregator", "plan-reviewer"),
    (PANEL_STAGE_PR_REVIEW, "pr_review_panel", "pr_review_aggregator", "implementation-reviewer"),
)

_CYCLE_RE = re.compile(r"[A-Za-z0-9._-]+")
_SLOT_RE = re.compile(r"[0-9]{1,3}")
_AGENT_CHOICES = frozenset(AGENT_CHOICES)


class PanelConfigError(ValueError):
    """One review-panel value violates its bounded contract."""


def _validate_stage(stage: object) -> str:
    if not isinstance(stage, str) or stage not in PANEL_STAGES:
        raise PanelConfigError(f"stage must be one of {PANEL_STAGES!r}; got {stage!r}")
    return stage


@dataclass(frozen=True, slots=True)
class PanelMember:
    """One resolved member of a review panel.

    The member grammar matches the per-role ``<agent>[:<model>[:<thinking>]]``
    selection format. Empty strings mean the corresponding option is unset.
    """

    agent: str = ""
    model: str = ""
    thinking: str = ""

    def __post_init__(self) -> None:
        """Validate the member field shapes."""
        fields = (("agent", self.agent), ("model", self.model), ("thinking", self.thinking))
        for name, value in fields:
            if not isinstance(value, str):
                raise TypeError(f"panel member {name} must be a string")
            _reject_control_chars(value, f"panel member {name}")
        if self.agent and self.agent not in _AGENT_CHOICES:
            raise PanelConfigError(f"unknown agent {self.agent!r}")


def parse_panel_member(value: object, *, stage: str) -> PanelMember:
    """Parse one ``<agent>[:<model>[:<thinking>]]`` member string.

    Args:
        value: The raw member flag value. Must be a string.
        stage: The review stage the member will be selected for.

    Returns:
        A frozen :class:`PanelMember`.

    Raises:
        TypeError: When ``value`` is not a string.
        ValueError: When ``value`` carries control characters.
        PanelConfigError: When ``value`` is blank, has more than three
            segments, names an unknown agent, or carries an empty model or
            thinking segment.

    """
    if not isinstance(value, str):
        raise TypeError("panel member value must be a string")
    _validate_stage(stage)
    _reject_control_chars(value, "panel member value")
    text = value.strip()
    if not text:
        raise PanelConfigError("panel member value must not be empty")
    segments = text.split(":")
    if len(segments) > 3:
        raise PanelConfigError("panel member value has more than three segments")
    agent = segments[0].strip()
    if not agent:
        raise PanelConfigError("panel member value must name an agent")
    if agent not in _AGENT_CHOICES:
        choices = ", ".join(sorted(_AGENT_CHOICES))
        raise PanelConfigError(f"unknown agent {agent!r} (choose one of: {choices})")
    model = segments[1].strip() if len(segments) > 1 else ""
    thinking = segments[2].strip() if len(segments) > 2 else ""
    if len(segments) > 1 and not model:
        raise PanelConfigError("panel member model segment must not be empty")
    if len(segments) > 2 and not thinking:
        raise PanelConfigError("panel member thinking segment must not be empty")
    return PanelMember(agent=agent, model=model, thinking=thinking)


def _reject_control_chars(value: str, label: str) -> None:
    for char in value:
        if ord(char) < 32 or ord(char) == 127:
            raise ValueError(f"{label} carries control characters")


def _validate_cycle(cycle: object, *, field_name: str) -> str:
    if not isinstance(cycle, str) or not cycle or len(cycle) > PANEL_CYCLE_MAX_CHARS:
        raise PanelConfigError(
            f"{field_name} must be a cycle of 1-{PANEL_CYCLE_MAX_CHARS} characters"
        )
    if not _CYCLE_RE.fullmatch(cycle):
        raise PanelConfigError(f"{field_name} contains an invalid character")
    return cycle


def _validate_slot_or_round(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not _SLOT_RE.fullmatch(value):
        raise PanelConfigError(f"{field_name} must be a 1-3 digit slot or round")
    return value


@dataclass(frozen=True, slots=True)
class ReviewPanel:
    """A bounded set of reviewers and one aggregator for one review stage.

    The panel is inert data. It is not a policy decision, a session identity,
    or a merge proof. Session keys are minted separately so an external
    composition can validate the same grammar without this value.
    """

    stage: str
    reviewers: tuple[PanelMember, ...]
    aggregator: PanelMember
    max_output_bytes: int | None = None
    deadline_timeout_s: int | None = None

    def __post_init__(self) -> None:
        """Validate the reviewer tuple, aggregator, and bounds."""
        _validate_stage(self.stage)
        if type(self.reviewers) is not tuple:
            raise PanelConfigError("reviewers must be a tuple")
        if not PANEL_MIN_REVIEWERS <= len(self.reviewers) <= PANEL_MAX_REVIEWERS:
            raise PanelConfigError(
                "reviewers must be "
                f"{PANEL_MIN_REVIEWERS}-{PANEL_MAX_REVIEWERS}; got {len(self.reviewers)}"
            )
        for idx, member in enumerate(self.reviewers):
            if not isinstance(member, PanelMember):
                raise PanelConfigError(f"reviewer {idx} must be a PanelMember")
        if not isinstance(self.aggregator, PanelMember):
            raise PanelConfigError("aggregator must be a PanelMember")
        for name, value in (
            ("max_output_bytes", self.max_output_bytes),
            ("deadline_timeout_s", self.deadline_timeout_s),
        ):
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise PanelConfigError(f"{name} must be a positive integer")


def panel_session_key(stage: str, cycle: str, slot: str) -> str:
    """Build the exact participant session key for one reviewer slot.

    Args:
        stage: ``plan-review`` or ``pr-review``.
        cycle: The bounded cycle identifier.
        slot: The 1-3 digit slot identifier.

    Returns:
        The exact key ``{stage}:{cycle}:participant:{slot}``.

    Raises:
        PanelConfigError: When stage, cycle, or slot are invalid.

    """
    _validate_stage(stage)
    _validate_cycle(cycle, field_name="cycle")
    _validate_slot_or_round(slot, field_name="slot")
    return f"{stage}:{cycle}:participant:{slot}"


def panel_aggregate_session_key(stage: str, cycle: str, round_index: str) -> str:
    """Build the exact aggregate session key for one reviewer round.

    Args:
        stage: ``plan-review`` or ``pr-review``.
        cycle: The bounded cycle identifier.
        round_index: The 1-3 digit round identifier.

    Returns:
        The exact key ``{stage}:{cycle}:round:{round}:aggregate``.

    Raises:
        PanelConfigError: When stage, cycle, or round_index are invalid.

    """
    _validate_stage(stage)
    _validate_cycle(cycle, field_name="cycle")
    _validate_slot_or_round(round_index, field_name="round_index")
    return f"{stage}:{cycle}:round:{round_index}:aggregate"


def validate_panel_session_key(value: object) -> tuple[str, str, str, str]:
    """Validate one exact panel session key.

    Args:
        value: The candidate session key.

    Returns:
        ``(stage, cycle, kind, slot_or_round)`` — ``kind`` is ``participant``
        or ``aggregate``. ``slot_or_round`` is the slot digits for a
        participant key and the round digits for an aggregate key.

    Raises:
        PanelConfigError: When the key is not exactly one of the two
            supported forms.

    """
    if not isinstance(value, str):
        raise PanelConfigError("session key must be a string")
    parts = value.split(":")
    if parts[0] not in PANEL_STAGES:
        raise PanelConfigError(f"unknown panel stage {parts[0]!r}")
    if len(parts) == 4:
        stage, cycle, kind, slot = parts
        if kind != "participant":
            raise PanelConfigError("unknown session key kind")
        _validate_cycle(cycle, field_name="cycle")
        _validate_slot_or_round(slot, field_name="slot")
        return stage, cycle, "participant", slot
    if len(parts) == 5:
        stage, cycle, kind, round_index, suffix = parts
        if kind != "round" or suffix != "aggregate":
            raise PanelConfigError("unknown session key kind or suffix")
        _validate_cycle(cycle, field_name="cycle")
        _validate_slot_or_round(round_index, field_name="round_index")
        return stage, cycle, "aggregate", round_index
    raise PanelConfigError("session key does not match an exact form")


def default_panel(
    stage: str,
    *,
    agent: str,
    model: str = "",
    thinking: str = "",
) -> ReviewPanel:
    """Build the default two-reviewer + aggregator panel from a spec.

    Args:
        stage: ``plan-review`` or ``pr-review``.
        agent: The provider name. Must be a nonempty known agent.
        model: Literal model name (may be empty).
        thinking: Provider thinking/effort level (may be empty).

    Returns:
        A frozen :class:`ReviewPanel` with two identical reviewer members and
        a fresh aggregator member.

    Raises:
        ValueError: When ``agent`` carries control characters.
        PanelConfigError: When the stage or agent is invalid, or the agent is empty.

    """
    _validate_stage(stage)
    if not isinstance(agent, str):
        raise TypeError("agent must be a string")
    _reject_control_chars(agent, "agent")
    name = agent.strip()
    if not name:
        raise PanelConfigError("agent must be a nonempty known agent")
    if name not in _AGENT_CHOICES:
        raise PanelConfigError(f"unknown agent {name!r}")
    return ReviewPanel(
        stage=stage,
        reviewers=(
            PanelMember(agent=name, model=model, thinking=thinking),
            PanelMember(agent=name, model=model, thinking=thinking),
        ),
        aggregator=PanelMember(agent=name, model=model, thinking=thinking),
    )


def resolve_panel(
    config: object,
    stage: str,
) -> ReviewPanel:
    """Return the panel configured for ``stage`` or its derived default.

    Args:
        config: The pipeline configuration carrying the two optional review
            panels and the resolved stage specs.
        stage: ``plan-review`` or ``pr-review``.

    Returns:
        The configured panel, or a default two-slot panel derived from the
        resolved stage reviewer selection.

    Raises:
        PanelConfigError: When the configured panel or derived selection is
            invalid, or the stage spec is unset.

    """
    _validate_stage(stage)
    explicit = getattr(config, _stage_panel_field(stage), None)
    if explicit is not None:
        if not isinstance(explicit, ReviewPanel):
            raise PanelConfigError("configured review panel is not a ReviewPanel")
        return explicit
    spec_field = _stage_spec_field(stage)
    spec = getattr(config, spec_field, None)
    if not isinstance(spec, AgentSpec) or spec.is_unset:
        raise PanelConfigError(f"no panel is configured for {stage!r} and its stage spec is unset")
    return default_panel(
        stage,
        agent=spec.agent,
        model=spec.model,
        thinking=spec.thinking,
    )


def _stage_panel_field(stage: str) -> str:
    return "plan_review_panel" if stage == PANEL_STAGE_PLAN_REVIEW else "pr_review_panel"


def _stage_spec_field(stage: str) -> str:
    if stage == PANEL_STAGE_PLAN_REVIEW:
        return "plan_reviewer_spec"
    return "implementation_reviewer_spec"


def build_panels(
    args: Namespace,
    role_agents: dict[str, AgentSpec] | None,
) -> tuple[ReviewPanel, ReviewPanel]:
    """Build both stage panels from CLI flags and resolved selections.

    Args:
        args: Parsed command arguments carrying the panel flags.
        role_agents: The resolved per-slot selections from
            :func:`hephaestus.automation.role_selection.resolve_role_agents`,
            or ``None`` when it could not be called.

    Returns:
        ``(plan_review_panel, pr_review_panel)``. Panels are inert data and
        never execute review work or decide verdicts.

    Raises:
        PanelConfigError: When a stage has no resolvable selection and no
            explicit panel flags. A missing stage slot falls back to the
            global selection carried on ``args``.

    """
    resolved = role_agents if isinstance(role_agents, dict) else {}
    global_spec = getattr(args, "agent_spec", None)
    if not isinstance(global_spec, AgentSpec):
        global_spec = None

    def _stage_spec(slot: str) -> AgentSpec | None:
        spec = resolved.get(slot)
        if isinstance(spec, AgentSpec) and not spec.is_unset:
            return spec
        if global_spec is not None and not global_spec.is_unset:
            return global_spec
        return None

    panels: list[ReviewPanel] = []
    for stage, panel_flag, aggregator_flag, slot in _STAGE_FLAGS:
        explicit_reviewers = tuple(getattr(args, panel_flag, None) or ())
        explicit_aggregator = getattr(args, aggregator_flag, None)
        spec = _stage_spec(slot)
        if explicit_reviewers:
            reviewers = tuple(parse_panel_member(raw, stage=stage) for raw in explicit_reviewers)
        elif spec is not None:
            reviewers = _default_reviewers(spec)
        else:
            raise PanelConfigError(
                f"no panel is configured for {stage!r} and the stage selection is unset"
            )
        if explicit_aggregator is not None:
            aggregator = parse_panel_member(explicit_aggregator, stage=stage)
        elif spec is not None:
            aggregator = _member_of(spec)
        else:
            raise PanelConfigError(
                f"no panel is configured for {stage!r} and the stage selection is unset"
            )
        panels.append(ReviewPanel(stage=stage, reviewers=reviewers, aggregator=aggregator))
    return panels[0], panels[1]


def _default_reviewers(spec: AgentSpec) -> tuple[PanelMember, ...]:
    member = _member_of(spec)
    return (
        member,
        PanelMember(agent=member.agent, model=member.model, thinking=member.thinking),
    )


def _member_of(spec: AgentSpec) -> PanelMember:
    if not isinstance(spec, AgentSpec) or spec.is_unset:
        raise PanelConfigError("the resolved stage selection is unset")
    return PanelMember(agent=spec.agent, model=spec.model, thinking=spec.thinking)
