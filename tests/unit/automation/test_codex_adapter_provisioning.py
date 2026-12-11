"""Behavior tests for clean-host Podman provisioning and transaction recovery.

Every external call goes through :class:`PodmanSeams`. No test runs a
privileged command or requires a real Podman installation.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    OWNERSHIP_ABSENT,
    OWNERSHIP_OPERATOR_COMPATIBLE,
    OWNERSHIP_OPERATOR_INCOMPATIBLE,
    OWNERSHIP_RELEASE_OWNED,
    AdapterPackageMarker,
    InstallStateRecord,
    InstallStateStore,
    PackageReceipt,
    PodmanObservation,
    PodmanPaths,
    PodmanProvisioningError,
    PodmanSeams,
    canonical_json,
    classify_podman_ownership,
    create_candidate_machine,
    install_locked_package,
    observe_podman_state,
    remove_incomplete_candidate,
    restore_release_package,
    verify_installer_package,
)

_INSTALLER_DIGEST = "8aeaa329cd86c502156d9ca6608776e9b72d0f6cc082255c31c8a936f64bbc8c"
_MACHINE_DIGEST = "2c0878ba6eaad525f7333b8013378d97468533ed8dd960215812d7c37db5aa61"
_PLACEHOLDER = "0" * 64
_PLACEHOLDER_SHA1 = "0" * 40
_SIGNING_IDENTITY = "DeveloperIDInstaller-TestSigner-TEST123"
_SUDO_PREFIX = ["/usr/bin/sudo", "/usr/sbin/installer"]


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
            "signing_identity": _SIGNING_IDENTITY,
        },
        "machine_image": {
            "release_repository": "containers/podman-machine-os",
            "version": "v5.8.2",
            "release_url": "https://github.com/containers/podman-machine-os/releases/tag/v5.8.2",
            "asset": "podman-machine.aarch64.applehv.raw.zst",
            "sha256": _MACHINE_DIGEST,
        },
        "oci": {
            "archive_asset": "adapter-oci.tar.zst",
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
        "relay": {"allowed_endpoints": ["https://PLACEHOLDER.invalid/provider"]},
        "protocol": {
            "adapter_api_version": 1,
            "request_schema_version": 1,
            "prepared_schema_version": 1,
            "result_schema_version": 1,
            "deployment_lock_version": 2,
        },
        "host": {
            "operating_system": "darwin",
            "architecture": "arm64",
            "provider": "applehv",
            "rootless": True,
            "supported_builds": ["PLACEHOLDER-macos-build"],
        },
        "resources": {"cpu_count": 4, "memory_mib": 8192, "disk_gib": 20},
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
        "host": json.loads(json.dumps(catalog["host"])),
        "resources": json.loads(json.dumps(catalog["resources"])),
        "signature": {
            "signer_identity": "PLACEHOLDER-release-signer",
            "bundle_sha256": _PLACEHOLDER,
            "trusted_root_sha256": _PLACEHOLDER,
            "rekor_log_index": 0,
        },
    }


class FakeSeams:
    """Record every external call and serve bounded canned responses."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.responses: dict[tuple[str, ...], tuple[int, str, str]] = {}
        self.removed: list[Path] = []
        self.written: dict[Path, bytes] = {}
        self.hashes: dict[Path, str] = {}
        self.contents: dict[Path, bytes] = {}
        self.files: set[Path] = set()

    def respond(
        self, command: list[str], stdout: str, *, returncode: int = 0, stderr: str = ""
    ) -> None:
        self.responses[tuple(command)] = (returncode, stdout, stderr)

    def run(self, command: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
        del timeout
        self.commands.append(list(command))
        returncode, stdout, stderr = self.responses.get(tuple(command), (0, "[]", ""))
        return subprocess.CompletedProcess(list(command), returncode, stdout, stderr)

    def file_sha256(self, path: Path) -> str:
        if path in self.hashes:
            return self.hashes[path]
        return hashlib.sha256(self.contents.get(path, b"")).hexdigest()

    def read_bytes(self, path: Path) -> bytes:
        if path not in self.contents:
            raise FileNotFoundError(path)
        return self.contents[path]

    def exists(self, path: Path) -> bool:
        return path in self.files or path in self.contents

    def write_bytes(self, path: Path, data: bytes) -> None:
        self.written[path] = data
        self.contents[path] = data
        self.files.add(path)

    def remove(self, path: Path) -> None:
        self.removed.append(path)
        self.files.discard(path)
        self.contents.pop(path, None)

    def seams(self) -> PodmanSeams:
        return PodmanSeams(
            run=self.run,
            file_sha256=self.file_sha256,
            read_bytes=self.read_bytes,
            exists=self.exists,
            write_bytes=self.write_bytes,
            remove=self.remove,
        )

    def privileged_commands(self) -> list[list[str]]:
        return [command for command in self.commands if command[:2] == _SUDO_PREFIX]

    def mutating_machine_commands(self) -> list[list[str]]:
        return [
            command
            for command in self.commands
            if "machine" in command and any(word in command for word in ("init", "rm", "start"))
        ]


def _store(tmp_path: Path) -> InstallStateStore:
    root = tmp_path / "install-root"
    root.mkdir(mode=0o700)
    os.chmod(root, 0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    return store


def _paths(tmp_path: Path) -> PodmanPaths:
    root = tmp_path / "install-root"
    return PodmanPaths(
        executable=root / "bin" / "podman",
        package_receipt=root / "receipts" / "io.podman.podman.bom",
        adapter_marker=root / "state" / "podman-package.json",
        machine_image=root / "images" / "podman-machine.aarch64.applehv.raw.zst",
    )


def _receipt(catalog: dict[str, Any]) -> PackageReceipt:
    return PackageReceipt(
        package_id="io.podman.podman",
        version=catalog["podman"]["version"],
        signing_identity=catalog["podman"]["signing_identity"],
        installer_sha256=catalog["podman"]["installer_sha256"],
    )


def _package(tmp_path: Path, seams: FakeSeams, *, tampered: bool = False) -> Path:
    package = tmp_path / "podman-installer-macos-arm64.pkg"
    digest = "1" * 64 if tampered else _INSTALLER_DIGEST
    seams.contents[package] = b"installer-payload"
    seams.files.add(package)
    seams.hashes[package] = digest
    seams.respond(
        ["/usr/sbin/pkgutil", "--check-signature", str(package)],
        f"  1. Developer ID Installer: {_SIGNING_IDENTITY}\n"
        f"   Status: {'bad' if tampered else 'good'}",
    )
    return package


def _machine_document(*, rootful: bool = False, provider: str = "applehv") -> dict[str, Any]:
    return {
        "Name": "candidate",
        "Image": "podman-machine.aarch64.applehv.raw.zst",
        "VMType": provider,
        "Rootful": rootful,
        "State": "running",
        "Mounts": [],
        "ConnectionInfo": {"PodmanSocket": {"Path": "/private/tmp/podman/candidate.sock"}},
        "SSHConfig": {"RemoteUsername": "core", "Port": 22, "IdentityPath": "/tmp/key"},
    }


def test_verify_installer_package_accepts_untampered_package(tmp_path: Path) -> None:
    """Verify that an untampered locked package yields a valid receipt."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    fake = FakeSeams()
    package = _package(tmp_path, fake)

    receipt = verify_installer_package(package, catalog, fake.seams())

    assert receipt == _receipt(catalog_raw)
    assert fake.privileged_commands() == []


def test_verify_installer_package_rejects_tampered_package(tmp_path: Path) -> None:
    """Verify that a tampered package digest fails closed."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog

    catalog = ReleaseCatalog.from_mapping(_catalog_dict())
    fake = FakeSeams()
    package = _package(tmp_path, fake, tampered=True)

    with pytest.raises(PodmanProvisioningError):
        verify_installer_package(package, catalog, fake.seams())
    assert fake.privileged_commands() == []


def test_verify_installer_package_rejects_wrong_signing_identity(tmp_path: Path) -> None:
    """Verify that a package with the wrong signing identity fails closed."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog

    catalog = ReleaseCatalog.from_mapping(_catalog_dict())
    fake = FakeSeams()
    package = _package(tmp_path, fake)
    fake.respond(
        ["/usr/sbin/pkgutil", "--check-signature", str(package)],
        "  1. Developer ID Installer: OtherSigner-OTHER1",
    )

    with pytest.raises(PodmanProvisioningError):
        verify_installer_package(package, catalog, fake.seams())


def test_install_locked_package_verifies_before_privileged_install(tmp_path: Path) -> None:
    """Verify that a tampered package never reaches the privileged installer."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    package = _package(tmp_path, fake, tampered=True)
    store = _store(tmp_path)
    paths = _paths(tmp_path)

    with pytest.raises(PodmanProvisioningError):
        install_locked_package(
            package, catalog, manifest, store, fake.seams(), paths.adapter_marker
        )

    assert fake.privileged_commands() == []
    assert fake.written == {}
    assert store.load_active() is None


def test_install_locked_package_uses_fixed_arguments_and_marker(tmp_path: Path) -> None:
    """Verify the fixed privileged argument vector and the ownership marker."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    package = _package(tmp_path, fake)
    fake.respond([*_SUDO_PREFIX, "-pkg", str(package), "-target", "/"], "installer ok")
    store = _store(tmp_path)
    paths = _paths(tmp_path)

    receipt = install_locked_package(
        package, catalog, manifest, store, fake.seams(), paths.adapter_marker
    )

    assert fake.privileged_commands() == [[*_SUDO_PREFIX, "-pkg", str(package), "-target", "/"]]
    assert fake.written[paths.adapter_marker] == canonical_json(
        AdapterPackageMarker(
            release_manifest_sha256=hashlib.sha256(
                canonical_json(manifest.to_mapping())
            ).hexdigest(),
            package_receipt=receipt,
        ).to_mapping()
    )
    assert [entry.phase for entry in store.read_journal()] == [
        "package-marker-before",
        "podman-package-installed",
    ]


def test_classify_podman_absent() -> None:
    """Verify that no executable and no receipt classifies as absent."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    observation = PodmanObservation()

    assert (
        classify_podman_ownership(
            observation,
            ReleaseCatalog.from_mapping(catalog_raw),
            ReleaseManifest.from_mapping(_manifest_dict(catalog_raw)),
        )
        == OWNERSHIP_ABSENT
    )


def test_classify_podman_release_owned() -> None:
    """Verify that a matching adapter marker classifies as release-owned."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    observation = PodmanObservation(
        executable_present=True,
        receipt_present=True,
        version=catalog.podman.version,
        signing_identity=catalog.podman.signing_identity,
        adapter_release_digest=digest,
        active_ownership=OWNERSHIP_RELEASE_OWNED,
    )

    assert classify_podman_ownership(observation, catalog, manifest) == OWNERSHIP_RELEASE_OWNED


def test_classify_podman_operator_compatible() -> None:
    """Verify that an unowned matching installation is operator-owned-compatible."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    observation = PodmanObservation(
        executable_present=True,
        receipt_present=True,
        version=catalog.podman.version,
        signing_identity=catalog.podman.signing_identity,
    )

    assert (
        classify_podman_ownership(observation, catalog, manifest) == OWNERSHIP_OPERATOR_COMPATIBLE
    )


def test_classify_podman_operator_incompatible() -> None:
    """Verify that an unowned mismatched installation fails closed."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    observation = PodmanObservation(
        executable_present=True,
        receipt_present=True,
        version="v4.9.0",
        signing_identity=catalog.podman.signing_identity,
    )

    assert (
        classify_podman_ownership(observation, catalog, manifest) == OWNERSHIP_OPERATOR_INCOMPATIBLE
    )


def test_classify_podman_ambiguous_state_fails_closed() -> None:
    """Verify that a receipt without an executable is rejected."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    observation = PodmanObservation(receipt_present=True)

    with pytest.raises(PodmanProvisioningError):
        classify_podman_ownership(observation, catalog, manifest)


def test_observe_podman_state_uses_injected_seams(tmp_path: Path) -> None:
    """Verify that observation reads version, identity, marker, and active record."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    store = _store(tmp_path)
    fake.files.update({paths.executable, paths.package_receipt})
    fake.respond(["podman", "--version"], "podman version 5.8.2")
    fake.respond(
        ["/usr/bin/codesign", "-dv", "--verbose=4", str(paths.executable)],
        "",
        stderr=f"Authority={_SIGNING_IDENTITY}\n",
    )
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    fake.contents[paths.adapter_marker] = canonical_json(
        AdapterPackageMarker(
            release_manifest_sha256=digest,
            package_receipt=_receipt(catalog_raw),
        ).to_mapping()
    )
    store.write_active(
        InstallStateRecord(
            schema_version=1,
            release_id=manifest.release_id,
            release_manifest_sha256=digest,
            machine_name=f"hephaestus-isolation-{digest}",
            podman_ownership=OWNERSHIP_RELEASE_OWNED,
            release_directory="/opt/hephaestus-isolation/release",
        )
    )

    observation = observe_podman_state(paths, store, fake.seams())

    assert observation.version == "v5.8.2"
    assert observation.signing_identity == _SIGNING_IDENTITY
    assert classify_podman_ownership(observation, catalog, manifest) == OWNERSHIP_RELEASE_OWNED


def test_create_candidate_machine_uses_unique_rootless_applehv_arguments(tmp_path: Path) -> None:
    """Verify the unique rootless AppleHV command with no home mount."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    manifest_digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{manifest_digest}"
    init = [
        "podman",
        "machine",
        "init",
        name,
        "--provider",
        "applehv",
        "--rootful=false",
        "--update-connection=false",
        "--cpus",
        "4",
        "--memory",
        "8192",
        "--disk-size",
        "20",
        "--image-path",
        str(paths.machine_image),
    ]
    fake.respond(["podman", "machine", "list", "--format", "json"], "[]")
    fake.respond(init, "machine initialized")
    fake.respond(
        ["podman", "machine", "inspect", name, "--format", "json"],
        json.dumps([_machine_document()]),
    )
    fake.respond(["podman", "system", "connection", "list", "--format", "json"], "[]")
    operator_home = tmp_path / "operator-home"

    result = create_candidate_machine(catalog, manifest, paths, fake.seams(), operator_home)

    assert result == name
    assert init in fake.commands
    assert "--volume" not in init and "-v" not in init
    assert all(str(operator_home) not in argument for argument in init)
    assert fake.privileged_commands() == []


def test_create_candidate_machine_rejects_existing_machine(tmp_path: Path) -> None:
    """Verify that an existing candidate name fails closed before creation."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    fake.respond(["podman", "machine", "list", "--format", "json"], json.dumps([{"Name": name}]))

    with pytest.raises(PodmanProvisioningError):
        create_candidate_machine(catalog, manifest, paths, fake.seams(), tmp_path / "home")

    assert not any("machine" in command and "init" in command for command in fake.commands)


def test_create_candidate_machine_rejects_operator_home_mount(tmp_path: Path) -> None:
    """Verify that an operator-home mount fails closed after creation."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    document = _machine_document()
    document["Mounts"] = [{"Source": str(tmp_path / "operator-home"), "Type": "bind"}]
    fake.respond(["podman", "machine", "list", "--format", "json"], "[]")
    fake.respond(["podman", "machine", "inspect", name, "--format", "json"], json.dumps([document]))

    with pytest.raises(PodmanProvisioningError):
        create_candidate_machine(catalog, manifest, paths, fake.seams(), tmp_path / "operator-home")


def test_create_candidate_machine_rejects_missing_mount_inspection(tmp_path: Path) -> None:
    """Verify that an inspect document without Mounts fails closed."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    document = _machine_document()
    del document["Mounts"]
    fake.respond(["podman", "machine", "list", "--format", "json"], "[]")
    fake.respond(["podman", "machine", "inspect", name, "--format", "json"], json.dumps([document]))

    with pytest.raises(PodmanProvisioningError):
        create_candidate_machine(catalog, manifest, paths, fake.seams(), tmp_path / "home")


def test_create_candidate_machine_rejects_default_connection_change(tmp_path: Path) -> None:
    """Verify that changing the operator default connection fails closed."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    fake.respond(["podman", "machine", "list", "--format", "json"], "[]")
    fake.respond(
        ["podman", "machine", "inspect", name, "--format", "json"],
        json.dumps([_machine_document()]),
    )
    fake.respond(
        ["podman", "system", "connection", "list", "--format", "json"],
        json.dumps(
            [
                {
                    "Name": "podman-machine-default",
                    "Default": True,
                    "IsMachine": True,
                    "URI": "unix:///private/tmp/podman/candidate.sock",
                }
            ]
        ),
    )

    with pytest.raises(PodmanProvisioningError):
        create_candidate_machine(catalog, manifest, paths, fake.seams(), tmp_path / "home")


def test_create_candidate_machine_rejects_rootful_machine(tmp_path: Path) -> None:
    """Verify that a rootful machine inspection fails closed."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    paths = _paths(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    fake.respond(["podman", "machine", "list", "--format", "json"], "[]")
    fake.respond(
        ["podman", "machine", "inspect", name, "--format", "json"],
        json.dumps([_machine_document(rootful=True)]),
    )

    with pytest.raises(PodmanProvisioningError):
        create_candidate_machine(catalog, manifest, paths, fake.seams(), tmp_path / "home")


def test_remove_incomplete_candidate_preserves_prior_active(tmp_path: Path) -> None:
    """Verify that candidate cleanup leaves the prior active record unchanged."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseManifest

    catalog_raw = _catalog_dict()
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    store = _store(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    prior = InstallStateRecord(
        schema_version=1,
        release_id="prior-release",
        release_manifest_sha256=_PLACEHOLDER,
        machine_name=f"hephaestus-isolation-{_PLACEHOLDER}",
        podman_ownership=OWNERSHIP_OPERATOR_COMPATIBLE,
        release_directory="/opt/hephaestus-isolation/prior",
    )
    store.write_active(prior)
    before = store.active_path.read_bytes()
    fake.respond(["podman", "machine", "list", "--format", "json"], json.dumps([{"Name": name}]))
    candidate_file = store.root / "release" / "candidate"
    fake.files.add(candidate_file)

    remove_incomplete_candidate(name, (candidate_file,), store.root, manifest, store, fake.seams())

    assert store.active_path.read_bytes() == before
    assert store.load_active() == prior
    assert fake.removed == [candidate_file]
    assert ["podman", "machine", "rm", "--force", name] in fake.commands
    assert fake.privileged_commands() == []


def test_remove_incomplete_candidate_refuses_operator_machine(tmp_path: Path) -> None:
    """Verify that cleanup refuses a machine name that is not release-bound."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseManifest

    manifest = ReleaseManifest.from_mapping(_manifest_dict(_catalog_dict()))
    fake = FakeSeams()
    store = _store(tmp_path)
    operator_file = tmp_path / "operator" / "podman"
    fake.files.add(operator_file)

    with pytest.raises(PodmanProvisioningError):
        remove_incomplete_candidate(
            "hephaestus-ci", (operator_file,), store.root, manifest, store, fake.seams()
        )

    assert fake.commands == []
    assert fake.removed == []
    assert fake.contents == {}


def test_remove_incomplete_candidate_refuses_path_outside_root(tmp_path: Path) -> None:
    """Verify that cleanup refuses candidate paths outside the install root."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseManifest

    manifest = ReleaseManifest.from_mapping(_manifest_dict(_catalog_dict()))
    fake = FakeSeams()
    store = _store(tmp_path)
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    outside = tmp_path / "outside" / "candidate"
    fake.files.add(outside)

    with pytest.raises(PodmanProvisioningError):
        remove_incomplete_candidate(name, (outside,), store.root, manifest, store, fake.seams())

    assert fake.commands == []
    assert fake.removed == []


def test_restore_release_package_after_failed_upgrade(tmp_path: Path) -> None:
    """Verify that a failed upgrade restores the retained release-owned package."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    store = _store(tmp_path)
    paths = _paths(tmp_path)
    retained = _package(tmp_path, fake)
    receipt = _receipt(catalog_raw)
    fake.respond([*_SUDO_PREFIX, "-pkg", str(retained), "-target", "/"], "installer ok")
    fake.hashes[paths.executable] = "c" * 64
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = f"hephaestus-isolation-{digest}"
    fake.respond(
        ["podman", "machine", "inspect", name, "--format", "json"],
        json.dumps([_machine_document()]),
    )
    fake.respond(["podman", "--connection", name, "info"], "healthy")

    restore_release_package(
        retained,
        receipt,
        paths,
        catalog,
        manifest,
        store,
        fake.seams(),
        ownership=OWNERSHIP_RELEASE_OWNED,
        machine_name=name,
        explicit_failure=True,
        prior_executable_sha256="c" * 64,
    )

    assert fake.privileged_commands() == [[*_SUDO_PREFIX, "-pkg", str(retained), "-target", "/"]]
    assert [entry.phase for entry in store.read_journal()] == ["podman-package-restored"]


def test_restore_release_package_requires_explicit_failure(tmp_path: Path) -> None:
    """Verify that no restore runs without an explicit upgrade failure."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    store = _store(tmp_path)
    paths = _paths(tmp_path)
    retained = _package(tmp_path, fake)

    with pytest.raises(PodmanProvisioningError):
        restore_release_package(
            retained,
            _receipt(catalog_raw),
            paths,
            catalog,
            manifest,
            store,
            fake.seams(),
            ownership=OWNERSHIP_RELEASE_OWNED,
            machine_name="hephaestus-isolation-" + "a" * 64,
            explicit_failure=False,
            prior_executable_sha256="c" * 64,
        )

    assert fake.privileged_commands() == []


def test_restore_release_package_refuses_tampered_retained_package(tmp_path: Path) -> None:
    """Verify that a tampered retained package is never reinstalled."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    catalog_raw = _catalog_dict()
    catalog = ReleaseCatalog.from_mapping(catalog_raw)
    manifest = ReleaseManifest.from_mapping(_manifest_dict(catalog_raw))
    fake = FakeSeams()
    store = _store(tmp_path)
    paths = _paths(tmp_path)
    retained = _package(tmp_path, fake, tampered=True)

    with pytest.raises(PodmanProvisioningError):
        restore_release_package(
            retained,
            _receipt(catalog_raw),
            paths,
            catalog,
            manifest,
            store,
            fake.seams(),
            ownership=OWNERSHIP_RELEASE_OWNED,
            machine_name="hephaestus-isolation-" + "a" * 64,
            explicit_failure=True,
            prior_executable_sha256="c" * 64,
        )

    assert fake.privileged_commands() == []


def test_operator_owned_state_is_byte_identical_after_recovery(tmp_path: Path) -> None:
    """Verify that recovery never changes operator-owned files or machines."""
    from hephaestus.automation.codex_adapter_distribution import ReleaseCatalog, ReleaseManifest

    manifest = ReleaseManifest.from_mapping(_manifest_dict(_catalog_dict()))
    fake = FakeSeams()
    store = _store(tmp_path)
    paths = _paths(tmp_path)
    operator_file = tmp_path / "operator" / "podman-config"
    operator_file.parent.mkdir(parents=True)
    operator_file.write_bytes(b"operator-owned-bytes")
    fake.files.update({paths.executable, paths.package_receipt, operator_file})
    fake.contents[operator_file] = operator_file.read_bytes()
    before = operator_file.read_bytes()

    with pytest.raises(PodmanProvisioningError):
        restore_release_package(
            paths.executable,
            _receipt(_catalog_dict()),
            paths,
            ReleaseCatalog.from_mapping(_catalog_dict()),
            manifest,
            store,
            fake.seams(),
            ownership=OWNERSHIP_OPERATOR_COMPATIBLE,
            machine_name="hephaestus-ci",
            explicit_failure=True,
            prior_executable_sha256="c" * 64,
        )

    with pytest.raises(PodmanProvisioningError):
        remove_incomplete_candidate(
            "hephaestus-ci", (operator_file,), store.root, manifest, store, fake.seams()
        )

    assert operator_file.read_bytes() == before
    assert fake.privileged_commands() == []
    assert fake.mutating_machine_commands() == []
    assert fake.removed == []
