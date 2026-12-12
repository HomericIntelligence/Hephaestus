"""Tests for bounded pipeline event-log lifecycle management."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from errno import ENOTSUP
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from types import SimpleNamespace

import pytest

from hephaestus.automation import event_log_io, event_log_retention
from hephaestus.automation.event_log_io import (
    EventLogCandidate,
    EventLogHandle,
    open_event_log_handle,
)
from hephaestus.automation.event_log_retention import event_log_lifecycle
from hephaestus.automation.pipeline.coordinator_observability import record_event
from hephaestus.utils.file_lock import LockUnavailableError, file_lock as real_file_lock


def _event_log(directory: Path, timestamp: datetime, pid: int) -> Path:
    """Create a named test event log with the supplied UTC timestamp."""
    path = directory / f"pipeline-events-{timestamp.strftime('%Y%m%dT%H%M%SZ')}-{pid}.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    return path


def test_age_retention_uses_strict_cutoff(tmp_path: Path) -> None:
    """Logs exactly at the age boundary remain while older logs expire."""
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    current = _event_log(tmp_path, now, 100)
    at_cutoff = _event_log(tmp_path, now - timedelta(days=30), 101)
    expired = _event_log(tmp_path, now - timedelta(days=30, seconds=1), 102)

    with event_log_lifecycle(
        current,
        retention_days=30,
        retention_count=0,
        dry_run=False,
        now=now,
    ):
        pass

    assert at_cutoff.exists()
    assert not expired.exists()


def test_count_retention_removes_oldest_logs_first(tmp_path: Path) -> None:
    """Count retention keeps the newest recognized logs."""
    now = datetime(2026, 1, 4, tzinfo=UTC)
    oldest = _event_log(tmp_path, now - timedelta(days=3), 101)
    second_oldest = _event_log(tmp_path, now - timedelta(days=2), 102)
    newest = _event_log(tmp_path, now - timedelta(days=1), 103)
    current = _event_log(tmp_path, now, 104)

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=2,
        dry_run=False,
        now=now,
    ):
        pass

    assert not oldest.exists()
    assert not second_oldest.exists()
    assert newest.exists()
    assert current.exists()


def test_combined_age_and_count_retention_applies_age_first(tmp_path: Path) -> None:
    """Age expiry happens before count trimming of the remaining set."""
    now = datetime(2026, 1, 10, tzinfo=UTC)
    expired = _event_log(tmp_path, now - timedelta(days=9), 101)
    oldest_retained = _event_log(tmp_path, now - timedelta(days=4), 102)
    newest_retained = _event_log(tmp_path, now - timedelta(days=3), 103)
    current = _event_log(tmp_path, now, 104)

    with event_log_lifecycle(
        current,
        retention_days=5,
        retention_count=2,
        dry_run=False,
        now=now,
    ):
        pass

    assert not expired.exists()
    assert not oldest_retained.exists()
    assert newest_retained.exists()
    assert current.exists()


@pytest.mark.parametrize(
    ("retention_days", "retention_count", "rotated_age_days", "newer_age_days"),
    [(30, 0, 31, 1), (0, 2, 3, 2)],
    ids=["age", "count"],
)
def test_retention_removes_orphaned_rotated_siblings(
    tmp_path: Path,
    retention_days: int,
    retention_count: int,
    rotated_age_days: int,
    newer_age_days: int,
) -> None:
    """Age and count cleanup include rotations left by an interrupted run."""
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    origin = _event_log(tmp_path, now - timedelta(days=rotated_age_days + 1), 101)
    rotated = tmp_path / (
        f"{origin.name}."
        f"{(now - timedelta(days=rotated_age_days)).strftime('%Y%m%dT%H%M%SZ')}"
        "-101.1.jsonl"
    )
    origin.rename(rotated)
    newer = _event_log(tmp_path, now - timedelta(days=newer_age_days), 102)
    current = _event_log(tmp_path, now, 103)

    with event_log_lifecycle(
        current,
        retention_days=retention_days,
        retention_count=retention_count,
        dry_run=False,
        now=now,
    ):
        pass

    assert not rotated.exists()
    assert newer.exists()
    assert current.exists()
    assert not event_log_retention._event_log_lock_path(rotated).exists()


def test_retention_preserves_rotated_sibling_of_active_log(tmp_path: Path) -> None:
    """The originating active log's sidecar protects its rotated siblings."""
    now = datetime(2026, 1, 31, 12, tzinfo=UTC)
    active = _event_log(tmp_path, now - timedelta(days=31), 101)
    rotated = tmp_path / (
        f"{active.name}.{(now - timedelta(days=30)).strftime('%Y%m%dT%H%M%SZ')}-101.1.jsonl"
    )
    rotated.write_text("{}\n", encoding="utf-8")
    current = _event_log(tmp_path, now, 102)

    with event_log_lifecycle(
        active,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=now,
    ):
        with event_log_lifecycle(
            current,
            retention_days=30,
            retention_count=0,
            dry_run=False,
            now=now,
        ):
            assert rotated.exists()

    assert rotated.exists()


