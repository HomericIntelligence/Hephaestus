"""Behavior tests for loading installed macOS V2 adapter evidence."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    InstallStateRecord,
    InstallStateStore,
    canonical_json,
)
from hephaestus.automation.codex_adapter_macos import (
    MacosAdapterEvidenceError,
    load_macos_v2_deployment,
)
from tests.unit.automation.test_codex_adapter_distribution import (
    _catalog_dict,
    _lock_dict,
    _manifest_dict,
)

_ENTRY_POINTS = (
    "[hephaestus.agent_isolation_adapters]\n"
    "podman-applehv = agent_isolation_adapter.applehv:factory\n"
    "podman-linux = agent_isolation_adapter.lifecycle:factory\n"
)


def _fixture(tmp_path: Path) -> tuple[Path, str, str, dict[str, str]]:
    raw_catalog = _catalog_dict()
    raw_manifest = _manifest_dict(raw_catalog)
    release_id = raw_manifest["release_id"]
    root = tmp_path / "install-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    release_root = root / "releases" / release_id
    release_root.mkdir(parents=True, mode=0o700)
    catalog_bytes = canonical_json(raw_catalog)
    manifest_bytes = canonical_json(raw_manifest)
    (release_root / "release-catalog.json").write_bytes(catalog_bytes)
    (release_root / "release-manifest.json").write_bytes(manifest_bytes)
    artifacts = {
        "podman": b"podman-executable",
        "machine": b"machine-image",
        "archive": b"oci-archive",
        "wheel": b"adapter-wheel",
    }
    podman_path = root / "bin" / "podman"
    podman_path.parent.mkdir(parents=True)
    podman_path.write_bytes(artifacts["podman"])
    machine_path = root / "images" / raw_catalog["machine_image"]["asset"]
    machine_path.parent.mkdir(parents=True)
    machine_path.write_bytes(artifacts["machine"])
    archive_path = release_root / raw_manifest["oci_archive_asset"]
    archive_path.write_bytes(artifacts["archive"])
    wheel_path = release_root / raw_manifest["adapter_wheel_asset"]
    wheel_path.write_bytes(artifacts["wheel"])
    raw_lock = _lock_dict(raw_catalog, raw_manifest)
    raw_lock.update(
        {
            "podman_executable_path": str(podman_path),
            "podman_executable_sha256": hashlib.sha256(artifacts["podman"]).hexdigest(),
            "install_state_path": str(root / "state" / "active.json"),
            "install_root": str(release_root),
            "oci_archive_path": str(archive_path),
            "adapter_wheel_path": str(wheel_path),
        }
    )
    lock_bytes = canonical_json(raw_lock)
    lock_path = release_root / "deployment-lock-v2.json"
    lock_path.write_bytes(lock_bytes)
    record = InstallStateRecord(
        schema_version=1,
        release_id=release_id,
        release_manifest_sha256=raw_lock["release_manifest_sha256"],
        machine_name=raw_lock["machine_name"],
        podman_ownership=raw_lock["podman_ownership"],
        release_directory=str(release_root),
    )
    store.write_active(record)
    site_packages = release_root / "venv" / "lib" / "python3.13" / "site-packages"
    package = site_packages / "agent_isolation_adapter"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("# test package\n", encoding="utf-8")
    (package / "applehv.py").write_text("# applehv\n", encoding="utf-8")
    dist_info = site_packages / "hephaestus_agent_isolation_adapter-1.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "entry_points.txt").write_text(_ENTRY_POINTS, encoding="utf-8")
    hashes = {
        "podman": hashlib.sha256(artifacts["podman"]).hexdigest(),
        "machine": hashlib.sha256(artifacts["machine"]).hexdigest(),
        "archive": hashlib.sha256(artifacts["archive"]).hexdigest(),
        "wheel": hashlib.sha256(artifacts["wheel"]).hexdigest(),
    }
    return lock_path, hashlib.sha256(lock_bytes).hexdigest(), release_id, hashes


def test_load_macos_v2_deployment_reconstructs_host_evidence(tmp_path: Path) -> None:
    """The loader binds the installed metadata, artifacts, and entry point."""
    lock_path, lock_digest, release_id, hashes = _fixture(tmp_path)

    deployment = load_macos_v2_deployment(lock_path, lock_digest, "podman-applehv")

    assert deployment.lock_path == lock_path
    assert deployment.lock.release_id == release_id
    assert deployment.install_state.release_id == release_id
    evidence = deployment.evidence
    assert evidence.entry_point_name == "podman-applehv"
    assert evidence.entry_point_module == "agent_isolation_adapter.applehv"
    assert evidence.entry_point_factory == "factory"
    assert evidence.measured_digests == {
        "podman_executable": hashes["podman"],
        "machine_image": hashes["machine"],
        "oci_archive": hashes["archive"],
        "relay_policy": hashlib.sha256(
            canonical_json(deployment.catalog.relay.to_mapping())
        ).hexdigest(),
        "adapter_wheel": hashes["wheel"],
    }
    assert evidence.installed_tree_digest == deployment.lock.adapter_wheel_sha256
    assert set(evidence.installed_tree.files) == {
        "agent_isolation_adapter/__init__.py",
        "agent_isolation_adapter/applehv.py",
    }


def test_load_macos_v2_deployment_rejects_digest_or_metadata_errors(tmp_path: Path) -> None:
    """A digest mismatch or missing entry point fails closed."""
    lock_path, lock_digest, _, _ = _fixture(tmp_path)

    with pytest.raises(MacosAdapterEvidenceError, match="digest"):
        load_macos_v2_deployment(lock_path, "f" * 64, "podman-applehv")
    with pytest.raises(MacosAdapterEvidenceError, match="entry point"):
        load_macos_v2_deployment(lock_path, lock_digest, "podman-unknown")
    lock_path.unlink()
    with pytest.raises(MacosAdapterEvidenceError, match="unavailable"):
        load_macos_v2_deployment(lock_path, lock_digest, "podman-applehv")
