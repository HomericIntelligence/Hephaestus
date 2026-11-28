"""Focused behavior for the coordinator observability helpers and their delegates."""

from __future__ import annotations

from typing import Any, cast
from unittest.mock import patch

from hephaestus.automation.pipeline.coordinator_observability import (
    job_result_event_fields,
    observe_timing,
    record_stage_event,
)
from hephaestus.automation.pipeline.coordinator_runtime import (
    CoordinatorRuntime,
    _bounded_retry_cause,
)
from hephaestus.automation.pipeline.events import RepositoryBusyEvent
from hephaestus.automation.pipeline.job_results import JobResult
from hephaestus.automation.pipeline.work_item import ItemKind, RetryCause, WorkItem

_EVENT = RepositoryBusyEvent(
    repository="org/repo",
    operation="checkout",
    elapsed_s=1.25,
    cumulative_lock_wait_s=0.5,
)


def test_record_stage_event_helper_encodes_closed_schema() -> None:
    """The helper emits the same closed event name and fields as the old body."""
    recorded: list[tuple[str, dict[str, Any]]] = []

    record_stage_event(_EVENT, record_fn=lambda name, fields: recorded.append((name, fields)))

    assert recorded == [
        (
            "repository_busy",
            {
                "repository": "org/repo",
                "operation": "checkout",
                "elapsed_s": 1.25,
                "cumulative_lock_wait_s": 0.5,
            },
        )
    ]


def test_record_stage_event_delegate_keeps_record_event_patch_seam() -> None:
    """A patched ``_record_event`` still observes stage events."""
    host = cast(Any, object.__new__(CoordinatorRuntime))
    seen: list[tuple[Any, ...]] = []
    host._record_event = lambda *args: seen.append(args)

    host._record_stage_event(_EVENT)

    assert seen[0][0] == "repository_busy"


def test_observe_timing_helper_tiles_windows_without_new_state() -> None:
    """The helper tiles time and keeps the bounded retry-cause fallback."""
    clock = [1_000.0]
    item = WorkItem(repo="org/repo", kind=ItemKind.ISSUE, issue=1)
    item.payload["_timing_retry_cause"] = "hosted_check_failure"

    first = observe_timing(item, now_fn=lambda: clock[0], retry_cause_fn=_bounded_retry_cause)
    assert first.elapsed_s == 0.0
    assert first.retry_cause is RetryCause.HOSTED_CHECK_FAILURE

    clock[0] += 2.5
    second = observe_timing(item, now_fn=lambda: clock[0], retry_cause_fn=_bounded_retry_cause)

    assert second.start == first.end
    assert second.elapsed_s == 2.5


def test_observe_timing_delegate_keeps_wall_time_patch_seam() -> None:
    """The delegate resolves ``_wall_time`` on the host at call time."""
    clock = [2_000.0]
    host = cast(Any, object.__new__(CoordinatorRuntime))
    host._wall_time = lambda: clock[0]
    item = WorkItem(repo="org/repo", kind=ItemKind.ISSUE, issue=1)

    receipt = cast(Any, CoordinatorRuntime)._observe_timing(host, item)

    assert receipt.elapsed_s == 0.0
    clock[0] += 1.5
    assert cast(Any, CoordinatorRuntime)._observe_timing(host, item).elapsed_s == 1.5


def test_job_result_event_fields_helper_uses_injected_callables() -> None:
    """The helper routes host operations through the injected callables."""
    calls: list[str] = []

    fields = job_result_event_fields(
        JobResult(ok=True, worker_id="worker-1", duration_s=2.0),
        error_class_fn=lambda result: "classified",
        add_lock_fields_fn=lambda fields, value, error: calls.append("lock"),
        add_source_workspace_recovery_fn=lambda fields, value: calls.append("source"),
        add_rebase_failure_diagnostic_fn=lambda fields, value, diagnostics: calls.append("rebase"),
        add_merge_admission_fn=lambda fields, value: calls.append("merge"),
    )

    assert fields == {
        "ok": True,
        "interrupted": False,
        "error": "classified",
        "duration_s": 2.0,
        "worker_id": "worker-1",
    }
    assert calls == ["lock", "source", "rebase", "merge"]


def test_job_result_event_fields_delegate_keeps_sibling_patch_seam() -> None:
    """A patched sibling static helper still changes the durable fields."""
    with patch.object(
        CoordinatorRuntime,
        "_maybe_add_merge_admission",
        side_effect=lambda fields, value: fields.update(
            {"merge_admission": {"outcome": "blocked"}}
        ),
    ) as spy:
        fields = CoordinatorRuntime._job_result_event_fields(JobResult(ok=True))

    spy.assert_called_once()
    assert fields["merge_admission"] == {"outcome": "blocked"}
