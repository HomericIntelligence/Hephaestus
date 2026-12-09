"""Check the Codex provider process boundary."""

from __future__ import annotations

import base64
import json
import platform
import queue
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hephaestus.fleet.provider import (
    CodexAppServer,
    ProviderError,
    provider_version_number,
    read_provider_version,
    resolve_codex_installation,
    resolve_provider_command,
)

pytestmark = pytest.mark.precommit
FIXTURE = Path(__file__).parents[2] / "fixtures" / "fleet_provider.py"


@pytest.mark.parametrize(
    "output",
    ["codex-cli 0.172.0", "codex-cli 1.0.0-alpha.1", "codex-cli 0.153.4"],
)
def test_provider_accepts_installed_codex_versions(tmp_path: Path, output: str) -> None:
    """Use the installed host Codex instead of one pinned patch release."""
    executable = tmp_path / "codex"
    executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({output!r} + '\\n')\n")
    executable.chmod(0o700)

    assert read_provider_version((str(executable),), env={"PATH": "/usr/bin:/bin"}, timeout=2)


@pytest.mark.parametrize("output", ["codex 0.172.0", "codex-cli latest", "codex-cli 0.172"])
def test_provider_rejects_unbounded_codex_version_output(tmp_path: Path, output: str) -> None:
    """Reject an executable that cannot report a concrete Codex version."""
    executable = tmp_path / "codex"
    executable.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write({output!r} + '\\n')\n")
    executable.chmod(0o700)

    with pytest.raises(ProviderError, match="provider_version_mismatch"):
        read_provider_version((str(executable),), env={"PATH": "/usr/bin:/bin"}, timeout=2)


def _version_script(path: Path, version: str = "0.172.0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write('codex-cli {version}\\n')\n")
    path.chmod(0o700)
    return path


def test_provider_version_number_is_the_measured_value() -> None:
    """Report the installation's concrete version, not a repository pin."""
    assert provider_version_number("codex-cli 0.172.0") == "0.172.0"
    assert provider_version_number("codex-cli 1.0.0-alpha.1") == "1.0.0-alpha.1"


def test_transport_mode_starts_the_configured_relay_without_provider_arguments(
    tmp_path: Path,
) -> None:
    """A container provider uses the attachment relay and the measured version."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer(
        [sys.executable, "-u", str(FIXTURE)],
        codex_home,
        transport=True,
        version="0.172.0",
    )
    try:
        provider.start()
        assert provider.process is not None
        assert provider.version == "0.172.0"
        assert provider.request("fixture/last-request", {"method": "initialize"}) == {}
    finally:
        closed = provider.close()
        assert closed is True


def test_transport_mode_rejects_an_unmeasured_version(tmp_path: Path) -> None:
    """Do not start a container relay without a concrete measured version."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer(
        [sys.executable, "-u", str(FIXTURE)],
        codex_home,
        transport=True,
        version="latest",
    )
    try:
        with pytest.raises(ProviderError, match="provider_version_unavailable"):
            provider.start()
    finally:
        provider.close()


def test_resolve_provider_command_passes_the_launcher_interpreter(tmp_path: Path) -> None:
    """A sanitized PATH must not hide the launcher's interpreter."""
    launcher = _version_script(tmp_path / "bin" / "codex")

    command = resolve_provider_command((str(launcher),))

    assert command == (str(Path(sys.executable).resolve()), str(launcher.resolve()))


def test_resolve_codex_installation_finds_the_native_binary(tmp_path: Path) -> None:
    """Mount the platform executable rather than requiring Node in the container."""
    package = tmp_path / "node_modules" / "@openai" / "codex"
    launcher = _version_script(package / "bin" / "codex.js")
    native = _version_script(
        package
        / "node_modules"
        / "@openai"
        / "codex-linux-x64"
        / "vendor"
        / f"{platform.machine()}-unknown-linux-musl"
        / "bin"
        / "codex"
    )

    installation = resolve_codex_installation((str(launcher),))

    assert installation.executable == native.resolve()
    assert installation.directory == native.parent.resolve()


