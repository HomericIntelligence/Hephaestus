"""Route private evidence reads without dispatching an execution command."""

from __future__ import annotations

import asyncio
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

    async def write(
        self,
        *,
        reference: str,
        body: bytes,
        sha256: str,
        request_id: str,
        timeout: float | None = None,
    ) -> Any:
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

        async def write(self, *, reference, body, sha256, request_id, timeout=None):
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
    assert isinstance(object_channel, worker_cli.AsyncStageChannelAdapter)
    assert object_channel._channel is channel
    assert callable(object_channel.write)
    assert worker.control_messages == []


def test_local_spool_feeds_worker_dispatch(tmp_path: Path) -> None:
    """A synchronous local spool channel passes directly to the worker."""
    from hephaestus.fleet.object_channel import LocalStageObjectChannel

    class LocalStageWorker(Worker):
        def __init__(self, channel: Any) -> None:
            super().__init__()
            self.stage_channel = channel
            self.stage_calls: list[tuple[Any, Any, Any]] = []
            self.control_messages: list[dict[str, Any]] = []

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.stage_calls.append((message.get("command"), prompt_body, object_channel))
            return {"schema": "hi/fleet/stage-result/v1", "outcome": "completed"}

        def handle(self, message):
            self.control_messages.append(message)
            return {"error": "unsupported_operation"}

    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    spool.chmod(0o700)
    body = b"local spool prompt"
    digest = _digest_for_test(body)
    ref = digest[:32]
    channel = LocalStageObjectChannel(spool)
    channel.write(reference=ref, body=body, sha256=digest, request_id="command-0001")
    worker: Any = LocalStageWorker(channel)
    result = _dispatch(
        worker,
        {
            "operation": "run-stage",
            "command": {
                "schema": "hi/fleet/stage/v1",
                "commandId": "command-0001",
                "promptRef": ref,
                "promptSha256": digest,
            },
        },
    )
    assert result["schema"] == "hi/fleet/stage-result/v1"
    _command, prompt_body, object_channel = worker.stage_calls[0]
    assert prompt_body == body
    assert isinstance(object_channel, LocalStageObjectChannel)
    assert object_channel is channel
    assert not isinstance(object_channel, worker_cli.AsyncStageChannelAdapter)
    assert worker.control_messages == []


def test_run_stage_accepts_bridge_injected_prompt_without_channel():
    """A private local message may carry a spool-resolved prompt body."""

    class StageWorker(Worker):
        def __init__(self) -> None:
            super().__init__()
            self.stage_calls: list[tuple[Any, Any]] = []
            self.control_messages: list[dict[str, Any]] = []

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.stage_calls.append((prompt_body, object_channel))
            return {"schema": "hi/fleet/stage-result/v1", "outcome": "completed"}

        def handle(self, message):
            self.control_messages.append(message)
            return {"error": "unsupported_operation"}

    worker = StageWorker()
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
            "prompt": "bridge-resolved prompt",
            "testsCommand": "pytest tests",
        },
    )
    assert result["schema"] == "hi/fleet/stage-result/v1"
    assert worker.stage_calls == [("bridge-resolved prompt", None)]
    assert worker.control_messages == []


def test_run_stage_injected_prompt_requires_digest_field():
    """A malformed private message cannot bypass the prompt digest binding."""

    class StageWorker(Worker):
        def __init__(self) -> None:
            super().__init__()
            self.calls: list[Any] = []

        def run_stage(self, message, *, prompt_body=None, object_channel=None):
            self.calls.append(prompt_body)
            return {"schema": "hi/fleet/stage-result/v1"}

        def handle(self, message):
            self.calls.append(message)
            return {"error": "unsupported_operation"}

    worker = StageWorker()
    with pytest.raises(ValueError, match="prompt_digest_missing"):
        _dispatch(
            worker,
            {
                "operation": "run-stage",
                "command": {"schema": "hi/fleet/stage/v1", "commandId": "command-0001"},
                "prompt": "bridge-resolved prompt",
            },
        )
    assert worker.calls == []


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


def test_async_channel_adapter_bounds_one_operation():
    """The sync adapter applies the command deadline to a stalled write."""

    class SlowChannel:
        async def write(self, *, reference, body, sha256, request_id, timeout=None):
            await asyncio.sleep(5)

    adapter = worker_cli.AsyncStageChannelAdapter(SlowChannel())
    with pytest.raises(TimeoutError):
        adapter.write(
            reference="a" * 32, body=b"body", sha256="b" * 64, request_id="r", timeout=0.01
        )