def test_only_recognized_regular_logs_are_candidates(tmp_path: Path) -> None:
    """Malformed names, directories, and symlinks remain untouched."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 100)
    valid_old = _event_log(tmp_path, now - timedelta(days=31), 101)
    malformed_date = tmp_path / "pipeline-events-20260230T000000Z-102.jsonl"
    malformed_date.write_text("{}\n", encoding="utf-8")
    zero_pid = tmp_path / "pipeline-events-20250101T000000Z-0.jsonl"
    zero_pid.write_text("{}\n", encoding="utf-8")
    wrong_suffix = tmp_path / "pipeline-events-20250101T000000Z-103.txt"
    wrong_suffix.write_text("{}\n", encoding="utf-8")
    matching_directory = tmp_path / "pipeline-events-20240101T000000Z-104.jsonl"
    matching_directory.mkdir()
    symlink = tmp_path / "pipeline-events-20240101T000000Z-105.jsonl"
    symlink.symlink_to(wrong_suffix)

    with event_log_lifecycle(
        current,
        retention_days=30,
        retention_count=0,
        dry_run=False,
        now=now,
    ):
        pass

    assert not valid_old.exists()
    assert malformed_date.exists()
    assert zero_pid.exists()
    assert wrong_suffix.exists()
    assert matching_directory.is_dir()
    assert symlink.is_symlink()


def test_active_log_is_not_removed_by_concurrent_cleanup(tmp_path: Path) -> None:
    """A live sidecar claim makes a candidate ineligible."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    active = _event_log(tmp_path, now - timedelta(days=31), os.getpid())
    current = _event_log(tmp_path, now, os.getpid())

    with event_log_lifecycle(
        active,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=now,
    ):
        with event_log_lifecycle(
            current,
            retention_days=30,
            retention_count=0,
            dry_run=False,
            now=now,
        ):
            assert active.exists()

    assert active.exists()


