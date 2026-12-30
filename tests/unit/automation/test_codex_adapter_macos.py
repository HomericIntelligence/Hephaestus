"""Behavior tests for loading installed macOS V2 adapter evidence."""

from __future__ import annotations

import hashlib
import importlib
import os
from pathlib import Path
from typing import Any

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    InstallStateRecord,
    InstallStateStore,
    canonical_json,
)
from hephaestus.automation.codex_adapter_macos import (
    MacosAdapterEvidenceError,
    MacosV2Deployment,
    build_macos_v2_request,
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
_ARTIFACTS = {
    "podman": b"podman-executable",
    "machine": b"machine-image",
    "archive": b"oci-archive",
    "wheel": b"adapter-wheel",
    "codex_artifact": b"codex-executable",
}


def _fixture(tmp_path: Path) -> tuple[MacosV2Deployment, str, dict[str, str]]:
    raw_catalog: dict[str, Any] = _catalog_dict()
    raw_catalog["machine_image"]["sha256"] = hashlib.sha256(_ARTIFACTS["machine"]).hexdigest()
    raw_catalog["oci"]["archive_sha256"] = hashlib.sha256(_ARTIFACTS["archive"]).hexdigest()
    raw_catalog["codex"]["artifact_asset"] = "codex-aarch64-unknown-linux-musl"
    raw_catalog["codex"]["artifact_sha256"] = hashlib.sha256(
        _ARTIFACTS["codex_artifact"]
    ).hexdigest()
    raw_catalog["relay"]["allowed_endpoints"] = ["https://provider.example.invalid/v1"]
    raw_manifest = _manifest_dict(raw_catalog)
    raw_manifest["release_id"] = "codex-adapter-test"
    raw_manifest["adapter_wheel_sha256"] = hashlib.sha256(_ARTIFACTS["wheel"]).hexdigest()
    raw_manifest["codex_artifact_sha256"] = raw_catalog["codex"]["artifact_sha256"]
    release_id = raw_manifest["release_id"]
    root = tmp_path / "install-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    release_root = root / "releases" / release_id
    release_root.mkdir(parents=True, mode=0o700)
    (release_root / "release-catalog.json").write_bytes(canonical_json(raw_catalog))
    (release_root / "release-manifest.json").write_bytes(canonical_json(raw_manifest))
    podman_path = root / "bin" / "podman"
    podman_path.parent.mkdir(parents=True)
    podman_path.write_bytes(_ARTIFACTS["podman"])
    machine_path = root / "images" / raw_catalog["machine_image"]["asset"]
    machine_path.parent.mkdir(parents=True)
    machine_path.write_bytes(_ARTIFACTS["machine"])
    archive_path = release_root / raw_manifest["oci_archive_asset"]
    archive_path.write_bytes(_ARTIFACTS["archive"])
    wheel_path = release_root / raw_manifest["adapter_wheel_asset"]
    wheel_path.write_bytes(_ARTIFACTS["wheel"])
    codex_path = release_root / raw_catalog["codex"]["artifact_asset"]
    codex_path.write_bytes(_ARTIFACTS["codex_artifact"])
    raw_lock = _lock_dict(raw_catalog, raw_manifest)
    archive_digest = hashlib.sha256(_ARTIFACTS["archive"]).hexdigest()
    raw_lock.update(
        {
            "podman_executable_path": str(podman_path),
            "podman_executable_sha256": hashlib.sha256(_ARTIFACTS["podman"]).hexdigest(),
            "install_state_path": str(root / "state" / "active.json"),
            "install_root": str(release_root),
            "oci_archive_path": str(archive_path),
            "oci_loaded_digest": archive_digest,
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
    source_root = (
        Path(__file__).resolve().parents[3]
        / "packages"
        / "hephaestus_agent_isolation_adapter"
        / "src"
        / "agent_isolation_adapter"
    )
    for source in sorted(source_root.glob("*.py")):
        (package / source.name).write_bytes(source.read_bytes())
    dist_info = site_packages / "hephaestus_agent_isolation_adapter-1.0.0.dist-info"
    dist_info.mkdir()
    (dist_info / "entry_points.txt").write_text(_ENTRY_POINTS, encoding="utf-8")
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in _ARTIFACTS.items()}
    deployment = load_macos_v2_deployment(
        lock_path,
        hashlib.sha256(lock_bytes).hexdigest(),
        "podman-applehv",
    )
    return deployment, hashlib.sha256(lock_bytes).hexdigest(), hashes


def test_load_macos_v2_deployment_reconstructs_host_evidence(tmp_path: Path) -> None:
    """The loader binds the installed metadata, artifacts, and entry point."""
    deployment, _, hashes = _fixture(tmp_path)
    evidence = deployment.evidence

    assert deployment.lock.release_id == "codex-adapter-test"
    assert deployment.install_state.release_id == "codex-adapter-test"
    assert deployment.package_version == "1.0.0"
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
        "codex_artifact": hashes["codex_artifact"],
    }
    assert evidence.installed_tree_digest == deployment.lock.adapter_wheel_sha256
    assert "agent_isolation_adapter/applehv.py" in evidence.installed_tree.files
    assert "agent_isolation_adapter/lifecycle.py" in evidence.installed_tree.files


def test_load_macos_v2_deployment_rejects_digest_or_metadata_errors(tmp_path: Path) -> None:
    """A digest mismatch or missing entry point fails closed."""
    deployment, lock_digest, _ = _fixture(tmp_path)

    with pytest.raises(MacosAdapterEvidenceError, match="digest"):
        load_macos_v2_deployment(deployment.lock_path, "f" * 64, "podman-applehv")
    with pytest.raises(MacosAdapterEvidenceError, match="entry point"):
        load_macos_v2_deployment(deployment.lock_path, lock_digest, "podman-unknown")
    deployment.lock_path.unlink()
    with pytest.raises(MacosAdapterEvidenceError, match="unavailable"):
        load_macos_v2_deployment(deployment.lock_path, lock_digest, "podman-applehv")


def test_build_macos_v2_request_passes_production_admission(tmp_path: Path) -> None:
    """The frozen request and loaded evidence satisfy the admission authority."""
    deployment, lock_digest, _ = _fixture(tmp_path)
    worktree = (tmp_path / "worktree").resolve()
    profile = (tmp_path / "profile").resolve()

    request = build_macos_v2_request(
        deployment,
        run_nonce="a" * 64,
        command=("codex", "exec", "--json", "bound prompt"),
        environment=(("LANG", "C.UTF-8"),),
        prompt="Bound prompt",
        worktree_path=worktree,
        worktree_identity=worktree,
        private_profile_path=profile,
        repository="HomericIntelligence/Hephaestus",
        issue=3062,
        model="gpt-5.6-sol",
        session="session-1",
        monotonic_deadline=900.0,
    )
    admission = importlib.import_module("hephaestus.agents.codex_adapter_admission")

    admitted = admission.validate_macos_v2_admission(
        lock_bytes=deployment.lock_bytes,
        expected_sha256=lock_digest,
        selected_entry_point="podman-applehv",
        macos_v2_request=request,
        macos_v2_evidence=deployment.evidence,
        macos_v2_importer=admission._default_importer,
        host_platform="darwin",
        host_machine="arm64",
        virtualization_available=True,
        podman_available=True,
        offline_verifier=lambda *_: None,
        importer=admission._default_importer,
    )

    assert request.package_version == "1.0.0"
    assert request.entry_point_name == "podman-applehv"
    assert request.supported_host == ("darwin", "arm64", "applehv")
    assert request.resources == (4, 8192, 20)
    assert request.codex_artifact_path == str(
        Path(deployment.lock.install_root) / deployment.catalog.codex.artifact_asset
    )
    assert request.codex_artifact_digest == deployment.lock.codex_artifact_sha256
    assert request.relay_endpoints == deployment.catalog.relay.allowed_endpoints
    assert admitted.deployment_lock_sha256 == lock_digest
    close = getattr(admitted.factory, "_close", None)
    if callable(close):
        close()
