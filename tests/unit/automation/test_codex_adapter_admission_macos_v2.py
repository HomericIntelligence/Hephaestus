"""Behavior tests for fail-closed macOS V2 adapter admission."""

from __future__ import annotations

import hashlib
import importlib
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    CodexAdapterDistributionError,
    DeploymentLockV2,
    InstallStateRecord,
    ReleaseCatalog,
    ReleaseManifest,
    canonical_json,
)


def _module() -> Any:
    return importlib.import_module("hephaestus.agents.codex_adapter_admission")


def _isolation() -> Any:
    return importlib.import_module("hephaestus.agents.codex_isolation")


def _digest(value: bytes | dict[str, Any]) -> str:
    data = canonical_json(value) if isinstance(value, dict) else value
    return hashlib.sha256(data).hexdigest()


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
            "installer_sha256": "1" * 64,
            "installer_url": "https://example.invalid/podman.pkg",
            "installation_docs_url": "https://podman.io/docs/installation",
            "release_url": "https://example.invalid/podman-release",
            "signing_identity": "PLACEHOLDER-developer-id-installer",
        },
        "machine_image": {
            "release_repository": "containers/podman-machine-os",
            "version": "v5.8.2",
            "release_url": "https://example.invalid/machine-os-release",
            "asset": "podman-machine.aarch64.applehv.raw.zst",
            "sha256": "2" * 64,
        },
        "oci": {
            "archive_asset": "PLACEHOLDER-oci-archive",
            "archive_sha256": "3" * 64,
            "base_image_ref": "PLACEHOLDER/base-image",
            "base_image_digest": "4" * 64,
        },
        "codex": {
            "release_tag": "PLACEHOLDER-codex-release-tag",
            "target": "aarch64-unknown-linux-musl",
            "artifact_asset": "PLACEHOLDER-codex-artifact",
            "artifact_sha256": "5" * 64,
        },
        "relay": {"allowed_endpoints": ["https://example.invalid/provider"]},
        "protocol": _protocol(),
        "host": _host(),
        "resources": _resources(),
        "related_work": {
            "supersedes_adr": "0042",
            "superseded_parts": ["guest-topology"],
            "related_issues": [3062],
            "related_pull_requests": [2888],
            "related_adrs": ["0043", "0072"],
            "host_control_service_owner": "issue-2977",
            "host_control_record_status": "plan-go-pending-signed-record",
            "release_acceptance_test": "tests/integration/test_codex_podman_adapter_real_host.py",
        },
    }


def _manifest_dict(catalog: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "release_id": "PLACEHOLDER-release-id",
        "source_revision": "0" * 40,
        "catalog_sha256": _digest(catalog),
        "adapter_wheel_asset": "PLACEHOLDER-adapter-wheel.whl",
        "adapter_wheel_sha256": "6" * 64,
        "oci_archive_asset": catalog["oci"]["archive_asset"],
        "oci_archive_sha256": catalog["oci"]["archive_sha256"],
        "sbom_asset": "PLACEHOLDER-sbom.json",
        "sbom_sha256": "7" * 64,
        "provenance_asset": "PLACEHOLDER-provenance.json",
        "provenance_sha256": "8" * 64,
        "checksums_asset": "PLACEHOLDER-checksums.txt",
        "checksums_sha256": "9" * 64,
        "podman_installer_sha256": catalog["podman"]["installer_sha256"],
        "machine_image_sha256": catalog["machine_image"]["sha256"],
        "oci_base_image_digest": catalog["oci"]["base_image_digest"],
        "codex_artifact_sha256": catalog["codex"]["artifact_sha256"],
        "relay_policy_sha256": "a" * 64,
        "host": _host(),
        "resources": _resources(),
        "signature": {
            "signer_identity": "PLACEHOLDER-release-signer",
            "bundle_sha256": "b" * 64,
            "trusted_root_sha256": "c" * 64,
            "rekor_log_index": 0,
        },
    }


