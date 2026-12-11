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


def _catalog(tmp_path: Path) -> Path:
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
        "base_image_digest": "0" * 64,
        "base_image_ref": "PLACEHOLDER/base-image",
        "cpu_count": 2,
        "disk_gib": 20,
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
    wheel = _wheel_bytes(tmp_path)
    catalog_path = _catalog(tmp_path)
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
    wheel = _wheel_bytes(tmp_path)
    catalog_path = _catalog(tmp_path)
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
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    install_adapter(
        wheel_path=wheel,
        install_root=root,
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
    wheel = _wheel_bytes(tmp_path)
    root = tmp_path / "install-root"
    install_adapter(
        wheel_path=wheel,
        install_root=root,
        host_platform="linux",
        host_machine="x86_64",
        podman_available=True,
    )
    diagnostic = diagnose_install(root)
    assert diagnostic.active_present is True
    assert diagnostic.degraded is False
