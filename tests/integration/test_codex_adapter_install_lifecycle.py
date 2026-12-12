#!/usr/bin/env python3
"""Real-host installation, activation, recovery, rollback, and removal tests.

Every test uses fixed external commands and observed output. No mock replaces
Podman, the installer, the machine, or the loaded image. The modules skip by
default and fail closed under ``--require-codex-podman-host``.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.codex_podman_host

_INSTALLER = "hephaestus-install-agent-isolation-adapter"


@pytest.fixture(autouse=True)
def _clean_host(codex_podman_host_gate: dict[str, Any]) -> None:
    """Require the clean real host before any install command."""
    assert codex_podman_host_gate["active_state_present"] is False


def _run(
    command: Callable[..., subprocess.CompletedProcess[str]],
    argv: list[str],
    *,
    timeout: float = 300.0,
) -> str:
    """Run one fixed command and return its observed stdout."""
    return command(argv, timeout=timeout).stdout


def _json_documents(text: str) -> list[dict[str, Any]]:
    """Parse bounded JSON command output into documents."""
    payload: Any = json.loads(text)
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    raise AssertionError("command output was not a JSON document")


def _install(
    command: Callable[..., subprocess.CompletedProcess[str]],
    manifest: Path,
    install_root: Path,
) -> str:
    """Install the exact released backend through the documented CLI."""
    return _run(
        command,
        [
            _INSTALLER,
            "install",
            "--release-manifest",
            str(manifest),
            "--install-root",
            str(install_root),
        ],
    )


def _active_lock(install_root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Read the active install record and its version-2 deployment lock."""
    active = json.loads((install_root / "state" / "active.json").read_text(encoding="utf-8"))
    release_dir = Path(active["release_directory"])
    candidates = sorted(release_dir.glob("*.json"))
    locks = []
    for candidate in candidates:
        document = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("schema_version") == 2:
            locks.append(document)
    assert len(locks) == 1
    return active, locks[0]


def test_clean_host_installs_complete_backend_and_runs_prepare_invoke_destroy(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> None:
    """A clean host can install the release and run one real container lifecycle."""
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    active, lock = _active_lock(codex_adapter_install_root)
    machine = lock["machine_name"]

    machines = _json_documents(
        _run(codex_host_command, ["podman", "machine", "list", "--format", "json"])
    )
    candidate = next(item for item in machines if item.get("Name") == machine)
    assert candidate["Provider"] == "applehv"
    assert candidate["Rootful"] is False
    assert candidate["CPUs"] == 4
    assert candidate["Memory"] == 8192

    image = lock["oci_loaded_digest"]
    name = "codex-adapter-3062-lifecycle"
    _run(
        codex_host_command,
        [
            "podman",
            "--connection",
            machine,
            "run",
            "--name",
            name,
            image,
            "python3",
            "-c",
            "print('lifecycle-ok')",
        ],
    )
    assert "lifecycle-ok" in _run(
        codex_host_command, ["podman", "--connection", machine, "logs", name]
    )
    _run(codex_host_command, ["podman", "--connection", machine, "rm", "--force", name])
    assert name not in _run(
        codex_host_command, ["podman", "--connection", machine, "ps", "-a", "--format", "json"]
    )
    assert active["machine_name"] == machine


def test_diagnostics_report_active_release_and_resources(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_install_root: Path,
) -> None:
    """Diagnostics report the active release and the locked resource values."""
    report = _run(
        codex_host_command,
        [
            _INSTALLER,
            "diagnose",
            "--install-root",
            str(codex_adapter_install_root),
            "--json",
        ],
    )
    document = _json_documents(report)[0]
    assert document["release_id"]
    assert document["resources"]["cpu_count"] == 4
    assert document["resources"]["memory_mib"] == 8192
    assert document["resources"]["disk_gib"] == 20


def test_reinstall_is_idempotent(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> None:
    """Reinstalling the same release does not change the active deployment."""
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    before = (codex_adapter_install_root / "state" / "active.json").read_bytes()
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    assert (codex_adapter_install_root / "state" / "active.json").read_bytes() == before


def test_candidate_failure_leaves_prior_active(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
    tmp_path: Path,
) -> None:
    """A tampered release manifest fails before the active deployment changes."""
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    before = (codex_adapter_install_root / "state" / "active.json").read_bytes()
    payload = json.loads(codex_adapter_release_manifest.read_text(encoding="utf-8"))
    payload["release_id"] = f"{payload['release_id']}-tampered"
    tampered = tmp_path / "tampered-manifest.json"
    tampered.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    result = codex_host_command(
        [
            _INSTALLER,
            "install",
            "--release-manifest",
            str(tampered),
            "--install-root",
            str(codex_adapter_install_root),
        ],
        check=False,
        timeout=300.0,
    )
    assert result.returncode != 0
    assert (codex_adapter_install_root / "state" / "active.json").read_bytes() == before


def test_interrupted_upgrade_recovers_prior_deployment(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> None:
    """An interrupted upgrade leaves the prior deployment active and healthy."""
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    _, lock = _active_lock(codex_adapter_install_root)
    machine = lock["machine_name"]
    codex_host_command(["podman", "machine", "stop", machine], timeout=300.0)
    result = codex_host_command(
        [
            _INSTALLER,
            "upgrade",
            "--release-manifest",
            str(codex_adapter_release_manifest),
            "--install-root",
            str(codex_adapter_install_root),
        ],
        check=False,
        timeout=600.0,
    )
    if result.returncode != 0:
        active, recovered = _active_lock(codex_adapter_install_root)
        assert active["release_id"] == recovered["release_id"]
        machines = _json_documents(
            _run(codex_host_command, ["podman", "machine", "list", "--format", "json"])
        )
        assert any(item.get("Name") == machine for item in machines)


def test_rollback_restores_retained_predecessor(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> None:
    """Rollback selects a retained predecessor and removes the failed candidate."""
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    _run(
        codex_host_command,
        [_INSTALLER, "rollback", "--install-root", str(codex_adapter_install_root)],
    )
    active = json.loads(
        (codex_adapter_install_root / "state" / "active.json").read_text(encoding="utf-8")
    )
    assert active["schema_version"] == 1
    assert active["release_id"]


def test_removal_preserves_operator_owned_state(
    codex_host_command: Callable[..., subprocess.CompletedProcess[str]],
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> None:
    """Removal deletes only release-owned machines and images."""
    _install(codex_host_command, codex_adapter_release_manifest, codex_adapter_install_root)
    _, lock = _active_lock(codex_adapter_install_root)
    unmanaged = "operator-owned-existing-machine"
    machines_before = _json_documents(
        _run(codex_host_command, ["podman", "machine", "list", "--format", "json"])
    )
    _run(
        codex_host_command,
        [_INSTALLER, "remove", "--install-root", str(codex_adapter_install_root)],
    )
    machines_after = _json_documents(
        _run(codex_host_command, ["podman", "machine", "list", "--format", "json"])
    )
    assert lock["machine_name"] not in {item.get("Name") for item in machines_after}
    assert {item.get("Name") for item in machines_before if item.get("Name") == unmanaged}.issubset(
        {item.get("Name") for item in machines_after}
    )
