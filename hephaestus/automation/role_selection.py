"""Resolve the unified per-role agent selection for the queue pipeline."""

from __future__ import annotations

from argparse import Namespace
from collections.abc import Callable, Sequence

from hephaestus.agents.selection import AgentSpec, parse_agent_spec

# Stage-slot flag name -> the loop-category flag it inherits from.
_CATEGORY_FLAG = {
    "planner": "plan_agent",
    "plan-reviewer": "plan_agent",
    "implementer": "impl_agent",
    "implementation-reviewer": "impl_agent",
    "merge-wait": "cicd_agent",
    "drive-green": "cicd_agent",
}

_EMPTY = AgentSpec()


def _flag_dest(slot: str) -> str:
    """Return the argparse dest for one stage slot (``plan-reviewer`` → ``plan_reviewer``)."""
    return slot.replace("-", "_")


def resolve_role_agents(
    args: Namespace,
    roles: Sequence[str],
    *,
    resolver: Callable[..., str],
) -> tuple[AgentSpec, dict[str, AgentSpec]]:
    """Validate each selected role with only the models that it will use.

    Each active slot resolves by precedence — the stage-specific flag, then
    the slot's loop-category flag, then the global ``--agent``, then an
    auto-detected backend. Every winning spec is sent to the resolver once
    (cached by spec) so a shared selection across slots is validated once.

    Args:
        args: Parsed command arguments carrying the unified agent-selection
            flags (``--agent``, the stage-specific flags, and the loop-category
            flags).
        roles: Slot names (``planner``, ``plan-reviewer``, …).
        resolver: Provider resolution callable. Receives the explicit ``agent``
            name (or ``None`` for auto-detect) together with
            ``model_references`` — ``None`` when the winner carries no model
            selection.

    Returns:
        ``(global_spec, resolved)`` — the resolved global selection and, per
        slot, the resolved selection carrying the auto-detected or validated
        provider name, literal model, and thinking level.

    Raises:
        ValueError: When a flag carries an unknown agent.

    """
    global_raw = _parse_flag(getattr(args, "agent", None), "--agent")
    cache: dict[AgentSpec, str] = {}

    def _resolve(spec: AgentSpec) -> AgentSpec:
        if spec.is_unset:
            if _EMPTY not in cache:
                cache[_EMPTY] = resolver(
                    None,
                    disable_pi_automation=getattr(args, "disable_pi_automation", False),
                    auth_status_timeout=getattr(args, "auth_status_timeout", 10),
                    pi_isolation_adapter=getattr(args, "pi_isolation_adapter", None),
                    pi_dir=getattr(args, "pi_dir", None),
                )
            return AgentSpec(agent=cache[_EMPTY])
        if spec not in cache:
            references = (spec.model_reference(),) if (spec.model or spec.thinking) else None
            cache[spec] = resolver(
                spec.agent,
                disable_pi_automation=getattr(args, "disable_pi_automation", False),
                auth_status_timeout=getattr(args, "auth_status_timeout", 10),
                pi_isolation_adapter=getattr(args, "pi_isolation_adapter", None),
                pi_dir=getattr(args, "pi_dir", None),
                model_references=references,
            )
        return AgentSpec(agent=cache[spec], model=spec.model, thinking=spec.thinking)

    def _parse_slot(slot: str) -> AgentSpec:
        return _parse_flag(getattr(args, _flag_dest(slot), None), f"--{slot}")

    def _parse_category(slot: str) -> AgentSpec:
        dest = _CATEGORY_FLAG.get(slot)
        if dest is None:
            return _EMPTY
        return _parse_flag(getattr(args, dest, None), f"--{dest.replace('_', '-')}")

    resolved: dict[str, AgentSpec] = {}
    for role in roles:
        picked = _pick(
            stage_spec=_parse_slot(role),
            category_spec=_parse_category(role),
            global_spec=global_raw,
        )
        resolved[role] = _resolve(picked)
    if not global_raw.is_unset:
        global_resolved = _resolve(global_raw)
    else:
        # No explicit global selection: inherit the auto-detected provider
        # only when some slot needed it (AGENTS.md default-role contract).
        detected = cache.get(_EMPTY)
        global_resolved = AgentSpec(agent=detected) if detected else _EMPTY
    return global_resolved, resolved


def _pick(
    *,
    stage_spec: AgentSpec,
    category_spec: AgentSpec,
    global_spec: AgentSpec,
) -> AgentSpec:
    for spec in (stage_spec, category_spec, global_spec):
        if not spec.is_unset:
            return spec
    return _EMPTY


def _parse_flag(value: str | None, flag: str) -> AgentSpec:
    try:
        return parse_agent_spec(value)
    except ValueError as exc:
        raise ValueError(f"{flag}: {exc}") from exc
