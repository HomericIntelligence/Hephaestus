"""Unified per-phase agent selection: ``<agent>[:<model>[:<thinking>]]``.

Every agent-selectable flag in the queue pipeline uses the same compact
format: an agent name, an optional literal model, and an optional provider
thinking/effort level. A flag with no segments past the agent means the
provider default; a model segment carries an optional effort segment that
reproduces the established ``MODEL[:EFFORT]`` contract for downstream
providers.

Examples:
    ``codex``                  # agent only — provider defaults
    ``codex:gpt-6-astra``      # agent + literal model
    ``codex:gpt-6-astra:high`` # agent + literal model + thinking level
    ``pi:qwen-3-codex:high``   # agent + model + thinking level

"""

from __future__ import annotations

from dataclasses import dataclass

from hephaestus.agents.runtime import AGENT_CHOICES

__all__ = ["AgentSpec", "parse_agent_spec"]


@dataclass(frozen=True)
class AgentSpec:
    """One resolved agent selection: provider, literal model, thinking level.

    ``agent`` is the normalized provider name (e.g. ``"claude"``). ``model`` is
    the literal model name, without any effort suffix. ``thinking`` is the
    provider thinking/effort level (free-form for codex/opencode, a
    :data:`hephaestus.agents.model_selection.PI_THINKING_LEVELS` member for
    Pi, ignored by Claude) and may be empty.
    """

    agent: str = ""
    model: str = ""
    thinking: str = ""

    @property
    def is_unset(self) -> bool:
        """Return True when the spec carries no selection at all."""
        return not self.agent and not self.model and not self.thinking

    def model_reference(self) -> str:
        """Return the ``MODEL[:EFFORT]`` reference passed to providers."""
        if self.model and self.thinking:
            return f"{self.model}:{self.thinking}"
        if self.thinking:
            return f":{self.thinking}"
        return self.model


def parse_agent_spec(value: str | None) -> AgentSpec:
    """Parse a ``<agent>[:<model>[:<thinking>]]`` flag value.

    Args:
        value: The raw flag value. ``None`` or blank means no selection
            (``AgentSpec()``).

    Returns:
        A frozen :class:`AgentSpec`.

    Raises:
        ValueError: When the agent segment is not a supported agent.

    """
    if value is None:
        return AgentSpec()
    text = value.strip()
    if not text:
        return AgentSpec()
    agent, _, rest = text.partition(":")
    agent = agent.strip()
    if agent not in AGENT_CHOICES:
        choices = ", ".join(AGENT_CHOICES)
        raise ValueError(f"unknown agent '{agent}' (choose one of: {choices})")
    if not rest:
        return AgentSpec(agent=agent)
    if ":" in rest:
        model, _, thinking = rest.rpartition(":")
    else:
        model, thinking = rest, ""
    model = model.strip()
    thinking = thinking.strip()
    # ``rpartition`` splits the final colon; an empty model segment (i.e.
    # ``agent::thinking``) is allowed — it means the provider default model
    # with an explicit thinking level.
    return AgentSpec(agent=agent, model=model, thinking=thinking)
