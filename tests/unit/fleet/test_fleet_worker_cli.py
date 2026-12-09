"""Route private evidence reads without dispatching an execution command."""

from __future__ import annotations

import inspect
import json
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from hephaestus.fleet import worker_cli
from hephaestus.fleet.worker_cli import _dispatch
from tests.unit.fleet.test_fleet_request_evidence import Worker

pytestmark = pytest.mark.precommit


class FakeConnection:
    """Stand-in for a nats-py connection, closing once."""

    def __init__(self) -> None:
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class FakeChannel:
    """Stand-in async stage channel (transport only)."""

    def __init__(self) -> None:
        self.reads: list[dict[str, Any]] = []
        self.writes: list[dict[str, Any]] = []

    async def read(self, *, reference: str, sha256: str, consumer: str) -> bytes:
        self.reads.append({"reference": reference, "sha256": sha256, "consumer": consumer})
        return b""

    async def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> Any:
        self.writes.append(
            {"reference": reference, "body": body, "sha256": sha256, "request_id": request_id}
        )
        return object()


class AttachedWorker(Worker):
    """Retain a visible fallback for an unsupported private operation."""

    def __init__(self) -> None:
        super().__init__()
        self.control_messages: list[dict[str, Any]] = []

    def handle(self, message):
        self.control_messages.append(message)
        return {"error": "unsupported_operation"}


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_worker_cli_supports_the_shared_version_contract(
    flag: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Report the installed package version without requiring an operation."""
    from hephaestus.fleet.worker_cli import main

    monkeypatch.setattr(sys, "argv", ["hephaestus-fleet-worker"])
    assert main([flag]) == 0
    assert capsys.readouterr().out.startswith("hephaestus-fleet-worker ")


def test_worker_cli_accepts_the_shared_json_flag_for_a_data_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Accept the common JSON flag and emit the requested structured payload."""
    expected = {"sessions": [], "activeReservations": 0}
    observed: list[tuple[Path, dict[str, Any]]] = []

    def fake_exchange(state_dir: Path, message: dict[str, Any]) -> dict[str, Any]:
        observed.append((state_dir, message))
        return expected

    monkeypatch.setattr(worker_cli, "exchange", fake_exchange)

    assert worker_cli.main(["--json", "inventory", "--state-dir", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == expected
    assert observed == [(tmp_path, {"operation": "inventory", "after": 0})]


def test_private_request_evidence_dispatch_reads_the_matching_patch():
    """Use the evidence helper for a private JSON request."""
    worker = AttachedWorker()
    result = _dispatch(
        worker,
        {"operation": "request-evidence", "targetId": "session-1", "requestId": "approval-1"},
    )
    assert result.get("evidence") == {"changes": [worker.change]}
    assert result["requestId"] == "approval-1"
    assert result["sessionId"] == "session-1"
    assert worker.calls == [("thread/read", {"threadId": "thread-1", "includeTurns": True})]
    assert worker.control_messages == []


@pytest.mark.parametrize("mode", ["wrong-session", "stale-request"])
def test_private_request_evidence_refuses_inactive_bindings(mode):
    """Read no history when the private request does not belong to the current turn."""
    worker = AttachedWorker()
    session_id = "session-1"
    if mode == "wrong-session":
        session_id = "other-session"
    else:
        worker.pending["approval-1"]["params"]["turnId"] = "finished-turn"
    with pytest.raises(ValueError, match="request_not_active"):
        _dispatch(
            worker,
            {"operation": "request-evidence", "targetId": session_id, "requestId": "approval-1"},
        )
    assert worker.calls == []
    assert worker.control_messages == []


def test_private_exchange_uses_the_callers_finite_deadline():
    """A connected but silent private worker cannot outlive the caller budget."""
    from hephaestus.fleet.worker_cli import exchange

    assert "timeout" in inspect.signature(exchange).parameters, (
        "the existing private attachment must accept the caller's remaining timeout"
    )
    connected = threading.Event()
    finish = threading.Event()
    failures = []
    with tempfile.TemporaryDirectory(
        prefix="fleet-socket-", dir=Path("/tmp").resolve()
    ) as temporary:
        directory = Path(temporary)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(directory / "worker.sock"))
            listener.listen(1)
            listener.settimeout(2)

            def serve():
                try:
                    connection, _ = listener.accept()
                    with connection:
                        connected.set()
                        finish.wait(2)
                except Exception as error:
                    failures.append(error)

            server = threading.Thread(target=serve)
            server.start()
            started = time.monotonic()
            try:
                with pytest.raises(TimeoutError):
                    exchange(directory, {"operation": "inventory"}, timeout=0.05)
                assert connected.is_set()
                assert time.monotonic() - started < 1
            finally:
                finish.set()
                server.join(timeout=3)
            assert not server.is_alive()
            assert failures == []


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), float("-inf")])
def test_private_exchange_rejects_unbounded_timeout_before_connect(tmp_path, timeout):
    """Invalid deadlines cannot become an unbounded attachment operation."""
    from hephaestus.fleet.worker_cli import exchange

    assert "timeout" in inspect.signature(exchange).parameters, (
        "the existing private attachment must accept the caller's remaining timeout"
    )
    with pytest.raises(ValueError, match="timeout"):
        exchange(tmp_path, {"operation": "inventory"}, timeout=timeout)


