"""Bounded lifecycle management for pipeline JSONL event logs.

Event logs are diagnostic artifacts, not pipeline state.  This module protects
the log for the current run and performs best-effort cleanup of recognized,
inactive sibling logs without allowing cleanup failures to affect routing.
"""

from __future__ import annotations

import logging
import os
import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hephaestus.automation.event_log_io import (
    EventLogCandidate,
    EventLogHandle,
    event_log_io_supported,
    event_log_locking_supported,
    open_event_log_handle,
)
from hephaestus.utils.file_lock import LockUnavailableError, file_lock

__all__ = [
    "LockUnavailableError",
    "delete_run_event_log_files",
    "event_log_lifecycle",
    "file_lock",
]

LOG = logging.getLogger(__name__)

DEFAULT_EVENT_LOG_RETENTION_DAYS = 30
DEFAULT_EVENT_LOG_RETENTION_COUNT = 100
# The active log rotates near this size. Heartbeat snapshots are bounded
# separately, so a 50 MB cap keeps one active log plus its rotated siblings
# small enough for a diagnostic directory.
DEFAULT_EVENT_LOG_ROTATE_BYTES = 50 * 1024 * 1024
DEFAULT_EVENT_LOG_ROTATE_COUNT = 3

_EVENT_LOG_NAME = re.compile(
    r"\A(?P<active_name>pipeline-events-(?P<active_timestamp>\d{8}T\d{6}Z)-(?P<pid>[1-9]\d*)\.jsonl)"
    r"(?:\.(?P<rotation_timestamp>\d{8}T\d{6}Z)-[1-9]\d*\.\d+\.jsonl)?\Z"
)
_SIDECAR_NAME = re.compile(
    r"\A\.pipeline-events-(?P<timestamp>\d{8}T\d{6}Z)-(?P<pid>[1-9]\d*)\.jsonl\.lock\Z"
)
_RETENTION_LOCK_NAME = ".pipeline-events-retention.lock"


def _event_log_lock_path(path: Path) -> Path:
    """Return the stable sidecar used to coordinate one event log."""
    return path.with_name(f".{path.name}.lock")


