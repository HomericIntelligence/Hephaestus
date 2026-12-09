"""Cohesive observability helpers extracted from the coordinator runtime."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any, cast

from hephaestus.automation.event_log_io import (
    EventLogCandidate,
    EventLogHandle,
    open_event_log_handle,
)
from hephaestus.observability.alerts import evaluate_alerts

from .coordinator_types import _json_safe
from .diagnostics import rebase_conflict_event_fields, redact_bounded_diagnostic_tails
from .events import StageEvent, encode_stage_event
from .jobs import GitJob, JobResult
from .routing import AUXILIARY_PIPELINE_ORDER, MAIN_PIPELINE_ORDER, StageName
from .work_item import PhaseActivity, RetryCause, TimingReceipt

logger = logging.getLogger("hephaestus.automation.pipeline.coordinator")

_DYNAMIC_METRIC_SERIES_CAP = 100
# An unchanged snapshot is recorded this often so a quiet pipeline still has a
# bounded liveness record. A changed snapshot is recorded on the next tick.
OBSERVABILITY_HEARTBEAT_INTERVAL_S = 30.0
_PIPELINE_STAGE_LABELS = frozenset(stage.value for stage in StageName)
_LANE_LABELS = frozenset({"main", "auxiliary"})
_BREAKER_STATE_LABELS = frozenset({"closed", "open", "half_open"})
_ALERT_NAME_LABELS = frozenset(
    {"circuit_breaker_open", "queue_depth_exceeds", "queue_saturated", "pipeline_stalled"}
)


def _append_event_log(
    path: Path,
    record: dict[str, Any],
    *,
    handle: EventLogHandle | None = None,
    rotate_bytes: int = 0,
    rotate_count: int = 0,
) -> None:
    """Append one record through a bound private directory."""
    line = json.dumps(record, sort_keys=True) + "\n"
    if handle is not None:
        handle.append_line(line)
        return
    candidate = EventLogCandidate(path=path, private_root=path.parent)
    with open_event_log_handle(
        candidate,
        rotate_bytes=rotate_bytes,
        rotate_count=rotate_count,
    ) as transient_handle:
        transient_handle.append_line(line)


def record_event(
    coordinator: Any,
    event: str,
    *fields: Any,
    now_fn: Callable[[], float],
    logger: logging.Logger,
    heartbeat: bool = True,
) -> None:
    """Append an event to memory and, when configured, to JSONL on disk.

    The bounded in-memory ring keeps every event. ``heartbeat=False`` marks a
    snapshot tick that the emitter deduplicated, so it stays in memory only.
    Every other event is durable by default.
    """
    coordinator.event_log.append((event, *fields))
    if not heartbeat:
        return
    if coordinator._event_log_disabled:
        return
    path = coordinator.config.event_log_path
    if path is None:
        return
    record = {
        "ts": now_fn(),
        "event": event,
        "fields": [_json_safe(field) for field in fields],
    }
    try:
        _append_event_log(
            path,
            record,
            handle=coordinator.config.event_log_handle,
            rotate_bytes=coordinator.config.event_log_max_bytes,
            rotate_count=coordinator.config.event_log_keep_rotated,
        )
    except OSError as exc:
        logger.warning("failed to write pipeline event log %s: %s", path, exc)
        coordinator._event_log_disabled = True


def observability_snapshot(coordinator: Any, *, logger: logging.Logger) -> dict[str, Any]:
    """Read the coordinator lifecycle values exposed to observability."""
    circuit_breakers: dict[str, dict[str, Any]] = {}
    snapshot_errors: list[str] = []
    provider = coordinator.config.circuit_breaker_snapshot_provider
    if provider is not None:
        try:
            circuit_breakers = provider()
        except Exception:
            # Observability must not terminate a production automation loop if
            # an optional diagnostic provider is broken.
            logger.exception("circuit-breaker snapshot provider failed")
            snapshot_errors.append("circuit_breaker_snapshot_provider_failed")

    queue_depths = {name.value: len(queue) for name, queue in coordinator.queues.items()}
    queue_capacities = {name.value: queue.capacity for name, queue in coordinator.queues.items()}
    # Occupancy counts ready and leased items, so a queue that reserved its
    # capacity for in-flight work is saturated even when ``queue_depths`` is
    # small. The latched completion fault joins the same list.
    saturated_queues = sorted(
        name.value
        for name, queue in coordinator.queues.items()
        if queue.occupancy >= queue.capacity
    )
    if coordinator._completion_saturation.is_set():
        saturated_queues = sorted({*saturated_queues, "completion"})
    lane_queue_depths = {
        "main": sum(queue_depths[stage.value] for stage in MAIN_PIPELINE_ORDER),
        "auxiliary": sum(queue_depths[stage.value] for stage in AUXILIARY_PIPELINE_ORDER),
    }
    inflight_by_lane = {
        "main": len(coordinator.in_flight),
        "auxiliary": len(coordinator.auxiliary_in_flight),
    }
    snapshot = {
        "queue_depths": queue_depths,
        "queue_capacities": queue_capacities,
        "saturated_queues": saturated_queues,
        "lane_queue_depths": lane_queue_depths,
        "inflight_per_repo": dict(coordinator.inflight_per_repo),
        "inflight_by_lane": inflight_by_lane,
        "inflight_jobs": sum(inflight_by_lane.values()),
        "circuit_breakers": circuit_breakers,
        "loops_run": coordinator._loops_run,
        "stalled_ticks": coordinator._stalled_ticks,
    }
    if snapshot_errors:
        snapshot["snapshot_errors"] = snapshot_errors
    return snapshot


def health_snapshot(
    coordinator: Any,
    *,
    logger: logging.Logger,
    stalled_ticks_threshold: int,
) -> dict[str, Any]:
    """Return the local server's JSON readiness response without external I/O."""
    snapshot = observability_snapshot(coordinator, logger=logger)
    active_alerts = evaluate_alerts(
        snapshot,
        queue_depth_threshold=coordinator.config.alert_queue_depth_threshold,
        stalled_ticks_threshold=stalled_ticks_threshold,
    )
    if coordinator.shutdown.is_set():
        status = "stopping"
    elif snapshot.get("snapshot_errors"):
        status = "error"
    elif active_alerts:
        status = "degraded"
    else:
        status = "ok"
    snapshot["status"] = status
    return snapshot