def test_pruning_removes_one_stale_sidecar(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An expired log with a dead-pid sidecar loses both files."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: False)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    old = _event_log(tmp_path, now - timedelta(days=31), 101)
    current = _event_log(tmp_path, now, 102)
    old_lock = event_log_retention._event_log_lock_path(old)
    old_lock.write_text("", encoding="utf-8")

    with event_log_lifecycle(
        current,
        retention_days=30,
        retention_count=0,
        dry_run=False,
        now=now,
    ):
        pass

    assert not old.exists()
    assert not old_lock.exists()


def test_live_sidecar_blocks_count_retention(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidecar whose pid is live keeps its log above the count cap."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: True)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    active = _event_log(tmp_path, now - timedelta(days=3), 101)
    current = _event_log(tmp_path, now, 102)
    event_log_retention._event_log_lock_path(active).write_text("", encoding="utf-8")

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=1,
        dry_run=False,
        now=now,
    ):
        pass

    assert active.exists()


def test_held_cleanup_lock_does_not_block_lifecycle(tmp_path: Path) -> None:
    """A peer cleaner causes cleanup to be skipped without delaying dispatch."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    cleanup_lock = tmp_path / event_log_retention._RETENTION_LOCK_NAME

    with real_file_lock(cleanup_lock, require_exclusive=True):
        started = monotonic()
        with event_log_lifecycle(
            current,
            retention_days=30,
            retention_count=100,
            dry_run=False,
            now=now,
        ):
            elapsed = monotonic() - started

    assert elapsed < 1


def test_active_logs_can_temporarily_exceed_count_limit(tmp_path: Path) -> None:
    """Concurrent active logs are preserved even when the cap is exceeded."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    active_one = _event_log(tmp_path, now - timedelta(days=3), 101)
    active_two = _event_log(tmp_path, now - timedelta(days=2), 102)
    current = _event_log(tmp_path, now, 103)

    with event_log_lifecycle(
        active_one,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=now,
    ):
        with event_log_lifecycle(
            active_two,
            retention_days=0,
            retention_count=0,
            dry_run=False,
            now=now,
        ):
            with event_log_lifecycle(
                current,
                retention_days=0,
                retention_count=1,
                dry_run=False,
                now=now,
            ):
                pass

    assert active_one.exists()
    assert active_two.exists()
    assert current.exists()


def test_dry_run_previews_removal_without_unlinking(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Dry-run retention logs prospective removals but preserves files."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    old = _event_log(tmp_path, now - timedelta(days=31), 101)
    current = _event_log(tmp_path, now, 102)

    with caplog.at_level("INFO", logger=event_log_retention.LOG.name):
        with event_log_lifecycle(
            current,
            retention_days=30,
            retention_count=0,
            dry_run=True,
            now=now,
        ):
            pass

    assert old.exists()
    assert any("[dry-run] would remove" in record.message for record in caplog.records)


def test_unlink_failure_is_logged_and_lifecycle_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed unlink does not prevent later candidates from being removed."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    first = _event_log(tmp_path, now - timedelta(days=32), 101)
    second = _event_log(tmp_path, now - timedelta(days=31), 102)
    current = _event_log(tmp_path, now, 103)
    original_unlink = event_log_retention._unlink_event_log

    def unlink(handle: EventLogHandle, log: event_log_retention._EventLog) -> None:
        if log.path == first:
            raise OSError("simulated unlink failure")
        original_unlink(handle, log)

    monkeypatch.setattr(event_log_retention, "_unlink_event_log", unlink)
    with caplog.at_level("WARNING", logger=event_log_retention.LOG.name):
        with event_log_lifecycle(
            current,
            retention_days=30,
            retention_count=0,
            dry_run=False,
            now=now,
        ):
            pass

    assert first.exists()
    assert not second.exists()
    assert any("cleanup failed" in record.message for record in caplog.records)


def test_current_lock_failure_is_nonfatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failure to acquire the current lock only warns and yields."""

    def unavailable(self: EventLogHandle, name: str, *, blocking: bool) -> None:
        del self, name, blocking
        raise LockUnavailableError("simulated lock failure")

    monkeypatch.setattr(EventLogHandle, "lock", unavailable)
    with caplog.at_level("WARNING", logger=event_log_retention.LOG.name):
        with event_log_lifecycle(
            tmp_path / "pipeline-events-20260131T000000Z-101.jsonl",
            retention_days=30,
            retention_count=100,
            dry_run=False,
        ):
            pass

    assert any("candidate is unavailable" in record.message for record in caplog.records)


def test_cleanup_lock_failure_is_nonfatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Failure to acquire the directory cleanup lock preserves the files."""
    old = _event_log(tmp_path, datetime(2025, 1, 1, tzinfo=UTC), 101)
    real_lock = EventLogHandle.lock

    @contextmanager
    def fail_cleanup_lock(handle: EventLogHandle, name: str, *, blocking: bool) -> Iterator[None]:
        if name == event_log_retention._RETENTION_LOCK_NAME:
            raise LockUnavailableError("simulated cleanup lock failure")
        with real_lock(handle, name, blocking=blocking):
            yield

    monkeypatch.setattr(EventLogHandle, "lock", fail_cleanup_lock)
    with caplog.at_level("WARNING", logger=event_log_retention.LOG.name):
        candidate = EventLogCandidate(
            path=tmp_path / "pipeline-events-20260131T000000Z-102.jsonl",
            private_root=tmp_path,
        )
        with open_event_log_handle(candidate) as handle:
            event_log_retention._cleanup_event_logs(
                handle,
                retention_days=30,
                retention_count=0,
                dry_run=False,
                now=datetime(2026, 1, 31, tzinfo=UTC),
            )

    assert old.exists()
    assert any("cleanup skipped" in record.message for record in caplog.records)


def test_zero_limits_disable_cleanup(tmp_path: Path) -> None:
    """Zero disables both retention dimensions without deleting logs."""
    old = _event_log(tmp_path, datetime(2025, 1, 1, tzinfo=UTC), 101)
    current = _event_log(tmp_path, datetime(2026, 1, 31, tzinfo=UTC), 102)

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=datetime(2026, 1, 31, tzinfo=UTC),
    ):
        pass

    assert old.exists()


def test_lifecycle_handle_survives_parent_replacement(tmp_path: Path) -> None:
    """A bound handle survives replacement of an intermediate component."""
    namespace = tmp_path / "namespace"
    original = namespace / "selected"
    original.mkdir(parents=True, mode=0o700)
    current = original / "pipeline-events-20260131T000000Z-102.jsonl"
    moved = tmp_path / "namespace-moved"
    attacker = tmp_path / "attacker"
    (attacker / "selected").mkdir(parents=True, mode=0o700)

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
    ) as handle:
        assert handle is not None
        coordinator = SimpleNamespace(
            config=SimpleNamespace(
                event_log_path=current,
                event_log_handle=handle,
                event_log_max_bytes=50 * 1024 * 1024,
                event_log_keep_rotated=3,
            ),
            event_log=[],
            _event_log_disabled=False,
        )
        namespace.rename(moved)
        namespace.symlink_to(attacker, target_is_directory=True)
        record_event(
            coordinator,
            "probe",
            now_fn=lambda: 0.0,
            logger=logging.getLogger(__name__),
        )

    record = json.loads((moved / "selected" / current.name).read_text(encoding="utf-8"))
    assert record["event"] == "probe"
    assert not (attacker / "selected" / current.name).exists()


