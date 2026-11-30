"""Filesystem-boundary tests for the tracked Codex adapter release catalog."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    CATALOG_FILENAME,
    CodexAdapterDistributionError,
    canonical_json,
    load_release_catalog,
)

_CATALOG_PATH = Path(__file__).parents[2] / "hephaestus" / "automation" / CATALOG_FILENAME


def test_tracked_catalog_loads_from_the_package_directory() -> None:
    """Verify that tracked catalog loads from the package directory."""
    catalog = load_release_catalog()
    assert catalog.podman.version == "v5.8.2"
    assert catalog.machine_image.version == "v5.8.2"
    assert canonical_json(catalog.to_mapping()) == _CATALOG_PATH.read_bytes()


def test_catalog_loader_rejects_a_noncanonical_copy(tmp_path: Path) -> None:
    """Verify that catalog loader rejects a noncanonical copy."""
    raw = json.loads(_CATALOG_PATH.read_bytes())
    candidate = tmp_path / "catalog.json"
    candidate.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    with pytest.raises(CodexAdapterDistributionError):
        load_release_catalog(candidate)


def test_catalog_loader_rejects_a_missing_path(tmp_path: Path) -> None:
    """Verify that catalog loader rejects a missing path."""
    with pytest.raises(CodexAdapterDistributionError):
        load_release_catalog(tmp_path / "absent.json")