def _overflow_executable(tmp_path: Path, descriptor: int = 1) -> tuple[Path, Path]:
    """Create a version command that continues only if its output is not bounded."""
    executable = tmp_path / "codex"
    sentinel = tmp_path / "continued-after-overflow"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        f"os.write({descriptor}, b'x' * (1024 * 1024 + 1))\n"
        "time.sleep(3)\n"
        f"pathlib.Path({str(sentinel)!r}).write_text('continued')\n"
    )
    executable.chmod(0o700)
    return executable, sentinel


@pytest.mark.parametrize("descriptor", [1, 2], ids=["stdout", "stderr"])
def test_provider_start_stops_excess_version_output(tmp_path: Path, descriptor: int) -> None:
    """Stop version discovery before excess output can consume host memory."""
    executable, sentinel = _overflow_executable(tmp_path, descriptor)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer([str(executable)], codex_home)

    started = time.monotonic()
    try:
        with pytest.raises(ProviderError, match="provider_version_response_limit"):
            provider.start()
    finally:
        provider.close()

    assert time.monotonic() - started < 2
    assert not sentinel.exists()


def test_lifecycle_queue_has_an_aggregate_byte_limit_and_recovers_after_drain(
    tmp_path: Path,
) -> None:
    """Several valid frames cannot exceed the lifecycle memory budget."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer(["codex"], codex_home)
    payload = "x" * (1024 * 1024 - 4096)

    for index in range(4):
        provider._enqueue(
            {
                "method": "turn/started",
                "params": {"threadId": "thread-1", "index": index, "payload": payload},
            }
        )
    with pytest.raises(queue.Full):
        provider._enqueue(
            {
                "method": "turn/started",
                "params": {"threadId": "thread-1", "index": 4, "payload": payload},
            }
        )

    assert len(provider.drain_notifications()) == 4
    provider._enqueue({"method": "turn/started", "params": {"threadId": "thread-1", "index": 5}})
    assert len(provider.drain_notifications()) == 1


def test_live_observations_have_an_aggregate_byte_limit_and_recover_after_drain(
    tmp_path: Path,
) -> None:
    """Coalesced observations cannot retain several gigabytes of identities."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer(["codex"], codex_home)
    accepted = 0

    for index in range(4096):
        try:
            provider._enqueue(
                {
                    "method": "thread/tokenUsage/updated",
                    "params": {
                        "threadId": f"thread-{index}-" + ("x" * 1000),
                        "turnId": "turn-" + ("y" * 1000),
                    },
                }
            )
        except queue.Full:
            break
        accepted += 1

    assert 0 < accepted < 4096
    assert len(provider.drain_notifications()) == accepted
    provider._enqueue(
        {
            "method": "thread/tokenUsage/updated",
            "params": {"threadId": "thread-recovered", "turnId": "turn-recovered"},
        }
    )
    assert len(provider.drain_notifications()) == 1


def test_live_observation_identity_has_a_utf8_byte_limit(tmp_path: Path) -> None:
    """A multibyte identity cannot bypass the observation field limit."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer(["codex"], codex_home)

    with pytest.raises(ValueError, match="invalid provider identity"):
        provider._enqueue(
            {
                "method": "thread/tokenUsage/updated",
                "params": {"threadId": "é" * 513, "turnId": "turn-1"},
            }
        )


@pytest.mark.parametrize(
    ("method", "result"),
    [
        ("thread/start", {}),
        ("thread/start", {"thread": None}),
        ("thread/start", {"thread": {"id": ""}}),
        ("thread/resume", {"thread": {"id": 1}}),
        ("thread/resume", {"thread": {"id": "x" * 1025}}),
        ("turn/start", {"turn": {}}),
        ("turn/start", {"turn": {"id": None}}),
    ],
)
def test_request_rejects_invalid_method_specific_results(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    result: dict[str, Any],
) -> None:
    """Reject a malformed result before a worker can use its identity."""
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir(mode=0o700)
    provider = CodexAppServer(["codex"], codex_home)

    def complete(message: dict[str, Any], *, deadline: float | None = None) -> None:
        del deadline
        provider._pending[message["id"]].set_result({"id": message["id"], "result": result})

    monkeypatch.setattr(provider, "_send", complete)

    with pytest.raises(ProviderError, match="provider_invalid_result"):
        provider.request(method, {})


class _ProbeInput:
    """Accept the probe's initialized notification."""

    def write(self, data: bytes) -> int:
        return len(data)


