"""Compatibility re-export for :mod:`hephaestus.automation.node_validator.snapshot`."""

from __future__ import annotations

from hephaestus.automation.node_validator.snapshot import (
    DirectoryBinding,
    PackageSnapshot,
    verify_snapshot_base,
)

__all__ = [
    "DirectoryBinding",
    "PackageSnapshot",
    "verify_snapshot_base",
]
