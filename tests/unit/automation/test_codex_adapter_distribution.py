"""Behavior tests for the locked Codex adapter catalog and deployment lock V2."""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    CodexAdapterDistributionError,
    DeploymentLockV2,
    ReleaseCatalog,
    ReleaseManifest,
    canonical_json,
    load_release_catalog,
    parse_deployment_lock_v2,
    parse_release_manifest,
    validate_lock_against_release,
    validate_manifest_against_catalog,
)

_INSTALLER_DIGEST = "8aeaa329cd86c502156d9ca6608776e9b72d0f6cc082255c31c8a936f64bbc8c"
_MACHINE_DIGEST = "2c0878ba6eaad525f7333b8013378d97468533ed8dd960215812d7c37db5aa61"
_PLACEHOLDER = "0" * 64
_PLACEHOLDER_SHA1 = "0" * 40


def _host() -> dict[str, Any]:
    return {
        "operating_system": "darwin",
        "architecture": "arm64",
        "provider": "applehv",
        "rootless": True,
        "supported_builds": ["PLACEHOLDER-macos-build"],
    }


def _resources() -> dict[str, Any]:
    return {"cpu_count": 4, "memory_mib": 8192, "disk_gib": 20}


def _protocol() -> dict[str, Any]:
    return {
        "adapter_api_version": 1,
        "request_schema_version": 1,
        "prepared_schema_version": 1,
        "result_schema_version": 1,
        "deployment_lock_version": 2,
    }


def _catalog_dict() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "podman": {
            "version": "v5.8.2",
            "installer_asset": "podman-installer-macos-arm64.pkg",
            "installer_sha256": _INSTALLER_DIGEST,
            "installer_url": (
                "https://github.com/containers/podman/releases/download/v5.8.2/"
                "podman-installer-macos-arm64.pkg"
            ),
            "installation_docs_url": "https://podman.io/docs/installation",
            "release_url": "https://github.com/containers/podman/releases/tag/v5.8.2",
            "signing_identity": "PLACEHOLDER-developer-id-installer",
        },
        "machine_image": {
            "release_repository": "containers/podman-machine-os",
            "version": "v5.8.2",
            "release_url": ("https://github.com/containers/podman-machine-os/releases/tag/v5.8.2"),
            "asset": "podman-machine.aarch64.applehv.raw.zst",
            "sha256": _MACHINE_DIGEST,
        },
        "oci": {
            "archive_asset": "PLACEHOLDER-oci-archive",
            "archive_sha256": _PLACEHOLDER,
            "base_image_ref": "PLACEHOLDER/base-image",
            "base_image_digest": _PLACEHOLDER,
        },
        "codex": {
            "release_tag": "PLACEHOLDER-codex-release-tag",
            "target": "aarch64-unknown-linux-musl",
            "artifact_asset": "PLACEHOLDER-codex-artifact",
            "artifact_sha256": _PLACEHOLDER,
        },
        "relay": {
            "allowed_endpoints": ["https://PLACEHOLDER.invalid/provider"],
        },
        "protocol": _protocol(),
        "host": _host(),
        "resources": _resources(),
        "related_work": {
            "supersedes_adr": "0042",
            "superseded_parts": ["guest-topology", "release-acceptance-clause"],
            "related_issues": [2887, 2977, 3019],
            "related_pull_requests": [2888],
            "related_adrs": ["0043", "0072"],
            "host_control_service_owner": "issue-2977",
            "host_control_record_status": "plan-go-pending-signed-record",
            "release_acceptance_test": (
                "tests/integration/test_codex_podman_adapter_real_host.py::"
                "test_start_and_resume_require_exact_bound_identity"
            ),
        },
    }


