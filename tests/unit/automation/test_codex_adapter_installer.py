"""Behavior tests for the Linux host-Codex adapter installer."""

from __future__ import annotations

import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from hephaestus.agents.codex_adapter_admission import CodexAdapterDeploymentLockV2
from hephaestus.automation.codex_adapter_distribution import InstallStateStore
from hephaestus.automation.codex_adapter_installer import (
    ADAPTER_ENTRY_POINT_GROUP,
    ADAPTER_ENTRY_POINT_NAME,
    ADAPTER_RELEASE_ID,
    LinuxAdapterInstallError,
    build_installed_tree,
    collect_host_codex,
    diagnose_install,
    install_adapter,
    load_linux_release_catalog,
    remove_install,
    verify_adapter_wheel,
)
from hephaestus.fleet.provider import ProviderError

WHEEL_ASSET = "hephaestus_agent_isolation_adapter-1.0.0-py3-none-any.whl"
WHEEL_TAGS = ("py3", "none", "any")
DIST_INFO = "hephaestus_agent_isolation_adapter-1.0.0.dist-info"


def _wheel_bytes(directory: Path) -> Path:
    """Build a minimal synthetic wheel that passes zip + name checks."""
    wheel = directory / WHEEL_ASSET
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr(
            "agent_isolation_adapter/__init__.py",
            "from agent_isolation_adapter.lifecycle import PodmanIsolationAdapter, factory\n",
        )
        archive.writestr(
            "agent_isolation_adapter/lifecycle.py",
            "class PodmanIsolationAdapter:\n    pass\n\n"
            "def factory():\n    return PodmanIsolationAdapter()\n",
        )
        archive.writestr(
            f"{DIST_INFO}/METADATA",
            "Metadata-Version: 2.1\nName: hephaestus-agent-isolation-adapter\nVersion: 1.0.0\n",
        )
        archive.writestr(
            f"{DIST_INFO}/entry_points.txt",
            f"[{ADAPTER_ENTRY_POINT_GROUP}]\n"
            f"{ADAPTER_ENTRY_POINT_NAME} = agent_isolation_adapter.lifecycle:factory\n",
        )
        rows = [
            ("agent_isolation_adapter/__init__.py", ""),
            ("agent_isolation_adapter/lifecycle.py", ""),
            (f"{DIST_INFO}/METADATA", ""),
            (f"{DIST_INFO}/entry_points.txt", ""),
            (f"{DIST_INFO}/RECORD", ""),
        ]
        record_lines = []
        for rel, _ in rows:
            record_lines.append(f"{rel},sha256=,0")
        archive.writestr(f"{DIST_INFO}/RECORD", "\n".join(record_lines) + "\n")
    return wheel


