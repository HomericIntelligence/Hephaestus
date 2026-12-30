"""Behavior tests for the Codex adapter install and recovery orchestration."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from hephaestus.automation.codex_adapter_distribution import (
    InstallStateRecord,
    InstallStateStore,
    PodmanProvisioningError,
    ReleaseCatalog,
    ReleaseManifest,
    adapter_command_json,
    canonical_json,
    diagnose_install_state,
    install_adapter,
    podman_paths,
    remove_adapter,
    rollback_adapter,
    upgrade_adapter,
)
from tests.unit.automation.test_codex_adapter_provisioning import (
    FakeSeams,
    _catalog_dict,
    _manifest_dict,
    _paths,
)


def _models() -> tuple[ReleaseCatalog, ReleaseManifest]:
    raw = _catalog_dict()
    return ReleaseCatalog.from_mapping(raw), ReleaseManifest.from_mapping(_manifest_dict(raw))


def _seams(catalog: ReleaseCatalog, manifest: ReleaseManifest, root: Path) -> FakeSeams:
    paths = podman_paths(root, catalog.machine_image.asset)
    release = root / "releases" / manifest.release_id
    fake = FakeSeams()
    fake.files.update({paths.executable, paths.package_receipt})
    for path, digest in (
        (paths.machine_image, manifest.machine_image_sha256),
        (release / "packages" / catalog.podman.installer_asset, manifest.podman_installer_sha256),
        (release / manifest.adapter_wheel_asset, manifest.adapter_wheel_sha256),
        (release / manifest.oci_archive_asset, manifest.oci_archive_sha256),
        (release / manifest.sbom_asset, manifest.sbom_sha256),
        (release / manifest.provenance_asset, manifest.provenance_sha256),
        (release / manifest.checksums_asset, manifest.checksums_sha256),
        (release / catalog.codex.artifact_asset, manifest.codex_artifact_sha256),
    ):
        fake.files.add(path)
        fake.hashes[path] = digest
    fake.hashes[paths.executable] = "f" * 64
    fake.respond(["podman", "--version"], "podman version 5.8.2")
    fake.respond(
        ["/usr/bin/codesign", "-dv", "--verbose=4", str(paths.executable)],
        f"Authority={catalog.podman.signing_identity}",
    )
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = "hephaestus-isolation-" + digest
    machine = {
        "Name": name,
        "Image": str(paths.machine_image),
        "VMType": "applehv",
        "Rootful": False,
        "State": "running",
        "Mounts": [],
    }
    fake.respond(
        ["podman", "machine", "inspect", name, "--format", "json"],
        json.dumps([machine]),
    )
    fake.respond(
        [
            "podman",
            "--connection",
            name,
            "image",
            "inspect",
            manifest.oci_archive_sha256,
            "--format",
            "json",
        ],
        json.dumps([{"Id": manifest.oci_archive_sha256}]),
    )
    return fake


def test_install_records_ordered_phases_and_atomic_activation(tmp_path: Path) -> None:
    """A verified install journals mutations and activates only after all checks."""
    catalog, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    fake_seams = _seams(catalog, manifest, root)
    seams = fake_seams.seams()
    record = install_adapter(
        catalog=catalog,
        manifest=manifest,
        install_root=root,
        install_state=store,
        seams=seams,
        operator_home=tmp_path / "home",
    )

    phases = [(entry.phase, entry.detail) for entry in store.read_journal()]
    assert phases[0][0] == "manifest-before-write"
    assert phases[-1] == ("active", manifest.release_id)
    assert store.load_active() == record
    assert record.podman_ownership == "operator-owned-compatible"
    lock = json.loads(
        fake_seams.written[root / "releases" / manifest.release_id / "deployment-lock-v2.json"]
    )
    release_root = root / "releases" / manifest.release_id
    assert fake_seams.written[release_root / "release-manifest.json"] == canonical_json(
        manifest.to_mapping()
    )
    assert fake_seams.written[release_root / "release-catalog.json"] == canonical_json(
        catalog.to_mapping()
    )
    phases = [(entry.phase, entry.detail) for entry in store.read_journal()]
    assert phases.index(("release-metadata-written", manifest.release_id)) < phases.index(
        ("deployment-lock-before", manifest.release_id)
    )
    assert lock["podman_executable_sha256"] == "f" * 64
    assert lock["oci_loaded_digest"] == manifest.oci_archive_sha256
    assert json.loads(adapter_command_json("install", record))["release_id"] == manifest.release_id


def test_install_rejects_incompatible_operator_before_external_change(tmp_path: Path) -> None:
    """Incompatible operator Podman state blocks all mutation before machines."""
    catalog, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    paths = _paths(tmp_path)
    fake_seams = FakeSeams()
    fake_seams.files.update({paths.executable, paths.package_receipt})
    fake_seams.respond(["podman", "--version"], "podman version 0.0.1")
    fake_seams.respond(
        ["/usr/bin/codesign", "-dv", "--verbose=4", str(paths.executable)],
        "Authority=OtherSigner",
    )
    fake_seams.respond(["podman", "machine", "list", "--format", "json"], "[]")
    seams = fake_seams.seams()

    with pytest.raises(PodmanProvisioningError):
        install_adapter(
            catalog=catalog,
            manifest=manifest,
            install_root=root,
            install_state=store,
            seams=seams,
            operator_home=tmp_path / "home",
        )
    assert not any(command[0] == "/usr/bin/sudo" for command in fake_seams.commands)
    assert not any(command[:3] == ["podman", "machine", "init"] for command in fake_seams.commands)
    assert not any(command[:3] == ["podman", "machine", "rm"] for command in fake_seams.commands)


def test_failed_first_install_cleans_candidate_without_active_record(tmp_path: Path) -> None:
    """An interrupted first install keeps no active state and cleans its machine."""
    catalog, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    seams = _seams(catalog, manifest, root).seams()

    def fail_image_load(*_args: object, **_kwargs: object) -> None:
        raise PodmanProvisioningError("image failed")

    with pytest.raises(PodmanProvisioningError):
        install_adapter(
            catalog=catalog,
            manifest=manifest,
            install_root=root,
            install_state=store,
            seams=seams,
            operator_home=tmp_path / "home",
            image_loader=fail_image_load,
        )
    assert store.load_active() is None


def test_rollback_restores_retained_active_record(tmp_path: Path) -> None:
    """Rollback selects the retained active predecessor without package changes."""
    _, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    first = InstallStateRecord(
        schema_version=1,
        release_id="release-a",
        release_manifest_sha256="a" * 64,
        machine_name="hephaestus-isolation-" + "a" * 64,
        podman_ownership="release-owned",
        release_directory="/opt/hephaestus-isolation/release-a",
    )
    store.write_active(first)
    second = InstallStateRecord(
        schema_version=1,
        release_id=manifest.release_id,
        release_manifest_sha256="b" * 64,
        machine_name="hephaestus-isolation-" + manifest.release_id,
        podman_ownership="release-owned",
        release_directory="/opt/hephaestus-isolation/" + manifest.release_id,
    )
    store.write_active(second)

    restored = rollback_adapter(store)

    assert restored == first
    assert store.load_active() == first
    assert any(entry.phase == "rollback" for entry in store.read_journal())


def test_remove_preserves_unrecorded_and_operator_owned_state(tmp_path: Path) -> None:
    """Removal leaves unrecorded machines and operator-owned Podman untouched."""
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    fake_seams = FakeSeams()
    fake_seams.respond(["podman", "machine", "list", "--format", "json"], "[]")
    seams = fake_seams.seams()

    removed = remove_adapter(
        catalog=None,
        manifest=None,
        install_root=root,
        install_state=store,
        seams=seams,
    )

    assert json.loads(removed)["removed"] is False
    assert store.load_active() is None


def test_absent_ownership_probe_returns_observation(tmp_path: Path) -> None:
    """Diagnostics report an empty store without creating active state."""
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    assert diagnose_install_state(store).active_present is False
    assert diagnose_install_state(store).degraded is False


def test_json_upgrade_command_uses_the_same_atomic_activation(tmp_path: Path) -> None:
    """The CLI surface returns the recorded activation as canonical JSON."""
    from hephaestus.automation.codex_adapter_install_cli import run_codex_adapter_command

    catalog, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    seams = _seams(catalog, manifest, root).seams()
    manifest_path = root / "release.json"
    manifest_path.write_bytes(canonical_json(manifest.to_mapping()))

    output = run_codex_adapter_command(
        [
            "upgrade",
            "--install-root",
            str(root),
            "--operator-home",
            str(tmp_path / "home"),
            "--release-manifest",
            str(manifest_path),
        ],
        seams=seams,
        catalog_loader=lambda _root: catalog,
    )

    assert json.loads(output)["command"] == "upgrade"
    assert json.loads(output)["release_id"] == manifest.release_id


def test_cli_loads_sibling_catalog_and_stages_external_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optional asset directory supplies the bound catalog and staged payloads."""
    from hephaestus.automation import codex_adapter_install_cli as cli

    catalog, manifest = _models()
    root = tmp_path / "install-root"
    assets = tmp_path / "downloaded-release"
    assets.mkdir()
    manifest_path = assets / "release-manifest.json"
    manifest_path.write_bytes(canonical_json(manifest.to_mapping()))
    ignored_catalog = tmp_path / "tracked-catalog.json"
    loader_paths: list[Path | None] = []
    staged: list[tuple[Path, Path, Path]] = []

    def load_catalog(path: Path | None) -> ReleaseCatalog:
        loader_paths.append(path)
        return catalog

    def stage(
        release_assets: Path,
        staged_catalog: ReleaseCatalog,
        staged_manifest: ReleaseManifest,
        install_root: Path,
        _seams: object,
        *,
        release_manifest: Path,
    ) -> None:
        assert staged_catalog == catalog
        assert staged_manifest == manifest
        staged.append((release_assets, install_root, release_manifest))

    record = InstallStateRecord(
        schema_version=1,
        release_id=manifest.release_id,
        release_manifest_sha256=hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest(),
        machine_name="hephaestus-isolation-" + "a" * 64,
        podman_ownership="operator-owned-compatible",
        release_directory=str(root / "releases" / manifest.release_id),
    )
    monkeypatch.setattr(cli, "stage_release_assets", stage, raising=False)
    monkeypatch.setattr(cli, "install_adapter", lambda **_kwargs: record)

    output = cli.run_codex_adapter_command(
        [
            "install",
            "--install-root",
            str(root),
            "--release-manifest",
            str(manifest_path),
            "--catalog",
            str(ignored_catalog),
            "--release-assets",
            str(assets),
        ],
        seams=FakeSeams().seams(),
        catalog_loader=load_catalog,
    )

    assert json.loads(output)["command"] == "install"
    assert loader_paths == [assets / "release-catalog.json"]
    assert staged == [(assets, root, manifest_path)]


