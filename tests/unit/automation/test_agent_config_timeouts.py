"""Tests for automation agent timeout configuration."""

from __future__ import annotations

import logging
from collections.abc import Callable

import pytest

from hephaestus.automation import agent_config

TWO_HOURS_S = 7200
DEFAULT_THROUGHPUT_TIMEOUT_S = 1800
DEFAULT_GIT_MESSAGE_TIMEOUT_S = 1200
DEFAULT_REVIEW_TIMEOUT_S = 3600


def _clear_planner_timeout_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEPH_AGENT_PLAN_TIMEOUT", raising=False)
    monkeypatch.delenv("HEPH_PLANNER_CLAUDE_TIMEOUT", raising=False)


def test_planner_timeout_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Planner timeout uses the documented default when unset."""
    _clear_planner_timeout_env(monkeypatch)

    assert agent_config.planner_claude_timeout() == DEFAULT_THROUGHPUT_TIMEOUT_S


def test_agent_default_timeout_is_generic(monkeypatch: pytest.MonkeyPatch) -> None:
    """The shared invoke fallback is generic (7200s), not the planner budget (#1415)."""
    monkeypatch.delenv("HEPH_AGENT_DEFAULT_TIMEOUT", raising=False)

    result = agent_config.agent_default_timeout()

    assert result == TWO_HOURS_S
    # Must NOT collapse onto any phase-specific budget.
    assert result != DEFAULT_THROUGHPUT_TIMEOUT_S


def test_agent_default_timeout_ignores_removed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removed process configuration cannot tune the shared invoke fallback."""
    monkeypatch.setenv("HEPH_AGENT_DEFAULT_TIMEOUT", "4321")

    assert agent_config.agent_default_timeout() == TWO_HOURS_S


@pytest.mark.parametrize(
    ("primary_env", "claude_env", "timeout_fn", "default"),
    [
        (
            "HEPH_AGENT_PLAN_TIMEOUT",
            "HEPH_PLANNER_CLAUDE_TIMEOUT",
            agent_config.planner_claude_timeout,
            DEFAULT_THROUGHPUT_TIMEOUT_S,
        ),
        (
            "HEPH_AGENT_REVIEW_TIMEOUT",
            "HEPH_PLAN_REVIEWER_CLAUDE_TIMEOUT",
            agent_config.plan_reviewer_claude_timeout,
            DEFAULT_REVIEW_TIMEOUT_S,
        ),
        (
            "HEPH_AGENT_IMPL_TIMEOUT",
            "HEPH_IMPLEMENTER_CLAUDE_TIMEOUT",
            agent_config.implementer_claude_timeout,
            TWO_HOURS_S,
        ),
        (
            "HEPH_ADVISE_AGENT_TIMEOUT",
            "HEPH_ADVISE_CLAUDE_TIMEOUT",
            agent_config.advise_claude_timeout,
            TWO_HOURS_S,
        ),
        (
            "HEPH_AGENT_REVIEW_TIMEOUT",
            "HEPH_PR_REVIEWER_CLAUDE_TIMEOUT",
            agent_config.pr_reviewer_claude_timeout,
            DEFAULT_REVIEW_TIMEOUT_S,
        ),
        (
            "HEPH_AGENT_LEARN_TIMEOUT",
            "HEPH_LEARN_CLAUDE_TIMEOUT",
            agent_config.learn_claude_timeout,
            DEFAULT_THROUGHPUT_TIMEOUT_S,
        ),
        (
            "HEPH_GIT_MESSAGE_AGENT_TIMEOUT",
            "HEPH_GIT_MESSAGE_CLAUDE_TIMEOUT",
            agent_config.git_message_agent_timeout,
            DEFAULT_GIT_MESSAGE_TIMEOUT_S,
        ),
    ],
)
def test_legacy_claude_timeout_envs_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
    primary_env: str,
    claude_env: str,
    timeout_fn: Callable[[], int],
    default: int,
) -> None:
    """Legacy Claude-named timeout env vars are no longer supported."""
    monkeypatch.delenv(primary_env, raising=False)
    monkeypatch.setenv(claude_env, "444")

    assert timeout_fn() == default


@pytest.mark.parametrize(
    ("primary_env", "timeout_fn"),
    [
        ("HEPH_AGENT_PLAN_TIMEOUT", agent_config.planner_claude_timeout),
        ("HEPH_AGENT_REVIEW_TIMEOUT", agent_config.plan_reviewer_claude_timeout),
        ("HEPH_AGENT_IMPL_TIMEOUT", agent_config.implementer_claude_timeout),
        ("HEPH_AGENT_REVIEW_TIMEOUT", agent_config.pr_reviewer_claude_timeout),
        ("HEPH_AGENT_LEARN_TIMEOUT", agent_config.learn_claude_timeout),
    ],
)
def test_agent_timeout_envs_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
    primary_env: str,
    timeout_fn: Callable[[], int],
) -> None:
    """New generic agent timeout env vars are read on every function call."""
    monkeypatch.setenv(primary_env, "333")
    expected = (
        TWO_HOURS_S
        if primary_env == "HEPH_AGENT_IMPL_TIMEOUT"
        else DEFAULT_REVIEW_TIMEOUT_S
        if primary_env == "HEPH_AGENT_REVIEW_TIMEOUT"
        else DEFAULT_THROUGHPUT_TIMEOUT_S
    )
    assert timeout_fn() == expected

    monkeypatch.setenv(primary_env, "444")
    assert timeout_fn() == expected


@pytest.mark.parametrize(
    ("canonical_env", "deprecated_env", "timeout_fn", "default"),
    [
        (
            "HEPH_AGENT_PLAN_TIMEOUT",
            "HEPH_PLANNER_AGENT_TIMEOUT",
            agent_config.planner_claude_timeout,
            DEFAULT_THROUGHPUT_TIMEOUT_S,
        ),
        (
            "HEPH_AGENT_REVIEW_TIMEOUT",
            "HEPH_PLAN_REVIEWER_AGENT_TIMEOUT",
            agent_config.plan_reviewer_claude_timeout,
            DEFAULT_REVIEW_TIMEOUT_S,
        ),
        (
            "HEPH_AGENT_IMPL_TIMEOUT",
            "HEPH_IMPLEMENTER_AGENT_TIMEOUT",
            agent_config.implementer_claude_timeout,
            TWO_HOURS_S,
        ),
        (
            "HEPH_AGENT_REVIEW_TIMEOUT",
            "HEPH_PR_REVIEWER_AGENT_TIMEOUT",
            agent_config.pr_reviewer_claude_timeout,
            DEFAULT_REVIEW_TIMEOUT_S,
        ),
        (
            "HEPH_AGENT_LEARN_TIMEOUT",
            "HEPH_LEARN_AGENT_TIMEOUT",
            agent_config.learn_claude_timeout,
            DEFAULT_THROUGHPUT_TIMEOUT_S,
        ),
    ],
)
def test_deprecated_agent_timeout_aliases_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
    canonical_env: str,
    deprecated_env: str,
    timeout_fn: Callable[[], int],
    default: int,
) -> None:
    """Deprecated phase-specific timeout aliases do not affect configuration."""
    monkeypatch.delenv(canonical_env, raising=False)
    monkeypatch.setenv(deprecated_env, "555")

    assert timeout_fn() == default


def test_planner_timeout_invalid_agent_env_is_ignored(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Malformed timeout values warn and fall back to the default."""
    _clear_planner_timeout_env(monkeypatch)
    monkeypatch.setenv("HEPH_AGENT_PLAN_TIMEOUT", "slow")

    with caplog.at_level(logging.WARNING, logger="hephaestus.constants"):
        assert agent_config.planner_claude_timeout() == DEFAULT_THROUGHPUT_TIMEOUT_S

    assert not caplog.records


def test_advise_timeout_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Advise timeout uses the same 2h default as other agent calls."""
    monkeypatch.delenv("HEPH_ADVISE_AGENT_TIMEOUT", raising=False)

    assert agent_config.advise_claude_timeout() == TWO_HOURS_S


def test_advise_timeout_ignores_removed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Removed timeout environment variables cannot affect defaults."""
    monkeypatch.setenv("HEPH_ADVISE_AGENT_TIMEOUT", "600")

    assert agent_config.advise_claude_timeout() == TWO_HOURS_S


def test_git_message_timeout_ignores_removed_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The lightweight git-message agent uses its own short tunable timeout."""
    monkeypatch.setenv("HEPH_GIT_MESSAGE_AGENT_TIMEOUT", "90")

    assert agent_config.git_message_agent_timeout() == DEFAULT_GIT_MESSAGE_TIMEOUT_S


def test_reviewer_timeout_paths_share_one_canonical_default() -> None:
    """Constant, CLI, programmatic, and stage review paths share 3600s (#3185)."""
    from hephaestus import constants
    from hephaestus.automation import pipeline_cli
    from hephaestus.automation.pipeline.coordinator_types import PipelineConfig

    assert constants.AGENT_REVIEW_TIMEOUT == DEFAULT_REVIEW_TIMEOUT_S
    assert constants.agent_review_timeout() == DEFAULT_REVIEW_TIMEOUT_S
    assert agent_config.plan_reviewer_claude_timeout() == DEFAULT_REVIEW_TIMEOUT_S
    assert agent_config.pr_reviewer_claude_timeout() == DEFAULT_REVIEW_TIMEOUT_S
    assert PipelineConfig(org="o", repos=["r"]).reviewer_timeout == DEFAULT_REVIEW_TIMEOUT_S
    for profile in ("full", "review"):
        args = pipeline_cli.build_parser(profile=profile).parse_args([])
        assert args.reviewer_timeout == DEFAULT_REVIEW_TIMEOUT_S