def _pid_running(pid: int) -> bool:
    """Return whether ``pid`` names a live process, failing closed.

    A missing process proves a stale sidecar. Any other error, including a
    permission error, fails closed so the sweep never removes a claim it
    cannot prove is stale.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


@dataclass(frozen=True)
class _EventLog:
    """A recognized log, its retention timestamp, and its originating lock path."""

    path: Path
    timestamp: datetime
    lock_path: Path
    pid: int


def _parse_event_log(path: Path) -> _EventLog | None:
    """Parse an active or rotated event-log name, returning ``None`` otherwise."""
    match = _EVENT_LOG_NAME.fullmatch(path.name)
    if match is None:
        return None
    try:
        timestamp = datetime.strptime(match.group("active_timestamp"), "%Y%m%dT%H%M%SZ")
        rotation_timestamp = match.group("rotation_timestamp")
        if rotation_timestamp is not None:
            timestamp = datetime.strptime(rotation_timestamp, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None
    return _EventLog(
        path=path,
        timestamp=timestamp.replace(tzinfo=UTC),
        lock_path=path.with_name(match.group("active_name")),
        pid=int(match.group("pid")),
    )


def _scan_event_logs(handle: EventLogHandle) -> list[_EventLog]:
    """Return recognized regular, non-symlink logs in ``directory``."""
    try:
        logs: list[_EventLog] = []
        for name in handle.names():
            entry = handle.path.parent / name
            parsed = _parse_event_log(entry)
            if parsed is None:
                continue
            try:
                mode = handle.stat_name(name).st_mode
            except OSError as exc:
                LOG.warning("pipeline event-log stat failed for %s: %s", entry, exc)
                continue
            if stat.S_ISREG(mode):
                logs.append(parsed)
    except OSError as exc:
        LOG.warning(
            "pipeline event-log cleanup scan failed for %s: %s",
            handle.path.parent,
            exc,
        )
        return []
    return logs


def _unlink_event_log(handle: EventLogHandle, log: _EventLog) -> None:
    """Unlink one event log relative to the bound directory."""
    handle.unlink_name(log.path.name)


def _unlink_sidecar(handle: EventLogHandle, log: _EventLog) -> None:
    """Unlink one stale sidecar relative to the bound directory, best effort."""
    try:
        handle.unlink_name(_event_log_lock_path(log.lock_path).name)
    except FileNotFoundError:
        return
    except OSError as exc:
        LOG.warning(
            "pipeline event-log sidecar cleanup failed for %s: %s",
            _event_log_lock_path(log.lock_path),
            exc,
        )


def _sidecar_held(handle: EventLogHandle, log: _EventLog) -> bool:
    """Return whether the log's sidecar exists and its pid is live.

    An active run always has its sidecar. A missing sidecar makes the log
    inert, so age and count retention can prune it even when the process
    identifier was reused by an unrelated process. A sidecar with a live pid
    is a claim: fail closed and keep the log.
    """
    try:
        handle.stat_name(_event_log_lock_path(log.lock_path).name)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return _pid_running(log.pid)


def _remove_event_log(handle: EventLogHandle, log: _EventLog, *, dry_run: bool) -> bool:
    """Remove one inactive log and its stale sidecar.

    This path never takes an advisory lock, so it is safe on a shared
    filesystem. A log is inactive when its sidecar is absent, or when its
    sidecar pid does not name a live process.
    """
    try:
        mode = handle.stat_name(log.path.name).st_mode
    except OSError as exc:
        LOG.warning("pipeline event-log stat failed for %s: %s", log.path, exc)
        return False
    if not stat.S_ISREG(mode):
        return False
    if _sidecar_held(handle, log):
        LOG.info("skipping active pipeline event log %s", log.path)
        return False
    if dry_run:
        LOG.info("[dry-run] would remove pipeline event log %s", log.path)
        return True
    try:
        _unlink_event_log(handle, log)
        _unlink_sidecar(handle, log)
        LOG.info("removed pipeline event log %s", log.path)
        return True
    except (OSError, RuntimeError) as exc:
        LOG.warning("pipeline event-log cleanup failed for %s: %s", log.path, exc)
        return False


def _age_candidates(
    logs: list[_EventLog], cutoff: datetime | None, current_name: str | None
) -> list[_EventLog]:
    """Return inactive logs older than ``cutoff`` in oldest-first order."""
    if cutoff is None:
        return []
    return [log for log in logs if log.timestamp < cutoff and log.path.name != current_name]


def _count_candidates(
    logs: list[_EventLog],
    *,
    current_name: str | None,
    removed: set[Path],
    attempted: set[Path],
) -> list[_EventLog]:
    """Return all oldest-first logs still eligible for count retention."""
    return [
        log
        for log in logs
        if log.path not in removed and log.path not in attempted and log.path.name != current_name
    ]


def _sweep_orphan_sidecars(
    handle: EventLogHandle, *, dry_run: bool, current_path: Path | None
) -> None:
    """Unlink sidecars whose run is dead and whose log is absent.

    The sweep never removes the current sidecar, a sidecar whose log exists
    (the prune pass owns it), or a sidecar whose pid is live. The pid probe,
    not log absence, is the race-safe test: the log is created lazily at the
    first append, so a live run's sidecar can appear before its log.
    """
    current_sidecar = _event_log_lock_path(current_path).name if current_path is not None else None
    try:
        names = handle.names()
    except OSError as exc:
        LOG.warning(
            "pipeline event-log sidecar scan failed for %s: %s",
            handle.path.parent,
            exc,
        )
        return
    for name in names:
        match = _SIDECAR_NAME.fullmatch(name)
        if match is None or name == current_sidecar:
            continue
        log_name = name[1 : -len(".lock")]
        try:
            handle.stat_name(log_name)
        except FileNotFoundError:
            pass
        except OSError:
            continue
        else:
            # A matching log exists. The age and count passes own it.
            continue
        if _pid_running(int(match.group("pid"))):
            continue
        if dry_run:
            LOG.info(
                "[dry-run] would remove pipeline event-log sidecar %s",
                handle.path.parent / name,
            )
            continue
        try:
            handle.unlink_name(name)
            LOG.info("removed pipeline event-log sidecar %s", handle.path.parent / name)
        except FileNotFoundError:
            continue
        except OSError as exc:
            LOG.warning(
                "pipeline event-log sidecar cleanup failed for %s: %s",
                handle.path.parent / name,
                exc,
            )


def _run_cleanup(
    handle: EventLogHandle,
    *,
    retention_days: int,
    retention_count: int,
    dry_run: bool,
    now: datetime,
    current_path: Path | None,
) -> None:
    """Run the retention passes for a handle that owns its cleanup claim."""
    logs = sorted(_scan_event_logs(handle), key=lambda log: log.timestamp)
    current_name = current_path.name if current_path is not None else None
    removed: set[Path] = set()
    attempted: set[Path] = set()

    cutoff = now - timedelta(days=retention_days) if retention_days > 0 else None
    for log in _age_candidates(logs, cutoff, current_name):
        attempted.add(log.path)
        if _remove_event_log(handle, log, dry_run=dry_run):
            removed.add(log.path)

    if retention_count > 0:
        for log in _count_candidates(
            logs,
            current_name=current_name,
            removed=removed,
            attempted=attempted,
        ):
            needed = max(0, len(logs) - len(removed) - retention_count)
            if needed == 0:
                break
            attempted.add(log.path)
            if _remove_event_log(handle, log, dry_run=dry_run):
                removed.add(log.path)

    _sweep_orphan_sidecars(handle, dry_run=dry_run, current_path=current_path)


def _cleanup_event_logs(
    handle: EventLogHandle,
    *,
    retention_days: int,
    retention_count: int,
    dry_run: bool,
    now: datetime,
    current_path: Path | None = None,
) -> None:
    """Apply age, count, and orphan-sidecar retention.

    A node-local directory takes a nonblocking retention lock. A shared
    directory takes no lock at all: the plan forbids a lock there, and each
    unlink is already best effort and idempotent.
    """
    if retention_days == 0 and retention_count == 0:
        return

    try:
        if handle.exclusive_claim:
            _run_cleanup(
                handle,
                retention_days=retention_days,
                retention_count=retention_count,
                dry_run=dry_run,
                now=now,
                current_path=current_path,
            )
            return
        with handle.lock(_RETENTION_LOCK_NAME, blocking=False):
            _run_cleanup(
                handle,
                retention_days=retention_days,
                retention_count=retention_count,
                dry_run=dry_run,
                now=now,
                current_path=current_path,
            )
    except (LockUnavailableError, OSError, RuntimeError) as exc:
        LOG.warning("pipeline event-log cleanup skipped: %s", exc)


def delete_run_event_log_files(handle: EventLogHandle, *, dry_run: bool) -> None:
    """Delete one active run log, its strict rotated siblings, and its lock.

    Deletion is best effort. A dry run reports the same paths without removing
    them. Names come from the bound event-log handle, not from a broad directory
    pattern, so unrelated diagnostic files stay untouched.
    """
    try:
        rotated_names = handle.rotated_names()
    except OSError as exc:
        LOG.warning("pipeline event-log rotation scan failed for %s: %s", handle.path, exc)
        rotated_names = []
    names = [handle.path.name, *rotated_names, _event_log_lock_path(handle.path).name]
    for name in names:
        path = handle.path.parent / name
        if dry_run:
            LOG.info("[dry-run] would remove pipeline event-log file %s", path)
            continue
        try:
            handle.unlink_name(name)
        except FileNotFoundError:
            if name == handle.path.name:
                handle.active_deleted = True
            continue
        except OSError as exc:
            LOG.warning("pipeline event-log deletion failed for %s: %s", path, exc)
            continue
        if name == handle.path.name:
            handle.active_deleted = True
        LOG.info("removed pipeline event-log file %s", path)


@contextmanager
def event_log_lifecycle(
    path: Path | None,
    *,
    retention_days: int,
    retention_count: int,
    dry_run: bool,
    rotate_bytes: int = DEFAULT_EVENT_LOG_ROTATE_BYTES,
    rotate_count: int = DEFAULT_EVENT_LOG_ROTATE_COUNT,
    now: datetime | None = None,
    candidates: tuple[EventLogCandidate, ...] = (),
) -> Iterator[EventLogHandle | None]:
    """Protect the active log and prune only recognized inactive logs.

    Cleanup is deliberately best effort. Lock, scan, stat, and unlink
    failures are logged and leave the pipeline's execution and exit status
    unchanged.

    A node-local root claims the run with a blocking sidecar lock. A shared
    root claims it with an exclusive create and takes no lock.

    Clean exit removes this run's lock sidecar and prunes rotated siblings of
    the active log to ``rotate_count``. A log whose pid is live is retained.
    On an exception exit the lock sidecar stays in place so a later run can
    still distinguish the interrupted log from an inactive one.
    """
    clean_exit = False
    if path is None:
        yield None
        return
    if not event_log_io_supported():
        LOG.warning("pipeline event logging is unavailable on this host")
        yield None
        return

    options = candidates or (EventLogCandidate(path=path, private_root=path.parent),)
    selected_stack: ExitStack | None = None
    handle: EventLogHandle | None = None
    for candidate in options:
        if not candidate.exclusive_claim and not event_log_locking_supported():
            LOG.warning(
                "The host cannot lock a node-local event-log root; "
                "set --diagnostics-dir to a node-local directory"
            )
            continue
        candidate_stack = ExitStack()
        try:
            candidate_handle = candidate_stack.enter_context(
                open_event_log_handle(
                    candidate,
                    rotate_bytes=rotate_bytes,
                    rotate_count=rotate_count,
                )
            )
            candidate_handle.probe_write()
            candidate_stack.enter_context(
                candidate_handle.lock(
                    _event_log_lock_path(candidate_handle.path).name,
                    blocking=True,
                )
            )
        except (LockUnavailableError, OSError, RuntimeError) as exc:
            candidate_stack.close()
            LOG.warning("pipeline event-log candidate is unavailable: %s", exc)
            continue
        selected_stack = candidate_stack
        handle = candidate_handle
        break

    if selected_stack is None or handle is None:
        yield None
        return

    try:
        try:
            cleanup_now = now if now is not None else datetime.now(UTC)
            if cleanup_now.tzinfo is None:
                cleanup_now = cleanup_now.replace(tzinfo=UTC)
            else:
                cleanup_now = cleanup_now.astimezone(UTC)
            _cleanup_event_logs(
                handle,
                retention_days=retention_days,
                retention_count=retention_count,
                dry_run=dry_run,
                now=cleanup_now,
                current_path=handle.path,
            )
        except Exception as exc:  # pragma: no cover - defensive final boundary
            LOG.warning("pipeline event-log cleanup failed: %s", exc)
        yield handle
        clean_exit = True
    finally:
        if clean_exit:
            _finalize_event_log(handle, dry_run=dry_run)
        try:
            selected_stack.close()
        except Exception as exc:  # pragma: no cover - defensive final boundary
            LOG.warning("pipeline event-log lock release failed: %s", exc)


def _finalize_event_log(handle: EventLogHandle, *, dry_run: bool) -> None:
    """Prune rotated siblings and remove this run's lock on clean exit."""
    try:
        if not dry_run and not handle.active_deleted:
            handle.prune_rotated()
    except (LockUnavailableError, OSError, RuntimeError) as exc:
        LOG.warning("pipeline event-log rotated-log cleanup skipped: %s", exc)
    lock_name = _event_log_lock_path(handle.path).name
    if dry_run:
        LOG.info(
            "[dry-run] would remove pipeline event-log lock %s",
            handle.path.parent / lock_name,
        )
        return
    try:
        handle.unlink_name(lock_name)
    except FileNotFoundError as exc:
        # Opt-in deletion already removed this run's sidecar. Preserve the
        # existing warning when ordinary lifecycle cleanup finds no lock.
        if not handle.active_deleted:
            LOG.warning("pipeline event-log lock cleanup skipped for %s: %s", handle.path, exc)
    except OSError as exc:
        LOG.warning("pipeline event-log lock cleanup skipped for %s: %s", handle.path, exc)
