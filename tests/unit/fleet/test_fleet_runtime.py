"""Exercise contained CLI startup with real journals, sockets, and fixture processes."""

from __future__ import annotations

import copy
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import sysconfig
import tempfile
import threading
import time
import tomllib
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import hephaestus.fleet.worker as worker_module
from hephaestus.agents.pi_plugins import ProcessResult
from hephaestus.errors import ExitCode
from hephaestus.fleet import podman, runtime, worker, worker_cli
from hephaestus.fleet.containment import ContainerSpec
from hephaestus.fleet.journal import WorkerJournal
from hephaestus.fleet.provider import CodexAppServer
from tests.unit.fleet.test_fleet_attachment import PipeEngine
from tests.unit.fleet.test_fleet_containment import (
    Kernel,
    add_toolchain_snapshot,
    make_toolchain,
    trusted_toolchain_home_fixture,  # noqa: F401 - pytest fixture
)
from tests.unit.fleet.test_fleet_worker import command

FIXTURE = Path(__file__).parents[2] / "fixtures" / "fleet_provider.py"
ATTACHMENT_PROGRAM = "attachment-python"
# A loopback attachment handshake completes in milliseconds. A loaded CI host
# can still delay the worker thread that answers it, so the budget is generous:
# it only has to separate a working handshake from a hung one, and a hung one
# fails at the assertion instead of at the socket.
_ATTACHMENT_TIMEOUT_S = 30.0


def private_attachment_program(root: Path) -> Path:
    """Create the attachment program and declare its private mode."""
    program = root / "control" / ATTACHMENT_PROGRAM
    shutil.copyfile(sys.executable, program)
    # The host interpreter can carry group write bits. The runtime rejects that program.
    program.chmod(0o700)
    assert program.is_file() and program.stat().st_mode & 0o022 == 0
    return program


class RuntimeEngine:
    """Control separate echo processes at the container engine boundary."""

    def __init__(self) -> None:
        self.children: dict[str, PipeEngine] = {}
        self.closed = False
        self.fail_create = False
        self.acquired = False

    def identity(self) -> dict[str, str]:
        return {
            "socket": "fixture-engine",
            "home": "fixture-private-home",
            "executionProfile": "keep-id-cgroups",
        }

    def create(self, spec: Any, lease_id: str) -> str:
        if self.fail_create and self.children:
            raise RuntimeError("fixture_second_create_failure")
        child = PipeEngine()
        child.create(spec, lease_id)
        if spec.toolchain is not None:
            add_toolchain_snapshot(cast(dict[str, Any], child.snapshot), spec)
        container_id = f"{len(self.children) + 1:064x}"
        cast(dict[str, Any], child.snapshot)["Id"] = container_id
        self.children[container_id] = child
        return container_id

    def inspect(self, container_id: str) -> dict[str, Any]:
        return copy.deepcopy(cast(dict[str, Any], self.children[container_id].snapshot))

    def attach(self, container_id: str) -> subprocess.Popen[bytes]:
        return self.children[container_id].attach(container_id)

    def remove(self, container_id: str) -> None:
        child = self.children[container_id]
        assert container_id == cast(dict[str, Any], child.snapshot)["Id"]
        if child.process is not None and child.process.poll() is None:
            child.process.terminate()
            child.process.wait(timeout=2)
        child.present = False

    def exists(self, container_id: str) -> bool:
        child = self.children.get(container_id)
        return bool(child is not None and child.present)

    def close(self) -> None:
        for child in self.children.values():
            if child.process is not None:
                if child.process.poll() is None:
                    child.process.terminate()
                child.process.wait(timeout=2)
                for stream in (child.process.stdin, child.process.stdout, child.process.stderr):
                    stream.close()
        self.closed = True