def test_stage_object_transport_prepares_and_closes_once(monkeypatch):
    """The production transport builds and provisions the channel once, then closes it."""
    fake_connection = FakeConnection()
    fake_channel = object()

    async def fake_connection_build(url):
        assert url == "nats://127.0.0.1:4222"
        return fake_connection, fake_channel

    monkeypatch.setattr(worker_cli, "_stage_channel_connection", fake_connection_build)

    transport = worker_cli.StageObjectTransport("nats://127.0.0.1:4222")
    transport.start()
    assert isinstance(transport.channel, worker_cli.AsyncStageChannelAdapter)
    assert transport.channel._channel is fake_channel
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

    async def fake_connection_build(url):
        return fake_connection, fake_channel

    monkeypatch.setattr(worker_cli, "_stage_channel_connection", fake_connection_build)
    serve_calls = []

    class StubWorker(Worker):
        def __init__(self, **options: Any) -> None:
            super().__init__()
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
    assert isinstance(worker.stage_channel, worker_cli.AsyncStageChannelAdapter)
    assert worker.stage_channel._channel is fake_channel
    assert fake_connection.closed is True


def test_serve_without_nats_url_leaves_stage_channel_empty(tmp_path, monkeypatch):
    """A serve session without stage-object config must not invent a channel."""
    from tests.unit.fleet.test_fleet_request_evidence import Worker

    serve_calls = []

    class StubWorker(Worker):
        def __init__(self, **options: Any) -> None:
            super().__init__()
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
            super().__init__()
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