def test_size_cap_rotates_active_log_and_keeps_bounded_siblings(tmp_path: Path) -> None:
    """Appends rotate the active log at the cap and keep at most N siblings."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    limit = 40
    lines = [f'{{"event": "e{i}", "pad": "xxxxxxxxxxxxxxxx"}}\n' for i in range(12)]

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        rotate_bytes=limit,
        rotate_count=2,
    ) as handle:
        assert handle is not None
        for line in lines:
            handle.append_line(line)
        handled_names = set(handle.names())

    active = [name for name in handled_names if name == current.name]
    rotated = sorted(
        name
        for name in handled_names
        if name.startswith(current.name + ".") and name.endswith(".jsonl")
    )
    assert active == [current.name]
    assert len(rotated) == 2
    # The newest line is in the fresh active file. The cap is a rotation
    # threshold, so the active file holds at most the one line just written.
    assert current.read_text(encoding="utf-8") == lines[-1]
    # Retained files hold only contiguous newest lines, each exactly once.
    retained = "".join(
        (tmp_path / name).read_text(encoding="utf-8") for name in [*rotated, *active]
    )
    surviving = [line for line in lines if line in retained]
    assert surviving == lines[-len(surviving) :]
    assert len(surviving) > 0
    for line in surviving:
        assert retained.count(line) == 1


def test_append_below_size_cap_does_not_rotate(tmp_path: Path) -> None:
    """A small append stays in the active log without a rotated sibling."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        rotate_bytes=1024,
        rotate_count=2,
    ) as handle:
        assert handle is not None
        handle.append_line("{}\n")

    assert current.read_text(encoding="utf-8") == "{}\n"
    assert not [
        name
        for name in (entry.name for entry in tmp_path.iterdir())
        if name.startswith(current.name + ".")
    ]