def test_install_verifies_all_assets_before_any_mutation(tmp_path: Path) -> None:
    """A wrong digest cannot create install state or start a Podman command."""
    catalog, manifest = _models()
    root = tmp_path / "clean-install-root"
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    fake_seams = _seams(catalog, manifest, root)
    paths = podman_paths(root, catalog.machine_image.asset)
    fake_seams.hashes[paths.machine_image] = "0" * 64

    with pytest.raises(PodmanProvisioningError, match="machine image digest"):
        install_adapter(
            catalog=catalog,
            manifest=manifest,
            install_root=root,
            install_state=store,
            seams=fake_seams.seams(),
            operator_home=tmp_path / "home",
        )

    assert not root.exists()
    assert fake_seams.commands == []
    assert fake_seams.written == {}


def test_diagnose_command_does_not_require_a_release_manifest(tmp_path: Path) -> None:
    """The diagnostics command reads state without installing a release."""
    from hephaestus.automation.codex_adapter_install_cli import run_codex_adapter_command

    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    catalog, manifest = _models()

    output = run_codex_adapter_command(
        ["diagnose", "--install-root", str(root)],
        seams=_seams(catalog, manifest, root).seams(),
    )

    assert json.loads(output)["degraded"] is False


def test_remove_deletes_only_the_recorded_release_owned_candidate(tmp_path: Path) -> None:
    """Removal binds the active machine and records exactly what was removed."""
    _, manifest = _models()
    digest = hashlib.sha256(canonical_json(manifest.to_mapping())).hexdigest()
    name = "hephaestus-isolation-" + digest
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    store.write_active(
        InstallStateRecord(
            schema_version=1,
            release_id=manifest.release_id,
            release_manifest_sha256=hashlib.sha256(
                canonical_json(manifest.to_mapping())
            ).hexdigest(),
            machine_name=name,
            podman_ownership="release-owned",
            release_directory=str(root / "releases" / manifest.release_id),
        )
    )
    fake_seams = FakeSeams()
    fake_seams.respond(
        ["podman", "machine", "list", "--format", "json"],
        json.dumps([{"Name": name}]),
    )

    result = json.loads(remove_adapter(None, manifest, root, store, fake_seams.seams()))

    assert result["removed"] is True
    assert ["podman", "machine", "rm", "--force", name] in fake_seams.commands
    assert not any(command[0] == "/usr/bin/sudo" for command in fake_seams.commands)