class _SuccessfulProbeConnection:
    """Reach version discovery without starting a real exec server."""

    def __init__(self, _executable: Path, _home: Path) -> None:
        self.stdin = _ProbeInput()
        self.diagnostics = ""

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            return {"sessionId": "synthetic-session"}
        if method == "fs/readFile":
            path = Path(params["path"].removeprefix("file://"))
            if path.name != "synthetic-marker":
                raise ValueError("forbidden")
            return {"dataBase64": base64.b64encode(path.read_bytes()).decode()}
        if method == "process/start":
            return {"sandboxType": "synthetic"}
        if method == "process/read":
            return {"exited": True, "exitCode": 0, "nextSeq": None}
        if method == "process/terminate":
            return {}
        raise AssertionError(f"unexpected probe method: {method}")

    def close(self) -> bool:
        return True


def test_exec_server_probe_stops_excess_version_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep the opt-in probe bounded when its selected executable is malformed."""
    from tests.integration import fleet_exec_server_probe

    executable, sentinel = _overflow_executable(tmp_path)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    forbidden = tmp_path / "forbidden"
    monkeypatch.setattr(fleet_exec_server_probe, "ProbeConnection", _SuccessfulProbeConnection)
    monkeypatch.setattr(fleet_exec_server_probe, "owned_processes", lambda _nonce: [(123, "456")])
    monkeypatch.setattr(fleet_exec_server_probe, "clean_owned_processes", lambda _nonce: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fleet_exec_server_probe.py",
            "--codex-bin",
            str(executable),
            "--workspace",
            str(workspace),
            "--forbidden",
            str(forbidden),
        ],
    )

    started = time.monotonic()
    assert fleet_exec_server_probe.main() == 1

    result = json.loads(capsys.readouterr().out)
    assert result["error"] == "provider_version_response_limit"
    assert result["authorizesAdmission"] is False
    assert time.monotonic() - started < 2
    assert not sentinel.exists()


def test_read_provider_version_accepts_any_valid_line(tmp_path: Path) -> None:
    """read_provider_version accepts any valid --version line."""
    from hephaestus.fleet import provider as fleet_provider

    for tag in (
        "codex-cli 0.153.0",
        "codex-cli 0.153.4",
        "codex-cli 0.153.99",
        "codex-cli 0.172.0",
        "codex-cli 1.0.0",
    ):
        executable = tmp_path / f"codex-{tag.replace(' ', '_')}"
        executable.write_text(f"#!{sys.executable}\nprint({tag!r})\n")
        executable.chmod(0o755)
        result = fleet_provider.read_provider_version(
            (str(executable),), env={"PATH": "/usr/bin:/bin"}, timeout=5.0
        )
        assert result == tag


def test_read_provider_version_rejects_malformed_output(tmp_path: Path) -> None:
    """read_provider_version fails closed for output outside the Codex CLI contract."""
    from hephaestus.fleet import provider as fleet_provider

    for tag in (
        "codex 0.172.0",
        "codex-cli latest",
        "codex-cli 0.172",
        "codex",
        "",
        "codex-cli 0.153",
        "codex-cli 0.153.4x",
        "codex-cli 0.153.4-",
    ):
        executable = tmp_path / f"codex-bad-{abs(hash(tag))}"
        executable.write_text(f"#!{sys.executable}\nprint({tag!r})\n")
        executable.chmod(0o755)
        with pytest.raises(ProviderError, match="provider_version_mismatch"):
            fleet_provider.read_provider_version(
                (str(executable),), env={"PATH": "/usr/bin:/bin"}, timeout=5.0
            )