def test_run_stage_resolves_prompt_via_the_channel_before_effects():
    """The prompt resolves through the private channel, worker-scoped."""

    class FakeChannel:
        def __init__(self) -> None:
            self.reads: list[dict[str, Any]] = []

        async def read(self, *, reference, sha256, consumer):
            self.reads.append({"reference": reference, "sha256": sha256, "consumer": consumer})
            return b"resolved-body"

        async def write(self, *, reference, body, sha256, request_id):
            raise AssertionError("results are published inside the runner, not here")

    class StageWorker(Worker):
        def __init__(self, channel: Any) -> None:
            super().__init__()
            self.stage_channel = channel
            self.stage_prompts: list[Any] = []
            self.control_messages: list[dict[str, Any]] = []

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.stage_prompts.append((message.get("command"), prompt_body, object_channel))
            return {"schema": "hi/fleet/stage-result/v1", "outcome": "completed"}

        def handle(self, message):
            self.control_messages.append(message)
            return {"error": "unsupported_operation"}

    channel = FakeChannel()
    worker = StageWorker(channel)
    result = _dispatch(
        worker,
        {
            "operation": "run-stage",
            "command": {
                "schema": "hi/fleet/stage/v1",
                "commandId": "command-0001",
                "promptRef": "e" * 32,
                "promptSha256": "d" * 64,
            },
        },
    )
    assert result["schema"] == "hi/fleet/stage-result/v1"
    assert channel.reads == [
        {
            "reference": "e" * 32,
            "sha256": "d" * 64,
            "consumer": "sw-" + "e" * 32,
        }
    ]
    _command, body, object_channel = worker.stage_prompts[0]
    assert body == b"resolved-body"
    assert callable(object_channel.write)
    assert worker.control_messages == []


def test_run_stage_without_channel_is_refused_before_the_worker():
    """A channel-free stage cannot cross the private boundary."""

    class StageWorker(Worker):
        def __init__(self) -> None:
            super().__init__()
            self.control_messages: list[dict[str, Any]] = []

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.control_messages.append(prompt_body)
            return {"schema": "hi/fleet/stage-result/v1"}

        def handle(self, message):
            self.control_messages.append(message)
            return {"error": "unsupported_operation"}

    with pytest.raises(ValueError, match="stage_channel_unavailable"):
        _dispatch(
            StageWorker(),
            {
                "operation": "run-stage",
                "command": {
                    "schema": "hi/fleet/stage/v1",
                    "commandId": "command-0001",
                    "promptRef": "e" * 32,
                    "promptSha256": "d" * 64,
                },
            },
        )


def test_run_stage_without_prompt_reference_is_refused():
    """A command without a prompt reference is refused at the boundary."""

    class StageWorker(Worker):
        def __init__(self) -> None:
            super().__init__()
            self.stage_channel = object()
            self.control_messages: list[dict[str, Any]] = []

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.control_messages.append(message)
            return {"schema": "hi/fleet/stage-result/v1"}

        def handle(self, message):
            self.control_messages.append(message)
            return {"error": "unsupported_operation"}

    with pytest.raises(ValueError, match="run_stage_prompt_missing"):
        _dispatch(
            StageWorker(),
            {
                "operation": "run-stage",
                "command": {"schema": "hi/fleet/stage/v1", "commandId": "command-0001"},
            },
        )


