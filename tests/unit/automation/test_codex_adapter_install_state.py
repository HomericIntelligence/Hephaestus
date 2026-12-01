"""Behavior tests for the Codex adapter install-state store."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

import hephaestus.io.utils as io_utils
from hephaestus.automation.codex_adapter_distribution import (
    MAX_JOURNAL_RECORDS,
    InstallStateBusyError,
    InstallStateIntegrityError,
    InstallStateRecord,
    InstallStateStore,
    InstallStateValidationError,
    canonical_json,
)
from hephaestus.io.utils import write_secure
from hephaestus.utils.file_lock import file_lock

_RELEASE_A = "release-A"
_RELEASE_B = "release-B"
_DIGEST_A = "a" * 64
_DIGEST_B = "b" * 64
_MACHINE_A = "hephaestus-codex-" + "a" * 64
_MACHINE_B = "hephaestus-codex-" + "b" * 64


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "install-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    return root


def _record(release_id: str, digest: str, machine: str) -> InstallStateRecord:
    return InstallStateRecord(
        schema_version=1,
        release_id=release_id,
        release_manifest_sha256=digest,
        machine_name=machine,
        podman_ownership="release-owned",
        release_directory=f"/opt/hephaestus-codex/{release_id}",
    )


def _record_a() -> InstallStateRecord:
    return _record(_RELEASE_A, _DIGEST_A, _MACHINE_A)


def _record_b() -> InstallStateRecord:
    return _record(_RELEASE_B, _DIGEST_B, _MACHINE_B)


def _store(root: Path, **kwargs: Any) -> InstallStateStore:
    return InstallStateStore(root, lock_timeout_seconds=0.01, **kwargs)


def test_symlinked_state_root_is_rejected(tmp_path: Path) -> None:
    """Verify that a symlinked state directory is refused."""
    root = _root(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    (root / "state").symlink_to(outside, target_is_directory=True)
    with pytest.raises(InstallStateValidationError):
        _store(root).initialize()
    assert list(outside.iterdir()) == []


def test_symlinked_install_root_is_rejected(tmp_path: Path) -> None:
    """Verify that a symlinked install root is refused without writing through it."""
    real_root = _root(tmp_path)
    link = tmp_path / "install-link"
    link.symlink_to(real_root, target_is_directory=True)
    with pytest.raises(InstallStateValidationError):
        _store(link).initialize()
    assert list(real_root.iterdir()) == []


def test_state_directory_wrong_mode_is_rejected(tmp_path: Path) -> None:
    """Verify that a state directory with broad mode is refused."""
    root = _root(tmp_path)
    state_dir = root / "state"
    state_dir.mkdir(mode=0o700)
    os.chmod(state_dir, 0o755)
    with pytest.raises(InstallStateValidationError):
        _store(root).initialize()


def test_state_directory_wrong_owner_is_rejected(tmp_path: Path) -> None:
    """Verify that a state directory owned by another user is refused."""
    root = _root(tmp_path)
    state_dir = root / "state"
    state_dir.mkdir(mode=0o700)
    os.chmod(state_dir, 0o700)
    other_uid = os.getuid() + 1
    with pytest.raises(InstallStateValidationError):
        _store(root, uid=other_uid).initialize()


def test_file_with_broad_mode_is_rejected(tmp_path: Path) -> None:
    """Verify that a state file with broad permissions is refused."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    active = store.active_path
    write_secure(active, canonical_json(_record_a().to_mapping()).decode(), permissions=0o644)
    with pytest.raises(InstallStateValidationError):
        store.load_active()


def test_symlinked_active_file_is_not_followed(tmp_path: Path) -> None:
    """Verify that a symlinked active record is refused on read."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    outside = tmp_path / "outside-active.json"
    write_secure(outside, canonical_json(_record_a().to_mapping()).decode(), permissions=0o600)
    store.active_path.symlink_to(outside)
    with pytest.raises(InstallStateValidationError):
        store.load_active()


def test_locked_store_fails_with_clear_error(tmp_path: Path) -> None:
    """Verify that a held lock produces a busy error after a bounded wait."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    with file_lock(store.lock_path, blocking=False, require_exclusive=True):
        with pytest.raises(InstallStateBusyError):
            store.load_active()


def test_interrupted_write_preserves_prior_record(tmp_path: Path) -> None:
    """Verify that a failed atomic write does not damage the active record."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    store.write_active(_record_a())

    def _fail_replace(*args: object, **kwargs: object) -> None:
        raise OSError("interrupted write")

    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(io_utils.os, "replace", _fail_replace)
        with pytest.raises(OSError):
            store.write_active(_record_b())
    finally:
        monkeypatch.undo()
    assert store.load_active() == _record_a()


def test_prior_active_record_is_retained_across_promotion(tmp_path: Path) -> None:
    """Verify that promotion retains the former active record for recovery."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    assert store.load_active() is None
    assert store.load_prior_active() is None

    store.write_active(_record_a())
    store.write_active(_record_b())

    assert store.load_active() == _record_b()
    assert store.load_prior_active() == _record_a()
    phases = [entry.phase for entry in store.read_journal()]
    assert phases == ["active", "active"]


