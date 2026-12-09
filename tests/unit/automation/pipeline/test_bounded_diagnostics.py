"""Bounded in-process diagnostics and terminal summary retention (#2399)."""

from __future__ import annotations

import json
import logging
from collections import deque
from pathlib import Path
from typing import Any

import pytest

from hephaestus.automation.pipeline.coordinator import Coordinator
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.pipeline.routing import Disposition, StageName, StageOutcome
from hephaestus.automation.pipeline.seeding import SeedEntry
from hephaestus.automation.pipeline.stage_base import Stage
from hephaestus.automation.pipeline.work_item import ItemKind, ItemResult, WorkItem
from hephaestus.observability.metrics import MetricsRegistry
from tests.unit.automation.pipeline.conftest import (
    FakeWorkerPool,
    fake_worker_factories,
    script_source_passes,
)
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub


def _coordinator(tmp_path: Path) -> Coordinator:
    """Create a C=1 coordinator with deliberately small diagnostic bounds."""
    config = PipelineConfig(
        org="org",
        repos=["repo-a"],
        projects_dir=tmp_path,
        metrics_port=9123,
        event_log_path=tmp_path / "events.jsonl",
        event_log_capacity=3,
        terminal_detail_capacity=2,
        rate_guard_enabled=False,
    )
    return Coordinator(
        config,
        github=FakeStageGitHub(),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
    )


def _finished_item(issue: int, *, passed: bool) -> WorkItem:
    """Build one terminal item for the coordinator-owned finished sink."""
    return WorkItem(
        repo="repo-a",
        kind=ItemKind.ISSUE,
        issue=issue,
        stage=StageName.FINISHED,
        result=ItemResult(
            passed=passed,
            reason="ok" if passed else "failed",
            final_stage=StageName.FINISHED,
        ),
    )


def _finding_record(issue: int) -> dict[str, object]:
    """Build one complete review-finding record with a private body."""
    return {
        "finding_id": f"{issue:064x}",
        "source_head": "a" * 40,
        "severity": "major",
        "body": f"private body {issue}",
        "evidence": f"private evidence {issue}",
        "original_anchor": {"path": f"file-{issue}.py", "line": issue, "side": "RIGHT"},
        "final_anchor": {"path": f"file-{issue}.py", "line": issue, "side": "RIGHT"},
        "status": "published",
        "surface": "inline",
        "reason": None,
    }


def test_coordinator_metric_policy_rejects_unknown_stage(tmp_path: Path) -> None:
    """The coordinator's queue-depth family rejects undeclared stages."""
    coordinator = _coordinator(tmp_path)
    coordinator._emit_observability_tick()
    registry = coordinator._metrics_registry
    assert registry is not None

    with pytest.raises(ValueError, match="not allowed"):
        registry.gauge("hephaestus_pipeline_queue_depth").set(
            1,
            labels={"stage": "adversarial"},
        )