class TestProductionWiringProbes:
    """Production wiring: admitted intake -> run-stage -> result.

    These probes use the real FleetWorker runner boundary, the real
    worker_cli dispatch, and the real StageRunner, with only the external OS
    boundaries (Git, gh, tests, signing env) and the private channel controlled.
    They are not live two-host canary evidence.
    """

    def _make_channel(self, body: bytes) -> Any:
        class IntakeChannel:
            def __init__(self, payload: bytes) -> None:
                self.payload = payload
                self.writes: list[dict[str, Any]] = []
                self.reads: list[dict[str, Any]] = []

            async def read(self, *, reference, sha256, consumer):
                self.reads.append({"reference": reference, "sha256": sha256, "consumer": consumer})
                return self.payload

            async def write(self, *, reference, body, sha256, request_id, timeout=None):
                self.writes.append(
                    {
                        "reference": reference,
                        "body": body,
                        "sha256": sha256,
                        "request_id": request_id,
                    }
                )
                return object()

        return IntakeChannel(body)

    def test_intake_runs_stage_and_returns_result(self, tmp_path, monkeypatch):
        """One admitted command flows from intake to a completed result."""
        import hephaestus.fleet.pipeline_stage_runner as stage_module
        from tests.unit.fleet.test_stage_runner_pipeline import (
            CountingProvider,
            FakeGitOps,
            FakePR,
            command,
            fake_signing_env_factory,
            make_tests_runner,
            make_worker,
        )

        worker = make_worker(tmp_path)
        try:
            git = FakeGitOps(
                head="d" * 40,
                diff_paths=["src/change.py"],
                url="git@github.com:HomericIntelligence/Hephaestus.git",
            )
            pr = FakePR()
            channel = self._make_channel(b"Deploy the stage runner")
            worker.stage_channel = channel
            monkeypatch.setattr(stage_module, "_default_git", git)
            monkeypatch.setattr(stage_module, "_default_pr", pr)
            monkeypatch.setattr(stage_module, "_default_tests_runner", make_tests_runner())
            monkeypatch.setattr(
                stage_module, "_default_signing_env", lambda worker: fake_signing_env_factory()
            )
            provider = CountingProvider(worker.provider)
            worker.provider = provider

            message = {
                "operation": "run-stage",
                "command": command(repository="HomericIntelligence/Hephaestus"),
                "testsCommand": "pytest tests/unit/fleet",
                "reservationPaths": ["src/change.py"],
            }
            result = _dispatch(worker, message)

            assert result["schema"] == "hi/fleet/stage-result/v1"
            assert result["outcome"] == "completed"
            assert result["stage"] == "implementation"
            assert result["headRevision"] == "d" * 40
            assert result["branch"] == "3853-stage-runner"
            assert result["pullRequest"] == {
                "number": 2023,
                "url": "https://github.com/owner/name/pull/2023",
            }
            assert len(provider.turn_starts) == 1
            joined = "\n".join(git.calls)
            assert "git clone" in joined
            assert "checkout -b 3853-stage-runner" in joined
            assert "push" in joined
            assert channel.reads and channel.reads[0]["reference"] == "b" * 32
            session = next(iter(worker.journal.sessions.values()))
            assert session["workerId"] == "worker-a"
            assert session["poolId"] == "local"
            assert session["hostId"] == "laptop"
            assert session["generation"] == 1
            assert session["sessionId"] == "stage-command-0001"
            # The receipt binds this command to the committed head.
            receipt = json.loads(
                (tmp_path / "state" / "stage-workspaces" / "workspace-3853.json").read_text()
            )
            assert receipt["commandId"] == "command-0001"
            assert receipt["head"] == "d" * 40
            assert receipt["publication"] == "published"
        finally:
            worker.close()

    def test_exact_head_review_probe(self, tmp_path, monkeypatch):
        """A PR review checks out the exact reviewed head, read-only."""
        import hephaestus.fleet.pipeline_stage_runner as stage_module
        from tests.unit.fleet.test_stage_runner_pipeline import (
            FakeGitOps,
            FakePR,
            command,
            fake_signing_env_factory,
            inject_final_answer,
            make_worker,
        )

        review_prompt = "Review the pull request head"
        worker = make_worker(tmp_path)
        try:
            git = FakeGitOps(head="e" * 40, branch="HEAD")
            channel = self._make_channel(review_prompt.encode())
            worker.stage_channel = channel
            monkeypatch.setattr(stage_module, "_default_git", git)
            monkeypatch.setattr(stage_module, "_default_pr", FakePR())
            monkeypatch.setattr(
                stage_module, "_default_signing_env", lambda worker: fake_signing_env_factory()
            )
            inject_final_answer(worker, "Findings body")

            reviewed_head = "e" * 40
            message = {
                "operation": "run-stage",
                "command": command(
                    stage="pr_review",
                    branch=None,
                    baseRevision=reviewed_head,
                    promptSha256=_digest_for_test(review_prompt.encode()),
                ),
            }
            result = _dispatch(worker, message)

            assert result["outcome"] == "completed"
            assert result["stage"] == "pr_review"
            assert result["headRevision"] == reviewed_head
            joined = "\n".join(git.calls)
            assert "checkout --detach" in joined
            assert reviewed_head in joined
            assert "checkout -b" not in joined
            assert "commit" not in joined
            assert "push" not in joined
            assert result["resultRef"] is not None
            thread_start_body = worker.provider.request(
                "fixture/last-request", {"method": "thread/start"}
            )
            filesystem = (
                thread_start_body.get("config", {})
                .get("permissions", {})
                .get("fleet", {})
                .get("filesystem", {})
            )
            for value in filesystem.values():
                assert value != "write"
            assert channel.writes and channel.writes[0]["body"] == b"Findings body"
        finally:
            worker.close()