def test_journal_records_are_ordered(tmp_path: Path) -> None:
    """Verify that journal entries carry consecutive sequence numbers."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    store.append_journal("prepare", "podman")
    store.append_journal("candidate", "machine")
    store.append_journal("activate", "release-A")

    entries = store.read_journal()
    assert [entry.sequence for entry in entries] == [0, 1, 2]
    assert [entry.detail for entry in entries] == ["podman", "machine", "release-A"]


def test_journal_rejects_out_of_order_records(tmp_path: Path) -> None:
    """Verify that a reordered journal is rejected and reported as degraded."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    store.append_journal("prepare", "podman")
    store.append_journal("activate", "release-A")

    reversed_entries = list(reversed(store.read_journal()))
    tampered = [entry.to_mapping() for entry in reversed_entries]
    write_secure(store.journal_path, canonical_json(tampered).decode(), permissions=0o600)

    with pytest.raises(InstallStateIntegrityError):
        store.read_journal()
    assert "journal_invalid" in store.diagnose().reasons


def test_journal_rejects_more_than_bounded_records(tmp_path: Path) -> None:
    """Verify that a journal with too many records is refused."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    oversized = [
        {
            "sequence": index,
            "phase": "prepare",
            "detail": "podman",
        }
        for index in range(MAX_JOURNAL_RECORDS + 1)
    ]
    write_secure(store.journal_path, canonical_json(oversized).decode(), permissions=0o600)
    with pytest.raises(InstallStateIntegrityError):
        store.read_journal()


def test_maximum_length_journal_records_stay_readable(tmp_path: Path) -> None:
    """Verify that the record bound never produces a journal the store rejects."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    phase = "p" * 128
    detail = "d" * 512
    for _ in range(MAX_JOURNAL_RECORDS):
        store.append_journal(phase, detail)
    entries = store.read_journal()
    assert len(entries) == MAX_JOURNAL_RECORDS
    assert entries[-1].phase == phase
    assert entries[-1].detail == detail


def test_journal_rejects_noncanonical_line(tmp_path: Path) -> None:
    """Verify that a journal must use deterministic JSON encoding."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    write_secure(
        store.journal_path,
        b'[{ "sequence": 0, "phase": "prepare", "detail": "podman"}]'.decode(),
        permissions=0o600,
    )
    with pytest.raises(InstallStateIntegrityError):
        store.read_journal()
    assert "journal_invalid" in store.diagnose().reasons


def test_diagnostics_report_degraded_state_without_mutating(tmp_path: Path) -> None:
    """Verify that diagnostics describe a bad state without changing it."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    store.write_active(_record_a())
    write_secure(
        store.active_path,
        b'{ "schema_version": 1 }'.decode(),
        permissions=0o600,
    )

    def _snapshot() -> dict[str, tuple[int, bytes | None]]:
        result: dict[str, tuple[int, bytes | None]] = {"root": root.lstat().st_mode}
        for path in store.paths():
            if path.is_symlink() or path.exists():
                content = path.read_bytes() if path.is_file() and not path.is_symlink() else None
                result[str(path)] = (path.lstat().st_mode, content)
        return result

    before = _snapshot()
    diagnostic = store.diagnose()
    after = _snapshot()

    assert diagnostic.degraded is True
    assert "active_invalid" in diagnostic.reasons
    assert before == after


def test_diagnostics_on_absent_state_create_nothing(tmp_path: Path) -> None:
    """Verify that a clean host diagnosis does not create state files."""
    root = _root(tmp_path)
    store = _store(root)
    diagnostic = store.diagnose()

    assert diagnostic.degraded is False
    assert diagnostic.state_dir_present is False
    assert diagnostic.active_present is False
    assert list(root.iterdir()) == []


def test_diagnostics_report_prior_without_active(tmp_path: Path) -> None:
    """Verify that a retained record without an active record is degraded."""
    root = _root(tmp_path)
    store = _store(root)
    store.initialize()
    write_secure(
        store.prior_active_path,
        canonical_json(_record_a().to_mapping()).decode(),
        permissions=0o600,
    )
    diagnostic = store.diagnose()
    assert "prior_without_active" in diagnostic.reasons


def test_install_state_record_rejects_unknown_field() -> None:
    """Verify that an install-state record accepts only its declared fields."""
    raw = _record_a().to_mapping()
    raw["unexpected"] = "value"
    with pytest.raises(InstallStateValidationError):
        InstallStateRecord.from_mapping(raw)