def _lock_dict(catalog: dict[str, Any], manifest: dict[str, Any]) -> dict[str, Any]:
    manifest_digest = _digest(manifest)
    return {
        "schema_version": 2,
        "release_manifest_sha256": manifest_digest,
        "release_catalog_sha256": _digest(catalog),
        "release_id": manifest["release_id"],
        "podman_version": catalog["podman"]["version"],
        "podman_executable_path": "/opt/hephaestus-isolation/podman",
        "podman_executable_sha256": "d" * 64,
        "podman_package_receipt": "PLACEHOLDER-package-receipt",
        "podman_signing_identity": catalog["podman"]["signing_identity"],
        "podman_ownership": "release-owned",
        "install_state_path": "/opt/hephaestus-isolation/state/install.json",
        "install_state_sha256": "e" * 64,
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
        "oci_loaded_digest": manifest["oci_archive_sha256"],
        "oci_base_image_digest": catalog["oci"]["base_image_digest"],
        "relay_policy_sha256": manifest["relay_policy_sha256"],
        "codex_release_tag": catalog["codex"]["release_tag"],
        "codex_artifact_sha256": manifest["codex_artifact_sha256"],
        "adapter_wheel_path": "/opt/hephaestus-isolation/release/adapter.whl",
        "adapter_wheel_sha256": manifest["adapter_wheel_sha256"],
        "host": _host(),
        "resources": _resources(),
        "protocol": _protocol(),
    }


def _evidence(tmp_path: Path, **changes: Any) -> Any:
    module = _module()
    catalog_dict = _catalog_dict()
    manifest_dict = _manifest_dict(catalog_dict)
    lock_dict = _lock_dict(catalog_dict, manifest_dict)
    catalog = ReleaseCatalog.from_mapping(catalog_dict)
    manifest = ReleaseManifest.from_mapping(manifest_dict)
    lock = DeploymentLockV2.from_mapping(lock_dict)
    install_state = InstallStateRecord.from_mapping(
        {
            "schema_version": 1,
            "release_id": manifest.release_id,
            "release_manifest_sha256": lock.release_manifest_sha256,
            "machine_name": lock.machine_name,
            "podman_ownership": lock.podman_ownership,
            "release_directory": lock.install_root,
        }
    )
    artifacts: dict[str, bytes] = {
        "podman_executable": b"podman-executable",
        "machine_image": b"applehv-machine-image",
        "oci_archive": b"oci-archive",
        "relay_policy": b"relay-policy",
        "adapter_wheel": b"adapter-wheel",
        "codex_artifact": b"codex-executable",
    }
    measured = {name: hashlib.sha256(data).hexdigest() for name, data in artifacts.items()}
    measured["podman_executable"] = lock.podman_executable_sha256
    measured["machine_image"] = lock.machine_image_sha256
    measured["oci_archive"] = lock.oci_archive_sha256
    measured["relay_policy"] = lock.relay_policy_sha256
    measured["adapter_wheel"] = lock.adapter_wheel_sha256
    measured["codex_artifact"] = lock.codex_artifact_sha256
    root = tmp_path / "install"
    root.mkdir(exist_ok=True)
    tree = SimpleNamespace(root=root, files={})
    values: dict[str, Any] = {
        "release_manifest": manifest,
        "release_catalog": catalog,
        "deployment_lock": lock,
        "install_state": install_state,
        "measured_digests": dict(measured),
        "installed_tree": tree,
        "installed_tree_digest": lock.adapter_wheel_sha256,
        "entry_point_name": "podman-applehv",
        "entry_point_module": "agent_isolation_adapter.applehv",
        "entry_point_factory": "factory",
    }
    values.update(changes)
    return module.MacosV2Evidence(**values)