def test_clean_exit_removes_run_lock_file_and_prunes_stale_siblings(tmp_path: Path) -> None:
    """A clean exit removes the run lock and stale rotated siblings only."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    # Older runs' rotated siblings: same active name, out-of-count indices.
    stale = [
        tmp_path / f"{current.name}.2025010{day}T000000Z-100.{index}.jsonl"
        for day in (1, 2, 3)
        for index in (7,)
    ]
    for path in stale:
        path.write_text("{}\n", encoding="utf-8")
    run_lock = event_log_retention._event_log_lock_path(current)

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        rotate_bytes=1024,
        rotate_count=2,
    ) as handle:
        assert handle is not None
        assert run_lock.exists()
        assert all(path.exists() for path in stale)

    assert not run_lock.exists()
    assert sum(1 for path in stale if path.exists()) == 2
    assert current.exists()


def test_clean_exit_retains_locked_active_log(tmp_path: Path) -> None:
    """A rotated sibling that another run holds stays on disk after exit."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    other = tmp_path / "pipeline-events-20260131T000000Z-101.jsonl"
    other.write_text('{"event": "peer"}\n', encoding="utf-8")
    other_lock = event_log_retention._event_log_lock_path(other)

    with event_log_lifecycle(
        other,
        retention_days=0,
        retention_count=0,
        dry_run=False,
    ):
        with event_log_lifecycle(
            current,
            retention_days=0,
            retention_count=0,
            dry_run=False,
            rotate_bytes=1024,
            rotate_count=2,
        ):
            assert other_lock.exists()

        assert other.exists()


def test_terminal_summary_lands_in_a_retained_file_after_rotation(tmp_path: Path) -> None:
    """A rotation near exit keeps the final summary in a retained file."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    noisy = [f'{{"event": "metrics_snapshot", "n": {i}}}\n' for i in range(8)]
    terminal = '{"event": "terminal_timing_summary", "done": 1}\n'

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        rotate_bytes=40,
        rotate_count=2,
    ) as handle:
        assert handle is not None
        for line in noisy:
            handle.append_line(line)
        handle.append_line(terminal)

    retained = "".join(
        path.read_text(encoding="utf-8")
        for path in sorted(tmp_path.iterdir())
        if path.is_file() and path.name.endswith(".jsonl")
    )
    assert terminal in retained


def test_dry_run_keeps_run_lock_file(tmp_path: Path) -> None:
    """A dry run previews lock cleanup without unlinking the lock."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    run_lock = event_log_retention._event_log_lock_path(current)

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=True,
    ):
        assert run_lock.exists()

    assert run_lock.exists()


def test_rotation_failure_is_logged_and_append_continues(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed rotation keeps the active log usable and warns once."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    current.write_text("", encoding="utf-8")
    monkeypatch.setattr(
        EventLogHandle,
        "_rotate_locked",
        lambda self: (_ for _ in ()).throw(OSError("simulated rotation failure")),
    )

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        rotate_bytes=1,
        rotate_count=2,
    ) as handle:
        assert handle is not None
        with caplog.at_level("WARNING", logger="hephaestus.automation.pipeline.coordinator"):
            handle.append_line("{}\n")
            handle.append_line("{}\n")

    assert current.read_text(encoding="utf-8") == "{}\n{}\n"
    assert any("rotation" in record.message for record in caplog.records)


