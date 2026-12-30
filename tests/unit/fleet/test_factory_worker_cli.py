"""Exercise the long-lived factory mesh worker CLI without live services."""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from argparse import Namespace
from pathlib import Path
from typing import Any

import pytest

from hephaestus.fleet import factory_worker_cli
from hephaestus.fleet.factory_worker_cli import (
    WorkerService,
    _build_parser,
    _build_subscriber,
    _install_stop_handlers,
    _nats_config,
    _private_workspace_root,
    _read_token_file,
    _run,
    _serve,
    _wait_for_shutdown,
    build_service,
    main,
)
from hephaestus.nats.config import NATSConfig

pytestmark = pytest.mark.precommit


def make_args(tmp_path: Path, **overrides: object) -> Namespace:
    """Return one complete serve argument namespace."""
    token = tmp_path / "token"
    token.write_text("secret-token\n", encoding="utf-8")
    token.chmod(0o600)
    workspace = tmp_path / "workspaces"
    workspace.mkdir(mode=0o700, exist_ok=True)
    workspace.chmod(0o700)
    values: dict[str, object] = {
        "operation": "serve",
        "json": False,
        "role": "research",
        "worker_id": "worker-1",
        "workspace_root": workspace,
        "agamemnon_url": "http://127.0.0.1:8080",
        "agamemnon_token_file": token,
        "nats_url": "nats://127.0.0.1:4222",
        "durable_name": None,
        "nats_plaintext": True,
        "nats_ca_file": None,
        "nats_cert_file": None,
        "nats_key_file": None,
        "agent": "claude",
        "model": "model-x",
        "timeout": 60,
        "lease_seconds": 120,
        "heartbeat_interval": None,
        "protected_path": [],
    }
    values.update(overrides)
    return Namespace(**values)


def test_read_token_file_accepts_private_regular_file(tmp_path: Path) -> None:
    """A private owned regular file supplies one stripped bearer token."""
    token = tmp_path / "token"
    token.write_text("  secret-token \n", encoding="utf-8")
    token.chmod(0o600)
    assert _read_token_file(token) == "secret-token"


def test_read_token_file_rejects_missing_and_unsafe_files(tmp_path: Path) -> None:
    """Missing, symlinked, non-private, empty, oversized, or stale-owned files fail."""
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="does not exist"):
        _read_token_file(missing)

    token = tmp_path / "token"
    token.write_text("secret", encoding="utf-8")
    token.chmod(0o644)
    with pytest.raises(ValueError, match="must not grant"):
        _read_token_file(token)
    token.chmod(0o600)

    link = tmp_path / "link"
    link.symlink_to(token)
    with pytest.raises(ValueError, match="regular file"):
        _read_token_file(link)

    directory = tmp_path / "dir"
    directory.mkdir()
    with pytest.raises(ValueError, match="regular file"):
        _read_token_file(directory)

    empty = tmp_path / "empty"
    empty.write_text("", encoding="utf-8")
    empty.chmod(0o600)
    with pytest.raises(ValueError, match="invalid size"):
        _read_token_file(empty)

    huge = tmp_path / "huge"
    huge.write_text("x" * 5000, encoding="utf-8")
    huge.chmod(0o600)
    with pytest.raises(ValueError, match="invalid size"):
        _read_token_file(huge)

    real_getuid = os.getuid
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(factory_worker_cli.os, "getuid", lambda: real_getuid() + 1)
        with pytest.raises(ValueError, match="owned by the worker user"):
            _read_token_file(token)
    finally:
        monkeypatch.undo()


def test_read_token_file_rejects_unreadable_text(tmp_path: Path) -> None:
    """A token file with invalid UTF-8 text is rejected."""
    token = tmp_path / "token"
    token.write_bytes(b"\xff\xfe")
    token.chmod(0o600)
    with pytest.raises(ValueError, match="cannot be read"):
        _read_token_file(token)


def test_private_workspace_root_accepts_private_directory(tmp_path: Path) -> None:
    """A private owned directory becomes the resolved workspace root."""
    root = tmp_path / "workspaces"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    assert _private_workspace_root(root) == root.resolve()