def _digest_for_test(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _async_channel(body: bytes) -> Any:
    class IntakeChannel:
        def __init__(self, payload: bytes) -> None:
            self.payload = payload
            self.writes: list[dict[str, Any]] = []

        async def read(self, *, reference, sha256, consumer):
            return self.payload

        async def write(self, *, reference, body, sha256, request_id, timeout=None):
            self.writes.append({"reference": reference, "body": body})
            return object()

    return IntakeChannel(body)


class TestContainedLegacyAdmissionProbe:
    """Contained worker over the real registry and supervisor (production pattern)."""

    def test_stage_runs_against_admitted_contained_session(self, tmp_path, monkeypatch):
        import copy
        import tempfile
        from dataclasses import replace
        from pathlib import Path as Pp

        import hephaestus.fleet.pipeline_stage_runner as stage_module
        from hephaestus.fleet.attachment import AttachmentEndpoint
        from hephaestus.fleet.environments import EnvironmentLease, EnvironmentRegistry
        from hephaestus.fleet.provider import CodexAppServer
        from tests.unit.fleet.test_fleet_containment import specification, supervisor
        from tests.unit.fleet.test_fleet_worker import (
            command as legacy_command,
            worker as legacy_worker_fixture,
        )
        from tests.unit.fleet.test_stage_runner_pipeline import (
            FakeGitOps,
            FakePR,
            command,
            fake_signing_env_factory,
            make_tests_runner,
        )

        # Build the plain worker first (the production test worker fixture),
        # then bind it to the contained registry and supervisor.
        worker_generator = legacy_worker_fixture.__wrapped__(tmp_path)
        worker_instance = next(worker_generator)
        try:
            with tempfile.TemporaryDirectory(prefix="hf-", dir="/tmp") as directory:
                root = Pp(directory).resolve()
                owner = supervisor(root)
                spec = replace(
                    specification(root),
                    worker_id="worker-a",
                    execution_id="session-1-exec",
                    workspace=worker_instance.workspace_root / "one",
                )
                lease = owner.create(spec)
                endpoint = AttachmentEndpoint(owner, lease["leaseId"])
                try:
                    endpoint_lease = EnvironmentLease.from_endpoint(
                        endpoint, "session-1-env", Pp(sys.executable)
                    )
                    registry = EnvironmentRegistry(
                        worker_instance.codex_home,
                        [endpoint_lease],
                    )
                    registry.write_configuration()
                    worker_instance.environment_registry = registry
                    worker_instance.containment_supervisor = owner

                    requests: list[tuple[str, dict[str, Any]]] = []
                    original_request = CodexAppServer.request

                    def capture(provider, method, params, *, timeout=None):
                        if method in {"thread/start", "turn/start"}:
                            requests.append((method, copy.deepcopy(params)))
                        return original_request(provider, method, params, timeout=timeout)

                    monkeypatch.setattr(CodexAppServer, "request", capture)

                    git = FakeGitOps(
                        head="d" * 40,
                        diff_paths=["src/change.py"],
                        url="git@github.com:HomericIntelligence/Hephaestus.git",
                    )
                    pr = FakePR()
                    async_channel = _async_channel(b"Deploy the stage runner")
                    worker_instance.stage_channel = async_channel
                    monkeypatch.setattr(stage_module, "_default_git", git)
                    monkeypatch.setattr(stage_module, "_default_pr", pr)
                    monkeypatch.setattr(stage_module, "_default_tests_runner", make_tests_runner())
                    monkeypatch.setattr(
                        stage_module,
                        "_default_signing_env",
                        lambda worker: fake_signing_env_factory(),
                    )

                    admitted = worker_instance.handle(
                        legacy_command(
                            "start",
                            target="session-1",
                            payload={
                                "workspace": "one",
                                "agentId": "session-1-agent",
                                "taskId": "session-1-task",
                                "executionId": "session-1-exec",
                                "stage": "implementation",
                                "issueRefs": ["HomericIntelligence/Hephaestus#3853"],
                            },
                        )
                    )
                    assert admitted.get("status") == "completed"

                    stage_command = command(
                        repository="HomericIntelligence/Hephaestus",
                        baseRevision="a" * 40,
                        branch="3853-stage-runner",
                        workspaceKey="one",
                    )
                    message = {
                        "operation": "run-stage",
                        "command": stage_command,
                        "targetId": "session-1",
                        "testsCommand": "pytest tests/unit/fleet",
                        "reservationPaths": ["src/change.py"],
                    }
                    result = _dispatch(worker_instance, message)

                    assert result["schema"] == "hi/fleet/stage-result/v1"
                    assert result["outcome"] == "completed"
                    assert result["stage"] == "implementation"
                    assert result["headRevision"] == "d" * 40
                    session = worker_instance.journal.sessions["session-1"]
                    assert session["sessionId"] == "session-1"
                    assert session["executionId"] == "session-1-exec"
                    assert session["lease"]["leaseId"] == lease["leaseId"]
                    turn_params = [params for method, params in requests if method == "turn/start"]
                    assert len(turn_params) == 1
                    assert turn_params[0].get("environments") == [
                        {
                            "environmentId": "session-1-env",
                            "cwd": "/workspace",
                            "runtimeWorkspaceRoots": ["/workspace"],
                        }
                    ]
                finally:
                    endpoint.close()
                    owner.close()
        finally:
            worker_generator.close()
