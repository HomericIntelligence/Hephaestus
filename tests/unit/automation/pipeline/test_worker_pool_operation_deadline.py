"""Keep the shared operation-deadline callback's diagnostics per operation."""

from __future__ import annotations

import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hephaestus.automation.pipeline import worker_pool


@pytest.mark.parametrize("operation", ["agent", "compact"])
def test_operation_deadline_returns_the_smaller_bound(operation: str) -> None:
    """The callback caps the remaining wall time at the job's own timeout."""
    clock = [100.0]
    callback = worker_pool._make_operation_deadline(
        shutdown=threading.Event(),
        deadline_s=clock[0] + 9,
        timeout_s=30,
        operation=operation,
    )

    with patch.object(worker_pool, "time", SimpleNamespace(monotonic=lambda: clock[0])):
        assert callback() == 9
        clock[0] += 7.5
        assert callback() == 1


@pytest.mark.parametrize("operation", ["agent", "compact"])
def test_operation_deadline_reports_cancellation_with_its_label(operation: str) -> None:
    """Cancellation keeps the exact message of the operation that was stopped."""
    shutdown = threading.Event()
    callback = worker_pool._make_operation_deadline(
        shutdown=shutdown,
        deadline_s=200.0,
        timeout_s=30,
        operation=operation,
    )
    shutdown.set()

    with pytest.raises(InterruptedError, match=f"{operation} operation cancelled"):
        callback()


@pytest.mark.parametrize("operation", ["agent", "compact"])
def test_operation_deadline_reports_expiry_with_its_label(operation: str) -> None:
    """An expired deadline keeps the exact message of the waiting operation."""
    callback = worker_pool._make_operation_deadline(
        shutdown=threading.Event(),
        deadline_s=100.0,
        timeout_s=30,
        operation=operation,
    )

    with (
        patch.object(worker_pool, "time", SimpleNamespace(monotonic=lambda: 101.0)),
        pytest.raises(subprocess.TimeoutExpired, match=f"{operation} operation deadline"),
    ):
        callback()


@pytest.mark.parametrize("operation", ["agent", "compact"])
def test_operation_deadline_rejects_a_non_positive_budget(operation: str) -> None:
    """A sub-second remaining budget never becomes a zero-length wait."""
    callback = worker_pool._make_operation_deadline(
        shutdown=threading.Event(),
        deadline_s=100.9,
        timeout_s=30,
        operation=operation,
    )

    with (
        patch.object(worker_pool, "time", SimpleNamespace(monotonic=lambda: 100.5)),
        pytest.raises(subprocess.TimeoutExpired, match=f"{operation} operation deadline"),
    ):
        callback()
