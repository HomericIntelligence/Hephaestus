"""Tests for the unified agent-selection format."""

import pytest

from hephaestus.agents.selection import AgentSpec, parse_agent_spec


def test_parse_agent_spec_agent_only() -> None:
    """Agent-only values carry the agent and no model or thinking."""
    assert parse_agent_spec("codex") == AgentSpec(agent="codex")


def test_parse_agent_spec_model_only() -> None:
    """An agent with a model but no thinking keeps the bare model."""
    assert parse_agent_spec("codex:gpt-6-astra") == AgentSpec(agent="codex", model="gpt-6-astra")


def test_parse_agent_spec_model_and_thinking() -> None:
    """An agent with a model and thinking parses the final segment as effort."""
    assert parse_agent_spec("codex:gpt-6-astra:high") == AgentSpec(
        agent="codex", model="gpt-6-astra", thinking="high"
    )


def test_parse_agent_spec_thinking_only_after_empty_model() -> None:
    """An empty model segment with a thinking level parses the thinking alone."""
    spec = parse_agent_spec("codex::high")
    assert spec == AgentSpec(agent="codex", thinking="high")


def test_parse_agent_spec_blank_and_none_are_unset() -> None:
    """Blank or missing values are the empty selection."""
    assert parse_agent_spec(None) == AgentSpec()
    assert parse_agent_spec("") == AgentSpec()
    assert parse_agent_spec("   ") == AgentSpec()


def test_parse_agent_spec_strips_agent_and_model_whitespace() -> None:
    """Whitespace around segments is trimmed."""
    spec = parse_agent_spec(" codex : gpt-6-astra : high ")
    assert spec == AgentSpec(agent="codex", model="gpt-6-astra", thinking="high")


def test_parse_agent_spec_rejects_unknown_agent() -> None:
    """Unknown agents are rejected."""
    with pytest.raises(ValueError, match="unknown agent"):
        parse_agent_spec("unknown-provider:model")


def test_parse_agent_spec_rejects_empty_agent_segment() -> None:
    """An empty agent segment is rejected."""
    with pytest.raises(ValueError, match="unknown agent"):
        parse_agent_spec(":gpt-6-astra")


def test_agent_spec_model_reference_composes_model_and_thinking() -> None:
    """model_reference() reproduces the MODEL[:EFFORT] shape."""
    assert AgentSpec(agent="codex", model="gpt-6-astra", thinking="high").model_reference() == (
        "gpt-6-astra:high"
    )
    assert AgentSpec(agent="codex", thinking="high").model_reference() == ":high"
    assert AgentSpec(agent="codex", model="gpt-6-astra").model_reference() == "gpt-6-astra"
    assert AgentSpec(agent="codex").model_reference() == ""


def test_agent_spec_is_unset() -> None:
    """Only a fully empty spec is unset."""
    assert AgentSpec().is_unset
    assert not AgentSpec(agent="codex").is_unset
    assert not AgentSpec(model="gpt").is_unset
    assert not AgentSpec(thinking="high").is_unset


def test_agent_spec_model_reference_defaults_are_empty() -> None:
    """The empty spec's reference is empty."""
    assert AgentSpec().model_reference() == ""
