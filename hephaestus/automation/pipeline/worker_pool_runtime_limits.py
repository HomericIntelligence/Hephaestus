"""Helpers extracted from worker_pool.py: runtime_limits."""

from __future__ import annotations

from hephaestus.automation.pipeline.worker_conflict_io import (
    _CONFLICT_HUNK_MAX,
)

_RESERVATION_CREATED = "_direct_scope_reservation_created"


_CONFLICT_CONTEXT_MAX = 16000


_CONFLICT_CONTEXT_VERSION = 1


_CONFLICT_PATHS_MAX_BYTES = 64 * 1024


_CONFLICT_INDEX_MAX_BYTES = 1024 * 1024


_CONFLICT_PATH_INDEX_MAX_BYTES = _CONFLICT_HUNK_MAX * 4


_CONFLICT_IGNORED_PATHS_MAX_BYTES = 1024 * 1024


_CONFLICT_IGNORED_FILE_MAX = 20_000


_CONFLICT_RESOLUTION_OUTCOMES = frozenset(
    {"no_edit", "residual_markers", "out_of_scope_edit", "resolved_content"}
)


_GIT_LOCK_WAIT_POLL_S = 0.1
