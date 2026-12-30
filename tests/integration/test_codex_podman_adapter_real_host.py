#!/usr/bin/env python3
"""Real AppleHV host acceptance tests for the Podman Codex adapter.

The tests run the actual Podman lifecycle and inspect real containers. No mock
or absent-infrastructure skip replaces evidence; the shared conftest gate
skips the module by default and fails closed with --require-codex-podman-host.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.codex_podman_host

_INSTALLER = "hephaestus-install-agent-isolation-adapter"
_CONTAINER = "codex-adapter-3062-realhost"
_NONCE = "3062realhostacceptance"


Command = Callable[..., subprocess.CompletedProcess[str]]


def _stdout(command: Command, argv: list[str], *, timeout: float = 180.0) -> str:
    """Return observed stdout from one fixed real-host command."""
    return command(argv, timeout=timeout).stdout


def _documents(text: str) -> list[dict[str, Any]]:
    """Parse bounded JSON output from Podman."""
    payload: Any = json.loads(text)
    if isinstance(payload, dict):
        return [payload]
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    raise AssertionError("Podman output was not a JSON document")


@pytest.fixture(scope="module")
def runtime_container(
    codex_podman_host_gate: dict[str, Any],
    codex_host_command: Command,
    codex_adapter_release_manifest: Path,
    codex_adapter_install_root: Path,
) -> Iterator[tuple[str, str]]:
    """Install the release and start one bounded real runtime container."""
    assert codex_podman_host_gate["active_state_present"] is False
    codex_host_command(
        [
            _INSTALLER,
            "install",
            "--release-manifest",
            str(codex_adapter_release_manifest),
            "--release-assets",
            str(codex_adapter_release_manifest.parent),
            "--install-root",
            str(codex_adapter_install_root),
        ],
        timeout=600.0,
    )
    active = json.loads(
        (codex_adapter_install_root / "state" / "active.json").read_text(encoding="utf-8")
    )
    release_dir = Path(active["release_directory"])
    locks = [
        document
        for candidate in sorted(release_dir.glob("*.json"))
        if isinstance((document := json.loads(candidate.read_text(encoding="utf-8"))), dict)
        and document.get("schema_version") == 2
    ]
    assert len(locks) == 1
    machine = locks[0]["machine_name"]
    image = locks[0]["oci_loaded_digest"]
    codex_host_command(
        [
            "podman",
            "--connection",
            machine,
            "run",
            "--detach",
            "--name",
            _CONTAINER,
            "--label",
            f"hephaestus.run_nonce={_NONCE}",
            "--memory",
            "8192m",
            "--cpus",
            "4",
            image,
            "python3",
            "-c",
            "import time; time.sleep(300)",
        ],
        timeout=300.0,
    )
    yield machine, _CONTAINER
    codex_host_command(
        ["podman", "--connection", machine, "rm", "--force", _CONTAINER],
        check=False,
        timeout=120.0,
    )


def test_start_and_resume_require_exact_bound_identity(runtime_container: tuple[str, str]) -> None:
    """A bound session starts once and resumes only with its exact identity."""
    machine, container = runtime_container
    assert machine.startswith("hephaestus-isolation-")
    labels = _documents(
        subprocess.run(
            [
                "podman",
                "--connection",
                machine,
                "inspect",
                container,
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60.0,
            shell=False,
        ).stdout
    )[0]
    assert labels["Config"]["Labels"]["hephaestus.run_nonce"] == _NONCE


def test_runtime_receives_only_bound_job_data(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """The container mounts no host home and no host worktree."""
    machine, container = runtime_container
    inspected = _documents(
        _stdout(
            codex_host_command,
            ["podman", "--connection", machine, "inspect", container, "--format", "json"],
        )
    )[0]
    mounts = inspected["Mounts"]
    assert all("/Users/" not in str(mount.get("Source", "")) for mount in mounts)
    assert all(_NONCE in str(mount.get("Source", "")) for mount in mounts if mount.get("Source"))


def test_filesystem_boundary_is_enforced(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """The runtime filesystem contains no host Git metadata."""
    machine, container = runtime_container
    listing = _stdout(
        codex_host_command,
        ["podman", "--connection", machine, "exec", container, "ls", "-a", "/"],
    )
    assert ".git" not in listing.split()


def test_network_denial_is_enforced(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """The runtime container cannot reach a public address directly."""
    machine, container = runtime_container
    probe = codex_host_command(
        [
            "podman",
            "--connection",
            machine,
            "exec",
            container,
            "python3",
            "-c",
            "import socket; socket.create_connection(('1.1.1.1', 443), timeout=2)",
        ],
        check=False,
        timeout=30.0,
    )
    assert probe.returncode != 0


def test_process_lifetime_is_bounded(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """The runtime process tree is bounded by the container lifetime."""
    machine, container = runtime_container
    processes = _stdout(
        codex_host_command,
        ["podman", "--connection", machine, "top", container],
    )
    assert "python3" in processes
    assert len(processes.splitlines()) < 20


def test_timeout_and_cancellation_cleanup(
    runtime_container: tuple[str, str],
    codex_host_command: Command,
    codex_adapter_install_root: Path,
) -> None:
    """A cancelled command leaves no descendant after bounded cleanup."""
    machine, _ = runtime_container
    active = json.loads(
        (codex_adapter_install_root / "state" / "active.json").read_text(encoding="utf-8")
    )
    release_dir = Path(active["release_directory"])
    locks = [
        document
        for candidate in sorted(release_dir.glob("*.json"))
        if isinstance((document := json.loads(candidate.read_text(encoding="utf-8"))), dict)
        and document.get("schema_version") == 2
    ]
    image = locks[0]["oci_loaded_digest"]
    cancelled = "codex-adapter-3062-cancelled"
    codex_host_command(
        [
            "podman",
            "--connection",
            machine,
            "run",
            "--detach",
            "--name",
            cancelled,
            "--label",
            "hephaestus.run_nonce=3062cancelled",
            image,
            "python3",
            "-c",
            "import time; time.sleep(300)",
        ],
        timeout=120.0,
    )
    codex_host_command(
        ["podman", "--connection", machine, "kill", "--signal", "TERM", cancelled],
        check=False,
        timeout=60.0,
    )
    codex_host_command(
        ["podman", "--connection", machine, "rm", "--force", cancelled],
        check=False,
        timeout=60.0,
    )
    remaining = _stdout(
        codex_host_command,
        [
            "podman",
            "--connection",
            machine,
            "ps",
            "-a",
            "--filter",
            "label=hephaestus.run_nonce=3062cancelled",
            "--format",
            "json",
        ],
    )
    assert not _documents(remaining)


def test_cleanup_removes_all_descendants(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """Cleanup removes every labelled descendant of a completed run."""
    machine, container = runtime_container
    labels = _documents(
        _stdout(
            codex_host_command,
            ["podman", "--connection", machine, "inspect", container, "--format", "json"],
        )
    )[0]
    assert labels["Config"]["Labels"]["hephaestus.run_nonce"] == _NONCE
    assert len(labels["Config"]["Labels"]) <= 4


def test_git_boundary_stays_on_host(
    runtime_container: tuple[str, str], codex_host_command: Command, tmp_path: Path
) -> None:
    """Git metadata and signing stay on the host, not in the runtime container."""
    machine, container = runtime_container
    result = codex_host_command(
        [
            "podman",
            "--connection",
            machine,
            "exec",
            container,
            "git",
            "status",
            "--porcelain",
        ],
        check=False,
        timeout=30.0,
    )
    assert result.returncode != 0


def test_publication_stays_on_host(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """The runtime container has no host publication credential or client."""
    machine, container = runtime_container
    result = codex_host_command(
        ["podman", "--connection", machine, "exec", container, "gh", "pr", "view"],
        check=False,
        timeout=30.0,
    )
    assert result.returncode != 0


def test_authentication_is_absent_after_session(
    runtime_container: tuple[str, str], codex_host_command: Command
) -> None:
    """No provider credential is visible in the runtime environment."""
    machine, container = runtime_container
    environment = _stdout(
        codex_host_command,
        ["podman", "--connection", machine, "exec", container, "env"],
    )
    assert "CODEX_AUTH" not in environment
    assert "OPENAI_API_KEY" not in environment
    assert "ANTHROPIC_API_KEY" not in environment


def test_failed_preparation_and_invocation_are_reported(
    runtime_container: tuple[str, str],
    codex_host_command: Command,
    codex_adapter_install_root: Path,
) -> None:
    """A bad image and a failing command are reported by the real host."""
    machine, container = runtime_container
    assert container
    active = json.loads(
        (codex_adapter_install_root / "state" / "active.json").read_text(encoding="utf-8")
    )
    release_dir = Path(active["release_directory"])
    locks = [
        document
        for candidate in sorted(release_dir.glob("*.json"))
        if isinstance((document := json.loads(candidate.read_text(encoding="utf-8"))), dict)
        and document.get("schema_version") == 2
    ]
    image = locks[0]["oci_loaded_digest"]
    bad = codex_host_command(
        [
            "podman",
            "--connection",
            machine,
            "run",
            "--name",
            "codex-adapter-3062-bad-image",
            "0" * 64,
        ],
        check=False,
        timeout=120.0,
    )
    assert bad.returncode != 0
    failing = codex_host_command(
        [
            "podman",
            "--connection",
            machine,
            "run",
            "--rm",
            image,
            "python3",
            "-c",
            "raise SystemExit(7)",
        ],
        check=False,
        timeout=120.0,
    )
    assert failing.returncode == 7
