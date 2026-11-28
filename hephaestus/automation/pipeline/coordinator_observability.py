"""Cohesive observability helpers extracted from the coordinator runtime."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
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
from .routing import AUXILIARY_PIPELINE_ORDER, MAIN_PIPELINE_ORDER
from .work_item import PhaseActivity, RetryCause, TimingReceipt


def _append_event_log(
    path: Path,
    record: dict[str, Any],
    *,
    handle: EventLogHandle | None = None,
) -> None:
    """Append one record through a bound private directory."""
    line = json.dumps(record, sort_keys=True) + "\n"
    if handle is not None:
        handle.append_line(line)
        return
    candidate = EventLogCandidate(path=path, private_root=path.parent)
    with open_event_log_handle(candidate) as transient_handle:
        transient_handle.append_line(line)


def record_event(
    coordinator: Any,
    event: str,
    *fields: Any,
    now_fn: Callable[[], float],
    logger: logging.Logger,
) -> None:
    """Append an event to memory and, when configured, to JSONL on disk."""
    coordinator.event_log.append((event, *fields))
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
        _append_event_log(path, record, handle=coordinator.config.event_log_handle)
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