def record_stage_event(
    event: StageEvent,
    *,
    record_fn: Callable[[str, dict[str, Any]], None],
) -> None:
    """Validate and persist one closed-schema event emitted by a stage."""
    event_name, fields = encode_stage_event(event)
    record_fn(event_name, fields)


def observe_timing(
    item: Any,
    *,
    activity: PhaseActivity = PhaseActivity.ACTIVE,
    retry_cause: RetryCause | None = None,
    now_fn: Callable[[], float],
    retry_cause_fn: Callable[[Any], RetryCause],
) -> TimingReceipt:
    """Update one item's single timing receipt without changing routing."""
    ended = datetime.fromtimestamp(now_fn(), UTC)
    previous = item.timing_receipt
    started = (
        datetime.fromisoformat(previous.end.replace("Z", "+00:00"))
        if previous is not None
        else ended
    )
    return cast(
        TimingReceipt,
        item.record_timing(
            started=started,
            ended=ended,
            activity=activity,
            retry_cause=(retry_cause if retry_cause is not None else retry_cause_fn(item)),
        ),
    )


def job_result_event_fields(
    result: JobResult,
    *,
    job: object | None = None,
    error_class_fn: Callable[[JobResult], str | None],
    add_lock_fields_fn: Callable[[dict[str, Any], object, str | None], None],
    add_source_workspace_recovery_fn: Callable[[dict[str, Any], object], None],
    add_rebase_failure_diagnostic_fn: Callable[[dict[str, Any], object, dict[str, str]], None],
    add_merge_admission_fn: Callable[[dict[str, Any], object], None],
) -> dict[str, Any]:
    """Return bounded, output-free job result fields for durable event logs."""
    fields: dict[str, Any] = {
        "ok": result.ok,
        "interrupted": result.interrupted,
        "error": error_class_fn(result),
        "duration_s": round(result.duration_s, 3),
    }
    if result.worker_id:
        fields["worker_id"] = result.worker_id
    value = result.value
    diagnostics = redact_bounded_diagnostic_tails(
        result.stdout_tail, result.stderr_tail, limit=4000
    )
    if diagnostics:
        fields["diagnostics"] = diagnostics
    add_lock_fields_fn(fields, value, result.error)
    add_source_workspace_recovery_fn(fields, value)
    add_rebase_failure_diagnostic_fn(fields, value, diagnostics)
    if isinstance(job, GitJob) and job.op in {
        "validate_rebase_conflict",
        "continue_rebase",
    }:
        fields |= rebase_conflict_event_fields(value, result.error)
    # Record merge admission outcome and bounded evidence for merge_wait_admission_cycle jobs.
    add_merge_admission_fn(fields, value)
    return fields