def _manifest_dict(catalog: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "release_id": "PLACEHOLDER-release-id",
        "source_revision": _PLACEHOLDER_SHA1,
        "catalog_sha256": hashlib.sha256(canonical_json(catalog)).hexdigest(),
        "adapter_wheel_asset": "PLACEHOLDER-adapter-wheel.whl",
        "adapter_wheel_sha256": _PLACEHOLDER,
        "oci_archive_asset": catalog["oci"]["archive_asset"],
        "oci_archive_sha256": catalog["oci"]["archive_sha256"],
        "sbom_asset": "PLACEHOLDER-sbom.json",
        "sbom_sha256": _PLACEHOLDER,
        "provenance_asset": "PLACEHOLDER-provenance.json",
        "provenance_sha256": _PLACEHOLDER,
        "checksums_asset": "PLACEHOLDER-checksums.txt",
        "checksums_sha256": _PLACEHOLDER,
        "podman_installer_sha256": catalog["podman"]["installer_sha256"],
        "machine_image_sha256": catalog["machine_image"]["sha256"],
        "oci_base_image_digest": catalog["oci"]["base_image_digest"],
        "codex_artifact_sha256": catalog["codex"]["artifact_sha256"],
        "relay_policy_sha256": hashlib.sha256(canonical_json(catalog["relay"])).hexdigest(),
        "host": deepcopy(catalog["host"]),
        "resources": deepcopy(catalog["resources"]),
        "signature": {
            "signer_identity": "PLACEHOLDER-release-signer",
            "bundle_sha256": _PLACEHOLDER,
            "trusted_root_sha256": _PLACEHOLDER,
            "rekor_log_index": 0,
        },
    }


def _lock_dict(catalog: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    manifest_digest = hashlib.sha256(canonical_json(manifest)).hexdigest()
    return {
        "schema_version": 2,
        "release_manifest_sha256": manifest_digest,
        "release_catalog_sha256": hashlib.sha256(canonical_json(catalog)).hexdigest(),
        "release_id": manifest["release_id"],
        "podman_version": catalog["podman"]["version"],
        "podman_executable_path": "/opt/hephaestus-isolation/podman",
        "podman_executable_sha256": _PLACEHOLDER,
        "podman_package_receipt": "PLACEHOLDER-package-receipt",
        "podman_signing_identity": catalog["podman"]["signing_identity"],
        "podman_ownership": "release-owned",
        "install_state_path": "/opt/hephaestus-isolation/state/install.json",
        "install_state_sha256": _PLACEHOLDER,
        "install_root": "/opt/hephaestus-isolation",
        "machine_name": f"hephaestus-isolation-{manifest_digest}",
        "machine_provider": "applehv",
        "machine_rootful": False,
        "machine_connection_changed": False,
        "machine_image_asset": catalog["machine_image"]["asset"],
        "machine_image_sha256": catalog["machine_image"]["sha256"],
        "machine_os_release": catalog["machine_image"]["version"],
        "machine_os_repository": catalog["machine_image"]["release_repository"],
        "oci_archive_path": "/opt/hephaestus-isolation/oci/adapter.tar.zst",
        "oci_archive_sha256": manifest["oci_archive_sha256"],
        "oci_loaded_digest": _PLACEHOLDER,
        "oci_base_image_digest": catalog["oci"]["base_image_digest"],
        "relay_policy_sha256": manifest["relay_policy_sha256"],
        "codex_release_tag": catalog["codex"]["release_tag"],
        "codex_artifact_sha256": manifest["codex_artifact_sha256"],
        "adapter_wheel_path": "/opt/hephaestus-isolation/release/adapter.whl",
        "adapter_wheel_sha256": manifest["adapter_wheel_sha256"],
        "host": deepcopy(catalog["host"]),
        "resources": deepcopy(catalog["resources"]),
        "protocol": deepcopy(catalog["protocol"]),
    }


def _parsed_catalog() -> tuple[dict[str, Any], ReleaseCatalog]:
    raw = _catalog_dict()
    return raw, ReleaseCatalog.from_mapping(raw)


def _parsed_manifest() -> tuple[dict[str, Any], dict[str, Any], ReleaseManifest]:
    catalog_raw, _ = _parsed_catalog()
    raw = _manifest_dict(catalog_raw)
    return catalog_raw, raw, ReleaseManifest.from_mapping(raw)


def _parsed_lock() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], DeploymentLockV2]:
    catalog_raw, manifest_raw, _ = _parsed_manifest()
    raw = _lock_dict(catalog_raw, manifest_raw)
    return catalog_raw, manifest_raw, raw, DeploymentLockV2.from_mapping(raw)


