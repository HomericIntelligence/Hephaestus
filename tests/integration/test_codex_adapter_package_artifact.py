#!/usr/bin/env python3
"""Verify released adapter artifacts without a live provider or Podman host.

These tests need the built release assets named by ``--codex-adapter-release-manifest``.
They skip by default and fail closed when ``--require-codex-podman-host`` is set.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

pytestmark = [pytest.mark.artifact, pytest.mark.codex_release_artifact]

_CONTAINERFILE = (
    Path(__file__).resolve().parents[2]
    / "packages"
    / "hephaestus_agent_isolation_adapter"
    / "Containerfile"
)


def _sha256(path: Path) -> str:
    """Return the observed SHA-256 of one released artifact."""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _manifest(path: Path) -> dict[str, Any]:
    """Read the signed release manifest for asset identities."""
    payload: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise AssertionError("release manifest must be a JSON object")
    return payload


def test_release_artifact_digests_match_manifest(
    codex_adapter_release_manifest: Path,
    codex_adapter_artifact_paths: dict[str, Path],
) -> None:
    """Every released asset digest matches the bytes in the release directory."""
    manifest = _manifest(codex_adapter_release_manifest)
    assets = {
        "adapter_wheel_asset": "adapter_wheel_sha256",
        "oci_archive_asset": "oci_archive_sha256",
        "sbom_asset": "sbom_sha256",
        "provenance_asset": "provenance_sha256",
        "checksums_asset": "checksums_sha256",
    }
    for asset_key, digest_key in assets.items():
        asset = codex_adapter_release_manifest.parent / manifest[asset_key]
        assert _sha256(asset) == manifest[digest_key]
    assert _sha256(codex_adapter_artifact_paths["wheel"]) == manifest["adapter_wheel_sha256"]
    assert _sha256(codex_adapter_artifact_paths["oci"]) == manifest["oci_archive_sha256"]


def test_release_bundle_contains_bound_catalog_and_all_payloads(
    codex_adapter_release_manifest: Path,
) -> None:
    """The published bundle contains every locked payload and non-recursive digest record."""
    root = codex_adapter_release_manifest.parent
    manifest = _manifest(codex_adapter_release_manifest)
    catalog_path = root / "release-catalog.json"
    catalog = _manifest(catalog_path)
    assert _sha256(catalog_path) == manifest["catalog_sha256"]
    assert "PLACEHOLDER" not in catalog_path.read_text(encoding="utf-8")

    payload_digests = {
        manifest["adapter_wheel_asset"]: manifest["adapter_wheel_sha256"],
        manifest["oci_archive_asset"]: manifest["oci_archive_sha256"],
        manifest["sbom_asset"]: manifest["sbom_sha256"],
        catalog["podman"]["installer_asset"]: manifest["podman_installer_sha256"],
        catalog["machine_image"]["asset"]: manifest["machine_image_sha256"],
        catalog["codex"]["artifact_asset"]: manifest["codex_artifact_sha256"],
        "release-catalog.json": manifest["catalog_sha256"],
    }
    for name, digest in payload_digests.items():
        assert _sha256(root / name) == digest

    provenance = _manifest(root / manifest["provenance_asset"])
    provenance_names = {record["name"] for record in provenance["artifacts"]}
    assert provenance_names == set(payload_digests)
    checksum_lines = (root / manifest["checksums_asset"]).read_text(encoding="utf-8").splitlines()
    checksums = {
        (parts := line.split("  "))[2]: (parts[0], int(parts[1])) for line in checksum_lines
    }
    assert set(checksums) == set(payload_digests) | {manifest["provenance_asset"]}
    for name, (digest, size) in checksums.items():
        path = root / name
        assert _sha256(path) == digest
        assert path.stat().st_size == size


def test_wheel_exposes_production_entry_points(
    codex_adapter_artifact_paths: dict[str, Path], tmp_path: Path
) -> None:
    """A clean wheel install exposes both production adapter entry points."""
    environment = tmp_path / "wheel-env"
    subprocess.run(
        ["python3", "-m", "venv", str(environment)],
        capture_output=True,
        text=True,
        check=True,
        timeout=180.0,
        shell=False,
    )
    python = environment / "bin" / "python"
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            str(codex_adapter_artifact_paths["wheel"]),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=180.0,
        shell=False,
    )
    probe = subprocess.run(
        [
            str(python),
            "-c",
            "\n".join(
                (
                    "import importlib.metadata as md",
                    "eps=md.entry_points(group='hephaestus.agent_isolation_adapters')",
                    "print(sorted(ep.name for ep in eps))",
                    "print(md.version('hephaestus-agent-isolation-adapter'))",
                )
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=60.0,
        shell=False,
    )
    lines = probe.stdout.splitlines()
    assert "podman-linux" in lines[0]
    assert "podman-applehv" in lines[0]
    assert lines[1] == "1.0.0"


def test_uninstall_leaves_no_package_files(
    codex_adapter_artifact_paths: dict[str, Path], tmp_path: Path
) -> None:
    """Uninstall removes the wheel package files from a clean environment."""
    environment = tmp_path / "uninstall-env"
    subprocess.run(
        ["python3", "-m", "venv", str(environment)],
        capture_output=True,
        text=True,
        check=True,
        timeout=180.0,
        shell=False,
    )
    python = environment / "bin" / "python"
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "install",
            "--no-index",
            "--no-deps",
            str(codex_adapter_artifact_paths["wheel"]),
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=180.0,
        shell=False,
    )
    subprocess.run(
        [
            str(python),
            "-m",
            "pip",
            "uninstall",
            "-y",
            "hephaestus-agent-isolation-adapter",
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=120.0,
        shell=False,
    )
    remaining = subprocess.run(
        [
            str(python),
            "-c",
            "\n".join(
                (
                    "import importlib.metadata as md",
                    "print(md.distribution('hephaestus-agent-isolation-adapter').files)",
                )
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60.0,
        shell=False,
    )
    assert remaining.returncode != 0
    assert not list(environment.glob("lib/python*/site-packages/agent_isolation_adapter"))


def test_containerfile_is_digest_pinned_and_non_root() -> None:
    """The runtime image has a pinned ARM64 base and no mutable download."""
    text = _CONTAINERFILE.read_text(encoding="utf-8")
    assert "FROM --platform=linux/arm64 python:3.13-slim@sha256:" in text
    assert "USER 10001:10001" in text
    assert "apt-get" not in text
    assert "curl" not in text
    assert "COPY --chown=10001:10001 src/agent_isolation_adapter/relay.py" in text
