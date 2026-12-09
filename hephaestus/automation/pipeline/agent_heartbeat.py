"""Observe live agent phases for fixed-interval heartbeat events."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from hephaestus.constants import AGENT_HEARTBEAT_INTERVAL_S
from hephaestus.utils.subprocess_registry import track_process_group

if TYPE_CHECKING:
    from hephaestus.agents.runtime import ProcessTracker


@dataclass(frozen=True)
class AgentHeartbeat:
    """Hold one consistent agent-phase observation."""

    item_key: str
    stage: str
    provider: str
    elapsed_s: float
    pid: int | None


@dataclass
class _Observation:
    item_key: str
    stage: str
    provider: str
    started_s: float
    next_due_s: float
    pid: int | None = None
    attempt: object | None = None


class AgentHeartbeatRegistry:
    """Share current process IDs between agent workers and the event loop."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        """Use one monotonic clock for cadence and elapsed-time measurements."""
        self._clock = clock
        self._lock = threading.Lock()
        self._observations: dict[object, _Observation] = {}

    @contextmanager
    def observe(self, item_key: str, stage: str, provider: str) -> Iterator[ProcessTracker]:
        """Observe one agent execution until its outermost context exits."""
        token = object()
        now = self._clock()
        observation = _Observation(
            item_key=item_key,
            stage=stage,
            provider=provider,
            started_s=now,
            next_due_s=now,
        )
        with self._lock:
            self._observations[token] = observation

        def track(pid: int) -> AbstractContextManager[None]:
            return self._track(token, pid)

        try:
            yield track
        finally:
            with self._lock:
                self._observations.pop(token, None)

    @contextmanager
    def _track(self, token: object, pid: int) -> Iterator[None]:
        """Compose process-group ownership with the current PID observation."""
        attempt = object()
        with self._lock:
            observation = self._observations.get(token)
            if observation is not None:
                observation.pid = pid
                observation.attempt = attempt
        try:
            with track_process_group(pid):
                yield
        finally:
            with self._lock:
                observation = self._observations.get(token)
                if observation is not None and observation.attempt is attempt:
                    observation.pid = None
                    observation.attempt = None

    def due(self) -> list[AgentHeartbeat]:
        """Return one snapshot for each observation whose interval elapsed."""
        now = self._clock()
        snapshots: list[AgentHeartbeat] = []
        with self._lock:
            for observation in self._observations.values():
                if now < observation.next_due_s:
                    continue
                snapshots.append(
                    AgentHeartbeat(
                        item_key=observation.item_key,
                        stage=observation.stage,
                        provider=observation.provider,
                        elapsed_s=now - observation.started_s,
                        pid=observation.pid,
                    )
                )
                observation.next_due_s = now + AGENT_HEARTBEAT_INTERVAL_S
        return snapshots