def _request(tmp_path: Path, evidence: Any, **changes: Any) -> Any:
    iso = _isolation()
    lock = evidence.deployment_lock
    bindings = (
        lock.release_manifest_sha256,
        _digest(lock.to_mapping()),
        lock.machine_name,
        lock.machine_image_sha256,
        lock.oci_archive_sha256,
        lock.relay_policy_sha256,
        ("darwin", "arm64", "applehv"),
        (lock.resources.cpu_count, lock.resources.memory_mib, lock.resources.disk_gib),
        str(Path(lock.install_root) / evidence.release_catalog.codex.artifact_asset),
        evidence.measured_digests["codex_artifact"],
        evidence.release_catalog.relay.allowed_endpoints,
        evidence.measured_digests["adapter_wheel"],
        evidence.installed_tree_digest,
    )
    command = ("codex", "exec", "--json", "bound prompt")
    environment = (("LANG", "C.UTF-8"),)
    identity = (
        "HomericIntelligence/Hephaestus",
        3062,
        "implementer",
        str((tmp_path / "worktree").resolve()),
        "gpt-5.6-sol",
        "session-3062",
    )
    values: dict[str, Any] = {
        "schema_version": 2,
        "run_nonce": "a" * 64,
        "entry_point_name": evidence.entry_point_name,
        "adapter_api_version": 1,
        "package_version": "1.0.0",
        "release_manifest_digest": bindings[0],
        "deployment_lock_digest": bindings[1],
        "machine_identity": bindings[2],
        "machine_image_digest": bindings[3],
        "oci_archive_digest": bindings[4],
        "relay_policy_digest": bindings[5],
        "supported_host": bindings[6],
        "resources": bindings[7],
        "codex_artifact_path": bindings[8],
        "codex_artifact_digest": bindings[9],
        "relay_endpoints": bindings[10],
        "wheel_digest": evidence.measured_digests["adapter_wheel"],
        "installed_tree_digest": evidence.installed_tree_digest,
        "binding_digest": iso.canonical_sha256(bindings),
        "command": command,
        "command_digest": iso.canonical_sha256(command),
        "environment": environment,
        "environment_digest": iso.canonical_sha256(environment),
        "prompt": "Bound macOS issue prompt",
        "prompt_digest": iso.canonical_sha256("Bound macOS issue prompt"),
        "worktree_path": str((tmp_path / "worktree").resolve()),
        "private_profile_path": str((tmp_path / "profile").resolve()),
        "repository": identity[0],
        "issue": identity[1],
        "role": identity[2],
        "worktree_identity": identity[3],
        "model": identity[4],
        "session": identity[5],
        "session_identity_digest": iso.canonical_sha256(identity),
        "monotonic_deadline": 900.0,
    }
    values.update(changes)
    return iso.CodexIsolationRequestV2(**values)


def _admit(
    module: Any,
    evidence: Any,
    request: Any,
    importer: Callable[..., object],
    **overrides: Any,
) -> Any:
    lock_bytes = canonical_json(evidence.deployment_lock.to_mapping())
    values: dict[str, Any] = {
        "lock_bytes": lock_bytes,
        "expected_sha256": hashlib.sha256(lock_bytes).hexdigest(),
        "selected_entry_point": request.entry_point_name,
        "macos_v2_request": request,
        "macos_v2_evidence": evidence,
        "macos_v2_importer": importer,
        "host_platform": "darwin",
        "host_machine": "arm64",
        "virtualization_available": True,
        "podman_available": True,
        "offline_verifier": lambda *_: None,
        "importer": importer,
    }
    values.update(overrides)
    return module._admit_macos_v2_bytes(**values)


def _importer(calls: list[Any]) -> Callable[..., object]:
    def importer(root: Any, module_name: str, factory_name: str) -> object:
        calls.append((root, module_name, factory_name))
        return object()

    return importer


