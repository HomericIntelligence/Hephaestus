#!/usr/bin/env python3
"""Hermetic tests for the real-host gate decision helpers in ``tests/conftest.py``."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

_CONFTEST = Path(__file__).resolve().parents[1] / "conftest.py"


def _load_conftest() -> ModuleType:
    """Load the shared conftest as a module to test its pure gate helpers."""
    spec = importlib.util.spec_from_file_location("hephaestus_test_conftest", _CONFTEST)
    if spec is None or spec.loader is None:
        raise RuntimeError("cannot load the shared conftest")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (
            {
                "system": "darwin",
                "machine": "arm64",
                "supported_build": True,
                "podman_executable": None,
                "manifest_present": True,
                "install_root_specified": True,
                "active_state_present": False,
            },
            (),
        ),
        (
            {
                "system": "linux",
                "machine": "arm64",
                "supported_build": True,
                "podman_executable": None,
                "manifest_present": True,
                "install_root_specified": True,
                "active_state_present": False,
            },
            ("operating-system-darwin",),
        ),
        (
            {
                "system": "darwin",
                "machine": "x86_64",
                "supported_build": True,
                "podman_executable": None,
                "manifest_present": True,
                "install_root_specified": True,
                "active_state_present": False,
            },
            ("architecture-arm64",),
        ),
        (
            {
                "system": "darwin",
                "machine": "arm64",
                "supported_build": False,
                "podman_executable": None,
                "manifest_present": True,
                "install_root_specified": True,
                "active_state_present": False,
            },
            ("supported-macos-build",),
        ),
        (
            {
                "system": "darwin",
                "machine": "arm64",
                "supported_build": True,
                "podman_executable": "/usr/bin/podman",
                "manifest_present": True,
                "install_root_specified": True,
                "active_state_present": False,
            },
            ("podman-absent",),
        ),
        (
            {
                "system": "darwin",
                "machine": "arm64",
                "supported_build": True,
                "podman_executable": None,
                "manifest_present": False,
                "install_root_specified": False,
                "active_state_present": False,
            },
            ("release-manifest", "install-root"),
        ),
        (
            {
                "system": "darwin",
                "machine": "arm64",
                "supported_build": True,
                "podman_executable": None,
                "manifest_present": True,
                "install_root_specified": True,
                "active_state_present": True,
            },
            ("adapter-state-absent",),
        ),
    ],
)
def test_codex_host_missing_requirements_table(
    facts: dict[str, object], expected: tuple[str, ...]
) -> None:
    """The host gate names every missing prerequisite in a stable order."""
    conftest = _load_conftest()
    assert conftest.codex_host_missing_requirements(**facts) == expected


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (
            {"manifest_present": True, "wheel_present": True, "oci_present": True},
            (),
        ),
        (
            {"manifest_present": False, "wheel_present": False, "oci_present": True},
            ("release-manifest", "adapter-wheel"),
        ),
        (
            {"manifest_present": True, "wheel_present": True, "oci_present": False},
            ("oci-archive",),
        ),
    ],
)
def test_codex_artifact_missing_requirements_table(
    facts: dict[str, bool], expected: tuple[str, ...]
) -> None:
    """The artifact gate names each missing released artifact."""
    conftest = _load_conftest()
    assert conftest.codex_artifact_missing_requirements(**facts) == expected


@pytest.mark.parametrize(
    ("missing", "required", "expected"),
    [
        ((), True, "pass"),
        ((), False, "pass"),
        (("podman-absent",), True, "fail"),
        (("podman-absent",), False, "skip"),
    ],
)
def test_codex_gate_decision_table(missing: tuple[str, ...], required: bool, expected: str) -> None:
    """The required flag changes a missing lane from skip to fail."""
    conftest = _load_conftest()
    assert conftest.codex_gate_decision(missing, required=required) == expected