def test_release_catalog_locks_pinned_podman_and_machine_identity() -> None:
    """Verify that release catalog locks pinned podman and machine identity."""
    catalog = load_release_catalog()
    assert catalog.schema_version == 1
    assert catalog.podman.version == "v5.8.2"
    assert catalog.podman.installer_asset == "podman-installer-macos-arm64.pkg"
    assert catalog.podman.installer_sha256 == _INSTALLER_DIGEST
    assert catalog.machine_image.release_repository == "containers/podman-machine-os"
    assert catalog.machine_image.version == "v5.8.2"
    assert catalog.machine_image.asset == "podman-machine.aarch64.applehv.raw.zst"
    assert catalog.machine_image.sha256 == _MACHINE_DIGEST
    assert (catalog.host.operating_system, catalog.host.architecture) == ("darwin", "arm64")
    assert catalog.host.provider == "applehv"
    assert catalog.host.rootless is True
    assert (
        catalog.resources.cpu_count,
        catalog.resources.memory_mib,
        catalog.resources.disk_gib,
    ) == (
        4,
        8192,
        20,
    )
    assert catalog.protocol.deployment_lock_version == 2


def test_release_contract_records_architecture_and_related_work() -> None:
    """Verify that release contract records architecture and related work."""
    catalog = load_release_catalog()
    work = catalog.related_work
    assert work.supersedes_adr == "0042"
    assert set(work.superseded_parts) == {"guest-topology", "release-acceptance-clause"}
    assert set(work.related_issues) == {2887, 2977, 3019}
    assert work.related_pull_requests == (2888,)
    assert set(work.related_adrs) == {"0043", "0072"}
    assert work.host_control_service_owner == "issue-2977"
    assert work.host_control_record_status == "plan-go-pending-signed-record"
    assert work.release_acceptance_test.endswith(
        "test_start_and_resume_require_exact_bound_identity"
    )


def test_release_catalog_rejects_unknown_field() -> None:
    """Verify that release catalog rejects unknown field."""
    raw = _catalog_dict()
    raw["unexpected"] = "value"
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseCatalog.from_mapping(raw)


def test_release_catalog_rejects_nested_unknown_field() -> None:
    """Verify that release catalog rejects nested unknown field."""
    raw = _catalog_dict()
    raw["podman"]["unexpected"] = "value"
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseCatalog.from_mapping(raw)


def test_release_catalog_rejects_wrong_type_and_bad_digest() -> None:
    """Verify that release catalog rejects wrong type and bad digest."""
    wrong_type = _catalog_dict()
    wrong_type["resources"]["cpu_count"] = "4"
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseCatalog.from_mapping(wrong_type)
    bad_digest = _catalog_dict()
    bad_digest["machine_image"]["sha256"] = "z" * 64
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseCatalog.from_mapping(bad_digest)


def test_release_manifest_parses_and_binds_catalog() -> None:
    """Verify that release manifest parses and binds catalog."""
    catalog_raw, _, manifest = _parsed_manifest()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    validate_manifest_against_catalog(manifest, catalog)


def test_release_manifest_rejects_unknown_field() -> None:
    """Verify that release manifest rejects unknown field."""
    _, raw, _ = _parsed_manifest()
    raw["unexpected"] = "value"
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseManifest.from_mapping(raw)


def test_release_manifest_rejects_missing_digest_binding() -> None:
    """Verify that release manifest rejects missing digest binding."""
    _, raw, _ = _parsed_manifest()
    del raw["sbom_sha256"]
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseManifest.from_mapping(raw)


def test_release_manifest_rejects_catalog_mismatch() -> None:
    """Verify that release manifest rejects catalog mismatch."""
    catalog_raw, _raw, manifest = _parsed_manifest()
    catalog_raw["machine_image"]["sha256"] = "1" * 64
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    with pytest.raises(CodexAdapterDistributionError):
        validate_manifest_against_catalog(manifest, catalog)


def test_release_manifest_rejects_noncanonical_bytes() -> None:
    """Verify that release manifest rejects noncanonical bytes."""
    _, raw, _ = _parsed_manifest()
    with pytest.raises(CodexAdapterDistributionError):
        parse_release_manifest(json.dumps(raw, indent=2).encode())