def test_remove_without_manifest_preserves_operator_owned_records(tmp_path: Path) -> None:
    """A remove without an active release record cannot erase operator state."""
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    store.write_active(
        InstallStateRecord(
            schema_version=1,
            release_id="operator-release",
            release_manifest_sha256="a" * 64,
            machine_name="operator-machine",
            podman_ownership="operator-owned-compatible",
            release_directory="/opt/operator/podman",
        )
    )

    with pytest.raises(PodmanProvisioningError):
        remove_adapter(None, None, root, store, FakeSeams().seams())

    active = store.load_active()
    assert active is not None
    assert active.machine_name == "operator-machine"


def test_install_is_idempotent_only_for_the_same_release(tmp_path: Path) -> None:
    """A repeated exact release does not create a second machine."""
    catalog, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    seams = _seams(catalog, manifest, root).seams()

    first = install_adapter(
        catalog=catalog,
        manifest=manifest,
        install_root=root,
        install_state=store,
        seams=seams,
        operator_home=tmp_path / "home",
    )
    initial_journal = len(store.read_journal())
    second = install_adapter(
        catalog=catalog,
        manifest=manifest,
        install_root=root,
        install_state=store,
        seams=seams,
        operator_home=tmp_path / "home",
    )

    assert second == first
    assert len(store.read_journal()) == initial_journal


