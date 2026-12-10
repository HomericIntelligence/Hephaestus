"""Tests for safe writer-receipt failure metadata."""

import os
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace

import pytest

from hephaestus.git import source_worktree
from hephaestus.git.source_worktree import SourceWorkspaceError
from hephaestus.git.worktree_manager import WorktreeCreationReceiptError
from hephaestus.git.worktree_receipt import (
    WorktreeReceiptDiagnostic,
    WorktreeReceiptDisposition,
)


def test_legacy_receipt_error_defaults_to_operational() -> None:
    """Old producers retain their message and recovery without a diagnostic."""
    recovery: dict[str, object] = {"source_workspace_path": "/private/example"}
    error = WorktreeCreationReceiptError("legacy detail", recovery=recovery)

    assert str(error) == "legacy detail"
    assert error.recovery is recovery
    assert error.disposition is WorktreeReceiptDisposition.OPERATIONAL
    assert error.diagnostic is None


@pytest.mark.parametrize(
    ("expected", "actual"),
    [
        ("match", "mismatch"),
        ("valid", "invalid"),
        ("main", "3819-auto-impl"),
        ("a" * 40, "b" * 40),
    ],
)
def test_deterministic_receipt_error_retains_safe_metadata(expected: str, actual: str) -> None:
    """Closed tokens, safe branch names, and full commit SHAs can cross boundaries."""
    diagnostic = WorktreeReceiptDiagnostic("writer.branch", expected, actual)
    error = WorktreeCreationReceiptError(
        "private detail",
        disposition=WorktreeReceiptDisposition.DETERMINISTIC,
        diagnostic=diagnostic,
    )

    assert error.disposition is WorktreeReceiptDisposition.DETERMINISTIC
    assert error.diagnostic == diagnostic


@pytest.mark.parametrize(
    "diagnostic",
    [
        None,
        WorktreeReceiptDiagnostic("", "match", "mismatch"),
        WorktreeReceiptDiagnostic("writer.branch", "", "mismatch"),
        WorktreeReceiptDiagnostic("writer.branch", "match", ""),
        WorktreeReceiptDiagnostic("writer branch", "match", "mismatch"),
        WorktreeReceiptDiagnostic("writer.branch", "match", "/private/path"),
        WorktreeReceiptDiagnostic("writer.branch", "https://example.invalid", "mismatch"),
        WorktreeReceiptDiagnostic("writer.branch", "match", "raw agent output"),
        WorktreeReceiptDiagnostic("writer.branch", "match", "secret:value"),
        WorktreeReceiptDiagnostic("receipt.content", "private_key", "secret_token"),
        WorktreeReceiptDiagnostic("writer.branch", "feature/.hidden", "mismatch"),
        WorktreeReceiptDiagnostic("writer.branch", "match", "feature/.hidden"),
    ],
)
def test_receipt_diagnostic_rejects_unsafe_values(
    diagnostic: WorktreeReceiptDiagnostic | None,
) -> None:
    """Incomplete or unsafe deterministic metadata becomes an operational failure."""
    error = WorktreeCreationReceiptError(
        "private detail",
        disposition=WorktreeReceiptDisposition.DETERMINISTIC,
        diagnostic=diagnostic,
    )

    assert error.disposition is WorktreeReceiptDisposition.OPERATIONAL
    assert error.diagnostic is None


def test_receipt_diagnostic_is_immutable() -> None:
    """A producer cannot change validated diagnostic values after construction."""
    diagnostic = WorktreeReceiptDiagnostic("receipt.schema", "closed_schema", "mismatch")

    with pytest.raises(FrozenInstanceError):
        diagnostic.field = "other.field"  # type: ignore[misc]


def _assert_receipt_diagnostic(
    error: SourceWorkspaceError,
    field: str,
    expected: str,
    actual: str,
) -> None:
    assert error.disposition is WorktreeReceiptDisposition.DETERMINISTIC
    assert error.diagnostic == WorktreeReceiptDiagnostic(field, expected, actual)


def test_secure_read_rejects_a_symlinked_parent(tmp_path: Path) -> None:
    """A symlinked evidence directory is deterministic and remains in place."""
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(link / "receipt.json")

    _assert_receipt_diagnostic(captured.value, "evidence.parent_type", "directory", "symlink")
    assert link.is_symlink()
    assert target.is_dir()


