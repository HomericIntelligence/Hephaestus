"""Focused tests for the shared bounded file-identity helper."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast

from hephaestus.io.file_identity import file_identity


def _expected(metadata: os.stat_result) -> tuple[int, ...]:
    return (
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_mode,
        metadata.st_uid,
        metadata.st_nlink,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    )


def test_file_identity_binds_the_eight_agreed_fields(tmp_path: Path) -> None:
    """Return the agreed stat fields in the agreed order."""
    target = tmp_path / "payload.bin"
    target.write_bytes(b"payload")
    metadata = os.lstat(target)
    assert file_identity(metadata) == _expected(metadata)


def test_file_identity_detects_a_size_change(tmp_path: Path) -> None:
    """Identity differs after the file size changes."""
    target = tmp_path / "payload.bin"
    target.write_bytes(b"one")
    before = file_identity(os.lstat(target))
    target.write_bytes(b"a longer value")
    assert file_identity(os.lstat(target)) != before


def test_both_callers_share_the_single_implementation() -> None:
    """Both callers import the one canonical helper."""
    from hephaestus.automation import repository_validation_runtime
    from hephaestus.fleet import build_artifacts

    assert cast(Any, build_artifacts)._fingerprint is file_identity
    assert cast(Any, repository_validation_runtime)._file_identity is file_identity