def test_stage_object_transport_prepares_and_closes_once(monkeypatch):
    """The production transport builds and provisions the channel once, then closes it."""
    fake_connection = FakeConnection()
    fake_channel = object()

    def fake_connection_build(url):
        assert url == "nats://127.0.0.1:4222"
        return fake_connection, fake_channel

    monkeypatch.setattr(worker_cli, "_stage_channel_connection", fake_connection_build)

    transport = worker_cli.StageObjectTransport("nats://127.0.0.1:4222")
    transport.start()
    assert transport.channel is fake_channel
    assert transport.connection is fake_connection
    transport.close()
    assert fake_connection.closed is True
    assert transport.channel is None
    assert transport.connection is None


def test_serve_path_injects_production_channel(tmp_path, monkeypatch):
    """The serve branch injects the production channel without test-side assignment."""
    from tests.unit.fleet.test_fleet_request_evidence import Worker

    fake_connection = FakeConnection()
    fake_channel = FakeChannel()

    monkeypatch.setattr(
        worker_cli,
        "_stage_channel_connection",
        lambda url: (fake_connection, fake_channel),
    )
    serve_calls = []

    class StubWorker(Worker):
        def __init__(self, **options: Any) -> None:
            self.options = options
            self.stage_channel = None
            self.started = False
            self.closed = False

        def start(self):
            self.started = True

        def close(self):
            self.closed = True

    monkeypatch.setattr(worker_cli, "FleetWorker", StubWorker)
    monkeypatch.setattr(worker_cli, "serve", lambda worker: serve_calls.append(worker))

    rc = worker_cli.main(
        [
            "serve",
            "--state-dir",
            str(tmp_path / "state"),
            "--workspace-root",
            str(tmp_path / "workspaces"),
            "--codex-home",
            str(tmp_path / "codex"),
            "--worker-id",
            "worker-1",
            "--pool-id",
            "pool-1",
            "--host-id",
            "host-1",
            "--capacity",
            "1",
            "--generation",
            "1",
            "--nats-url",
            "nats://127.0.0.1:4222",
        ]
    )
    assert rc == 0
    worker = serve_calls[0]
    assert worker.started is True
    assert worker.closed is True
    assert worker.stage_channel is fake_channel
    assert fake_connection.closed is True


def test_serve_without_nats_url_leaves_stage_channel_empty(tmp_path, monkeypatch):
    """A serve session without stage-object config must not invent a channel."""
    from tests.unit.fleet.test_fleet_request_evidence import Worker

    serve_calls = []

    class StubWorker(Worker):
        def __init__(self, **options: Any) -> None:
            self.options = options
            self.stage_channel = None
            self.started = False
            self.closed = False

        def start(self):
            self.started = True

        def close(self):
            self.closed = True

    monkeypatch.setattr(worker_cli, "FleetWorker", StubWorker)
    monkeypatch.setattr(worker_cli, "serve", lambda worker: serve_calls.append(worker))

    rc = worker_cli.main(
        [
            "serve",
            "--state-dir",
            str(tmp_path / "state"),
            "--workspace-root",
            str(tmp_path / "workspaces"),
            "--codex-home",
            str(tmp_path / "codex"),
            "--worker-id",
            "worker-1",
            "--pool-id",
            "pool-1",
            "--host-id",
            "host-1",
            "--capacity",
            "1",
            "--generation",
            "1",
        ]
    )
    assert rc == 0
    worker = serve_calls[0]
    assert worker.stage_channel is None
    assert worker.started is True


def test_associate_job_still_works_without_stage_channel(monkeypatch):
    """Legacy dispatch is untouched by the stage-channel wiring."""
    from tests.unit.fleet.test_fleet_request_evidence import Worker

    class LegacyWorker(Worker):
        def __init__(self) -> None:
            self.associate_calls = 0
            self.run_stage_calls = 0

        def associate_job(self, message):
            self.associate_calls += 1
            return {"schema": "hi/fleet/job/v1", "status": "associated"}

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.run_stage_calls += 1
            return {"schema": "hi/fleet/stage-result/v1"}

        def handle(self, message):
            return {"error": "unsupported_operation"}

    worker = LegacyWorker()
    result = _dispatch(
        worker,
        {
            "operation": "associate-job",
            "schema": "hi/fleet/job/v1",
            "jobId": "job-1",
            "targetId": "session-1",
            "generation": 1,
            "bindingDigest": "a" * 64,
        },
    )
    assert worker.associate_calls == 1
    assert worker.run_stage_calls == 0
    assert result["status"] == "associated"