@pytest.fixture
def runtime_setup(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    """Replace external engines and the provider, with the admission guard unchanged."""
    private_storage = getattr(request, "param", False)
    parent = Path.home() / ".cache" / "hf" if private_storage else Path("/tmp")
    if private_storage:
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        assert parent.is_dir() and not parent.is_symlink()
        assert parent.stat().st_uid == os.getuid() and parent.stat().st_mode & 0o077 == 0
    capacity = 1 if private_storage else 2
    with tempfile.TemporaryDirectory(prefix="hf-", dir=parent) as directory:
        root = Path(directory).resolve()
        for name in (
            "auth",
            "worker",
            "supervisor",
            "engine",
            "control",
            "gateway",
            "spool",
            "work",
        ):
            (root / name).mkdir(mode=0o700)
        environments = []
        for index in range(1, capacity + 1):
            workspace = root / "work" / str(index)
            workspace.mkdir()
            environments.append(
                {
                    "environmentId": f"env-{index}",
                    "spec": {
                        "workerId": "worker-a",
                        "sessionId": f"session-{index}",
                        "executionId": f"execution-{index}",
                        "generation": 1,
                        "workspace": str(workspace),
                        "imageDigest": "sha256:" + "a" * 64,
                        "cpus": 1,
                        "memoryBytes": 1024**3,
                        "pidsLimit": 64,
                    },
                }
            )
        config = {
            "schema": "hi/fleet/contained-runtime/v1",
            "supervisorState": str(root / "supervisor"),
            "engine": {
                "executable": sys.executable,
                "socket": str(root / "engine" / "engine.sock"),
                "home": str(root / "engine"),
            },
            "attachmentProgram": str(private_attachment_program(root)),
            "authorityRoots": {
                "controller": str(root / "control"),
                "gateway": str(root / "gateway"),
                "spool": str(root / "spool"),
            },
            "environments": environments,
        }
        config_path = root / "control" / "runtime.json"
        config_path.write_text(json.dumps(config))
        config_path.chmod(0o600)
        engine = RuntimeEngine()
        providers = []

        def provider(_command: list[str], home: Path) -> CodexAppServer:
            value = CodexAppServer([sys.executable, "-u", str(FIXTURE)], home)
            providers.append(value)
            return value

        def acquire_engine(**_: Any) -> RuntimeEngine:
            engine.acquired = True
            return engine

        monkeypatch.setattr(worker_module, "CodexAppServer", provider)
        if not private_storage:
            monkeypatch.setattr(worker_module, "validate_worker_storage", lambda *_: None)
        monkeypatch.setattr(podman, "PodmanEngine", acquire_engine)
        monkeypatch.setattr(podman, "LinuxKernel", lambda: Kernel(PipeEngine()))
        arguments = ["serve", "--contained-config", str(config_path)]
        for name, value in {
            "state-dir": root / "worker",
            "workspace-root": root / "work",
            "codex-home": root / "auth",
            "worker-id": "worker-a",
            "pool-id": "pool-a",
            "host-id": "host-a",
            "capacity": capacity,
            "generation": 1,
        }.items():
            arguments.extend(["--" + name, str(value)])
        yield root, config, config_path, arguments, engine, providers
        engine.close()
        for value in providers:
            value.close()


def load_runtime_configuration(
    root: Path, path: Path, *, capacity: int = 2
) -> runtime.RuntimeConfiguration:
    """Load a private runtime document and release its worker journal."""
    worker_instance = worker_module.FleetWorker(
        state_dir=root / "worker",
        workspace_root=root / "work",
        codex_home=root / "auth",
        worker_id="worker-a",
        pool_id="pool-a",
        host_id="host-a",
        generation=1,
        capacity=capacity,
    )
    try:
        return runtime.RuntimeConfiguration.load(path, worker_instance)
    finally:
        worker_instance.close()


def test_runtime_loads_one_top_level_toolchain_into_each_retained_spec(
    runtime_setup, trusted_toolchain_home: Path
) -> None:
    """Declare the host toolchain once in a v1 runtime document."""
    root, value, path, _arguments, _engine, _providers = runtime_setup
    toolchain = make_toolchain(root / "toolchain")
    value["toolchain"] = {"root": str(toolchain.root), "interpreter": "bin/python3.13"}
    path.write_text(json.dumps(value))
    configuration = load_runtime_configuration(root, path)

    assert configuration.toolchain == toolchain
    assert [spec.toolchain for _identity, spec in configuration.environments] == [
        toolchain,
        toolchain,
    ]
    for _identity, spec in configuration.environments:
        assert spec.document()["toolchain"] == toolchain.document()
        assert ContainerSpec.from_document(spec.document()) == spec


def test_runtime_without_toolchain_retains_the_original_spec_documents(runtime_setup) -> None:
    """Keep the absent-key rollback shape byte-for-byte compatible."""
    root, value, path, _arguments, _engine, _providers = runtime_setup
    configuration = load_runtime_configuration(root, path)

    assert configuration.toolchain is None

    def canonical(document: dict) -> str:
        return json.dumps(document, sort_keys=True, separators=(",", ":"))

    assert [canonical(spec.document()) for _identity, spec in configuration.environments] == [
        canonical(entry["spec"]) for entry in value["environments"]
    ]


def test_restart_rejects_toolchain_for_retained_toolchain_free_leases(
    runtime_setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    trusted_toolchain_home: Path,
) -> None:
    """Reconcile immutable retained mounts before exposing a newly declared toolchain."""
    root, value, path, arguments, engine, providers = runtime_setup
    monkeypatch.setattr(worker_cli, "serve", lambda *_args, **_kwargs: None)
    started_providers = []
    start_provider = CodexAppServer.start

    def record_start(provider: CodexAppServer) -> None:
        started_providers.append(provider)
        start_provider(provider)

    monkeypatch.setattr(CodexAppServer, "start", record_start)

    assert worker_cli.main(arguments) == 0
    retained_children = dict(engine.children)
    assert started_providers == providers
    retained_provider_starts = list(started_providers)

    toolchain = make_toolchain(root / "toolchain")
    value["toolchain"] = {"root": str(toolchain.root), "interpreter": "bin/python3.13"}
    path.write_text(json.dumps(value))
    monkeypatch.setattr(runtime, "_measure_toolchain", lambda *_args: None)

    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "contained_runtime_restart_requires_reconciliation" in capsys.readouterr().err
    assert engine.children == retained_children
    assert started_providers == retained_provider_starts
    assert all(provider.process is None for provider in providers)


def test_toolchain_measurement_uses_adjacent_uv_and_private_bounded_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trusted_toolchain_home: Path
) -> None:
    """Measure only the declared executables with a private environment and time bound."""
    toolchain = make_toolchain(tmp_path / "toolchain")
    codex_home = tmp_path / "auth"
    codex_home.mkdir(mode=0o700)
    monkeypatch.setenv("AGAMEMNON_API_KEY", "synthetic-only")
    calls = []

    def measure(argv, *, env, timeout):
        calls.append((argv, env, timeout))
        output = (
            "uv 0.12.7\n"
            if argv[0] == str(toolchain.uv)
            else json.dumps({"implementation": "CPython", "versionInfo": [3, 13, 12, "final", 0]})
        )
        return ProcessResult(0, output, "")

    monkeypatch.setattr(runtime, "run_bounded_command", measure, raising=False)
    runtime._measure_toolchain(toolchain, codex_home)

    assert calls[0][0] == (str(toolchain.uv), "--version")
    interpreter_argv = calls[1][0]
    assert interpreter_argv[:3] == (str(toolchain.interpreter), "-I", "-c")
    assert "platform.python_implementation()" in interpreter_argv[3]
    assert "sys.version_info" in interpreter_argv[3]
    assert all(call[2] == 10 for call in calls)
    for _argv, environment, _timeout in calls:
        assert environment["HOME"] == str(codex_home / "fleet-runtime" / "home")
        assert "AGAMEMNON_API_KEY" not in environment


@pytest.mark.parametrize("output", ["", "python 3.13.12\n", "uv 0.12\n", "uv 0.12.7rc1\n"])
def test_toolchain_measurement_rejects_unverified_uv_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trusted_toolchain_home: Path,
    output: str,
) -> None:
    """Require the adjacent uv process to identify a final numeric uv version."""
    toolchain = make_toolchain(tmp_path / "toolchain")
    codex_home = tmp_path / "auth"
    codex_home.mkdir(mode=0o700)
    calls = []

    def measure(argv, *, env, timeout):
        calls.append(argv)
        return ProcessResult(0, output, "")

    monkeypatch.setattr(runtime, "run_bounded_command", measure, raising=False)
    with pytest.raises(ValueError, match="toolchain_uv_unavailable"):
        runtime._measure_toolchain(toolchain, codex_home)
    assert calls == [(str(toolchain.uv), "--version")]


@pytest.mark.parametrize(
    "failure,expected",
    [
        ("uv-exit", "toolchain_uv_unavailable"),
        ("uv-timeout", "toolchain_uv_unavailable"),
        ("uv-overflow", "toolchain_uv_unavailable"),
        ("uv-os-error", "toolchain_uv_unavailable"),
        ("interpreter-exit", "toolchain_interpreter_unavailable"),
        ("interpreter-timeout", "toolchain_interpreter_unavailable"),
        ("interpreter-overflow", "toolchain_interpreter_unavailable"),
        ("interpreter-os-error", "toolchain_interpreter_unavailable"),
        ("wrong-version", "toolchain_interpreter_version_mismatch"),
        ("prerelease", "toolchain_interpreter_version_mismatch"),
        ("non-cpython", "toolchain_interpreter_version_mismatch"),
        ("invalid-version-shape", "toolchain_interpreter_version_mismatch"),
        ("malformed-version", "toolchain_interpreter_version_mismatch"),
    ],
)
def test_toolchain_measurement_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    trusted_toolchain_home: Path,
    failure: str,
    expected: str,
) -> None:
    """Stop startup on an unavailable tool or an unsupported interpreter."""
    toolchain = make_toolchain(tmp_path / "toolchain")
    codex_home = tmp_path / "auth"
    codex_home.mkdir(mode=0o700)

    def measure(argv, *, env, timeout):
        assert timeout == 10
        if failure.endswith("os-error") and (
            failure.startswith("uv") == (argv[0] == str(toolchain.uv))
        ):
            raise OSError("synthetic execution failure")
        if argv[0] == str(toolchain.uv):
            return ProcessResult(
                int(failure == "uv-exit"),
                "uv 0.12.7\n",
                "",
                timed_out=failure == "uv-timeout",
                output_overflow=failure == "uv-overflow",
            )
        version = {
            "wrong-version": [3, 12, 9, "final", 0],
            "prerelease": [3, 13, 0, "candidate", 1],
            "invalid-version-shape": [3, 13, "final", 0],
        }.get(failure, [3, 13, 12, "final", 0])
        implementation = "PyPy" if failure == "non-cpython" else "CPython"
        output = (
            "not a Python version\n"
            if failure == "malformed-version"
            else json.dumps({"implementation": implementation, "versionInfo": version})
        )
        return ProcessResult(
            int(failure == "interpreter-exit"),
            output,
            "",
            timed_out=failure == "interpreter-timeout",
            output_overflow=failure == "interpreter-overflow",
        )

    monkeypatch.setattr(runtime, "run_bounded_command", measure)
    with pytest.raises(ValueError, match=expected):
        runtime._measure_toolchain(toolchain, codex_home)