def test_private_workspace_root_rejects_unsafe_paths(tmp_path: Path) -> None:
    """Missing, non-directory, symlinked, exposed, or stale-owned roots fail."""
    missing = tmp_path / "missing"
    with pytest.raises(ValueError, match="does not exist"):
        _private_workspace_root(missing)

    file_path = tmp_path / "file"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError, match="must be a directory"):
        _private_workspace_root(file_path)

    root = tmp_path / "root"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    link = tmp_path / "link"
    link.symlink_to(root)
    with pytest.raises(ValueError, match="must be a directory"):
        _private_workspace_root(link)

    root.chmod(0o755)
    with pytest.raises(ValueError, match="must not grant"):
        _private_workspace_root(root)
    root.chmod(0o700)

    real_getuid = os.getuid
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(factory_worker_cli.os, "getuid", lambda: real_getuid() + 1)
        with pytest.raises(ValueError, match="owned by the worker user"):
            _private_workspace_root(root)
    finally:
        monkeypatch.undo()


def test_nats_config_is_role_scoped_and_tls_by_default(tmp_path: Path) -> None:
    """The subscriber configuration targets one role queue and selects TLS."""
    args = make_args(tmp_path, nats_plaintext=False, nats_url="tls://nats.example:4222")
    config = _nats_config(args)
    assert config.enabled is True
    assert config.url == "tls://nats.example:4222"
    assert config.tls is True
    assert config.allow_plaintext is False
    assert config.stream == "homeric-myrmidon"
    assert config.subjects == ["hi.myrmidon.pipeline.research.task.>"]
    assert config.durable_name == "mesh-worker-research-worker-1"
    assert config.ack_wait_seconds == 360.0
    assert config.heartbeat_interval_seconds == 10.0
    assert config.ledger_lease_seconds == 30.0


def test_nats_config_accepts_explicit_durable_and_plaintext(tmp_path: Path) -> None:
    """Explicit durable names and development plaintext are honored."""
    args = make_args(tmp_path, durable_name="custom-durable", nats_plaintext=True)
    config = _nats_config(args)
    assert config.durable_name == "custom-durable"
    assert config.tls is False
    assert config.allow_plaintext is True
    assert config.tls_ca_file is None


def test_nats_config_rejects_invalid_durable_name(tmp_path: Path) -> None:
    """Durable names reject whitespace and wildcard characters."""
    args = make_args(tmp_path, durable_name="bad name")
    with pytest.raises(ValueError, match="durable consumer name"):
        _nats_config(args)


def test_build_service_wires_injected_client_and_runner(tmp_path: Path) -> None:
    """Injected pieces build one supervisor and non-live subscriber config."""
    args = make_args(
        tmp_path,
        protected_path=["terraform/", "infra/"],
        lease_seconds=120,
        heartbeat_interval=5.0,
    )
    client = object()
    runner = object()
    service = build_service(args, client=client, runner=runner)  # type: ignore[arg-type]
    assert isinstance(service, WorkerService)
    assert service.supervisor._client is client
    assert service.supervisor._runner is runner
    assert service.supervisor._worker_id == "worker-1"
    assert service.supervisor._role == "research"
    assert service.supervisor._workspace_root == (tmp_path / "workspaces").resolve()
    assert service.supervisor._lease_seconds == 120
    assert service.supervisor._heartbeat_interval == 5.0
    assert service.nats_config.subjects == ["hi.myrmidon.pipeline.research.task.>"]


def test_build_service_reads_token_and_builds_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without injected pieces the service reads the private token and builds a runner."""
    captured: dict[str, object] = {}

    class FakeRunner:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    class FakeClient:
        def __init__(self, base_url: str, token: str) -> None:
            captured["client"] = (base_url, token)

    monkeypatch.setattr(factory_worker_cli, "AgamemnonFactoryClient", FakeClient)
    monkeypatch.setattr(factory_worker_cli, "AgentFactoryStageRunner", FakeRunner)
    args = make_args(tmp_path, protected_path=["terraform/"])
    service = build_service(args)
    assert captured["client"] == ("http://127.0.0.1:8080", "secret-token")
    assert captured["agent"] == "claude"
    assert captured["model"] == "model-x"
    assert captured["timeout"] == 60
    assert captured["protected_paths"] == ("terraform/",)
    assert service.supervisor is not None


def test_build_service_rejects_unsafe_token_file(tmp_path: Path) -> None:
    """An exposed token file fails before a supervisor is built."""
    args = make_args(tmp_path)
    token_path = args.agamemnon_token_file
    assert isinstance(token_path, Path)
    token_path.chmod(0o644)
    with pytest.raises(ValueError, match="must not grant"):
        build_service(args, runner=object())  # type: ignore[arg-type]


def test_build_subscriber_invokes_thread_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The subscriber factory passes the config and handler to the thread type."""
    captured: dict[str, object] = {}

    class FakeSubscriber:
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(factory_worker_cli, "NATSSubscriberThread", FakeSubscriber)
    config = NATSConfig(enabled=True, url="nats://localhost:4222", allow_plaintext=True)
    handler = lambda event: None  # noqa: E731
    subscriber = _build_subscriber(config, handler)
    assert isinstance(subscriber, FakeSubscriber)
    assert captured["config"] is config
    assert captured["handler"] is handler