def test_macos_v2_admission_validates_and_imports(tmp_path: Path) -> None:
    """A complete macOS V2 deployment admits the exact locked factory."""
    module = _module()
    evidence = _evidence(tmp_path)
    request = _request(tmp_path, evidence)
    calls: list[Any] = []

    admitted = _admit(module, evidence, request, _importer(calls))

    assert calls == [(evidence.installed_tree, "agent_isolation_adapter.applehv", "factory")]
    assert admitted.lock is evidence.deployment_lock
    assert (
        admitted.deployment_lock_sha256
        == hashlib.sha256(canonical_json(evidence.deployment_lock.to_mapping())).hexdigest()
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"host_platform": "linux"},
        {"host_machine": "x86_64"},
        {"virtualization_available": False},
    ],
)
def test_macos_v2_admission_rejects_an_unsupported_host(
    tmp_path: Path, overrides: dict[str, Any]
) -> None:
    """A non-AppleHV host fails before the adapter import."""
    module = _module()
    evidence = _evidence(tmp_path)
    request = _request(tmp_path, evidence)
    calls: list[Any] = []

    with pytest.raises(module.CodexAdapterAdmissionError):
        _admit(module, evidence, request, _importer(calls), **overrides)
    assert calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("operating_system", "linux"),
        ("architecture", "x86_64"),
        ("provider", "wsl"),
        ("rootless", False),
    ],
)
def test_macos_v2_admission_rejects_a_wrong_host_binding(
    tmp_path: Path, field: str, value: Any
) -> None:
    """A changed supported-host binding fails before the adapter import."""
    module = _module()
    evidence = _evidence(tmp_path)
    host = replace(evidence.release_catalog.host, **{field: value})
    evidence = replace(
        evidence,
        release_catalog=replace(evidence.release_catalog, host=host),
        release_manifest=replace(evidence.release_manifest, host=host),
        deployment_lock=replace(evidence.deployment_lock, host=host),
    )
    request = _request(tmp_path, evidence)
    calls: list[Any] = []

    with pytest.raises(module.CodexAdapterAdmissionError):
        _admit(module, evidence, request, _importer(calls))
    assert calls == []


@pytest.mark.parametrize(
    "field,value",
    [("cpu_count", 8), ("memory_mib", 4096), ("disk_gib", 40)],
)
def test_macos_v2_admission_rejects_changed_resources(
    tmp_path: Path, field: str, value: int
) -> None:
    """A changed resource binding fails before the adapter import."""
    module = _module()
    evidence = _evidence(tmp_path)
    resources = replace(evidence.deployment_lock.resources, **{field: value})
    evidence = replace(
        evidence,
        release_catalog=replace(evidence.release_catalog, resources=resources),
        release_manifest=replace(evidence.release_manifest, resources=resources),
        deployment_lock=replace(evidence.deployment_lock, resources=resources),
    )
    request = _request(tmp_path, evidence)
    calls: list[Any] = []

    with pytest.raises(module.CodexAdapterAdmissionError):
        _admit(module, evidence, request, _importer(calls))
    assert calls == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("podman_ownership", "operator-owned-incompatible"),
        ("machine_rootful", True),
        ("machine_connection_changed", True),
        ("machine_provider", "wsl"),
    ],
)
def test_macos_v2_admission_rejects_unsafe_machine_and_ownership_state(
    tmp_path: Path, field: str, value: Any
) -> None:
    """Unsafe ownership or machine state fails before the adapter import."""
    module = _module()
    evidence = _evidence(tmp_path)
    lock = replace(evidence.deployment_lock, **{field: value})
    state = replace(evidence.install_state, podman_ownership=lock.podman_ownership)
    evidence = replace(evidence, deployment_lock=lock, install_state=state)
    request = _request(tmp_path, evidence)
    calls: list[Any] = []

    with pytest.raises(module.CodexAdapterAdmissionError):
        _admit(module, evidence, request, _importer(calls))
    assert calls == []


@pytest.mark.parametrize(
    "field",
    [
        "release_manifest_digest",
        "deployment_lock_digest",
        "machine_identity",
        "machine_image_digest",
        "oci_archive_digest",
        "relay_policy_digest",
        "codex_artifact_digest",
        "wheel_digest",
        "installed_tree_digest",
    ],
)
def test_macos_v2_admission_rejects_a_one_byte_request_binding_change(
    tmp_path: Path, field: str
) -> None:
    """A one-byte request binding change fails before the adapter import."""
    module = _module()
    evidence = _evidence(tmp_path)
    request = _request(tmp_path, evidence)
    changed = "0" + request.__getattribute__(field)[1:]
    calls: list[Any] = []

    # A changed binding is rejected at request construction or at admission.
    with pytest.raises((ValueError, module.CodexAdapterAdmissionError)):
        request = replace(request, **{field: changed})
        _admit(module, evidence, request, _importer(calls))
    assert calls == []


