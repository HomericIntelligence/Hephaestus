"""Tests for fixed-interval agent-phase heartbeat observations."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import patch

import pytest

from hephaestus.agents.runtime import ProcessTracker
from hephaestus.agents.workspace import WorkspaceBinding
from hephaestus.automation.pipeline.coordinator import Coordinator
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.pipeline.jobs import AgentJob, JobResult
from hephaestus.utils.subprocess_registry import process_alive
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub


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

    with pytest.raises(RuntimeError, match="agent failed"):
        with registry.observe("issue:6", "implementation", "claude") as track:
            with track(123):
                msg = "agent failed"
                raise RuntimeError(msg)

    assert registry.due() == []


def test_sleeping_agent_job_emits_heartbeat_and_process_is_alive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real submitted job proves liveness while its child produces no output."""
    clock = [100.0]
    child_started = threading.Event()
    release_child = threading.Event()
    children: list[subprocess.Popen[bytes]] = []
    event_log_path = tmp_path / "pipeline-events.jsonl"

    def invoke_agent(
        _job: AgentJob,
        _cwd: Path,
        *,
        deadline_s: float,
        remaining_timeout: Callable[[], int],
        source_fence: object | None = None,
        process_tracker: ProcessTracker | None = None,
    ) -> JobResult:
        del deadline_s, remaining_timeout, source_fence
        assert process_tracker is not None
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        children.append(child)
        with process_tracker(child.pid):
            child_started.set()
            if not release_child.wait(timeout=10):
                raise TimeoutError("test did not release the sleeping child")
        return JobResult(ok=True, value="done")

    coordinator = Coordinator(
        PipelineConfig(
            org="org",
            repos=[],
            loops=1,
            projects_dir=tmp_path,
            rate_guard_enabled=False,
            event_log_path=event_log_path,
        ),
        github=FakeStageGitHub(),
        install_signals=False,
        monotonic=lambda: clock[0],
    )
    monkeypatch.setattr(coordinator.pool, "_invoke_agent", invoke_agent)
    job = AgentJob(
        repo="org/repo",
        issue=3871,
        agent="claude",
        model="claude-test",
        prompt_builder=lambda: "test prompt",
        cwd=tmp_path,
        timeout_s=60,
        workspace=WorkspaceBinding.external(tmp_path),
    )
    baseline = (
        [json.loads(line) for line in event_log_path.read_text(encoding="utf-8").splitlines()]
        if event_log_path.exists()
        else []
    )

    try:
        handle = coordinator.pool.submit(
            job,
            "finished",
            claim_key="org/repo#3871",
            claim_stage="implementation",
        )
        assert child_started.wait(timeout=5), "the provider child did not start"
        clock[0] += 60.0
        coordinator._observe_agent_heartbeats()

        records = [
            json.loads(line) for line in event_log_path.read_text(encoding="utf-8").splitlines()
        ]
        new_records = records[len(baseline) :]
        assert [record["event"] for record in new_records] == ["agent_heartbeat"]
        item_key, payload = new_records[0]["fields"]
        assert item_key == "org/repo#3871"
        assert payload["stage"] == "implementation"
        assert payload["provider"] == "claude"
        assert payload["elapsed_s"] == 60.0
        assert type(payload["pid"]) is int
        assert payload["pid"] == children[0].pid
        assert process_alive(payload["pid"]) is True
        assert children[0].poll() is None

        release_child.set()
        completed_handle, result = coordinator.completion_q.get(timeout=5)
        assert completed_handle == handle
        assert result.ok is True
        assert result.value == "done"
        assert coordinator._agent_heartbeats.due() == []
    finally:
        release_child.set()
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=10)
        coordinator.pool.shutdown(mark_interrupted=False)
        coordinator.auxiliary_pool.shutdown(mark_interrupted=False)
