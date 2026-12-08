"""Tests for fixed-interval agent-phase heartbeat observations."""

from __future__ import annotations

from contextlib import AbstractContextManager
from unittest.mock import patch


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def _registry(clock: _Clock):
    from hephaestus.automation.pipeline.agent_heartbeat import AgentHeartbeatRegistry

    return AgentHeartbeatRegistry(clock=clock)


def test_first_observation_and_fixed_interval_use_one_clock_sample() -> None:
    """Emit at observation start and at the exact fixed interval."""
    clock = _Clock()
    registry = _registry(clock)

    with registry.observe("issue:1", "implementation", "claude") as track:
        with track(123):
            due = registry.due()
            assert len(due) == 1
            assert due[0].item_key == "issue:1"
            assert due[0].stage == "implementation"
            assert due[0].provider == "claude"
            assert due[0].elapsed_s == 0.0
            assert due[0].pid == 123
            assert registry.due() == []

            clock.now = 159.999
            assert registry.due() == []
            clock.now = 160.0
            assert registry.due()[0].elapsed_s == 60.0
            assert registry.due() == []


def test_delayed_tick_emits_one_current_snapshot_without_catching_up() -> None:
    """Schedule from a delayed observation without a heartbeat burst."""
    clock = _Clock()
    registry = _registry(clock)

    with registry.observe("pr:2", "pr_review", "codex") as track:
        with track(456):
            assert registry.due()[0].pid == 456
            clock.now = 290.0

            due = registry.due()

            assert len(due) == 1
            assert due[0].elapsed_s == 190.0
            assert registry.due() == []
            clock.now = 349.999
            assert registry.due() == []
            clock.now = 350.0
            assert registry.due()[0].elapsed_s == 250.0


def test_null_pid_supports_external_and_pre_spawn_execution() -> None:
    """Report a null PID before a child exists or for external execution."""
    clock = _Clock()
    registry = _registry(clock)

    with registry.observe("issue:3", "planning", "opencode"):
        assert registry.due()[0].pid is None
        clock.now += 60.0
        assert registry.due()[0].pid is None


def test_tracker_composes_process_group_cleanup_and_clears_current_pid() -> None:
    """Retain process-group tracking and clear the PID after the attempt."""
    clock = _Clock()
    registry = _registry(clock)
    entered: list[int] = []
    exited: list[int] = []

    def track_group(pid: int) -> AbstractContextManager[None]:
        class _Track:
            def __enter__(self) -> None:
                entered.append(pid)

            def __exit__(self, *args: object) -> None:
                exited.append(pid)

        return _Track()

    with patch(
        "hephaestus.automation.pipeline.agent_heartbeat.track_process_group",
        side_effect=track_group,
    ):
        with registry.observe("issue:4", "implementation", "claude") as track:
            with track(123):
                assert registry.due()[0].pid == 123
            clock.now += 60.0
            assert registry.due()[0].pid is None

    assert entered == [123]
    assert exited == [123]


def test_stale_tracker_cannot_clear_a_replacement_attempt_pid() -> None:
    """Keep the replacement PID when an earlier attempt exits late."""
    clock = _Clock()
    registry = _registry(clock)

    with registry.observe("issue:5", "implementation", "claude") as track:
        first = track(100)
        second = track(200)
        with first:
            with second:
                first.__exit__(None, None, None)
                assert registry.due()[0].pid == 200
            clock.now += 60.0
            assert registry.due()[0].pid is None


def test_finally_removes_observation_after_tracker_error() -> None:
    """Remove the observation when the agent attempt raises an error."""
    clock = _Clock()
    registry = _registry(clock)

    try:
        with registry.observe("issue:6", "implementation", "claude") as track:
            with track(123):
                msg = "agent failed"
                raise RuntimeError(msg)
    except RuntimeError:
        pass
    else:
        raise AssertionError("the agent failure must propagate")

    assert registry.due() == []