def test_transient_handles_preserve_fixed_second_rotations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient writers derive unique rotation names from existing siblings."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"

    class FixedDatetime:
        @classmethod
        def now(cls, timezone: object) -> datetime:
            assert timezone is UTC
            return datetime(2026, 1, 31, tzinfo=UTC)

    monkeypatch.setattr(event_log_io, "datetime", FixedDatetime)
    coordinator = SimpleNamespace(
        config=SimpleNamespace(
            event_log_path=current,
            event_log_handle=None,
            event_log_max_bytes=1,
            event_log_keep_rotated=3,
        ),
        event_log=[],
        _event_log_disabled=False,
    )
    for index in range(3):
        record_event(
            coordinator,
            f"record-{index}",
            now_fn=lambda: 0.0,
            logger=logging.getLogger(__name__),
        )

    rotated = sorted(tmp_path.glob(f"{current.name}.*.jsonl"))
    assert len(rotated) == 2
    assert sorted(json.loads(path.read_text(encoding="utf-8"))["event"] for path in rotated) == [
        "record-0",
        "record-1",
    ]
    assert json.loads(current.read_text(encoding="utf-8"))["event"] == "record-2"


def test_rotation_serializes_two_writers_on_stable_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second writer cannot append between a peer's rotation and append."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    current.write_text("record-0\n", encoding="utf-8")
    candidate = EventLogCandidate(path=current, private_root=tmp_path)
    first_rotated = Event()
    allow_first_append = Event()
    second_appended = Event()
    errors: list[Exception] = []

    with ExitStack() as stack:
        first = stack.enter_context(
            open_event_log_handle(candidate, rotate_bytes=1, rotate_count=4)
        )
        second = stack.enter_context(
            open_event_log_handle(candidate, rotate_bytes=1, rotate_count=4)
        )
        original_rotate = first._rotate_locked
        original_second_write = second._write_line

        def paused_rotate() -> bool:
            rotated = original_rotate()
            first_rotated.set()
            assert allow_first_append.wait(timeout=5)
            return rotated

        def observed_second_write(descriptor: int, line: str) -> None:
            second_appended.set()
            original_second_write(descriptor, line)

        monkeypatch.setattr(first, "_rotate_locked", paused_rotate)
        monkeypatch.setattr(second, "_write_line", observed_second_write)

        def append(handle: EventLogHandle, line: str) -> None:
            try:
                handle.append_line(line)
            except Exception as exc:  # pragma: no cover - reported by assertions
                errors.append(exc)

        first_writer = Thread(target=append, args=(first, "record-1\n"))
        second_writer = Thread(target=append, args=(second, "record-2\n"))
        first_writer.start()
        assert first_rotated.wait(timeout=5)
        second_writer.start()
        overlapped = second_appended.wait(timeout=0.5)
        allow_first_append.set()
        first_writer.join(timeout=5)
        second_writer.join(timeout=5)

        assert not first_writer.is_alive()
        assert not second_writer.is_alive()
        assert not errors
        assert not overlapped

    rotated = sorted(
        tmp_path.glob(f"{current.name}.*.jsonl"),
        key=lambda path: int(path.name.rsplit(".", 2)[1]),
    )
    retained = [*(path.read_text(encoding="utf-8") for path in rotated), current.read_text()]
    assert retained == ["record-0\n", "record-1\n", "record-2\n"]