def test_deployment_lock_v2_parses_valid_lock() -> None:
    """Verify that deployment lock v2 parses valid lock."""
    catalog_raw, manifest_raw, _raw, lock = _parsed_lock()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(manifest_raw)
    assert lock.schema_version == 2
    validate_manifest_against_catalog(manifest, catalog)
    validate_lock_against_release(lock, manifest, catalog)


def test_deployment_lock_v2_rejects_unknown_field() -> None:
    """Verify that deployment lock v2 rejects unknown field."""
    _, _, raw, _ = _parsed_lock()
    raw["unexpected"] = "value"
    with pytest.raises(CodexAdapterDistributionError):
        DeploymentLockV2.from_mapping(raw)


def test_deployment_lock_v2_rejects_missing_identity_binding() -> None:
    """Verify that deployment lock v2 rejects missing identity binding."""
    _, _, raw, _ = _parsed_lock()
    del raw["install_state_sha256"]
    with pytest.raises(CodexAdapterDistributionError):
        DeploymentLockV2.from_mapping(raw)


def test_deployment_lock_v2_rejects_wrong_type() -> None:
    """Verify that deployment lock v2 rejects wrong type."""
    _, _, raw, _ = _parsed_lock()
    raw["machine_rootful"] = 0
    with pytest.raises(CodexAdapterDistributionError):
        DeploymentLockV2.from_mapping(raw)


def test_deployment_lock_v2_rejects_out_of_range_resources() -> None:
    """Verify that deployment lock v2 rejects out of range resources."""
    _, _, raw, _ = _parsed_lock()
    raw["resources"]["cpu_count"] = 0
    with pytest.raises(CodexAdapterDistributionError):
        DeploymentLockV2.from_mapping(raw)


def test_deployment_lock_v2_rejects_noncanonical_bytes() -> None:
    """Verify that deployment lock v2 rejects noncanonical bytes."""
    _, _, raw, _ = _parsed_lock()
    with pytest.raises(CodexAdapterDistributionError):
        parse_deployment_lock_v2(json.dumps(raw, indent=2).encode())


def test_deployment_lock_v2_rejects_machine_name_outside_release() -> None:
    """Verify that deployment lock v2 rejects machine name outside release."""
    catalog_raw, manifest_raw, raw, _ = _parsed_lock()
    raw["machine_name"] = "hephaestus-isolation-" + "1" * 64
    lock = DeploymentLockV2.from_mapping(raw)
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(manifest_raw)
    with pytest.raises(CodexAdapterDistributionError):
        validate_lock_against_release(lock, manifest, catalog)


def test_deployment_lock_v2_rejects_unbound_machine_image() -> None:
    """Verify that deployment lock v2 rejects unbound machine image."""
    catalog_raw, manifest_raw, raw, _ = _parsed_lock()
    raw["machine_image_sha256"] = "1" * 64
    lock = DeploymentLockV2.from_mapping(raw)
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(manifest_raw)
    with pytest.raises(CodexAdapterDistributionError):
        validate_lock_against_release(lock, manifest, catalog)


def test_deployment_lock_v2_rejects_operator_incompatible_ownership_value() -> None:
    """Verify that deployment lock v2 rejects operator incompatible ownership value."""
    _, _, raw, _ = _parsed_lock()
    raw["podman_ownership"] = "unknown-owner"
    with pytest.raises(CodexAdapterDistributionError):
        DeploymentLockV2.from_mapping(raw)


def test_deployment_lock_v2_rejects_absolute_path_escape() -> None:
    """Verify that deployment lock v2 rejects absolute path escape."""
    _, _, raw, _ = _parsed_lock()
    raw["install_root"] = "/opt/hephaestus-isolation/../other"
    with pytest.raises(CodexAdapterDistributionError):
        DeploymentLockV2.from_mapping(raw)


def test_release_catalog_bytes_are_canonical() -> None:
    """Verify that release catalog bytes are canonical."""
    catalog_path = (
        Path(__file__).parents[3]
        / "hephaestus"
        / "automation"
        / "codex_adapter_release_catalog.json"
    )
    catalog = load_release_catalog()
    assert canonical_json(catalog.to_mapping()) == catalog_path.read_bytes()