@pytest.mark.parametrize("declaration", [None, {}, {"root": "unused"}])
def test_runtime_rejects_malformed_toolchain_documents(runtime_setup, declaration: object) -> None:
    """Reject missing or wrongly shaped top-level toolchain declarations."""
    root, value, path, _arguments, _engine, _providers = runtime_setup
    value["toolchain"] = declaration
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="invalid_toolchain_document"):
        load_runtime_configuration(root, path)


def test_runtime_toolchain_declaration_requires_a_relative_interpreter(
    runtime_setup, trusted_toolchain_home: Path
) -> None:
    """Reserve absolute interpreter paths for retained spec documents."""
    root, value, path, _arguments, _engine, _providers = runtime_setup
    toolchain = make_toolchain(root / "toolchain")
    value["toolchain"] = toolchain.document()
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="invalid_toolchain_document"):
        load_runtime_configuration(root, path)


def test_runtime_rejects_toolchain_overlap_with_a_protected_root(
    runtime_setup, trusted_toolchain_home: Path
) -> None:
    """Keep the read-only toolchain outside every writable engine authority."""
    root, value, path, _arguments, _engine, _providers = runtime_setup
    toolchain = make_toolchain(root / "engine")
    value["toolchain"] = {"root": str(toolchain.root), "interpreter": "bin/python3.13"}
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match="runtime_authority_overlap"):
        load_runtime_configuration(root, path)


def runtime_worker(root: Path) -> worker.FleetWorker:
    """Construct the two-environment worker used by runtime startup tests."""
    return worker.FleetWorker(
        state_dir=root / "worker",
        workspace_root=root / "work",
        codex_home=root / "auth",
        worker_id="worker-a",
        pool_id="pool-a",
        host_id="host-a",
        generation=1,
        capacity=2,
    )


def test_runtime_measures_toolchain_before_engine_and_injects_worker(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, trusted_toolchain_home: Path
) -> None:
    """Measure once, then retain the same declaration in every lease and worker."""
    root, value, path, _arguments, engine, _providers = runtime_setup
    toolchain = make_toolchain(root / "toolchain")
    value["toolchain"] = {"root": str(toolchain.root), "interpreter": "bin/python3.13"}
    path.write_text(json.dumps(value))
    worker_instance = runtime_worker(root)
    measurements = []

    def measure(selected, codex_home):
        measurements.append((selected, codex_home, engine.acquired, worker_instance.toolchain))

    monkeypatch.setattr(runtime, "_measure_toolchain", measure)
    contained = runtime.ContainedRuntime(worker_instance, path)
    try:
        contained.start()
        assert measurements == [(toolchain, root / "auth", False, None)]
        assert engine.acquired is True
        assert worker_instance.toolchain == toolchain
        assert contained.supervisor is not None
        assert [lease["spec"]["toolchain"] for lease in contained.supervisor.inventory()] == [
            toolchain.document(),
            toolchain.document(),
        ]
    finally:
        contained.close()


def test_toolchain_measurement_failure_precedes_engine_and_worker_startup(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, trusted_toolchain_home: Path
) -> None:
    """Do not acquire an engine or start a provider after a failed measurement."""
    root, value, path, _arguments, engine, _providers = runtime_setup
    toolchain = make_toolchain(root / "toolchain")
    value["toolchain"] = {"root": str(toolchain.root), "interpreter": "bin/python3.13"}
    path.write_text(json.dumps(value))
    worker_instance = runtime_worker(root)
    started = []

    def fail_measurement(_toolchain, _codex_home):
        raise ValueError("toolchain_uv_unavailable")

    monkeypatch.setattr(runtime, "_measure_toolchain", fail_measurement)
    monkeypatch.setattr(worker_instance, "start", lambda: started.append(True))
    contained = runtime.ContainedRuntime(worker_instance, path)
    try:
        with pytest.raises(ValueError, match="toolchain_uv_unavailable"):
            contained.start()
        assert engine.acquired is False
        assert started == []
        assert worker_instance.toolchain is None
    finally:
        contained.close()


@pytest.fixture
def contained_session(runtime_setup, monkeypatch: pytest.MonkeyPatch):
    """Prepare the real worker with a provider that uses its owned attachment."""
    from hephaestus.fleet.runtime import ContainedRuntime

    root, _config, path, _arguments, _engine, _providers = runtime_setup
    # Control the host observation, not the production admission decision.
    monkeypatch.setattr(worker_module, "sys", SimpleNamespace(platform="linux"))
    original_request = CodexAppServer.request
    requests = []
    expected_selection = [
        {"environmentId": "env-1", "cwd": "/workspace", "runtimeWorkspaceRoots": ["/workspace"]}
    ]
    with ExitStack() as attachments:

        def request(provider, method, params, *, timeout=None):
            if method in {"thread/start", "turn/start"}:
                requests.append((method, copy.deepcopy(params)))
                assert params["environments"] == expected_selection
            if method == "thread/start":
                registry = tomllib.loads((provider.codex_home / "environments.toml").read_text())
                assert registry["include_local"] is False and registry["default"] == "none"
                assert len(registry["environments"]) == 1
                environment = registry["environments"][0]
                assert environment["id"] == "env-1"
                args = environment["args"]
                values = dict(zip(args[2::2], args[3::2], strict=True))
                client = attachments.enter_context(
                    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                )
                client.settimeout(_ATTACHMENT_TIMEOUT_S)
                client.connect(values["--socket"])
                client.sendall(
                    json.dumps(
                        {
                            "schema": "hi/fleet/attachment/v1",
                            "leaseId": values["--lease-id"],
                            "bindingDigest": values["--binding-digest"],
                        }
                    ).encode()
                    + b"\n"
                )
                stream = attachments.enter_context(client.makefile("rb"))
                assert json.loads(stream.readline(1024)) == {"status": "attached"}
                client.sendall(b"owned attachment marker\n")
                assert stream.readline(1024) == b"owned attachment marker\n"
            return original_request(provider, method, params, timeout=timeout)

        monkeypatch.setattr(CodexAppServer, "request", request)
        worker_instance = worker.FleetWorker(
            state_dir=root / "worker",
            workspace_root=root / "work",
            codex_home=root / "auth",
            worker_id="worker-a",
            pool_id="pool-a",
            host_id="host-a",
            generation=1,
            capacity=1,
        )
        runtime = ContainedRuntime(worker_instance, path)
        try:
            runtime.start()
            start = command(
                "start",
                payload={
                    "workspace": "1",
                    "agentId": "agent-1",
                    "taskId": "task-1",
                    "executionId": "execution-1",
                    "stage": "implementation",
                    "issueRefs": ["HomericIntelligence/Hephaestus#3308"],
                },
            )
            yield worker_instance, runtime, requests, start, original_request
        finally:
            attachments.close()
            runtime.close()


