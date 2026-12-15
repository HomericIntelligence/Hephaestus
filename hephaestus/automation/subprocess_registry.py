"""Compatibility alias for the library-owned subprocess registry."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from hephaestus.utils import subprocess_registry as _implementation

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    _register: Callable[[int], None]
    _shutdown_started: bool
    _unregister: Callable[[int], None]
    begin_shutdown: Callable[[], None]
    escalate: Callable[..., tuple[int, ...]]
    force_kill: Callable[..., tuple[int, ...]]
    live_count: Callable[[], int]
    process_alive: Callable[[int], bool]
    process_group_running: Callable[[int], bool]
    process_running: Callable[[int], bool]
    process_start_time: Callable[[int], int | None]
    shutdown_started: Callable[[], bool]
    stop_process_group: Callable[..., bool]
    supported: Callable[[], bool]
    terminate_all: Callable[..., int]
    track_process_group: Callable[[int], AbstractContextManager[None]]
else:
    sys.modules[__name__] = _implementation