def test_failed_upgrade_restores_retained_package_and_active_record(tmp_path: Path) -> None:
    """An explicit upgrade failure restores only the release-owned prior package."""
    catalog, manifest = _models()
    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    store = InstallStateStore(root, lock_timeout_seconds=0.01)
    store.initialize()
    prior = InstallStateRecord(
        schema_version=1,
        release_id="release-a",
        release_manifest_sha256="a" * 64,
        machine_name="hephaestus-isolation-" + "a" * 64,
        podman_ownership="release-owned",
        release_directory=str(root / "releases" / "release-a"),
    )
    store.write_active(prior)
    fake_seams = _seams(catalog, manifest, root)
    paths = podman_paths(root, catalog.machine_image.asset)
    fake_seams.files.discard(paths.executable)
    fake_seams.files.discard(paths.package_receipt)
    fake_seams.hashes[paths.executable] = manifest.podman_installer_sha256
    old_package = root / "releases" / "release-a" / "packages" / catalog.podman.installer_asset
    fake_seams.files.add(old_package)
    fake_seams.hashes[old_package] = manifest.podman_installer_sha256
    fake_seams.respond(
        ["/usr/bin/codesign", "-dv", "--verbose=4", "/usr/local/bin/podman"],
        f"Authority={catalog.podman.signing_identity}",
    )
    for package in (
        root / "releases" / manifest.release_id / "packages" / catalog.podman.installer_asset,
        old_package,
    ):
        fake_seams.respond(
            ["/usr/sbin/pkgutil", "--check-signature", str(package)],
            "Authority=" + catalog.podman.signing_identity,
        )
    fake_seams.respond(
        ["podman", "machine", "list", "--format", "json"],
        "[]",
    )
    fake_seams.respond(
        ["podman", "machine", "inspect", prior.machine_name, "--format", "json"],
        '[{"State":"running"}]',
    )

    def fail_image_load(*_args: object, **_kwargs: object) -> None:
        raise PodmanProvisioningError("image failed")

    with pytest.raises(PodmanProvisioningError):
        upgrade_adapter(
            catalog,
            manifest,
            root,
            store,
            fake_seams.seams(),
            tmp_path / "home",
            image_loader=fail_image_load,
        )

    assert store.load_active() == prior
    assert any(
        command[:2] == ["/usr/bin/sudo", "/usr/sbin/installer"] for command in fake_seams.commands
    )
    assert any(entry.phase == "podman-package-restored" for entry in store.read_journal())