class CoordinatorGaugeEmitter:
    """Emit coordinator gauges from host state supplied through injected calls.

    The host owns every field. This class receives call-time accessors and two
    shared mutable label caches, which it updates in place.
    """

    def __init__(
        self,
        *,
        snapshot: Callable[[], dict[str, Any]],
        record_event: Callable[..., bool],
        metrics_registry: Callable[[], Any],
        alert_tracker: Callable[[], Any],
        observed_inflight_repos: set[str],
        observed_circuit_breaker_states: dict[str, str],
        clock: Callable[[], float] = monotonic,
        heartbeat_interval_s: float = OBSERVABILITY_HEARTBEAT_INTERVAL_S,
    ) -> None:
        """Bind the injected accessors and shared label caches."""
        self._snapshot = snapshot
        self._record_event = record_event
        self._metrics_registry = metrics_registry
        self._alert_tracker = alert_tracker
        self._observed_inflight_repos = observed_inflight_repos
        self._observed_circuit_breaker_states = observed_circuit_breaker_states
        self._clock = clock
        self._heartbeat_interval_s = heartbeat_interval_s
        self._last_encoded_snapshot: str | None = None
        self._last_recorded_at: float | None = None

    def _record_snapshot(self, snapshot: dict[str, Any]) -> None:
        """Record one snapshot in memory and durably on change or interval.

        Accepted ticks reach the bounded in-memory ring. The emitter requests
        a durable write only when the snapshot changed or the heartbeat
        interval elapsed, so a quiet 1 Hz tick does not fill the event log.
        The host can reject that request at its own throttle. Durable
        bookkeeping follows acceptance so a rejected change remains pending.
        """
        encoded = json.dumps(snapshot, sort_keys=True, default=str)
        now = self._clock()
        changed = encoded != self._last_encoded_snapshot
        due = (
            self._last_recorded_at is None
            or now - self._last_recorded_at >= self._heartbeat_interval_s
        )
        durable = changed or due
        accepted = self._record_event("metrics_snapshot", snapshot, heartbeat=durable)
        if durable and accepted:
            self._last_encoded_snapshot = encoded
            self._last_recorded_at = now

    def emit_observability_tick(self) -> None:
        """Update live gauges and record alert state transitions."""
        registry = self._metrics_registry()
        tracker = self._alert_tracker()
        if registry is None or tracker is None:
            return
        snapshot = self._snapshot()
        for stage, depth in snapshot["queue_depths"].items():
            registry.gauge(
                "hephaestus_pipeline_queue_depth",
                "Queued pipeline work items by stage.",
                allowed_labels={"stage": _PIPELINE_STAGE_LABELS},
                series_cap=len(_PIPELINE_STAGE_LABELS),
            ).set(depth, labels={"stage": stage})
        registry.gauge(
            "hephaestus_pipeline_inflight_jobs",
            "Pipeline jobs currently owned by the worker pool.",
            allowed_labels={},
            series_cap=1,
        ).set(snapshot["inflight_jobs"])
        self.emit_lane_gauges(registry, snapshot)
        inflight_by_repo = registry.gauge(
            "hephaestus_pipeline_inflight_per_repo",
            "Main-lane pipeline jobs currently in flight by repository.",
            allowed_labels={"repo": None},
            series_cap=_DYNAMIC_METRIC_SERIES_CAP,
        )
        current_repos: set[str] = set()
        for repo, count in snapshot["inflight_per_repo"].items():
            repo_name = str(repo)
            current_repos.add(repo_name)
            inflight_by_repo.set(count, labels={"repo": repo_name})
        for repo in self._observed_inflight_repos - current_repos:
            inflight_by_repo.set(0, labels={"repo": repo})
        self._observed_inflight_repos.clear()
        self._observed_inflight_repos.update(current_repos)

        registry.gauge(
            "hephaestus_pipeline_loops_total",
            "Reseed passes run by this coordinator process.",
            allowed_labels={},
            series_cap=1,
        ).set(snapshot["loops_run"])

        registry.gauge(
            "hephaestus_pipeline_stalled_ticks",
            "Consecutive drain ticks without pipeline progress.",
            allowed_labels={},
            series_cap=1,
        ).set(snapshot["stalled_ticks"])

        breaker_states = registry.gauge(
            "hephaestus_circuit_breaker_state",
            "Circuit-breaker lifecycle state (active state has value 1).",
            allowed_labels={"name": None, "state": _BREAKER_STATE_LABELS},
            series_cap=_DYNAMIC_METRIC_SERIES_CAP,
        )
        current_breaker_states: dict[str, str] = {}
        for name, breaker in snapshot["circuit_breakers"].items():
            breaker_name = str(name)
            if not isinstance(breaker, dict):
                logger.warning("ignoring malformed circuit-breaker snapshot for %s", breaker_name)
                continue
            state = breaker.get("state")
            if not isinstance(state, str) or state not in _BREAKER_STATE_LABELS:
                logger.warning(
                    "ignoring circuit-breaker snapshot with invalid state for %s: %r",
                    breaker_name,
                    state,
                )
                continue
            previous_state = self._observed_circuit_breaker_states.get(breaker_name)
            if previous_state is not None and previous_state != state:
                breaker_states.set(0, labels={"name": breaker_name, "state": previous_state})
            breaker_states.set(1, labels={"name": breaker_name, "state": state})
            current_breaker_states[breaker_name] = state
        for name, state in self._observed_circuit_breaker_states.items():
            if name not in current_breaker_states:
                breaker_states.set(0, labels={"name": name, "state": state})
        self._observed_circuit_breaker_states.clear()
        self._observed_circuit_breaker_states.update(current_breaker_states)

        self._record_snapshot(snapshot)
        for event in tracker.observe(snapshot):
            registry.gauge(
                "hephaestus_pipeline_alert_active",
                "Current active pipeline alert state (1 active, 0 resolved).",
                allowed_labels={"name": _ALERT_NAME_LABELS},
                series_cap=len(_ALERT_NAME_LABELS),
            ).set(int(event.status == "fired"), labels={"name": event.name})
            self._record_event(
                f"alert_{event.status}",
                {
                    "name": event.name,
                    "severity": event.severity,
                    "message": event.message,
                },
            )

    @staticmethod
    def emit_lane_gauges(registry: Any, snapshot: dict[str, Any]) -> None:
        """Update the two fixed-cardinality auxiliary-lane gauges."""
        queue_gauge = registry.gauge(
            "hephaestus_pipeline_lane_queue_depth",
            "Queued pipeline work items by worker lane.",
            allowed_labels={"lane": _LANE_LABELS},
            series_cap=len(_LANE_LABELS),
        )
        inflight_gauge = registry.gauge(
            "hephaestus_pipeline_lane_inflight_jobs",
            "Pipeline jobs currently in flight by worker lane.",
            allowed_labels={"lane": _LANE_LABELS},
            series_cap=len(_LANE_LABELS),
        )
        for lane in _LANE_LABELS:
            queue_gauge.set(snapshot["lane_queue_depths"][lane], labels={"lane": lane})
            inflight_gauge.set(snapshot["inflight_by_lane"][lane], labels={"lane": lane})