def _catalog(
    tmp_path: Path,
    *,
    base_image_ref: str = "PLACEHOLDER/base-image",
    base_image_digest: str = "0" * 64,
    forwarder_image_ref: str = "PLACEHOLDER/achaean-relay-forwarder",
    forwarder_image_digest: str = "0" * 64,
    relay_endpoint: str = "https://api.example.test",
    relay_max_body_bytes: int = 1048576,
) -> Path:
    """Write a valid canonical catalog next to the tests."""
    import json

    catalog = {
        "adapter_entry_point_factory": "factory",
        "adapter_entry_point_group": ADAPTER_ENTRY_POINT_GROUP,
        "adapter_entry_point_module": "agent_isolation_adapter.lifecycle",
        "adapter_entry_point_name": ADAPTER_ENTRY_POINT_NAME,
        "adapter_name": "hephaestus-agent-isolation-adapter",
        "adapter_version": "1.0.0",
        "adapter_wheel_asset": WHEEL_ASSET,
        "base_image_digest": base_image_digest,
        "base_image_ref": base_image_ref,
        "cpu_count": 2,
        "disk_gib": 20,
        "forwarder_image_digest": forwarder_image_digest,
        "forwarder_image_ref": forwarder_image_ref,
        "relay_endpoint": relay_endpoint,
        "relay_max_body_bytes": relay_max_body_bytes,
        "host_architecture": "x86_64",
        "host_operating_system": "linux",
        "host_provider": "podman",
        "host_rootless": True,
        "memory_mib": 4096,
        "related_issues": [3062],
        "schema_version": 1,
        "wheel_tags": list(WHEEL_TAGS),
    }
    data = json.dumps(catalog, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode(
        "utf-8"
    )
    path = tmp_path / "catalog-linux.json"
    path.write_bytes(data)
    return path


def _fake_executable(tmp_path: Path) -> Path:
    executable = tmp_path / "fake-codex"
    executable.write_bytes(b"\x7fELF\x02\x01\x01\x00\x00\x00\x00\x00\x00" + b"\x00" * 54)
    executable.chmod(0o755)
    return executable


def _fake_host_codex(monkeypatch, executable: Path, version_output: str = "codex-cli 0.172.0"):
    from hephaestus.automation import codex_adapter_installer as installer

    def _resolve(command):
        return SimpleNamespace(
            command=(str(executable),),
            executable=executable,
            directory=executable.parent,
        )

    def _version(command, *, env, timeout):
        return version_output

    monkeypatch.setattr(installer, "resolve_codex_installation", _resolve)
    monkeypatch.setattr(installer, "read_provider_version", _version)


_CONFIGURED_IMAGE_REF = "example.test/achaean-lifeboat"
_CONFIGURED_IMAGE_DIGEST = "ab" * 32


_CONFIGURED_FORWARDER_REF = "example.test/achaean-relay-forwarder"
_CONFIGURED_FORWARDER_DIGEST = "ef" * 32
_CONFIGURED_RELAY_ENDPOINT = "https://api.example.test"
_CONFIGURED_RELAY_MAX_BODY_BYTES = 1048576


def _configured_catalog(tmp_path: Path) -> Path:
    """Write a catalog whose guest base image is configured."""
    return _catalog(
        tmp_path,
        base_image_ref=_CONFIGURED_IMAGE_REF,
        base_image_digest=_CONFIGURED_IMAGE_DIGEST,
    )


def _v3_catalog(tmp_path: Path) -> Path:
    """Write a catalog whose guest image, forwarder, and relay are configured."""
    return _catalog(
        tmp_path,
        base_image_ref=_CONFIGURED_IMAGE_REF,
        base_image_digest=_CONFIGURED_IMAGE_DIGEST,
        forwarder_image_ref=_CONFIGURED_FORWARDER_REF,
        forwarder_image_digest=_CONFIGURED_FORWARDER_DIGEST,
        relay_endpoint=_CONFIGURED_RELAY_ENDPOINT,
        relay_max_body_bytes=_CONFIGURED_RELAY_MAX_BODY_BYTES,
    )


def _fake_podman(monkeypatch, *, local_image: str | None = None, fail_pull: bool = False):
    """Replace the podman seam with a recorder; return the call list."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls: list[tuple[str, ...]] = []

    def _run(args, *, timeout):
        calls.append(tuple(args))
        if fail_pull and args[0] == "pull":
            raise installer.subprocess.CalledProcessError(1, ("podman", *args))
        if args[0] == "image" and args[1] == "inspect":
            if local_image is not None:
                return local_image
            return f"{_CONFIGURED_IMAGE_REF}@sha256:{_CONFIGURED_IMAGE_DIGEST}"
        return ""

    monkeypatch.setattr(installer, "_podman_run", _run)
    return calls


def _fake_stage_guest_image(monkeypatch, calls: list[str] | None = None) -> None:
    """Replace the staging step with a call recorder."""
    from hephaestus.automation import codex_adapter_installer as installer

    def _stage(catalog):
        if calls is not None:
            calls.append("stage")

    monkeypatch.setattr(installer, "stage_guest_image", _stage)


def test_stage_guest_image_rejects_an_unconfigured_catalog(monkeypatch, tmp_path: Path) -> None:
    """A placeholder catalog fails fast and never reaches podman."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls = _fake_podman(monkeypatch)
    catalog, _, _ = installer.load_linux_release_catalog(_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="not configured"):
        installer.stage_guest_image(catalog)
    assert calls == []


def test_stage_guest_image_pulls_and_verifies_the_configured_image(
    monkeypatch, tmp_path: Path
) -> None:
    """The configured image is pulled by exact ref@digest and digest-checked."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls = _fake_podman(monkeypatch)
    catalog, _, _ = installer.load_linux_release_catalog(_configured_catalog(tmp_path))
    installer.stage_guest_image(catalog)
    image = f"{_CONFIGURED_IMAGE_REF}@sha256:{_CONFIGURED_IMAGE_DIGEST}"
    assert calls[0] == ("pull", image)
    assert calls[1][:2] == ("image", "inspect")
    assert image in calls[1]


def test_stage_guest_image_rejects_a_digest_mismatch(monkeypatch, tmp_path: Path) -> None:
    """A local image whose digest differs from the catalog fails the install."""
    from hephaestus.automation import codex_adapter_installer as installer

    _fake_podman(
        monkeypatch,
        local_image=f"{_CONFIGURED_IMAGE_REF}@sha256:{'cd' * 32}",
    )
    catalog, _, _ = installer.load_linux_release_catalog(_configured_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="digest mismatch"):
        installer.stage_guest_image(catalog)


def test_stage_guest_image_reports_pull_failure_with_recovery(monkeypatch, tmp_path: Path) -> None:
    """A failed pull names the recovery path instead of leaking a raw traceback."""
    from hephaestus.automation import codex_adapter_installer as installer

    _fake_podman(monkeypatch, fail_pull=True)
    catalog, _, _ = installer.load_linux_release_catalog(_configured_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="pull failed"):
        installer.stage_guest_image(catalog)


def test_stage_guest_image_reports_a_missing_podman(monkeypatch, tmp_path: Path) -> None:
    """A missing podman executable maps to a clear error, not a raw OSError."""
    from hephaestus.automation import codex_adapter_installer as installer

    def _missing(args, *, timeout):
        raise FileNotFoundError(2, "No such file or directory: 'podman'")

    monkeypatch.setattr(installer, "_podman_run", _missing)
    catalog, _, _ = installer.load_linux_release_catalog(_configured_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="podman"):
        installer.stage_guest_image(catalog)


def test_stage_guest_image_maps_bounded_wait_timeouts(monkeypatch, tmp_path: Path) -> None:
    """The pull and the inspect timeouts both map to install errors."""
    from hephaestus.automation import codex_adapter_installer as installer

    catalog, _, _ = installer.load_linux_release_catalog(_configured_catalog(tmp_path))
    calls: list[tuple[str, ...]] = []

    def _timeout_on_pull(args, *, timeout):
        calls.append(tuple(args))
        raise installer.subprocess.TimeoutExpired(cmd=("podman", *args), timeout=timeout)

    monkeypatch.setattr(installer, "_podman_run", _timeout_on_pull)
    with pytest.raises(LinuxAdapterInstallError, match="timed out"):
        installer.stage_guest_image(catalog)
    assert len(calls) == 1

    def _timeout_on_inspect(args, *, timeout):
        calls.append(tuple(args))
        if args[0] == "image":
            raise installer.subprocess.TimeoutExpired(cmd=("podman", *args), timeout=timeout)
        return ""

    monkeypatch.setattr(installer, "_podman_run", _timeout_on_inspect)
    with pytest.raises(LinuxAdapterInstallError, match="verification failed"):
        installer.stage_guest_image(catalog)


def test_install_adapter_cleans_up_when_guest_image_staging_fails(
    monkeypatch, tmp_path: Path
) -> None:
    """A staging failure leaves no lock and no active record."""
    from hephaestus.automation import codex_adapter_installer as installer

    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)

    def _failing_run(args, *, timeout):
        raise installer.subprocess.CalledProcessError(1, ("podman", *args))

    monkeypatch.setattr(installer, "_podman_run", _failing_run)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    with pytest.raises(LinuxAdapterInstallError, match="pull failed"):
        install_adapter(
            wheel_path=wheel,
            install_root=root,
            catalog_path=_configured_catalog(tmp_path),
            host_platform="linux",
            host_machine="x86_64",
            podman_available=True,
        )
    assert not (root / "extracted").exists()
    assert not (root / "deployment-lock.json").exists()


def test_install_adapter_stages_the_guest_image_before_writing_the_lock(
    monkeypatch, tmp_path: Path
) -> None:
    """Staging runs before the lock write, and the lock binds the catalog digest."""
    from hephaestus.automation import codex_adapter_installer as installer

    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    calls: list[str] = []
    _fake_stage_guest_image(monkeypatch, calls)
    real_lock = installer.build_deployment_lock

    def _recording_lock(**kwargs):
        calls.append("lock")
        return real_lock(**kwargs)

    monkeypatch.setattr(installer, "build_deployment_lock", _recording_lock)
    wheel = _wheel_bytes(tmp_path)
    result = install_adapter(
        wheel_path=wheel,
        install_root=tmp_path / "install-root",
        catalog_path=_configured_catalog(tmp_path),
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )
    assert calls == ["stage", "lock"]
    assert result.lock.guest_image_sha256 == _CONFIGURED_IMAGE_DIGEST


def test_load_linux_release_catalog_parses_the_real_catalog() -> None:
    """Verify that the real tracked catalog parses strictly."""
    catalog, source, digest = load_linux_release_catalog()
    assert catalog.adapter_wheel_asset == WHEEL_ASSET
    assert catalog.related_issues == (3062,)
    assert catalog.wheel_tags == WHEEL_TAGS
    assert source.name == "codex_adapter_release_catalog_linux.json"
    assert len(digest) == 64


def test_load_linux_release_catalog_rejects_unknown_fields(tmp_path: Path) -> None:
    """Verify that unknown catalog fields are rejected."""
    path = _catalog(tmp_path)
    import json

    data = json.loads(path.read_bytes())
    data["extra_field"] = "bad"
    import json as _json

    path.write_bytes(
        _json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    with pytest.raises(LinuxAdapterInstallError):
        load_linux_release_catalog(path)


def test_load_linux_release_catalog_rejects_noncanonical_bytes(tmp_path: Path) -> None:
    """Verify that noncanonical catalog bytes are rejected."""
    path = _catalog(tmp_path)
    path.write_bytes(b'{"schema_version": 1}\n')
    with pytest.raises(LinuxAdapterInstallError):
        load_linux_release_catalog(path)


@pytest.mark.parametrize("field", ["forwarder_image_digest", "forwarder_image_ref"])
def test_load_linux_release_catalog_requires_the_forwarder_image(
    tmp_path: Path, field: str
) -> None:
    """A catalog without either forwarder image field is rejected."""
    import json

    path = _catalog(tmp_path)
    data = json.loads(path.read_bytes())
    del data[field]
    path.write_bytes(
        json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    with pytest.raises(LinuxAdapterInstallError):
        load_linux_release_catalog(path)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("forwarder_image_ref", "bad ref"),
        ("forwarder_image_digest", "not-a-digest"),
        ("forwarder_image_digest", "A" * 64),
    ],
    ids=("ref-with-space", "short-digest", "uppercase-digest"),
)
def test_load_linux_release_catalog_rejects_a_bad_forwarder_binding(
    tmp_path: Path, field: str, value: str
) -> None:
    """A malformed forwarder image ref or digest is rejected at the catalog boundary."""
    import json

    path = _catalog(tmp_path)
    data = json.loads(path.read_bytes())
    data[field] = value
    path.write_bytes(
        json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    with pytest.raises(LinuxAdapterInstallError):
        load_linux_release_catalog(path)


def test_verify_adapter_wheel_accepts_matching_wheel(tmp_path: Path) -> None:
    """Verify that a matching wheel is verified."""
    wheel = _wheel_bytes(tmp_path)
    catalog, _, _ = load_linux_release_catalog()
    verified = verify_adapter_wheel(wheel, catalog)
    assert verified.tags == WHEEL_TAGS
    assert verified.sha256 == __import__("hashlib").sha256(wheel.read_bytes()).hexdigest()


def test_verify_adapter_wheel_rejects_mismatched_name(tmp_path: Path) -> None:
    """Verify that a misnamed wheel is rejected."""
    wheel = _wheel_bytes(tmp_path)
    catalog, _, _ = load_linux_release_catalog()
    renamed = tmp_path / "wrong-name.whl"
    renamed.write_bytes(wheel.read_bytes())
    renamed.chmod(0o644)
    # provide a wrong-name wheel to the verifier
    with pytest.raises(LinuxAdapterInstallError):
        verify_adapter_wheel(renamed, catalog)


def test_verify_adapter_wheel_rejects_non_zip(tmp_path: Path) -> None:
    """Verify that a non-zip file is rejected."""
    bad = tmp_path / WHEEL_ASSET
    bad.write_bytes(b"not a zip")
    catalog, _, _ = load_linux_release_catalog()
    with pytest.raises(LinuxAdapterInstallError):
        verify_adapter_wheel(bad, catalog)


def test_build_installed_tree_produces_manifest(tmp_path: Path) -> None:
    """Verify that the extracted tree carries a bound manifest."""
    wheel = _wheel_bytes(tmp_path)
    _, _, raw = load_linux_release_catalog()
    root = tmp_path / "extracted"
    tree_root, manifest, tree_sha256 = build_installed_tree(wheel, root, expected_tags=WHEEL_TAGS)
    assert tree_root == root
    assert [item.path for item in manifest] == sorted(item.path for item in manifest)
    assert len(manifest) == 5
    assert all(0o000 <= item.mode <= 0o777 for item in manifest)
    expected = (
        __import__("hashlib")
        .sha256(
            __import__("json")
            .dumps(
                [
                    {"mode": item.mode, "path": item.path, "sha256": item.sha256, "size": item.size}
                    for item in manifest
                ],
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            )
            .encode("utf-8")
        )
        .hexdigest()
    )
    assert tree_sha256 == expected
    assert raw  # sanity: digest came from real bytes


def test_build_installed_tree_removes_a_traversal_entry(tmp_path: Path) -> None:
    """Verify that an unsafe tree entry is refused and the tree is removed."""
    wheel = tmp_path / WHEEL_ASSET
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("../escape.py", "print('bad')\n")
    root = tmp_path / "extracted"
    with pytest.raises(LinuxAdapterInstallError):
        build_installed_tree(wheel, root, expected_tags=WHEEL_TAGS)
    assert list(tmp_path.iterdir()) == [wheel]
    assert not root.exists()


def test_collect_host_codex_rejects_a_broken_install(monkeypatch, tmp_path: Path) -> None:
    """Verify that an unresolvable host Codex fails closed."""
    from hephaestus.automation import codex_adapter_installer as installer

    def _resolve(command):
        raise ProviderError("provider_installation_unresolved")

    monkeypatch.setattr(installer, "resolve_codex_installation", _resolve)
    with pytest.raises(LinuxAdapterInstallError, match="host Codex is unavailable"):
        collect_host_codex(["codex"])


def test_collect_host_codex_measures_the_native_executable(monkeypatch, tmp_path: Path) -> None:
    """Verify that the native executable is measured and bound."""
    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    identity = collect_host_codex(["codex"])
    assert identity.executable_path == str(executable)
    assert identity.version_output == "codex-cli 0.172.0"
    assert identity.size == executable.stat().st_size
    assert identity.sha256 == __import__("hashlib").sha256(executable.read_bytes()).hexdigest()


def test_install_adapter_completes_the_full_chain(monkeypatch, tmp_path: Path) -> None:
    """Verify that the full chain installs and records one locked deployment."""
    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    catalog_path = _configured_catalog(tmp_path)
    root = tmp_path / "install-root"
    result = install_adapter(
        wheel_path=wheel,
        install_root=root,
        catalog_path=catalog_path,
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )
    assert result.install_root == str(root)
    assert result.catalog_sha256 is not None
    assert result.tree_root == str(root / "extracted")
    assert result.record.release_id == ADAPTER_RELEASE_ID
    assert result.record.machine_name == ADAPTER_RELEASE_ID
    assert result.record.release_manifest_sha256 == result.catalog_sha256
    assert result.record.release_directory == str(root)
    assert result.record.podman_ownership == "operator-owned-compatible"
    assert result.lock.codex_version_output == "codex-cli 0.172.0"
    assert result.lock.guest_image_sha256 == _CONFIGURED_IMAGE_DIGEST
    assert result.lock.extracted_elf_path == str(executable)
    assert (
        result.lock.extracted_elf_sha256
        == __import__("hashlib").sha256(executable.read_bytes()).hexdigest()
    )
    assert result.lock.installed_tree_root == result.tree_root
    assert (root / "extracted").is_dir()
    assert (root / "deployment-lock.json").is_file()
    reloaded = CodexAdapterDeploymentLockV2.from_bytes((root / "deployment-lock.json").read_bytes())
    assert reloaded.extracted_elf_path == str(executable)
    assert reloaded.installed_tree_sha256 == result.lock.installed_tree_sha256
    assert result.lock.codex_executable_size == executable.stat().st_size


def test_install_adapter_rejects_unsupported_host(tmp_path: Path) -> None:
    """Verify that an unsupported host is refused before any work."""
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    with pytest.raises(LinuxAdapterInstallError, match="linux/x86_64"):
        install_adapter(
            wheel_path=wheel,
            install_root=root,
            host_platform="darwin",
            host_machine="arm64",
            podman_available=True,
        )


def test_install_adapter_rejects_missing_podman(tmp_path: Path) -> None:
    """Verify that a missing podman is refused before any work."""
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    with pytest.raises(LinuxAdapterInstallError, match="podman"):
        install_adapter(
            wheel_path=wheel,
            install_root=root,
            host_platform="linux",
            host_machine="x86_64",
            podman_available=False,
        )


def test_install_adapter_rejects_tree_overwrite(monkeypatch, tmp_path: Path) -> None:
    """Verify that an existing installed tree is refused."""
    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    root.mkdir(mode=0o700)
    (root / "extracted").mkdir(mode=0o700)
    with pytest.raises(LinuxAdapterInstallError, match="already exists"):
        install_adapter(
            wheel_path=wheel,
            install_root=root,
            host_platform="linux",
            host_machine="x86_64",
            podman_available=True,
        )


def test_install_adapter_removes_tree_on_failure(monkeypatch, tmp_path: Path) -> None:
    """Verify that the tree is removed when installation fails."""
    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    catalog_path = _configured_catalog(tmp_path)
    root = tmp_path / "install-root"

    from hephaestus.automation import codex_adapter_installer as installer

    def _failing_lock(**kwargs):
        raise LinuxAdapterInstallError("forced failure")

    monkeypatch.setattr(installer, "build_deployment_lock", _failing_lock)
    with pytest.raises(LinuxAdapterInstallError, match="forced failure"):
        install_adapter(
            wheel_path=wheel,
            install_root=root,
            catalog_path=catalog_path,
            host_platform="linux",
            host_machine="x86_64",
            podman_available=True,
        )
    assert not (root / "extracted").exists()
    assert not (root / "deployment-lock.json").exists()


def test_remove_install_deletes_records_and_journals(monkeypatch, tmp_path: Path) -> None:
    """Verify that removal deletes the records and journals."""
    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    install_adapter(
        wheel_path=wheel,
        install_root=root,
        catalog_path=_configured_catalog(tmp_path),
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )
    store = InstallStateStore(root)
    assert store.load_active() is not None
    removed = remove_install(root)
    assert removed.release_id == ADAPTER_RELEASE_ID
    assert store.load_active() is None
    journal = store.read_journal()
    assert journal[-1].phase == "remove"
    with pytest.raises(LinuxAdapterInstallError, match="no active deployment"):
        remove_install(root)


def test_diagnose_install_reports_presence(monkeypatch, tmp_path: Path) -> None:
    """Verify that diagnostics report the installed record."""
    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    install_adapter(
        wheel_path=wheel,
        install_root=root,
        catalog_path=_configured_catalog(tmp_path),
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )
    diagnostic = diagnose_install(root)
    assert diagnostic.active_present is True
    assert diagnostic.degraded is False


# ---------------------------------------------------------------------------
# Relay forwarder staging and the V3 deployment lock (#3923 increment 2).
# ---------------------------------------------------------------------------


def _fake_forwarder_podman(monkeypatch, *, local_digest: str | None = None):
    """Replace the podman seam for forwarder staging; return the call list."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls: list[tuple[str, ...]] = []
    image = f"{_CONFIGURED_FORWARDER_REF}@sha256:{_CONFIGURED_FORWARDER_DIGEST}"

    def _run(args, *, timeout):
        calls.append(tuple(args))
        if args[0] == "image" and args[1] == "inspect":
            if local_digest is not None:
                return local_digest
            return image
        if args[0] == "cp":
            Path(args[2]).write_bytes(b"forwarder-binary")
        return ""

    monkeypatch.setattr(installer, "_podman_run", _run)
    return calls


def test_stage_forwarder_pulls_verifies_and_extracts(monkeypatch, tmp_path: Path) -> None:
    """The forwarder image is pulled by digest and its binary is staged."""
    import hashlib
    import stat

    from hephaestus.automation import codex_adapter_installer as installer

    calls = _fake_forwarder_podman(monkeypatch)
    catalog, _, _ = installer.load_linux_release_catalog(_v3_catalog(tmp_path))
    stage_root = tmp_path / "forwarder"

    staged = installer.stage_forwarder(catalog, stage_root)

    image = f"{_CONFIGURED_FORWARDER_REF}@sha256:{_CONFIGURED_FORWARDER_DIGEST}"
    assert ("pull", image) in calls
    assert ("image", "inspect", "--format", "{{index .RepoDigests 0}}", image) in calls
    create = next(call for call in calls if call[0] == "create")
    container = create[create.index("--name") + 1]
    assert container.startswith("hephaestus-forwarder-")
    assert create[-1] == image
    assert ("cp", f"{container}:/relay-forwarder", str(stage_root / "relay-forwarder")) in calls
    assert ("rm", "--force", container) in calls
    path = Path(staged.path)
    assert path == stage_root / "relay-forwarder"
    assert stat.S_IMODE(path.stat().st_mode) == 0o755
    assert staged.sha256 == hashlib.sha256(b"forwarder-binary").hexdigest()
    assert staged.size == len(b"forwarder-binary")


def test_stage_forwarder_cleans_up_the_created_container_on_failure(
    monkeypatch, tmp_path: Path
) -> None:
    """A failed copy still removes the temporary container."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls: list[tuple[str, ...]] = []

    def _run(args, *, timeout):
        calls.append(tuple(args))
        if args[0] == "cp":
            raise installer.subprocess.CalledProcessError(1, ("podman", *args))
        if args[0] == "image":
            return f"{_CONFIGURED_FORWARDER_REF}@sha256:{_CONFIGURED_FORWARDER_DIGEST}"
        return ""

    monkeypatch.setattr(installer, "_podman_run", _run)
    catalog, _, _ = installer.load_linux_release_catalog(_v3_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="extraction failed"):
        installer.stage_forwarder(catalog, tmp_path / "forwarder")
    assert any(call[0] == "rm" for call in calls)


def test_stage_forwarder_leaves_other_containers_alone_when_create_fails(
    monkeypatch, tmp_path: Path
) -> None:
    """A failed container create never removes an existing container."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls: list[tuple[str, ...]] = []

    def _run(args, *, timeout):
        calls.append(tuple(args))
        if args[0] == "create":
            raise installer.subprocess.CalledProcessError(1, ("podman", *args))
        if args[0] == "image":
            return f"{_CONFIGURED_FORWARDER_REF}@sha256:{_CONFIGURED_FORWARDER_DIGEST}"
        return ""

    monkeypatch.setattr(installer, "_podman_run", _run)
    catalog, _, _ = installer.load_linux_release_catalog(_v3_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="extraction failed"):
        installer.stage_forwarder(catalog, tmp_path / "forwarder")
    assert not any(call[0] == "rm" for call in calls)


def test_stage_forwarder_removes_a_dangling_symlink_after_copy_failure(
    monkeypatch, tmp_path: Path
) -> None:
    """A failed copy that leaves a symbolic link removes the link before raising."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls: list[tuple[str, ...]] = []

    def _run(args, *, timeout):
        calls.append(tuple(args))
        if args[0] == "image":
            return f"{_CONFIGURED_FORWARDER_REF}@sha256:{_CONFIGURED_FORWARDER_DIGEST}"
        if args[0] == "cp":
            Path(args[2]).symlink_to(tmp_path / "missing-forwarder-target")
            return ""
        return ""

    monkeypatch.setattr(installer, "_podman_run", _run)
    catalog, _, _ = installer.load_linux_release_catalog(_v3_catalog(tmp_path))
    stage_root = tmp_path / "forwarder"
    with pytest.raises(LinuxAdapterInstallError, match="extraction failed"):
        installer.stage_forwarder(catalog, stage_root)
    assert not (stage_root / "relay-forwarder").exists()
    assert not (stage_root / "relay-forwarder").is_symlink()
    assert any(call[0] == "rm" for call in calls)


def test_stage_forwarder_refuses_an_existing_destination(monkeypatch, tmp_path: Path) -> None:
    """A pre-existing destination object is never overwritten."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls = _fake_forwarder_podman(monkeypatch)
    stage_root = tmp_path / "forwarder"
    stage_root.mkdir(mode=0o700)
    existing = stage_root / "relay-forwarder"
    existing.write_bytes(b"old")
    catalog, _, _ = installer.load_linux_release_catalog(_v3_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="already exists"):
        installer.stage_forwarder(catalog, stage_root)
    assert existing.read_bytes() == b"old"
    assert not any(call[0] == "cp" for call in calls)


def test_install_adapter_cleans_the_forwarder_staging_on_lock_failure(
    monkeypatch, tmp_path: Path
) -> None:
    """A lock-build failure after forwarder staging removes every staged path."""
    from hephaestus.automation import codex_adapter_installer as installer

    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    _fake_forwarder_podman(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"

    def _failing_lock(**kwargs):
        raise LinuxAdapterInstallError("deployment lock could not be built")

    monkeypatch.setattr(installer, "build_deployment_lock", _failing_lock)
    with pytest.raises(LinuxAdapterInstallError):
        install_adapter(
            wheel_path=wheel,
            install_root=root,
            catalog_path=_v3_catalog(tmp_path),
            host_platform="linux",
            host_machine="x86_64",
            podman_available=True,
        )
    assert not (root / "forwarder").exists()
    assert not (root / "extracted").exists()
    assert not (root / "deployment-lock.json").exists()


def test_stage_forwarder_rejects_an_unconfigured_catalog(monkeypatch, tmp_path: Path) -> None:
    """A placeholder forwarder catalog fails before podman runs."""
    from hephaestus.automation import codex_adapter_installer as installer

    calls: list[tuple[str, ...]] = []

    def _run(args, *, timeout):
        calls.append(tuple(args))
        return ""

    monkeypatch.setattr(installer, "_podman_run", _run)
    catalog, _, _ = installer.load_linux_release_catalog(_configured_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="not configured"):
        installer.stage_forwarder(catalog, tmp_path / "forwarder")
    assert calls == []


def test_stage_forwarder_rejects_a_digest_mismatch(monkeypatch, tmp_path: Path) -> None:
    """A local forwarder image with another digest is refused."""
    from hephaestus.automation import codex_adapter_installer as installer

    _fake_forwarder_podman(
        monkeypatch,
        local_digest=f"{_CONFIGURED_FORWARDER_REF}@sha256:" + "0" * 64,
    )
    catalog, _, _ = installer.load_linux_release_catalog(_v3_catalog(tmp_path))
    with pytest.raises(LinuxAdapterInstallError, match="digest mismatch"):
        installer.stage_forwarder(catalog, tmp_path / "forwarder")


def test_install_adapter_writes_a_v3_lock_when_the_forwarder_is_configured(
    monkeypatch, tmp_path: Path
) -> None:
    """A configured forwarder and relay produce the V3 deployment lock."""
    import hashlib

    from hephaestus.agents.codex_adapter_admission import CodexAdapterDeploymentLockV3

    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    calls = _fake_forwarder_podman(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"

    result = install_adapter(
        wheel_path=wheel,
        install_root=root,
        catalog_path=_v3_catalog(tmp_path),
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )

    lock = result.lock
    assert type(lock) is CodexAdapterDeploymentLockV3
    assert lock.schema_version == 3
    assert lock.deployment_lock_version == 3
    assert lock.request_schema_version == 3
    assert lock.guest_image_ref == _CONFIGURED_IMAGE_REF
    assert lock.guest_image_sha256 == _CONFIGURED_IMAGE_DIGEST
    assert lock.relay_endpoint == _CONFIGURED_RELAY_ENDPOINT
    assert lock.relay_max_body_bytes == _CONFIGURED_RELAY_MAX_BODY_BYTES
    forwarder_path = root / "forwarder" / "relay-forwarder"
    assert lock.forwarder_path == str(forwarder_path)
    assert lock.forwarder_sha256 == hashlib.sha256(b"forwarder-binary").hexdigest()
    assert lock.forwarder_executable_size == len(b"forwarder-binary")
    assert any(call[0] == "pull" for call in calls)
    reloaded = CodexAdapterDeploymentLockV3.from_bytes((root / "deployment-lock.json").read_bytes())
    assert reloaded.forwarder_path == str(forwarder_path)
    assert reloaded.relay_endpoint == _CONFIGURED_RELAY_ENDPOINT


def test_install_adapter_without_a_forwarder_keeps_a_v2_lock(monkeypatch, tmp_path: Path) -> None:
    """A catalog without a configured forwarder writes the V2 lock."""
    from hephaestus.agents.codex_adapter_admission import CodexAdapterDeploymentLockV2
    from hephaestus.automation import codex_adapter_installer as installer

    executable = _fake_executable(tmp_path)
    _fake_host_codex(monkeypatch, executable)
    _fake_stage_guest_image(monkeypatch)
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"

    def _unexpected_stage(catalog, staging_root):
        raise AssertionError("forwarder staging must not run for a placeholder catalog")

    monkeypatch.setattr(installer, "stage_forwarder", _unexpected_stage)
    result = install_adapter(
        wheel_path=wheel,
        install_root=root,
        catalog_path=_configured_catalog(tmp_path),
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )

    assert type(result.lock) is CodexAdapterDeploymentLockV2
    assert not (root / "forwarder").exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("relay_endpoint", "http://api.example.test"),
        ("relay_endpoint", "https://api.example.test/xhttps://y"),
        ("relay_endpoint", "https://api.example.test:99999"),
        ("relay_endpoint", "https://PLACEHOLDER.invalid"),
        (
            "relay_endpoint",
            "https://api.example.test/" + "é" * (256 - len("https://api.example.test/")),
        ),
        ("relay_max_body_bytes", 0),
        ("relay_max_body_bytes", 1048577),
    ],
    ids=(
        "http",
        "two-schemes",
        "bad-port",
        "placeholder-host",
        "multibyte-over-byte-bound",
        "zero-cap",
        "over-cap",
    ),
)
def test_load_linux_release_catalog_rejects_a_bad_relay_binding(
    tmp_path: Path, field: str, value: object
) -> None:
    """The relay endpoint and body cap are validated at the catalog boundary."""
    path = _catalog(tmp_path)
    import json

    data = json.loads(path.read_bytes())
    data[field] = value
    path.write_bytes(
        json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    with pytest.raises(LinuxAdapterInstallError):
        load_linux_release_catalog(path)