def test_gauge_emitter_resolves_host_seams_at_each_tick(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The emitter reads patched host accessors on the next tick.

    The in-memory ring keeps the tick snapshot, and the changed snapshot also
    reaches the durable recorder as a heartbeat record.
    """
    coordinator = _coordinator(tmp_path)
    coordinator._emit_observability_tick()
    snapshot = coordinator._observability_snapshot()
    snapshot["stalled_ticks"] = 9
    fresh_registry = MetricsRegistry()
    recorded: list[str] = []

    def record(name: str, *fields: Any, **_kwargs: Any) -> bool:
        recorded.append(name)
        return True

    monkeypatch.setattr(coordinator, "_observability_snapshot", lambda: snapshot)
    monkeypatch.setattr(coordinator, "_metrics_registry", fresh_registry)
    monkeypatch.setattr(coordinator, "_record_event", record)
    coordinator._emit_observability_tick()

    assert "hephaestus_pipeline_stalled_ticks 9" in fresh_registry.render_prometheus()
    # The patched tick records one snapshot: the changed snapshot is durable.
    assert recorded.count("metrics_snapshot") == 1


class _FakeClock:
    """Advance a deterministic monotonic clock for heartbeat tests."""

    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def _emitter_with_clock(
    coordinator: Coordinator, clock: _FakeClock
) -> tuple[Any, list[tuple[str, Any]], Any]:
    """Build a gauge emitter and a snapshot recorder driven by one fake clock."""
    from hephaestus.automation.pipeline.coordinator_observability import (
        CoordinatorGaugeEmitter,
        record_event,
    )

    recorded: list[tuple[str, Any]] = []
    coordinator.event_log.clear()
    fake_logger = logging.getLogger("hephaestus.automation.pipeline.test-emitter")

    def record(name: str, fields: Any, *, heartbeat: bool = True, **_kwargs: Any) -> bool:
        # Mirror the host: ``record_event`` appends to the ring, and writes
        # durably only when ``heartbeat`` is True. Unselected snapshot ticks
        # stay in memory. ``recorded`` holds durable writes only.
        record_event(
            coordinator,
            name,
            fields,
            now_fn=clock,
            logger=fake_logger,
            heartbeat=heartbeat,
        )
        if heartbeat:
            recorded.append((name, fields))
        return True

    emitter = CoordinatorGaugeEmitter(
        snapshot=lambda: coordinator._observability_snapshot(),
        record_event=record,
        metrics_registry=lambda: coordinator._metrics_registry,
        alert_tracker=lambda: coordinator._alert_tracker,
        observed_inflight_repos=coordinator._observed_inflight_repos,
        observed_circuit_breaker_states=coordinator._observed_circuit_breaker_states,
        clock=clock,
    )
    return emitter, recorded, coordinator


def _snapshot_events(recorded: list[tuple[str, Any]]) -> list[dict[str, Any]]:
    return [fields for name, fields in recorded if name == "metrics_snapshot"]


def _durable_snapshot_count(coordinator: Coordinator) -> int:
    path = coordinator.config.event_log_path
    assert path is not None and path.exists()
    return sum(
        1
        for line in path.read_text(encoding="utf-8").splitlines()
        if json.loads(line)["event"] == "metrics_snapshot"
    )


def _ring_snapshot_count(coordinator: Coordinator) -> int:
    return sum(1 for entry in coordinator.event_log if entry[0] == "metrics_snapshot")


def test_unchanged_snapshot_does_not_emit_heartbeat_before_interval(tmp_path: Path) -> None:
    """Repeated ticks with an unchanged snapshot write one durable snapshot."""
    coordinator = _coordinator(tmp_path)
    clock = _FakeClock()
    emitter, recorded, _ = _emitter_with_clock(coordinator, clock)

    for _ in range(10):
        emitter.emit_observability_tick()
        clock.advance(1.0)

    # The in-memory ring keeps ticks up to its bound; only one durable record is
    # written.
    assert len(_snapshot_events(recorded)) == 1
    assert _ring_snapshot_count(coordinator) == 3
    assert _durable_snapshot_count(coordinator) == 1


def test_changed_snapshot_emits_immediately(tmp_path: Path) -> None:
    """A changed snapshot is recorded on the next tick regardless of interval."""
    coordinator = _coordinator(tmp_path)
    clock = _FakeClock()
    emitter, _recorded, _ = _emitter_with_clock(coordinator, clock)

    emitter.emit_observability_tick()
    clock.advance(0.5)
    coordinator._stalled_ticks = 4
    emitter.emit_observability_tick()

    assert _durable_snapshot_count(coordinator) == 2


def test_unchanged_snapshot_emits_low_rate_liveness_heartbeat(tmp_path: Path) -> None:
    """An unchanged snapshot records one liveness heartbeat after the interval."""
    from hephaestus.automation.pipeline.coordinator_observability import (
        OBSERVABILITY_HEARTBEAT_INTERVAL_S,
    )

    coordinator = _coordinator(tmp_path)
    clock = _FakeClock()
    emitter, _recorded, _ = _emitter_with_clock(coordinator, clock)

    emitter.emit_observability_tick()
    clock.advance(OBSERVABILITY_HEARTBEAT_INTERVAL_S - 1.0)
    emitter.emit_observability_tick()
    assert _durable_snapshot_count(coordinator) == 1

    clock.advance(2.0)
    emitter.emit_observability_tick()
    assert _durable_snapshot_count(coordinator) == 2

    clock.advance(1.0)
    emitter.emit_observability_tick()
    assert _durable_snapshot_count(coordinator) == 2


def test_liveness_heartbeat_counts_as_last_record_time(tmp_path: Path) -> None:
    """A changed snapshot resets the interval instead of adding a heartbeat."""
    from hephaestus.automation.pipeline.coordinator_observability import (
        OBSERVABILITY_HEARTBEAT_INTERVAL_S,
    )

    coordinator = _coordinator(tmp_path)
    clock = _FakeClock()
    emitter, _recorded, _ = _emitter_with_clock(coordinator, clock)

    emitter.emit_observability_tick()
    clock.advance(OBSERVABILITY_HEARTBEAT_INTERVAL_S - 5.0)
    coordinator._stalled_ticks = 1
    emitter.emit_observability_tick()
    clock.advance(6.0)
    emitter.emit_observability_tick()

    assert _durable_snapshot_count(coordinator) == 2


def test_alert_transitions_always_emit_between_heartbeats(tmp_path: Path) -> None:
    """Alert transitions still record even when the snapshot is unchanged."""
    config = PipelineConfig(
        org="org",
        repos=["repo-a"],
        projects_dir=tmp_path,
        metrics_port=9123,
        alert_queue_depth_threshold=0,
        rate_guard_enabled=False,
    )
    coordinator = Coordinator(
        config,
        github=FakeStageGitHub(),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
    )
    clock = _FakeClock()
    emitter, recorded, _ = _emitter_with_clock(coordinator, clock)

    emitter.emit_observability_tick()
    clock.advance(1.0)
    coordinator.queues[StageName.PLANNING].push(_issue_item(45, StageName.PLANNING))
    emitter.emit_observability_tick()
    clock.advance(1.0)
    coordinator.queues[StageName.PLANNING].pop()
    emitter.emit_observability_tick()

    alert_events = [name for name, _ in recorded if name.startswith("alert_")]
    assert alert_events.count("alert_fired") >= 2
    assert alert_events.count("alert_resolved") >= 2
    # Alert ticks stay well below the heartbeat interval.
    assert clock.value < 1000.0 + 3.0


def _issue_item(issue: int, stage: StageName) -> WorkItem:
    """Build one ready work item for a coordinator queue."""
    return WorkItem(repo="repo-a", kind=ItemKind.ISSUE, issue=issue, stage=stage)


class _TerminalStage(Stage):
    """Return one terminal outcome per re-seeded planning item."""

    def __init__(self, *outcomes: StageOutcome) -> None:
        self._outcomes = deque(outcomes)

    def on_enter(self, item: WorkItem, ctx: Any) -> None:
        del item, ctx
        return None

    def step(self, item: WorkItem, ctx: Any) -> StageOutcome:
        del item, ctx
        return self._outcomes.popleft()

    def on_job_done(self, item: WorkItem, result: Any, ctx: Any) -> None:
        del item, result, ctx


def test_terminal_summary_uses_only_the_latest_reseed_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful replacement must supersede an earlier failed loop outcome."""
    passes = deque(
        [
            [SeedEntry(kind="issue", identifier=7, stage=StageName.PLANNING, reason="first")],
            [SeedEntry(kind="issue", identifier=7, stage=StageName.PLANNING, reason="second")],
        ]
    )
    coordinator = Coordinator(
        PipelineConfig(
            org="org", repos=["repo-a"], loops=2, projects_dir=tmp_path, rate_guard_enabled=False
        ),
        github=FakeStageGitHub(),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
    )
    script_source_passes(coordinator, monkeypatch, list(passes))
    coordinator.stages[StageName.PLANNING] = _TerminalStage(
        StageOutcome(Disposition.FINISH_FAIL, "first failed"),
        StageOutcome(Disposition.FINISH_PASS, "replacement passed"),
    )

    assert coordinator.run() == 0
    assert coordinator._terminal_summary.total == 1
    assert coordinator._terminal_summary.dispositions == {"pass": 1}