def test_lifecycle_lock_allows_cross_thread_appends(tmp_path: Path) -> None:
    """A worker thread can append while another thread owns the lifecycle."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    candidate = EventLogCandidate(path=current, private_root=tmp_path)
    appended = Event()
    errors: list[Exception] = []

    with ExitStack() as stack:
        handle = stack.enter_context(
            open_event_log_handle(candidate, rotate_bytes=1024, rotate_count=2)
        )
        with event_log_lifecycle(
            current,
            retention_days=0,
            retention_count=0,
            dry_run=False,
            rotate_bytes=1024,
            rotate_count=2,
        ):

            def append() -> None:
                try:
                    handle.append_line("worker\n")
                except Exception as exc:  # pragma: no cover - reported by assertions
                    errors.append(exc)
                else:
                    appended.set()

            worker = Thread(target=append)
            worker.start()
            appended_while_open = appended.wait(timeout=0.5)

        worker.join(timeout=5)
    assert not worker.is_alive()
    assert not errors
    assert appended_while_open
    assert current.read_text(encoding="utf-8") == "worker\n"


@pytest.mark.parametrize("rollback_fails", [False, True], ids=["rollback", "rollback-failure"])
def test_partial_write_rolls_back_without_unlocked_duplicate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    rollback_fails: bool,
) -> None:
    """A failed partial append never retries a duplicate outside the lock."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    current.write_text("record-0\n", encoding="utf-8")
    real_write = os.write
    writes = 0

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        rotate_bytes=1,
        rotate_count=2,
    ) as handle:
        assert handle is not None

        def partial_write_then_fail(descriptor: int, data: bytes) -> int:
            nonlocal writes
            writes += 1
            if writes == 1:
                return real_write(descriptor, data[:5])
            if writes == 2:
                raise OSError("simulated partial append failure")
            return real_write(descriptor, data)

        monkeypatch.setattr(os, "write", partial_write_then_fail)
        if rollback_fails:
            monkeypatch.setattr(
                os,
                "ftruncate",
                lambda descriptor, length: (_ for _ in ()).throw(
                    OSError("simulated rollback failure")
                ),
            )
        with caplog.at_level("WARNING", logger=event_log_io.LOG.name):
            with pytest.raises(OSError, match="simulated partial append failure"):
                handle.append_line("record-1\n")

    rotated = list(tmp_path.glob(f"{current.name}.*.jsonl"))
    assert len(rotated) == 1
    assert rotated[0].read_text(encoding="utf-8") == "record-0\n"
    assert current.read_bytes() == (b"recor" if rollback_fails else b"")
    assert ("append rollback failed" in caplog.text) is rollback_fails


