"""Opt-in deletion of one run's event-log files on a clean exit (#3825)."""

from __future__ import annotations

from pathlib import Path

import pytest

from hephaestus.automation import event_log_retention
from hephaestus.automation.event_log_retention import event_log_lifecycle


def _run_files(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Create one active log, one rotated sibling, and an unrelated sibling."""
    active = tmp_path / "pipeline-events-20260131T000000Z-102.jsonl"
    rotated = tmp_path / f"{active.name}.20260131T000001Z-102.1.jsonl"
    unrelated = tmp_path / f"{active.name}.notes.jsonl"
    rotated.write_text('{"event": "rotated"}\n', encoding="utf-8")
    unrelated.write_text('{"event": "unrelated"}\n', encoding="utf-8")
    lock = event_log_retention._event_log_lock_path(active)
    return active, rotated, unrelated, lock


def test_delete_run_event_log_files_removes_only_this_run(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Clean-exit deletion removes the active log, rotations, and sidecar lock."""
    active, rotated, unrelated, lock = _run_files(tmp_path)
    delete = getattr(event_log_retention, "delete_run_event_log_files", None)
    assert callable(delete)

    with caplog.at_level("WARNING", logger=event_log_retention.LOG.name):
        with event_log_lifecycle(
            active,
            retention_days=0,
            retention_count=0,
            dry_run=False,
        ) as handle:
            assert handle is not None
            handle.append_line('{"event": "active"}\n')
            assert lock.exists()
            delete(handle, dry_run=False)

    assert not active.exists()
    assert not rotated.exists()
    assert not lock.exists()
    assert unrelated.exists()
    assert not any("lock cleanup skipped" in record.message for record in caplog.records)


def test_delete_run_event_log_files_warns_and_preserves_a_failed_active_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failed active-file unlink is best effort and keeps final pruning enabled."""
    active, _rotated, _unrelated, _lock = _run_files(tmp_path)
    delete = getattr(event_log_retention, "delete_run_event_log_files", None)
    assert callable(delete)

    with caplog.at_level("WARNING", logger=event_log_retention.LOG.name):
        with event_log_lifecycle(
            active,
            retention_days=0,
            retention_count=0,
            dry_run=False,
        ) as handle:
            assert handle is not None
            handle.append_line('{"event": "active"}\n')
            original_unlink = handle.unlink_name

            def fail_active_unlink(name: str) -> None:
                if name == active.name:
                    raise OSError("unlink denied")
                original_unlink(name)

            monkeypatch.setattr(handle, "unlink_name", fail_active_unlink)
            delete(handle, dry_run=False)
            assert not handle.active_deleted

    assert active.exists()
    assert any("event-log deletion failed" in record.message for record in caplog.records)


def test_delete_run_event_log_files_dry_run_preserves_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Dry-run reports deletion without removing any run file."""
    active, rotated, unrelated, lock = _run_files(tmp_path)
    delete = getattr(event_log_retention, "delete_run_event_log_files", None)
    assert callable(delete)

    with caplog.at_level("INFO", logger=event_log_retention.LOG.name):
        with event_log_lifecycle(
            active,
            retention_days=0,
            retention_count=0,
            dry_run=True,
        ) as handle:
            assert handle is not None
            handle.append_line('{"event": "active"}\n')
            delete(handle, dry_run=True)

    assert active.exists()
    assert rotated.exists()
    assert lock.exists()
    assert unrelated.exists()
    assert any("[dry-run] would remove" in record.message for record in caplog.records)