def test_wait_for_shutdown_returns_on_stop_and_raises_on_dead_subscriber() -> None:
    """Shutdown wait returns on stop and reports an unexpected subscriber exit."""

    class StopEvent:
        def __init__(self, result: bool) -> None:
            self.result = result

        def wait(self, timeout: float) -> bool:
            assert timeout == 0.5
            return self.result

    class FakeSubscriber:
        def __init__(self, alive: bool) -> None:
            self.alive = alive

        def is_alive(self) -> bool:
            return self.alive

    _wait_for_shutdown(FakeSubscriber(False), StopEvent(True))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="stopped unexpectedly"):
        _wait_for_shutdown(FakeSubscriber(False), StopEvent(False))  # type: ignore[arg-type]


def test_install_stop_handlers_maps_signals_to_stop_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SIGINT and SIGTERM handlers set the local stop event."""
    registered: dict[int, Any] = {}
    monkeypatch.setattr(
        factory_worker_cli.signal,
        "signal",
        lambda signum, handler: registered.__setitem__(signum, handler),
    )
    stop = threading.Event()
    _install_stop_handlers(stop)
    assert set(registered) == {signal.SIGINT, signal.SIGTERM}
    registered[signal.SIGINT](signal.SIGINT, None)
    assert stop.is_set()

    stop.clear()
    registered[signal.SIGTERM](signal.SIGTERM, None)
    assert stop.is_set()


def test_install_stop_handlers_skips_non_main_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker started off the main thread installs no signal handlers."""
    calls: list[object] = []
    monkeypatch.setattr(factory_worker_cli.signal, "signal", lambda *args: calls.append(args))
    monkeypatch.setattr(
        factory_worker_cli.threading,
        "current_thread",
        lambda: object(),
    )
    monkeypatch.setattr(factory_worker_cli.threading, "main_thread", lambda: "main")
    _install_stop_handlers(threading.Event())
    assert calls == []


class FakeSupervisor:
    """Provide the handler attribute read by the serve loop."""

    def handle_event(self, event: object) -> None:
        """Accept one delivery without side effects."""