@pytest.mark.parametrize("runtime_setup", [True], indirect=True, ids=["private-storage"])
def test_contained_runtime_admits_one_fresh_session(contained_session) -> None:
    """Admit work only through the real runtime and its owned attachment."""
    worker, runtime, requests, start, _original_request = contained_session
    result = worker.handle(start)
    assert result["status"] == "completed", (
        f"start error: {result.get('error') or result.get('receipt', {}).get('error')}"
    )
    assert worker.handle(start) == result
    assert [method for method, _ in requests] == ["thread/start"]
    session = worker.inventory()["sessions"][0]
    assert session["activity"] == "idle" and session["providerTurnId"] is None
    assert session["providerThreadId"] == result["receipt"]["providerThreadId"]
    assert worker.journal.commands[start["idempotencyKey"]]["result"] == result
    assert runtime.supervisor is not None
    lease = runtime.supervisor.inventory()[0]
    assert lease["phase"] == "active" and lease["spec"]["sessionId"] == session["sessionId"]
    assert lease["runtime"]["containerId"] == lease["containerId"]
    assert requests[0][1]["config"]["permissions"]["fleet"] == {
        "filesystem": {":minimal": "read", "/workspace": "write"},
        "network": {"enabled": True},
    }
    result = worker.handle(command("input", number=2, payload={"text": "approval"}))
    assert result["status"] == "completed", result
    # This response follows the fixture's approval frame on the same stream.
    worker.provider.request("fixture/last-request", {"method": "turn/start"})
    worker.poll()
    assert worker.inventory()["sessions"][0]["activity"] == "waiting_approval"
    response = command(
        "respond",
        number=3,
        payload={"requestId": "approve-1", "response": {"decision": "decline"}},
    )
    result = worker.handle(response)
    assert result["status"] == "completed", result
    assert worker.handle(response) == result
    worker.provider.request("fixture/last-request", {"method": "turn/start"})
    session = worker.inventory()["sessions"][0]
    assert session["activity"] == "idle" and session["outcome"] == "completed"
    assert [method for method, _ in requests] == ["thread/start", "turn/start"]
    assert worker.inventory()["activeReservations"] == 1
    resumed = worker.handle(command("resume", number=4))
    assert resumed["receipt"]["error"] == "environment_resume_requires_reconciliation"
    assert worker.provider.request("fixture/last-request", {"method": "thread/resume"}) == {}


@pytest.mark.parametrize("runtime_setup", [True], indirect=True, ids=["private-storage"])
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("macos", "native_macos_requires_isolated_linux_worker"),
        ("bare-linux", "linux_execution_requires_verified_boundary"),
        ("supervisor", "containment_supervisor_required"),
        ("assignment", "environment_not_owned"),
        ("owner", "environment_binding_mismatch"),
        ("registry", "environment_configuration_changed"),
        ("engine", "engine_context_changed"),
    ],
)
def test_contained_start_rejects_unverified_assignment(
    contained_session, monkeypatch: pytest.MonkeyPatch, failure, expected
) -> None:
    """Reject an invalid boundary before a thread or reservation is created."""
    worker, runtime, requests, start, _original_request = contained_session
    owner = runtime.supervisor
    lease = owner.inventory()[0]
    if failure == "macos":
        monkeypatch.setattr(worker_module, "sys", SimpleNamespace(platform="darwin"))
    elif failure == "bare-linux":
        worker.environment_registry = None
    elif failure == "supervisor":
        worker.containment_supervisor = None
    elif failure == "assignment":
        start["payload"]["executionId"] = "other-execution"
    elif failure == "owner":
        owner.leases[lease["leaseId"]]["spec"]["generation"] = 2
    elif failure == "registry":
        (worker.codex_home / "environments.toml").write_text("include_local = true\n")
    elif failure == "engine":
        monkeypatch.setattr(owner.engine, "identity", lambda: {"socket": "other"})
    result = worker.handle(start)
    assert result["status"] == "failed" and result["receipt"]["error"] == expected
    assert worker.handle(start) == result
    assert requests == [] and worker.inventory()["sessions"] == []
    assert worker.inventory()["activeReservations"] == 0