def test_event_log_capability_requires_directory_relative_rename(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hosts without descriptor-relative rename cannot use rotating logs."""
    supported = set(os.supports_dir_fd)
    monkeypatch.setattr(os, "supports_dir_fd", supported - {os.rename})

    assert not event_log_io.event_log_io_supported()


@pytest.mark.parametrize("rename_behavior", ["error", "noop"])
def test_probe_requires_effective_directory_relative_rename(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rename_behavior: str,
) -> None:
    """The admission probe rejects failed and no-op descriptor-relative renames."""
    current = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"

    def unsupported_rename(*args: object, **kwargs: object) -> None:
        del args, kwargs
        if rename_behavior == "error":
            raise OSError(ENOTSUP, "simulated unsupported rename")

    supported = set(os.supports_dir_fd)
    supported.discard(os.rename)
    supported.add(unsupported_rename)
    monkeypatch.setattr(os, "supports_dir_fd", supported)
    monkeypatch.setattr(os, "rename", unsupported_rename)
    with open_event_log_handle(EventLogCandidate(path=current, private_root=tmp_path)) as handle:
        with pytest.raises(OSError):
            handle.probe_write()

    assert list(tmp_path.iterdir()) == []


def _orphan_sidecar(directory: Path, timestamp: datetime, pid: int) -> Path:
    """Create a sidecar-shaped file with no matching log."""
    sidecar = directory / (
        f".pipeline-events-{timestamp.strftime('%Y%m%dT%H%M%SZ')}-{pid}.jsonl.lock"
    )
    sidecar.write_text("", encoding="utf-8")
    return sidecar


def test_orphan_sidecar_sweep_unlinks_dead_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidecar with no log and a dead pid is removed."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: False)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    orphan = _orphan_sidecar(tmp_path, now - timedelta(days=40), 101)

    with event_log_lifecycle(
        current, retention_days=0, retention_count=100, dry_run=False, now=now
    ):
        pass

    assert not orphan.exists()


def test_orphan_sidecar_sweep_skips_live_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidecar whose pid is live is never removed."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: True)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    orphan = _orphan_sidecar(tmp_path, now - timedelta(days=40), 101)

    with event_log_lifecycle(
        current, retention_days=0, retention_count=100, dry_run=False, now=now
    ):
        pass

    assert orphan.exists()


def test_orphan_sidecar_sweep_skips_sidecar_with_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sidecar with a matching log belongs to the prune passes."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: False)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    kept = _event_log(tmp_path, now - timedelta(days=1), 101)
    sidecar = event_log_retention._event_log_lock_path(kept)
    sidecar.write_text("", encoding="utf-8")

    with event_log_lifecycle(
        current, retention_days=0, retention_count=100, dry_run=False, now=now
    ):
        pass

    assert kept.exists()
    assert sidecar.exists()


def test_orphan_sidecar_sweep_never_touches_retention_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The retention-lock name does not match the sidecar shape."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: False)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    retention_lock = tmp_path / event_log_retention._RETENTION_LOCK_NAME
    retention_lock.write_text("", encoding="utf-8")

    with event_log_lifecycle(
        current, retention_days=0, retention_count=100, dry_run=False, now=now
    ):
        pass

    assert retention_lock.exists()


def test_orphan_sidecar_sweep_dry_run_preserves_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dry run reports the sidecar without removing it."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: False)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    orphan = _orphan_sidecar(tmp_path, now - timedelta(days=40), 101)

    with event_log_lifecycle(current, retention_days=0, retention_count=100, dry_run=True, now=now):
        pass

    assert orphan.exists()


def test_orphan_sidecar_sweep_is_disabled_when_both_limits_are_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both zero limits disable retention and the orphan sweep."""
    monkeypatch.setattr(event_log_retention, "_pid_running", lambda pid: False)
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = _event_log(tmp_path, now, 102)
    orphan = _orphan_sidecar(tmp_path, now - timedelta(days=40), 101)

    with event_log_lifecycle(current, retention_days=0, retention_count=0, dry_run=False, now=now):
        pass

    assert orphan.exists()


def test_shared_candidate_claims_without_flock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared candidate claims with an exclusive create and never locks."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = tmp_path / f"pipeline-events-{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}.jsonl"
    candidate = EventLogCandidate(path=current, private_root=tmp_path, exclusive_claim=True)
    sidecar = event_log_retention._event_log_lock_path(current)

    class _NoFlock:
        def flock(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("a shared root must not call flock")

    monkeypatch.setattr(event_log_io, "fcntl", _NoFlock())

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=now,
        candidates=(candidate,),
    ) as handle:
        assert handle is not None
        assert sidecar.is_file()
        handle.append_line('{"event":"probe"}\n')

    assert not sidecar.exists()


def test_shared_candidate_rejects_an_existing_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An existing sidecar makes the exclusive-create candidate unavailable."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    current = tmp_path / f"pipeline-events-{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}.jsonl"
    candidate = EventLogCandidate(path=current, private_root=tmp_path, exclusive_claim=True)
    event_log_retention._event_log_lock_path(current).write_text("", encoding="utf-8")

    with event_log_lifecycle(
        current,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=now,
        candidates=(candidate,),
    ) as handle:
        assert handle is None


def test_lock_admission_is_required_only_for_the_flock_posture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host without fcntl keeps the descriptor path for shared candidates."""
    now = datetime(2026, 1, 31, tzinfo=UTC)
    monkeypatch.setattr(event_log_io, "fcntl", None)
    assert event_log_io.event_log_io_supported() is True
    assert event_log_io.event_log_locking_supported() is False

    local = tmp_path / f"pipeline-events-{now.strftime('%Y%m%dT%H%M%SZ')}-{os.getpid()}.jsonl"
    with event_log_lifecycle(
        local, retention_days=0, retention_count=0, dry_run=False, now=now
    ) as handle:
        assert handle is None

    shared = EventLogCandidate(path=local, private_root=tmp_path, exclusive_claim=True)
    with event_log_lifecycle(
        local,
        retention_days=0,
        retention_count=0,
        dry_run=False,
        now=now,
        candidates=(shared,),
    ) as handle:
        assert handle is not None
