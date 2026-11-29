"""Helpers extracted from worker_pool.py: errors."""

from __future__ import annotations

from hephaestus.automation.host_capabilities import (
    QuotaLifecycleError,
)
from hephaestus.automation.pipeline.jobs import (
    JobResult,
)


class _HostVerificationBoundaryError(QuotaLifecycleError):
    """Raised when a host verification cannot keep PR code contained."""


class _PendingRebaseRemoteReadError(RuntimeError):
    """Carry a failed remote observation through retained-source admission."""

    def __init__(self, result: JobResult) -> None:
        """Keep the original failure without treating it as remote drift."""
        super().__init__(result.error)
        self.result = result