@pytest.mark.parametrize(
    "artifact",
    [
        "podman_executable",
        "machine_image",
        "oci_archive",
        "relay_policy",
        "adapter_wheel",
        "codex_artifact",
    ],
)
def test_macos_v2_admission_rejects_a_one_byte_artifact_change(
    tmp_path: Path, artifact: str
) -> None:
    """A one-byte change to any measured artifact fails before the import."""
    module = _module()
    evidence = _evidence(tmp_path)
    measured = dict(evidence.measured_digests)
    original = measured[artifact]
    measured[artifact] = "0" + original[1:]
    evidence = replace(evidence, measured_digests=measured)
    request = _request(tmp_path, evidence)
    calls: list[Any] = []

    with pytest.raises(module.CodexAdapterAdmissionError):
        _admit(module, evidence, request, _importer(calls))
    assert calls == []


def test_macos_v2_admission_rejects_an_unknown_release_field(tmp_path: Path) -> None:
    """The strict release model rejects an unknown field before admission."""
    module = _module()
    catalog_dict = _catalog_dict()
    manifest_dict = _manifest_dict(catalog_dict)
    manifest_dict["unexpected"] = "x"
    with pytest.raises(CodexAdapterDistributionError):
        ReleaseManifest.from_mapping(manifest_dict)
    assert hasattr(module, "validate_macos_v2_admission")


def test_macos_v2_request_round_trips_through_the_isolated_value_codec(
    tmp_path: Path,
) -> None:
    """The production isolated helper accepts the macOS V2 request dataclass."""
    module = _module()
    evidence = _evidence(tmp_path)
    request = _request(tmp_path, evidence)

    encoded = module._encode_adapter_value(request)

    assert module._decode_adapter_value(encoded) == request


def test_macos_v2_proxy_uses_the_applehv_output_limit(tmp_path: Path) -> None:
    """The isolated V2 proxy does not apply the smaller V1 default output limit."""
    from tests.unit.agents.test_codex_isolation_v2 import _prepared_v2, _result_v2

    module = _module()
    evidence = _evidence(tmp_path)
    request = _request(tmp_path, evidence)
    prepared = _prepared_v2(request)
    result = replace(_result_v2(request, prepared), output="x" * 5000)

    class Process:
        def __init__(self) -> None:
            self.invoke_limit = 0

        def close(self) -> None:
            pass

        def request(self, operation: str, *_args: Any, **kwargs: Any) -> dict[str, Any]:
            if operation == "prepare":
                return {
                    "ok": True,
                    "cleanup_handle": "prepared-handle",
                    "value": module._encode_adapter_value(prepared),
                }
            if operation == "invoke_prepared":
                self.invoke_limit = kwargs["max_output_bytes"]
                return {"value": module._encode_adapter_value(result)}
            raise AssertionError(operation)

    process = Process()
    adapter = module._IsolatedAdapter(
        process,
        adapter_distribution="adapter",
        adapter_version="1.0.0",
        installed_tree_sha256="a" * 64,
        accepted_request_schema_versions=(2,),
    )

    accepted_prepared = adapter.prepare(request)
    accepted_result = adapter.invoke(accepted_prepared, "/auth/temporary.json")

    assert accepted_result.output == "x" * 5000
    assert process.invoke_limit == 256 * 1024


def test_v1_admission_regression_is_retained(tmp_path: Path) -> None:
    """The retained version-1 admission path still admits a complete lock."""
    module = _module()
    prior = importlib.import_module("tests.unit.automation.test_codex_adapter_admission")
    lock, digest, _payload = prior._deployment(tmp_path)

    admitted = prior._admit(module, lock, digest)

    assert type(admitted.lock) is module.CodexAdapterDeploymentLockV1