def test_secure_read_rejects_a_noncanonical_parent(tmp_path: Path) -> None:
    """A noncanonical lexical parent cannot alias another evidence directory."""
    nested = tmp_path / "nested"
    nested.mkdir()

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(nested / ".." / "receipt.json")

    _assert_receipt_diagnostic(captured.value, "evidence.parent_path", "canonical", "mismatch")


def test_secure_read_rejects_a_nonregular_file(tmp_path: Path) -> None:
    """A directory is not valid terminal evidence."""
    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(tmp_path)

    _assert_receipt_diagnostic(captured.value, "evidence.file_type", "regular_file", "non_regular")
    assert tmp_path.is_dir()


def test_secure_read_rejects_initial_oversize_without_deleting_evidence(tmp_path: Path) -> None:
    """The initial size check preserves an oversized receipt for investigation."""
    path = tmp_path / "receipt.json"
    content = b"x" * (source_worktree._SOURCE_EVIDENCE_MAX_BYTES + 1)
    path.write_bytes(content)

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(path)

    _assert_receipt_diagnostic(captured.value, "evidence.size", "within_limit", "exceeds_limit")
    assert path.read_bytes() == content


def test_secure_read_rejects_accumulated_oversize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The accumulated read limit also applies when metadata reports a small file."""
    path = tmp_path / "receipt.json"
    path.write_bytes(b"")
    monkeypatch.setattr(
        os,
        "read",
        lambda _descriptor, _size: b"x" * (source_worktree._SOURCE_EVIDENCE_MAX_BYTES + 1),
    )

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(path)

    _assert_receipt_diagnostic(captured.value, "evidence.size", "within_limit", "exceeds_limit")
    assert path.exists()


@pytest.mark.parametrize("flag", ["O_NOFOLLOW", "O_NONBLOCK"])
def test_secure_read_unavailable_flags_are_operational(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    """Missing platform flags never become a deterministic evidence verdict."""
    monkeypatch.setattr(os, flag, 0)

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(tmp_path / "receipt.json")

    assert captured.value.disposition is WorktreeReceiptDisposition.OPERATIONAL
    assert captured.value.diagnostic is None


@pytest.mark.parametrize("operation", ["open", "read", "fstat", "lstat", "close"])
def test_secure_read_os_failures_are_operational(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    """Open, read, metadata, and close failures retain operational retry semantics."""
    path = tmp_path / "receipt.json"
    path.write_bytes(b"{}")
    if operation == "lstat":
        monkeypatch.setattr(Path, "lstat", lambda _path: (_ for _ in ()).throw(OSError("private")))
    elif operation == "close":
        real_close = os.close
        closed: set[int] = set()

        def close_once(descriptor: int) -> None:
            if descriptor not in closed:
                closed.add(descriptor)
                real_close(descriptor)
                raise OSError("private")
            real_close(descriptor)

        monkeypatch.setattr(os, "close", close_once)
    elif operation == "fstat":
        monkeypatch.setattr(
            source_worktree,
            "os",
            SimpleNamespace(
                O_RDONLY=os.O_RDONLY,
                O_NOFOLLOW=os.O_NOFOLLOW,
                O_NONBLOCK=os.O_NONBLOCK,
                open=os.open,
                read=os.read,
                fstat=lambda descriptor: (_ for _ in ()).throw(OSError("private")),
                close=os.close,
            ),
        )
    else:
        monkeypatch.setattr(
            os,
            operation,
            lambda *_args: (_ for _ in ()).throw(OSError("private")),
        )

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(path)

    assert captured.value.disposition is WorktreeReceiptDisposition.OPERATIONAL
    assert captured.value.diagnostic is None
    assert "private" not in str(captured.value.diagnostic)


def test_secure_read_identity_instability_is_operational(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed file during the read is not deterministic receipt corruption."""
    path = tmp_path / "receipt.json"
    path.write_bytes(b"{}")
    real_read = os.read
    changed = False

    def read_then_change(descriptor: int, size: int) -> bytes:
        nonlocal changed
        data = real_read(descriptor, size)
        if data and not changed:
            changed = True
            path.write_bytes(b"{ }")
        return data

    monkeypatch.setattr(os, "read", read_then_change)

    with pytest.raises(SourceWorkspaceError) as captured:
        source_worktree._terminal_read_bytes(path)

    assert captured.value.disposition is WorktreeReceiptDisposition.OPERATIONAL
    assert captured.value.diagnostic is None
    assert path.exists()