def test_serve_starts_and_stops_subscriber(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Serve starts the subscriber, waits for shutdown, and stops it."""
    events: list[str] = []

    class FakeSubscriber:
        def start(self) -> None:
            events.append("start")

        def stop(self, timeout: float) -> None:
            events.append(f"stop:{timeout}")

        def is_alive(self) -> bool:
            return True

    supervisor = FakeSupervisor()
    service = WorkerService(supervisor=supervisor, nats_config=object())  # type: ignore[arg-type]
    calls: dict[str, object] = {}
    monkeypatch.setattr(factory_worker_cli, "build_service", lambda args: service)
    monkeypatch.setattr(
        factory_worker_cli,
        "_build_subscriber",
        lambda config, handler: (calls.update(config=config, handler=handler), FakeSubscriber())[1],
    )
    monkeypatch.setattr(
        factory_worker_cli,
        "_install_stop_handlers",
        lambda stop: calls.update(stop=stop),
    )
    monkeypatch.setattr(
        factory_worker_cli,
        "_wait_for_shutdown",
        lambda subscriber, stop: events.append("wait"),
    )
    args = make_args(tmp_path)
    assert _serve(args) == 0
    assert events == ["start", "wait", "stop:10.0"]
    assert calls["config"] is service.nats_config
    assert calls["handler"] == supervisor.handle_event
    assert capsys.readouterr().out == ""


def test_serve_emits_json_status_when_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Serve emits the shared status envelope when --json is set."""

    class FakeSubscriber:
        def start(self) -> None:
            pass

        def stop(self, timeout: float) -> None:
            pass

    service = WorkerService(supervisor=FakeSupervisor(), nats_config=object())  # type: ignore[arg-type]
    monkeypatch.setattr(factory_worker_cli, "build_service", lambda args: service)
    monkeypatch.setattr(
        factory_worker_cli, "_build_subscriber", lambda config, handler: FakeSubscriber()
    )
    monkeypatch.setattr(factory_worker_cli, "_install_stop_handlers", lambda stop: None)
    monkeypatch.setattr(factory_worker_cli, "_wait_for_shutdown", lambda subscriber, stop: None)
    args = make_args(tmp_path, json=True)
    assert _serve(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload == {
        "status": "ok",
        "exit_code": 0,
        "role": "research",
        "workerId": "worker-1",
    }


def test_serve_stops_subscriber_when_wait_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shutdown wait error still stops the subscriber thread."""
    events: list[str] = []

    class FakeSubscriber:
        def start(self) -> None:
            events.append("start")

        def stop(self, timeout: float) -> None:
            events.append("stop")

    service = WorkerService(supervisor=FakeSupervisor(), nats_config=object())  # type: ignore[arg-type]
    monkeypatch.setattr(factory_worker_cli, "build_service", lambda args: service)
    monkeypatch.setattr(
        factory_worker_cli, "_build_subscriber", lambda config, handler: FakeSubscriber()
    )
    monkeypatch.setattr(factory_worker_cli, "_install_stop_handlers", lambda stop: None)

    def fail(subscriber: object, stop: threading.Event) -> None:
        raise RuntimeError("subscriber died")

    monkeypatch.setattr(factory_worker_cli, "_wait_for_shutdown", fail)
    args = make_args(tmp_path)
    with pytest.raises(RuntimeError, match="subscriber died"):
        _serve(args)
    assert events == ["start", "stop"]


def test_parser_and_run_validate_worker_identity(tmp_path: Path) -> None:
    """The parser exposes serve options and rejects invalid worker identities."""
    parser = _build_parser()
    parsed = parser.parse_args(
        [
            "--json",
            "serve",
            "--role",
            "plan",
            "--worker-id",
            "worker-2",
            "--workspace-root",
            str(tmp_path),
            "--agamemnon-url",
            "http://127.0.0.1:8080",
            "--agamemnon-token-file",
            str(tmp_path / "token"),
            "--nats-url",
            "nats://localhost:4222",
            "--nats-plaintext",
        ]
    )
    assert parsed.role == "plan"
    assert parsed.worker_id == "worker-2"
    assert parsed.json is True
    assert parsed.timeout == 3600
    assert parsed.lease_seconds == 300
    assert parsed.agent == "claude"
    assert parsed.protected_path == []

    with pytest.raises(ValueError, match="worker identity is invalid"):
        _run(
            [
                "serve",
                "--role",
                "research",
                "--worker-id",
                "bad id",
                "--workspace-root",
                str(tmp_path),
                "--agamemnon-url",
                "http://127.0.0.1:8080",
                "--agamemnon-token-file",
                str(tmp_path / "token"),
                "--nats-url",
                "nats://localhost:4222",
                "--nats-plaintext",
            ]
        )


def test_run_dispatches_valid_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Valid serve arguments reach the serve implementation."""
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        factory_worker_cli,
        "_serve",
        lambda args: seen.update(role=args.role, worker_id=args.worker_id) or 0,
    )
    path = Path(os.environ.get("TMPDIR", "/tmp")) / "unused"
    assert (
        _run(
            [
                "serve",
                "--role",
                "implementation",
                "--worker-id",
                "worker-9",
                "--workspace-root",
                str(path),
                "--agamemnon-url",
                "http://127.0.0.1:8080",
                "--agamemnon-token-file",
                str(path / "token"),
                "--nats-url",
                "nats://localhost:4222",
                "--nats-plaintext",
            ]
        )
        == 0
    )
    assert seen == {"role": "implementation", "worker_id": "worker-9"}


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_cli_version_contract(
    flag: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The mesh worker supports the shared version flag."""
    monkeypatch.setattr(sys, "argv", ["hephaestus-mesh-worker"])
    assert main([flag]) == 0
    assert capsys.readouterr().out.startswith("hephaestus-mesh-worker ")


def test_main_reports_invalid_identity_through_boundary(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invalid serve configuration becomes a non-zero boundary report."""
    path = Path(os.environ.get("TMPDIR", "/tmp")) / "unused"
    code = main(
        [
            "serve",
            "--role",
            "research",
            "--worker-id",
            "bad id",
            "--workspace-root",
            str(path),
            "--agamemnon-url",
            "http://127.0.0.1:8080",
            "--agamemnon-token-file",
            str(path / "token"),
            "--nats-url",
            "nats://localhost:4222",
            "--nats-plaintext",
        ]
    )
    assert code != 0
    assert "worker identity is invalid" in capsys.readouterr().err
