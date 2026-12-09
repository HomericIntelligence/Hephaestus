"""Acceptance tests for bounded and idle-aware metrics snapshots (#3825)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from hephaestus.automation.pipeline.routing import StageName
from tests.unit.automation.pipeline.test_bounded_diagnostics import (
    _coordinator,
    _durable_snapshot_count,
    _FakeClock,
    _issue_item,
    _ring_snapshot_count,
)


def test_throttle_stops_changed_stall_snapshots_before_the_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changing stall counters cannot force a 1 Hz durable snapshot stream."""
    coordinator = _coordinator(tmp_path)
    clock = _FakeClock()
    monkeypatch.setattr(coordinator, "_monotonic", clock)

    for tick in range(10):
        coordinator._stalled_ticks = tick
        coordinator._emit_observability_tick()
        clock.advance(1.0)

    assert _durable_snapshot_count(coordinator) == 1
    assert _ring_snapshot_count(coordinator) == 1

    clock.advance(20.0)
    coordinator._stalled_ticks = 10
    coordinator._emit_observability_tick()

    assert _durable_snapshot_count(coordinator) == 2
    assert _ring_snapshot_count(coordinator) == 2


@pytest.mark.parametrize("change_burst", [False, True], ids=["control", "change-burst"])
def test_heartbeat_survives_stabilization_before_the_interval_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_burst: bool
) -> None:
    """A stable snapshot keeps its durable heartbeat after a change burst."""
    coordinator = _coordinator(tmp_path)
    coordinator.config = replace(
        coordinator.config,
        snapshot_min_interval_s=30.0,
        snapshot_idle_grace_s=0.0,
    )
    clock = _FakeClock()
    monkeypatch.setattr(coordinator, "_monotonic", clock)
    durable_ticks: list[int] = []
    previous_count = 0

    for tick in range(121):
        if change_burst and tick < 10:
            coordinator._stalled_ticks = tick
        coordinator._emit_observability_tick()
        durable_count = _durable_snapshot_count(coordinator)
        if durable_count > previous_count:
            durable_ticks.append(tick)
        previous_count = durable_count
        clock.advance(1.0)

    assert durable_ticks == [0, 30, 60, 90, 120]


def test_throttle_uses_the_configured_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A custom positive interval controls snapshot emission."""
    coordinator = _coordinator(tmp_path)
    coordinator.config = replace(coordinator.config, snapshot_min_interval_s=2.0)
    clock = _FakeClock()
    monkeypatch.setattr(coordinator, "_monotonic", clock)

    coordinator._emit_observability_tick()
    clock.advance(1.0)
    coordinator._stalled_ticks = 1
    coordinator._emit_observability_tick()
    clock.advance(1.0)
    coordinator._stalled_ticks = 2
    coordinator._emit_observability_tick()

    assert _durable_snapshot_count(coordinator) == 2


def test_alert_transitions_pass_during_the_snapshot_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The snapshot throttle does not suppress alert transition events."""
    coordinator = _coordinator(tmp_path)
    coordinator.config = replace(coordinator.config, alert_queue_depth_threshold=0)
    clock = _FakeClock()
    monkeypatch.setattr(coordinator, "_monotonic", clock)

    coordinator._emit_observability_tick()
    coordinator.queues[StageName.PLANNING].push(_issue_item(45, StageName.PLANNING))
    coordinator._emit_observability_tick()
    coordinator.queues[StageName.PLANNING].pop()
    coordinator._emit_observability_tick()

    path = coordinator.config.event_log_path
    assert path is not None
    events = [json.loads(line)["event"] for line in path.read_text(encoding="utf-8").splitlines()]
    assert events.count("alert_fired") == 2
    assert events.count("alert_resolved") == 2
    assert events.count("metrics_snapshot") == 1


def test_idle_grace_suppresses_snapshots_but_not_gauges_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Idle snapshots stop at the grace boundary and resume with activity."""
    coordinator = _coordinator(tmp_path)
    coordinator.config = replace(coordinator.config, snapshot_min_interval_s=1.0)
    clock = _FakeClock()
    monkeypatch.setattr(coordinator, "_monotonic", clock)
    monkeypatch.setattr(coordinator, "_all_idle", lambda: True)
    coordinator._emit_observability_tick()
    coordinator._idle_since = clock.value

    clock.advance(4.0)
    coordinator._stalled_ticks = 1
    coordinator._emit_observability_tick()
    assert _durable_snapshot_count(coordinator) == 2

    clock.advance(1.0)
    coordinator._stalled_ticks = 2
    coordinator._emit_observability_tick()
    assert _durable_snapshot_count(coordinator) == 2
    assert _ring_snapshot_count(coordinator) == 2
    registry = coordinator._metrics_registry
    assert registry is not None
    assert "hephaestus_pipeline_stalled_ticks 2" in registry.render_prometheus()

    clock.advance(30.0)
    monkeypatch.setattr(coordinator, "_all_idle", lambda: False)
    coordinator._stalled_ticks = 3
    coordinator._emit_observability_tick()
    assert _durable_snapshot_count(coordinator) == 3
    assert any(
        entry[0] == "metrics_snapshot" and entry[1]["stalled_ticks"] == 3
        for entry in coordinator.event_log
    )


def test_zero_idle_grace_disables_suppression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A zero idle grace retains snapshot records while the loop is idle."""
    coordinator = _coordinator(tmp_path)
    coordinator.config = replace(
        coordinator.config,
        snapshot_min_interval_s=1.0,
        snapshot_idle_grace_s=0.0,
    )
    clock = _FakeClock()
    monkeypatch.setattr(coordinator, "_monotonic", clock)
    monkeypatch.setattr(coordinator, "_all_idle", lambda: True)

    coordinator._emit_observability_tick()
    coordinator._idle_since = clock.value
    clock.advance(1.0)
    coordinator._stalled_ticks = 1
    coordinator._emit_observability_tick()

    assert _durable_snapshot_count(coordinator) == 2