@pytest.mark.parametrize("runtime_setup", [False], indirect=True, ids=["two-environments"])
def test_multi_conversation_runtime_isolates_containers_and_disposes_only_the_cancelled_session(
    runtime_setup: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run two logical agents in one shared provider with independent tool containers."""
    from hephaestus.fleet.runtime import ContainedRuntime

    root, config, path, _arguments, _engine, _providers = runtime_setup
    assert config["schema"] == "hi/fleet/contained-runtime/v1"
    assert [entry["environmentId"] for entry in config["environments"]] == [
        "env-1",
        "env-2",
    ]
    monkeypatch.setattr(worker_module, "sys", SimpleNamespace(platform="linux"))
    original_request = CodexAppServer.request
    requests: list[tuple[str, str]] = []
    with ExitStack() as attachments:

        def request(provider, method, params, *, timeout=None):
            if method in {"thread/start", "turn/start"}:
                selection = params["environments"]
                assert len(selection) == 1
                environment_id = selection[0]["environmentId"]
                requests.append((method, environment_id))
                if method == "thread/start":
                    registry = tomllib.loads(
                        (provider.codex_home / "environments.toml").read_text()
                    )
                    assert registry["include_local"] is False
                    assert registry["default"] == "none"
                    assert [item["id"] for item in registry["environments"]] == [
                        "env-1",
                        "env-2",
                    ]
                    environment = next(
                        item for item in registry["environments"] if item["id"] == environment_id
                    )
                    args = environment["args"]
                    values = dict(zip(args[2::2], args[3::2], strict=True))
                    client = attachments.enter_context(
                        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    )
                    client.settimeout(_ATTACHMENT_TIMEOUT_S)
                    client.connect(values["--socket"])
                    client.sendall(
                        json.dumps(
                            {
                                "schema": "hi/fleet/attachment/v1",
                                "leaseId": values["--lease-id"],
                                "bindingDigest": values["--binding-digest"],
                            }
                        ).encode()
                        + b"\n"
                    )
                    stream = attachments.enter_context(client.makefile("rb"))
                    assert json.loads(stream.readline(1024)) == {"status": "attached"}
                    marker = f"owned attachment marker {environment_id}\n".encode()
                    client.sendall(marker)
                    assert stream.readline(1024) == marker
            return original_request(provider, method, params, timeout=timeout)

        monkeypatch.setattr(CodexAppServer, "request", request)
        worker_instance = worker.FleetWorker(
            state_dir=root / "worker",
            workspace_root=root / "work",
            codex_home=root / "auth",
            worker_id="worker-a",
            pool_id="pool-a",
            host_id="host-a",
            generation=1,
            capacity=2,
        )
        runtime = ContainedRuntime(worker_instance, path)
        try:
            runtime.start()
            starts = [
                command(
                    "start",
                    target="session-1",
                    number=1,
                    payload={
                        "workspace": "1",
                        "agentId": "agent-1",
                        "taskId": "task-1",
                        "executionId": "execution-1",
                        "stage": "implementation",
                        "issueRefs": ["HomericIntelligence/Hephaestus#1"],
                    },
                ),
                command(
                    "start",
                    target="session-2",
                    number=2,
                    payload={
                        "workspace": "2",
                        "agentId": "agent-2",
                        "taskId": "task-2",
                        "executionId": "execution-2",
                        "stage": "implementation",
                        "issueRefs": ["HomericIntelligence/Hephaestus#2"],
                    },
                ),
            ]
            for start_command in starts:
                result = worker_instance.handle(start_command)
                assert result["status"] == "completed", result
            assert requests == [("thread/start", "env-1"), ("thread/start", "env-2")]
            sessions = {
                session["sessionId"]: session for session in worker_instance.inventory()["sessions"]
            }
            assert set(sessions) == {"session-1", "session-2"}
            assert (
                sessions["session-1"]["providerThreadId"]
                != sessions["session-2"]["providerThreadId"]
            )
            assert sessions["session-1"]["agentId"] == "agent-1"
            assert sessions["session-2"]["agentId"] == "agent-2"
            assert runtime.supervisor is not None
            leases = {lease["spec"]["sessionId"]: lease for lease in runtime.supervisor.inventory()}
            assert set(leases) == {"session-1", "session-2"}
            assert {session_id: lease["phase"] for session_id, lease in leases.items()} == {
                "session-1": "active",
                "session-2": "active",
            }
            assert leases["session-1"]["containerId"] != leases["session-2"]["containerId"]
            assert (
                leases["session-1"]["spec"]["workspace"] != leases["session-2"]["spec"]["workspace"]
            )
            full = worker_instance.handle(
                command(
                    "start",
                    target="session-3",
                    number=90,
                    payload={
                        "workspace": "3",
                        "agentId": "agent-3",
                        "taskId": "task-3",
                        "executionId": "execution-3",
                        "stage": "implementation",
                        "issueRefs": ["HomericIntelligence/Hephaestus#3"],
                    },
                )
            )
            assert full["status"] == "failed"
            assert full["receipt"]["error"] == "worker_capacity"
            for start_command in (
                command("input", target="session-1", number=3, payload={"text": "tool"}),
                command("input", target="session-2", number=4, payload={"text": "tool"}),
            ):
                result = worker_instance.handle(start_command)
                assert result["status"] == "completed", result
            assert requests == [
                ("thread/start", "env-1"),
                ("thread/start", "env-2"),
                ("turn/start", "env-1"),
                ("turn/start", "env-2"),
            ]
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                sessions = {
                    session["sessionId"]: session
                    for session in worker_instance.inventory()["sessions"]
                }
                if all(
                    sessions[session_id]["activity"] == "tool_running"
                    for session_id in ("session-1", "session-2")
                ):
                    break
                time.sleep(0.01)
            else:
                pytest.fail(f"tool activity did not converge: {sessions}")
            cancelled = worker_instance.handle(command("cancel", target="session-1", number=5))
            assert cancelled["status"] == "accepted"
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                sessions = {
                    session["sessionId"]: session
                    for session in worker_instance.inventory()["sessions"]
                }
                if (
                    sessions["session-1"]["outcome"] == "cancelled"
                    and sessions["session-1"]["released"] is True
                ):
                    break
                time.sleep(0.01)
            else:
                pytest.fail(f"cancellation did not converge: {sessions}")
            assert sessions["session-2"]["activity"] == "tool_running"
            assert sessions["session-2"]["released"] is False
            leases = {lease["spec"]["sessionId"]: lease for lease in runtime.supervisor.inventory()}
            assert leases["session-1"]["phase"] == "disposed"
            assert leases["session-2"]["phase"] == "active"
            assert worker_instance.inventory()["activeReservations"] == 1
            (root / "work" / "3").mkdir()
            unregistered = worker_instance.handle(
                command(
                    "start",
                    target="session-3",
                    number=6,
                    payload={
                        "workspace": "3",
                        "agentId": "agent-3",
                        "taskId": "task-3",
                        "executionId": "execution-3",
                        "stage": "implementation",
                        "issueRefs": ["HomericIntelligence/Hephaestus#3"],
                    },
                )
            )
            assert unregistered["status"] == "failed"
            assert unregistered["receipt"]["error"] == "environment_not_owned"
        finally:
            attachments.close()
            runtime.close()


@pytest.mark.parametrize("runtime_setup", [True], indirect=True, ids=["private-storage"])
@pytest.mark.parametrize("failure", ["no-attachment", "changed-owner"])
def test_contained_start_keeps_known_thread_when_readiness_is_unconfirmed(
    contained_session, monkeypatch: pytest.MonkeyPatch, failure
) -> None:
    """Keep the known thread and reservation without retrying an uncertain start."""
    worker, runtime, requests, start, original_request = contained_session
    owner = runtime.supervisor
    lease_id = owner.inventory()[0]["leaseId"]
    request_with_attachment = CodexAppServer.request

    def request(provider, method, params, *, timeout=None):
        invoke = original_request if failure == "no-attachment" else request_with_attachment
        result = invoke(provider, method, params, timeout=timeout)
        if method == "thread/start" and failure == "changed-owner":
            owner.leases[lease_id]["spec"]["generation"] = 2
        return result

    monkeypatch.setattr(CodexAppServer, "request", request)
    result = worker.handle(start)
    expected = (
        "container_phase_not_ready"
        if failure == "no-attachment"
        else "environment_binding_mismatch"
    )
    assert result["status"] == "failed" and result["receipt"]["error"] == expected
    assert worker.handle(start) == result
    session = worker.inventory()["sessions"][0]
    assert session["providerThreadId"] == "thread-1" and session["activity"] == "unknown"
    assert session["waitingReason"] == expected and session["admissionReserved"] is True
    assert worker.inventory()["activeReservations"] == 1 and session["released"] is False
    assert len(requests) == (0 if failure == "no-attachment" else 1)
    assert worker.handle(command("input", number=2, payload={"text": "tool"}))["status"] == "failed"
    assert worker.provider.request("fixture/last-request", {"method": "turn/start"}) == {}


@pytest.mark.parametrize("runtime_setup", [True], indirect=True, ids=["private-storage"])
@pytest.mark.parametrize("operation", ["input", "steer", "respond"])
@pytest.mark.parametrize("failure", ["registry", "stopped", "kernel", "uncertain", "disposed"])
def test_contained_effect_rechecks_current_boundary(
    contained_session, monkeypatch: pytest.MonkeyPatch, operation, failure
) -> None:
    """A lost boundary rejects new input and replies while keeping the task reserved."""
    worker, runtime, requests, start, _original_request = contained_session
    assert worker.handle(start)["status"] == "completed"
    if operation != "input":
        text = "approval" if operation == "respond" else "tool"
        assert worker.handle(command("input", number=2, payload={"text": text}))["status"] == (
            "completed"
        )
        worker.provider.request("fixture/last-request", {"method": "turn/start"})
        worker.poll()
    owner = runtime.supervisor
    lease = owner.inventory()[0]
    if failure == "registry":
        (worker.codex_home / "environments.toml").write_text("include_local = true\n")
        expected = "environment_configuration_changed"
    elif failure == "stopped":
        owner.engine.children[lease["containerId"]].snapshot["State"]["Running"] = False
        expected = "container_running_state_changed"
    elif failure == "kernel":
        owner.kernel.fail_capture = True
        expected = "container_observation_unavailable"
    else:
        owner.leases[lease["leaseId"]]["phase"] = failure
        expected = "container_phase_not_ready"
    responses = []
    monkeypatch.setattr(worker.provider, "respond", lambda *args: responses.append(args))
    methods_before = [method for method, _ in requests]
    action = (
        command(
            "respond",
            number=3,
            payload={"requestId": "approve-1", "response": {"decision": "decline"}},
        )
        if operation == "respond"
        else command("input", number=3, payload={"text": "tool"})
    )
    result = worker.handle(action)
    assert result["status"] == "failed" and result["receipt"]["error"] == expected
    assert worker.handle(action) == result
    assert [method for method, _ in requests] == methods_before and responses == []
    assert worker.provider.request("fixture/last-request", {"method": "turn/steer"}) == {}
    session = worker.inventory()["sessions"][0]
    assert session["activity"] == "unknown" and session["waitingReason"] == expected
    assert session["providerThreadId"] == "thread-1" and session["admissionReserved"] is True
    assert worker.inventory()["activeReservations"] == 1


def test_cli_serves_two_fixed_attachments_with_one_provider(
    runtime_setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All attachment loops and remote configuration precede shared provider startup."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    observed = []
    original_start = CodexAppServer.start

    def observe_start(provider: CodexAppServer) -> None:
        config = tomllib.loads((root / "auth" / "environments.toml").read_text())
        assert config["include_local"] is False
        assert config["default"] == "none"
        assert len(config["environments"]) == 2
        for environment in config["environments"]:
            args = environment["args"]
            values = dict(zip(args[2::2], args[3::2], strict=True))
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.settimeout(_ATTACHMENT_TIMEOUT_S)
                client.connect(values["--socket"])
                client.sendall(
                    json.dumps(
                        {
                            "schema": "hi/fleet/attachment/v1",
                            "leaseId": values["--lease-id"],
                            "bindingDigest": values["--binding-digest"],
                        }
                    ).encode()
                    + b"\n"
                )
                assert client.recv(1024) == b'{"status":"attached"}\n'
                client.sendall(b"fixture-echo\n")
                assert client.recv(1024) == b"fixture-echo\n"
            observed.append(environment["id"])
        original_start(provider)

    def serve(worker: worker.FleetWorker) -> None:
        assert observed == ["env-1", "env-2"]
        assert worker.journal.sessions == {}
        assert worker.journal.commands == {}
        assert worker.containment_supervisor is not None
        assert len(worker.containment_supervisor.inventory()) == 2
        assert worker.provider.request("fixture/last-request", {"method": "thread/start"}) == {}
        with pytest.raises(ValueError):
            worker.execution_guard({}, False)

    monkeypatch.setattr(CodexAppServer, "start", observe_start)
    monkeypatch.setattr(worker_cli, "serve", serve)
    assert worker_cli.main(arguments) == 0
    assert len(providers) == 1
    assert engine.closed
    assert all(child.process.poll() is not None for child in engine.children.values())
    assert list((root / "supervisor").glob("*.sock")) == []
    with_journal = WorkerJournal(root / "supervisor")
    try:
        leases = [
            record["value"] for record in with_journal.records if record["kind"] == "containment"
        ]
        assert len({item["leaseId"] for item in leases}) == 2
        assert all(item["phase"] != "disposed" for item in leases)
        assert not any(item.get("disposal") for item in leases)
    finally:
        with_journal.close()


def test_registry_program_keeps_its_virtual_environment(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The serialized interpreter must load packages from its configured environment."""
    root, config, path, arguments, _engine, providers = runtime_setup
    environment = root / "attachment-venv"
    # The environment base is the private program, so the resolved program stays private.
    base = private_attachment_program(root)
    built = subprocess.run(
        [str(base), "-m", "venv", "--without-pip", str(environment)],
        check=False,
        capture_output=True,
        text=True,
    )
    if built.returncode != 0:
        # A relocated interpreter that cannot find its standard library (for
        # example a uv-managed standalone build) cannot build a venv. That
        # host cannot run this test; other hosts keep the full behavior.
        pytest.skip(
            "copied interpreter cannot build a venv on this host: "
            f"{built.stderr.strip().splitlines()[-1] if built.stderr.strip() else built.returncode}"
        )
    program = environment / "bin" / "python"
    assert program.is_symlink()
    assert program.resolve() == base
    packages = Path(
        sysconfig.get_path("purelib", vars={"base": str(environment), "platbase": str(environment)})
    )
    (packages / "fleet_attachment_venv_marker.py").write_text('VALUE = "configured-venv"\n')
    config["attachmentProgram"] = str(program)
    path.write_text(json.dumps(config))
    outside = root / "outside"
    outside.mkdir()

    def inspect_registry(_provider: CodexAppServer) -> None:
        registry = tomllib.loads((root / "auth" / "environments.toml").read_text())
        registered_program = registry["environments"][0]["program"]
        result = subprocess.run(
            [
                registered_program,
                "-I",
                "-c",
                "import fleet_attachment_venv_marker as marker; print(marker.VALUE)",
            ],
            cwd=outside,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "configured-venv"
        raise RuntimeError("fixture_registry_program_verified")

    monkeypatch.setattr(CodexAppServer, "start", inspect_registry)
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "fixture_registry_program_verified" in capsys.readouterr().err
    assert providers and all(provider.process is None for provider in providers)


def test_second_creation_failure_releases_local_owners_without_disposal(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A partial startup retains both creation facts without launching a provider."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    engine.fail_create = True
    monkeypatch.setattr(worker_cli, "serve", lambda _: pytest.fail("control served"))
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "fixture_second_create_failure" in capsys.readouterr().err
    assert engine.closed
    assert len(engine.children) == 1
    assert providers and all(value.process is None for value in providers)
    assert list((root / "supervisor").glob("*.sock")) == []
    for name in ("supervisor", "worker"):
        journal = WorkerJournal(root / name)
        try:
            if name == "supervisor":
                phases = [
                    record["value"]["phase"]
                    for record in journal.records
                    if record["kind"] == "containment"
                ]
                assert "created" in phases and "uncertain" in phases
                assert "disposed" not in phases
        finally:
            journal.close()


@pytest.mark.parametrize(
    "invalid",
    [
        "worker",
        "generation",
        "session",
        "execution",
        "workspace",
        "environment",
        "authority",
        "program-directory",
        "program-not-executable",
        "workspace-comma",
    ],
)
def test_invalid_inventory_fails_before_engine_acquisition(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], invalid: str
) -> None:
    """Reject the whole inventory before the first local engine effect."""
    root, config, path, arguments, engine, providers = runtime_setup
    first, second = config["environments"]
    if invalid == "worker":
        second["spec"]["workerId"] = "other-worker"
    elif invalid == "generation":
        second["spec"]["generation"] = 2
    elif invalid in {"session", "execution", "workspace"}:
        key = invalid if invalid == "workspace" else invalid + "Id"
        second["spec"][key] = first["spec"][key]
    elif invalid == "environment":
        second["environmentId"] = first["environmentId"]
    elif invalid == "authority":
        del config["authorityRoots"]["gateway"]
    elif invalid == "program-directory":
        config["attachmentProgram"] = str(root / "control")
    elif invalid == "program-not-executable":
        config["attachmentProgram"] = str(path)
    else:
        workspace = root / "work" / "comma,name"
        workspace.mkdir()
        second["spec"]["workspace"] = str(workspace)
    path.write_text(json.dumps(config))
    monkeypatch.setattr(worker_cli, "serve", lambda _: pytest.fail("control served"))
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "ValueError: " in capsys.readouterr().err
    assert engine.acquired is False
    assert engine.children == {}
    assert providers and all(value.process is None for value in providers)


@pytest.mark.parametrize("overlap", ["invocation", "target"])
def test_attachment_program_cannot_overlap_a_workspace(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], overlap: str
) -> None:
    """Keep the invocation path and its resolved executable outside workspaces."""
    root, config, path, arguments, engine, providers = runtime_setup
    private = private_attachment_program(root)
    workspace_program = root / "work" / "1" / "python"
    if overlap == "invocation":
        workspace_program.symlink_to(private)
        program = workspace_program
    else:
        shutil.copyfile(private, workspace_program)
        workspace_program.chmod(0o700)
        program = root / "python"
        program.symlink_to(workspace_program)
    config["attachmentProgram"] = str(program)
    path.write_text(json.dumps(config))
    monkeypatch.setattr(worker_cli, "serve", lambda _: pytest.fail("control served"))
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "runtime_authority_overlap" in capsys.readouterr().err
    assert engine.acquired is False
    assert providers and all(provider.process is None for provider in providers)


def test_retained_registry_without_leases_cannot_create_containers(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A known incompatible configuration must stop before container creation."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    retained = root / "auth" / "environments.toml"
    retained.write_text('include_local = false\ndefault = "none"\n')
    retained.chmod(0o600)
    before = retained.read_bytes()
    monkeypatch.setattr(worker_cli, "serve", lambda _: pytest.fail("control served"))
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "Error: " in capsys.readouterr().err
    assert engine.children == {}
    assert retained.read_bytes() == before
    assert providers and all(value.process is None for value in providers)


def test_restart_reuses_created_leases_and_exact_registry(
    runtime_setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unused fixed inventory can restart without new container identities."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    observed = []

    def inspect(worker: worker.FleetWorker) -> None:
        assert worker.containment_supervisor is not None
        observed.append(worker.containment_supervisor.inventory())

    monkeypatch.setattr(worker_cli, "serve", inspect)
    assert worker_cli.main(arguments) == 0
    registry = (root / "auth" / "environments.toml").read_bytes()
    assert worker_cli.main(arguments) == 0
    assert len(providers) == 2
    assert len(engine.children) == 2
    assert observed[0] == observed[1]
    assert {item["phase"] for item in observed[1]} == {"created"}
    assert (root / "auth" / "environments.toml").read_bytes() == registry


def test_restart_migrates_legacy_engine_identity_before_reuse(
    runtime_setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retained pre-profile lease inherits the original keep-id cgroup boundary."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    monkeypatch.setattr(worker_cli, "serve", lambda _: None)
    assert worker_cli.main(arguments) == 0
    receipts = root / "supervisor" / "receipts.jsonl"
    records = [json.loads(line) for line in receipts.read_text().splitlines()]
    for record in records:
        if record["kind"] == "containment":
            record["value"]["engine"].pop("executionProfile", None)
    receipts.write_text("".join(json.dumps(record) + "\n" for record in records))
    assert worker_cli.main(arguments) == 0
    assert len(providers) == 2 and len(engine.children) == 2


def test_endpoint_listen_failure_removes_only_its_owned_socket(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A constructor failure after bind must not leave an orphan attachment path."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    original = socket.socket.listen
    calls = 0

    def fail_second(channel: socket.socket, backlog: int = 0) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("fixture_listen_failure")
        original(channel, backlog)

    monkeypatch.setattr(socket.socket, "listen", fail_second)
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "fixture_listen_failure" in capsys.readouterr().err
    assert engine.closed
    assert providers and all(value.process is None for value in providers)
    assert list((root / "supervisor").glob("*.sock")) == []


def test_uncertain_engine_cleanup_keeps_supervisor_writer_for_retry(
    runtime_setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Release the supervisor writer only after local attachment cleanup succeeds."""
    from hephaestus.fleet.runtime import ContainedRuntime

    root, _config, path, _arguments, engine, _providers = runtime_setup
    worker = worker_module.FleetWorker(
        state_dir=root / "worker",
        workspace_root=root / "work",
        codex_home=root / "auth",
        worker_id="worker-a",
        pool_id="pool-a",
        host_id="host-a",
        generation=1,
        capacity=2,
    )
    runtime = ContainedRuntime(worker, path)
    original = engine.close

    def fail_close() -> None:
        raise OSError("fixture_attachment_cleanup_uncertain")

    try:
        runtime.start()
        monkeypatch.setattr(engine, "close", fail_close)
        with pytest.raises(BaseExceptionGroup):
            runtime.close()
        try:
            probe = WorkerJournal(root / "supervisor")
        except RuntimeError:
            locked = True
        else:
            probe.close()
            locked = False
        assert locked, "Unconfirmed attachment cleanup released the supervisor writer."
    finally:
        monkeypatch.setattr(engine, "close", original)
        runtime.close()
    assert engine.closed
    probe = WorkerJournal(root / "supervisor")
    probe.close()


@pytest.mark.parametrize("prior", ["generation", "uncertain", "pid"])
def test_worker_preflight_precedes_engine_acquisition(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], prior: str
) -> None:
    """Retained worker ownership blocks resource preparation without receipt changes."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    journal = WorkerJournal(root / "worker")
    if prior == "generation":
        journal.append("generation", {"generation": 2})
    else:
        journal.append(
            "runtime",
            {"pid": os.getpid() if prior == "pid" else None, "uncertain": prior == "uncertain"},
        )
    journal.close()
    receipts = root / "worker" / "receipts.jsonl"
    before = receipts.read_bytes()
    monkeypatch.setattr(worker_cli, "serve", lambda _: pytest.fail("control served"))
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "RuntimeError: " in capsys.readouterr().err
    assert not engine.acquired
    assert all(value.process is None for value in providers)
    assert receipts.read_bytes() == before


@pytest.mark.parametrize("failure_point", ["provider", "pid", "control"])
def test_partial_runtime_failure_closes_all_local_resources(
    runtime_setup,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure_point: str,
) -> None:
    """Keep prepared leases after a failed shared provider or control startup."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    original_start = CodexAppServer.start
    original_append = WorkerJournal.append
    processes: list[subprocess.Popen[bytes]] = []

    def start(provider: CodexAppServer) -> None:
        original_start(provider)
        assert provider.process is not None
        processes.append(provider.process)
        if failure_point == "provider":
            raise RuntimeError("fixture_provider_failure")

    def append(journal: WorkerJournal, kind: str, value: dict[str, Any]) -> None:
        if failure_point == "pid" and kind == "runtime" and value.get("pid") is not None:
            raise RuntimeError("fixture_pid_failure")
        original_append(journal, kind, value)

    def serve(_worker: worker.FleetWorker) -> None:
        assert failure_point == "control"
        raise RuntimeError("fixture_control_failure")

    monkeypatch.setattr(CodexAppServer, "start", start)
    monkeypatch.setattr(WorkerJournal, "append", append)
    monkeypatch.setattr(worker_cli, "serve", serve)
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert f"fixture_{failure_point}_failure" in capsys.readouterr().err
    assert engine.closed
    assert len(engine.children) == 2
    assert len(processes) == 1
    assert all(process.poll() is not None for process in processes)
    assert all(value.process is None for value in providers)
    assert list((root / "supervisor").glob("*.sock")) == []
    for name in ("worker", "supervisor"):
        journal = WorkerJournal(root / name)
        try:
            assert journal.sessions == {}
            assert journal.runtime_uncertain is False
            assert all(
                record["value"]["phase"] == "created"
                for record in journal.records
                if record["kind"] == "containment" and record["value"]["phase"] != "creating"
            )
        finally:
            journal.close()


def test_failed_worker_construction_releases_its_journal(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Keep no writer lock when the unstarted provider object cannot be created."""
    root, _config, _path, arguments, engine, _providers = runtime_setup

    def fail_provider(*_args: Any) -> None:
        raise RuntimeError("fixture_provider_construction_failure")

    monkeypatch.setattr(worker, "CodexAppServer", fail_provider)
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "fixture_provider_construction_failure" in capsys.readouterr().err
    assert not engine.acquired
    journal = WorkerJournal(root / "worker")
    journal.close()


def test_failed_attachment_loop_blocks_provider_start(
    runtime_setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bound socket with no serving loop cannot qualify startup readiness."""
    from hephaestus.fleet.attachment import AttachmentEndpoint

    root, _config, _path, arguments, engine, providers = runtime_setup

    def fail_server(_endpoint: AttachmentEndpoint) -> None:
        raise RuntimeError("fixture_server_entry_failure")

    monkeypatch.setattr(AttachmentEndpoint, "serve_once", fail_server)
    monkeypatch.setattr(worker_cli, "serve", lambda _: pytest.fail("control served"))
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert providers and all(value.process is None for value in providers)
    assert engine.closed
    assert list((root / "supervisor").glob("*.sock")) == []
    journal = WorkerJournal(root / "supervisor")
    journal.close()


def test_shutdown_deadline_keeps_writer_while_a_serving_thread_remains(
    runtime_setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Bound the join and keep journal ownership until the last thread stops."""
    from hephaestus.fleet.attachment import AttachmentEndpoint

    root, _config, _path, arguments, engine, _providers = runtime_setup
    release = threading.Event()
    threads = []
    owners = []

    def delay_server(endpoint: AttachmentEndpoint) -> None:
        threads.append(threading.current_thread())
        endpoint.ready.set()
        release.wait(5)

    def serve(worker: worker.FleetWorker) -> None:
        assert worker.containment_supervisor is not None
        owners.append(worker.containment_supervisor)

    monkeypatch.setattr(AttachmentEndpoint, "serve_once", delay_server)
    monkeypatch.setattr(runtime, "_JOIN_TIMEOUT", 0.02)
    monkeypatch.setattr(worker_cli, "serve", serve)
    started = time.monotonic()
    try:
        assert worker_cli.main(arguments) == int(ExitCode.ERROR)
        assert time.monotonic() - started < 2
        assert not engine.closed
        with pytest.raises(RuntimeError, match="another journal writer"):
            WorkerJournal(root / "supervisor")
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=1)
            assert not thread.is_alive()
        engine.close()
        for owner in owners:
            owner.close()


def test_runtime_retains_uncertain_provider_cleanup_after_failed_start(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Closing the local owner cannot erase a failed provider cleanup observation."""
    root, _config, _path, arguments, engine, _providers = runtime_setup
    original_start = CodexAppServer.start
    original_close = CodexAppServer.close

    def start(provider: CodexAppServer) -> None:
        original_start(provider)
        raise RuntimeError("fixture_initialization_failure")

    def close(provider: CodexAppServer) -> bool:
        assert original_close(provider) is True
        return False

    monkeypatch.setattr(CodexAppServer, "start", start)
    monkeypatch.setattr(CodexAppServer, "close", close)
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "fixture_initialization_failure" in capsys.readouterr().err
    assert engine.closed
    journal = WorkerJournal(root / "worker")
    try:
        assert journal.runtime_uncertain
        assert journal.runtime_pid is None
    finally:
        journal.close()


def test_auth_owner_conflict_preserves_prepared_leases(
    runtime_setup, capsys: pytest.CaptureFixture[str]
) -> None:
    """Authentication ownership failure must not erase container preparation."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    with (root / "auth" / "fleet-owner.lock").open("a+b") as owner:
        fcntl.flock(owner.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert worker_cli.main(arguments) == int(ExitCode.ERROR)
        assert "another authentication owner" in capsys.readouterr().err
    assert engine.closed
    assert len(engine.children) == 2
    assert all(value.process is None for value in providers)
    assert list((root / "supervisor").glob("*.sock")) == []
    journal = WorkerJournal(root / "supervisor")
    try:
        retained = {
            record["value"]["leaseId"]: record["value"]
            for record in journal.records
            if record["kind"] == "containment"
        }
        assert len(retained) == 2
        assert {item["phase"] for item in retained.values()} == {"created"}
    finally:
        journal.close()


def test_changed_retained_registry_stops_before_provider_restart(
    runtime_setup, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Retain configuration and container identities after a registry mismatch."""
    root, _config, _path, arguments, engine, providers = runtime_setup
    monkeypatch.setattr(worker_cli, "serve", lambda _: None)
    assert worker_cli.main(arguments) == 0
    registry = root / "auth" / "environments.toml"
    registry.write_bytes(b"# changed\n" + registry.read_bytes())
    changed = registry.read_bytes()
    identities = set(engine.children)
    assert worker_cli.main(arguments) == int(ExitCode.ERROR)
    assert "environment_configuration_changed" in capsys.readouterr().err
    assert len(providers) == 2
    assert all(value.process is None for value in providers)
    assert set(engine.children) == identities
    assert registry.read_bytes() == changed
    assert list((root / "supervisor").glob("*.sock")) == []
