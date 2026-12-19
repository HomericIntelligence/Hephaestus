"""Behavior tests for the version-3 worker request and relay wire."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hephaestus.agents import agent_isolation_relay as relay_module, runtime as agent_runtime
from hephaestus.agents.agent_isolation import (
    ISOLATION_RELAY_GUEST_LISTENER,
    ISOLATION_RELAY_GUEST_SOCKET,
    RELAY_TOKEN_DELIVERY,
    adapter_accepts_request_schema,
)
from hephaestus.agents.agent_isolation_relay import (
    IsolationRelayServer,
    RelayServerBinding,
    RelayServerError,
)
from hephaestus.agents.codex_adapter_admission import (
    CodexAdapterAdmission,
    CodexAdapterDeploymentLockV3,
    _default_importer,
    _VerifiedInstalledTree,
)
from hephaestus.agents.codex_isolation import (
    CODEX_VERSION_OUTPUT_PATTERN,
    CodexExecutionPolicyV1,
    CodexIsolationError,
    IsolationRequestV3,
    StagedLinuxExecutable,
    canonical_sha256,
    codex_version_probe,
)
from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.automation.pipeline import worker_codex
from tests.unit.agents.test_runtime_v3 import (
    _CREDENTIAL,
    _git_receipt,
    _V3Adapter,
)


@pytest.fixture
def relay_root() -> Iterator[Path]:
    """Return one short node-local runtime root for socket paths."""
    root = Path(tempfile.mkdtemp(prefix="hh-relay-", dir="/tmp")).resolve()
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


_V3_CONFIG_OVERRIDE_KEYS = (
    "model_provider",
    "model_providers.hephaestus-relay.name",
    "model_providers.hephaestus-relay.base_url",
    "model_providers.hephaestus-relay.wire_api",
    "model_providers.hephaestus-relay.http_headers.Authorization",
)


class _Factory:
    """Callable adapter factory with the protocol API marker."""

    codex_isolation_api_version = 1

    def __init__(self, adapter: object) -> None:
        self._adapter = adapter

    def __call__(self) -> object:
        return self._adapter


@dataclass
class _Wire:
    """Bundle one built V3 worker request with its source objects."""

    request: IsolationRequestV3
    executable: StagedLinuxExecutable
    worktree: Path
    store: Path
    lock: CodexAdapterDeploymentLockV3
    admission: CodexAdapterAdmission
    receipt: Any
    forwarder: Path
    job: Any
    execution_request: ExecutionRequest


def _build_lock(
    tmp_path: Path,
    *,
    forwarder: Path,
    executable_digest: str,
    executable_size: int,
) -> CodexAdapterDeploymentLockV3:
    """Return one V3 deployment lock bound to the test artifacts."""
    return CodexAdapterDeploymentLockV3(
        schema_version=3,
        adapter_distribution="hephaestus-agent-isolation-adapter",
        adapter_version="1.0.0",
        deployment_lock_version=3,
        wheel_path=str(tmp_path / "adapter.whl"),
        wheel_sha256="c" * 64,
        wheel_tags=("py3", "none", "any"),
        installed_tree_root=str((tmp_path / "installed-tree").resolve()),
        installed_tree_manifest=(),
        installed_tree_sha256="d" * 64,
        entry_point_group="hephaestus.agent_isolation_adapters",
        entry_point_name="podman-linux",
        entry_point_module="agent_isolation_adapter.lifecycle",
        entry_point_factory="factory",
        adapter_api_version=1,
        request_schema_version=3,
        prepared_schema_version=1,
        result_schema_version=1,
        guest_image_ref="ghcr.io/homericintelligence/achaean-lifeboat",
        guest_image_sha256="f" * 64,
        guest_image_platform="linux/x86_64",
        relay_endpoint="https://api.openai.com",
        relay_max_body_bytes=1048576,
        forwarder_path=str(forwarder),
        forwarder_sha256=hashlib.sha256(forwarder.read_bytes()).hexdigest(),
        forwarder_executable_size=forwarder.stat().st_size,
        codex_target="x86_64-unknown-linux-musl",
        codex_version_output="codex-cli 0.172.0",
        codex_executable_size=executable_size,
        extracted_elf_path=str(tmp_path / "staged-codex"),
        extracted_elf_sha256=executable_digest,
    )


def _build_wire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
) -> _Wire:
    """Build one V3 lock, admission, job, and request through worker_codex."""
    worktree = (tmp_path / "worktree").resolve()
    worktree.mkdir(mode=0o700)
    forwarder = (tmp_path / "relay-forwarder").resolve()
    forwarder.write_bytes(b"\x7fELF\x02\x01" + b"\0" * 56)
    forwarder.chmod(0o700)
    staged_path = (tmp_path / "staged-codex").resolve()
    staged_bytes = b"\x7fELF\x02\x01" + b"\0" * 56
    staged_path.write_bytes(staged_bytes)
    staged_path.chmod(0o500)
    status = staged_path.stat()
    digest = hashlib.sha256(staged_bytes).hexdigest()
    executable = StagedLinuxExecutable(
        path=staged_path,
        descriptor=-1,
        digest=digest,
        file_identity=(
            status.st_dev,
            status.st_ino,
            status.st_mode,
            status.st_uid,
            status.st_size,
            status.st_mtime_ns,
        ),
    )
    store = (tmp_path / "codex-sessions").resolve()
    store.mkdir(mode=0o700)
    store.chmod(0o700)
    receipt = _git_receipt(worktree, tmp_path)
    lock = _build_lock(
        tmp_path,
        forwarder=forwarder,
        executable_digest=digest,
        executable_size=len(staged_bytes),
    )
    execution_request = ExecutionRequest(
        AgentRole.IMPLEMENTER,
        AgentOperation.IMPLEMENT,
        SessionLifecycle.START_NEW,
    )
    job = SimpleNamespace(
        repo="HomericIntelligence/Hephaestus",
        issue=3923,
        model="gpt-6.2-sol",
        timeout_s=120,
        sandbox="workspace-write",
        allowed_tools=None,
        execution_request=execution_request,
        resume_binding=None,
        resume_session_id=None,
    )
    factory = SimpleNamespace(codex_isolation_api_version=1)
    admission = CodexAdapterAdmission(
        lock=lock,
        deployment_lock_sha256="a" * 64,
        factory=factory,
    )
    monkeypatch.setattr(worker_codex, "_relay_runtime_root", lambda: str(relay_root))
    request = worker_codex._codex_implementation_request(
        job=cast(Any, job),
        worktree=worktree,
        prompt="Bound issue prompt",
        private_profile=store,
        admission=admission,
        git_receipt=receipt,
        executable=executable,
        deadline_s=time.monotonic() + 120,
    )
    assert type(request) is IsolationRequestV3
    return _Wire(
        request=request,
        executable=executable,
        worktree=worktree,
        store=store,
        lock=lock,
        admission=admission,
        receipt=receipt,
        forwarder=forwarder,
        job=job,
        execution_request=execution_request,
    )


def _snapshot_request_fields(request: IsolationRequestV3) -> dict[str, object]:
    """Return the request's scalar fields for containment assertions."""
    return {field.name: getattr(request, field.name) for field in dataclasses.fields(request)}


def _profile_spies(
    monkeypatch: pytest.MonkeyPatch,
    request: IsolationRequestV3,
) -> dict[str, list[Any]]:
    """Install small profile spies around one request."""
    calls: dict[str, list[Any]] = {"preserved": [], "exported": []}

    def populate(current: object) -> Path:
        assert current is request
        profile = Path(request.private_profile_path)
        profile.mkdir(parents=True, mode=0o700)
        profile.chmod(0o700)
        return profile

    monkeypatch.setattr(agent_runtime, "_populate_codex_implementation_profile", populate)
    monkeypatch.setattr(agent_runtime, "_validate_codex_profile_inventory", lambda *_a: None)
    monkeypatch.setattr(agent_runtime, "_codex_protected_profile_snapshot", lambda *_a: ())
    monkeypatch.setattr(agent_runtime, "_capture_codex_preserved_state", lambda *_a: {})
    monkeypatch.setattr(
        agent_runtime,
        "_validate_codex_preserved_state",
        lambda current, **kwargs: calls["preserved"].append((current, kwargs)),
    )
    monkeypatch.setattr(
        agent_runtime,
        "_export_codex_rollout",
        lambda current, session_id, worktree: calls["exported"].append(
            (current, session_id, worktree)
        ),
    )
    return calls


_FAKE_RELAY = """\
import json
import os
import pathlib
import signal
import sys
import time

capture = pathlib.Path(sys.argv[1])
config = json.loads(sys.stdin.read())
socket_path = pathlib.Path(config["socket_path"])
socket_path.write_text("bound", encoding="utf-8")
capture.write_text(
    json.dumps(
        {
            "config": config,
            "env": dict(os.environ),
            "argv": sys.argv,
            "pid": os.getpid(),
            "sid": os.getsid(0),
        }
    ),
    encoding="utf-8",
)
sys.stdout.write("ready\\n")
sys.stdout.flush()
stopped = False


def stop(_signum, _frame):
    global stopped
    stopped = True


signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
while not stopped:
    time.sleep(0.01)
"""

_BAD_READY_RELAY = """\
import sys
import time

sys.stdout.write("relay_server: relay_config_invalid\\n")
sys.stdout.flush()
time.sleep(30)
"""

_EXIT_RELAY = """\
import sys

sys.stderr.write("relay_server: relay_config_invalid\\n")
raise SystemExit(2)
"""


def test_worker_relay_helper_binds_the_lock_endpoint_and_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
) -> None:
    """The worker relay helper passes the lock endpoint, body cap, and tree root."""
    wire = _build_wire(tmp_path, monkeypatch, relay_root)
    relay = worker_codex._codex_implementation_relay(wire.request, wire.lock)

    assert isinstance(relay, IsolationRelayServer)
    assert relay._binding == RelayServerBinding(
        socket_path=wire.request.relay_socket_host_binding[0],
        nonce=wire.request.relay_socket_host_binding[1],
        endpoint=wire.lock.relay_endpoint,
        max_body_bytes=wire.lock.relay_max_body_bytes,
    )
    assert relay._environment == {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PYTHONPATH": wire.lock.installed_tree_root,
    }
    assert worker_codex._codex_implementation_relay(cast(Any, object()), wire.lock) is None


def test_v2_lock_skips_the_schema_3_declaration_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a V3 lock requires an adapter that declares request schema 3."""
    adapter = SimpleNamespace(
        prepare=lambda request: None,
        invoke=lambda prepared, auth_path: None,
        destroy=lambda prepared: None,
    )
    lock = SimpleNamespace(adapter_api_version=1, request_schema_version=2)
    admission = CodexAdapterAdmission(
        lock=cast(Any, lock),
        deployment_lock_sha256="a" * 64,
        factory=_Factory(adapter),
    )

    assert worker_codex._initialize_codex_adapter(admission) is adapter


def test_worker_v3_request_binds_every_field_and_provider_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
) -> None:
    """A V3 lock builds the frozen V3 request with relay and harness fields."""
    wire = _build_wire(tmp_path, monkeypatch, relay_root)
    request = wire.request
    lock = wire.lock

    assert request.schema_version == 3
    assert request.run_nonce
    assert request.entry_point_name == lock.entry_point_name
    assert request.adapter_api_version == lock.adapter_api_version
    assert request.package_version == lock.adapter_version
    assert request.deployment_lock_digest == wire.admission.deployment_lock_sha256
    assert request.wheel_digest == lock.wheel_sha256
    assert request.installed_tree_digest == lock.installed_tree_sha256
    assert request.guest_image_ref == lock.guest_image_ref
    assert request.guest_image_digest == lock.guest_image_sha256
    assert request.repository == wire.job.repo
    assert request.issue == wire.job.issue
    assert request.role == "implementer"
    assert request.worktree_path == request.worktree_identity == wire.receipt.canonical_worktree
    assert request.private_profile_path == str(wire.store / ".runs" / request.run_nonce / "profile")
    assert request.command[0] == str(wire.executable.path)
    assert request.command[1:2] == ("exec",)
    assert request.command[-2:] == ("--json", "-")
    override_keys = []
    override_pairs = []
    index = request.command.index("-c")
    while index < len(request.command):
        if request.command[index] == "-c":
            pair = request.command[index + 1]
            key, value = pair.split("=", 1)
            override_pairs.append((key, value))
            if key.startswith("model_provider"):
                override_keys.append(key)
            index += 2
        else:
            index += 1
    assert tuple(override_keys) == _V3_CONFIG_OVERRIDE_KEYS
    assert (
        "model_providers.hephaestus-relay.base_url",
        f'"http://{ISOLATION_RELAY_GUEST_LISTENER}/v1"',
    ) in override_pairs
    assert (
        "model_providers.hephaestus-relay.http_headers.Authorization",
        '"Bearer relay-forwarder"',
    ) in override_pairs
    operation_index = request.command.index('hephaestus_automation.operation="implement"')
    allowed_index = request.command.index(
        "hephaestus_automation.allowed_tools="
        + json.dumps(["Bash", "Edit", "Glob", "Grep", "Read", "Write"], separators=(",", ":"))
    )
    first_override_index = next(
        index for index, value in enumerate(request.command) if value.startswith("model_provider")
    )
    assert operation_index < allowed_index < first_override_index < len(request.command) - 2
    assert request.harness_id == "codex"
    assert request.harness_version == lock.codex_version_output
    assert request.harness_asset == f"codex-{lock.codex_target}"
    assert request.harness_version_probe == codex_version_probe(str(wire.executable.path))
    assert request.harness_version_output_pattern == CODEX_VERSION_OUTPUT_PATTERN
    assert request.harness_config_overrides == tuple(
        (key, value)
        for key, value in (pair.split("=", 1) for pair in request.command if "=" in pair)
        if key.startswith("model_provider")
    )
    assert request.executable_platform == "linux"
    assert request.executable_target == lock.codex_target
    assert request.executable_path == str(wire.executable.path)
    assert request.executable_digest == wire.executable.digest
    assert request.executable_file_identity == wire.executable.file_identity
    assert request.model == wire.job.model
    assert request.session_identity_digest == canonical_sha256(
        (
            request.repository,
            request.issue,
            request.role,
            request.worktree_identity,
            request.model,
            request.session,
        )
    )
    assert request.relay_socket_guest_path == ISOLATION_RELAY_GUEST_SOCKET
    socket_path, relay_nonce = request.relay_socket_host_binding
    assert socket_path == str(relay_root / f"hephaestus-relay-{relay_nonce[:24]}" / "relay.sock")
    assert relay_nonce != request.run_nonce
    assert len(relay_nonce) == 64
    forwarder_status = wire.forwarder.stat()
    assert request.forwarder_executable_path == str(wire.forwarder)
    assert request.forwarder_executable_digest == lock.forwarder_sha256
    assert request.forwarder_file_identity == (
        forwarder_status.st_dev,
        forwarder_status.st_ino,
        forwarder_status.st_mode,
        forwarder_status.st_uid,
        forwarder_status.st_size,
        forwarder_status.st_mtime_ns,
    )
    assert request.guest_listener_address == ISOLATION_RELAY_GUEST_LISTENER
    assert request.token_delivery == RELAY_TOKEN_DELIVERY
    assert request.lo_bringup is True
    policy = cast(CodexExecutionPolicyV1, request.policy)
    assert policy.provider_relay == "host-relay"
    assert str(wire.forwarder) not in policy.read_only_mounts
    auth_path = agent_runtime._codex_authentication_path(
        Path(request.private_profile_path),
        request.run_nonce,
    )
    assert str(auth_path) not in policy.read_only_mounts
    assert str(auth_path) not in policy.read_write_mounts
    assert request.git_receipt is wire.receipt
    assert request.command_digest == canonical_sha256(request.command)
    assert request.environment_digest == canonical_sha256(request.environment)
    assert request.prompt_digest == canonical_sha256(request.prompt)
    assert request.policy_digest == canonical_sha256(request.policy)
    assert request.git_receipt_digest == canonical_sha256(request.git_receipt)


def test_v3_worker_wire_spawns_relay_with_stdin_credential_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
) -> None:
    """The V3 session spawns the relay, keeps the credential off guest inputs, and tears down."""
    wire = _build_wire(tmp_path, monkeypatch, relay_root)
    request = wire.request
    calls = _profile_spies(monkeypatch, request)
    adapter = _V3Adapter(request)
    capture_path = tmp_path / "relay-capture.json"
    relay_script = tmp_path / "fake-relay.py"
    relay_script.write_text(_FAKE_RELAY, encoding="utf-8")
    socket_path, relay_nonce = request.relay_socket_host_binding
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=socket_path,
            nonce=relay_nonce,
            endpoint=wire.lock.relay_endpoint,
            max_body_bytes=wire.lock.relay_max_body_bytes,
        ),
        command=(sys.executable, str(relay_script), str(capture_path)),
        installed_tree_root=wire.lock.installed_tree_root,
        start_timeout=5.0,
        stop_timeout=2.0,
    )
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text(
        json.dumps({"tokens": {"access_token": _CREDENTIAL}}),
        encoding="utf-8",
    )
    auth_source.chmod(0o600)

    with open(wire.executable.path, "rb") as executable_stream:
        result = agent_runtime._run_admitted_codex_implementation_session(
            adapter=cast(Any, adapter),
            request=request,
            execution_request=wire.execution_request,
            executable_descriptor=executable_stream.fileno(),
            auth_source=auth_source,
            relay=relay,
        )

    assert result.session_id == "provider-v3"
    assert adapter.auth_paths == [""]
    assert calls["preserved"]
    assert calls["exported"] == [(Path(request.private_profile_path), "provider-v3", wire.worktree)]
    assert not Path(socket_path).exists()
    assert not Path(socket_path).parent.exists()
    captured = json.loads(capture_path.read_text(encoding="utf-8"))
    assert captured["config"] == {
        "socket_path": socket_path,
        "endpoint": wire.lock.relay_endpoint,
        "allowed_endpoints": [wire.lock.relay_endpoint],
        "max_body_bytes": wire.lock.relay_max_body_bytes,
        "nonce": relay_nonce,
        "credential": _CREDENTIAL,
    }
    assert set(captured["env"]) == {"LANG", "LC_ALL", "PYTHONPATH"}
    assert captured["env"]["PYTHONPATH"] == wire.lock.installed_tree_root
    assert captured["sid"] == captured["pid"]
    assert capture_path.read_text(encoding="utf-8").count(_CREDENTIAL) == 1
    assert _CREDENTIAL not in " ".join(captured["argv"])
    assert _CREDENTIAL not in json.dumps(captured["env"])
    assert _CREDENTIAL not in " ".join(request.command)
    assert _CREDENTIAL not in json.dumps(request.environment)
    assert _CREDENTIAL not in request.prompt
    assert _CREDENTIAL not in request.session
    assert _CREDENTIAL not in request.model
    assert _CREDENTIAL not in json.dumps(_snapshot_request_fields(request), default=repr)
    assert _CREDENTIAL not in result.stdout
    with pytest.raises(ProcessLookupError):
        os.kill(captured["pid"], 0)


def test_ready_gate_failure_is_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
) -> None:
    """A relay that never prints ready maps to initialization failure and cleans up."""
    wire = _build_wire(tmp_path, monkeypatch, relay_root)
    request = wire.request
    _profile_spies(monkeypatch, request)
    adapter = _V3Adapter(request)
    relay_script = tmp_path / "bad-relay.py"
    relay_script.write_text(_BAD_READY_RELAY, encoding="utf-8")
    socket_path, relay_nonce = request.relay_socket_host_binding
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=socket_path,
            nonce=relay_nonce,
            endpoint=wire.lock.relay_endpoint,
            max_body_bytes=wire.lock.relay_max_body_bytes,
        ),
        command=(sys.executable, str(relay_script)),
        start_timeout=0.2,
        stop_timeout=1.0,
    )
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text(
        json.dumps({"tokens": {"access_token": _CREDENTIAL}}),
        encoding="utf-8",
    )
    auth_source.chmod(0o600)

    with open(wire.executable.path, "rb") as executable_stream:
        with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
            agent_runtime._run_admitted_codex_implementation_session(
                adapter=cast(Any, adapter),
                request=request,
                execution_request=wire.execution_request,
                executable_descriptor=executable_stream.fileno(),
                auth_source=auth_source,
                relay=relay,
            )

    assert not Path(socket_path).exists()
    assert not Path(socket_path).parent.exists()
    assert adapter.auth_paths == []


def test_relay_exit_before_ready_is_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
) -> None:
    """A relay that exits non-zero before ready maps to initialization failure."""
    wire = _build_wire(tmp_path, monkeypatch, relay_root)
    request = wire.request
    _profile_spies(monkeypatch, request)
    adapter = _V3Adapter(request)
    relay_script = tmp_path / "exit-relay.py"
    relay_script.write_text(_EXIT_RELAY, encoding="utf-8")
    socket_path, relay_nonce = request.relay_socket_host_binding
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=socket_path,
            nonce=relay_nonce,
            endpoint=wire.lock.relay_endpoint,
            max_body_bytes=wire.lock.relay_max_body_bytes,
        ),
        command=(sys.executable, str(relay_script)),
        start_timeout=2.0,
        stop_timeout=1.0,
    )
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text(
        json.dumps({"tokens": {"access_token": _CREDENTIAL}}),
        encoding="utf-8",
    )
    auth_source.chmod(0o600)

    with open(wire.executable.path, "rb") as executable_stream:
        with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
            agent_runtime._run_admitted_codex_implementation_session(
                adapter=cast(Any, adapter),
                request=request,
                execution_request=wire.execution_request,
                executable_descriptor=executable_stream.fileno(),
                auth_source=auth_source,
                relay=relay,
            )

    assert not Path(socket_path).exists()
    assert not Path(socket_path).parent.exists()
    assert adapter.auth_paths == []


def test_relay_launcher_rejects_empty_credential_and_restart(relay_root: Path) -> None:
    """A relay start requires a credential and cannot run twice."""
    capture_path = relay_root / "capture.json"
    relay_script = relay_root / "relay.py"
    relay_script.write_text(_FAKE_RELAY, encoding="utf-8")
    socket_path = relay_root / "relay-run" / "relay.sock"
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=str(socket_path),
            nonce="a" * 64,
            endpoint="https://api.openai.com",
            max_body_bytes=1024,
        ),
        command=(sys.executable, str(relay_script), str(capture_path)),
        start_timeout=2.0,
        stop_timeout=2.0,
    )

    with pytest.raises(RelayServerError, match="relay_credential_invalid"):
        relay.start("")
    relay.start("test-credential-value")
    with pytest.raises(RelayServerError, match="relay_already_started"):
        relay.start("test-credential-value")
    relay.close()
    relay.close()

    assert not socket_path.exists()
    assert not socket_path.parent.exists()


def test_forwarder_measurement_stops_hashing_an_oversized_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An oversized replacement forwarder is not hashed past the locked size."""
    forwarder = tmp_path / "forwarder-oversized"
    prefix = b"a" * 64
    forwarder.write_bytes(prefix + b"b" * (1024 * 1024))
    forwarder.chmod(0o700)
    reads: list[int] = []
    real_pread = os.pread

    def observe(descriptor: int, size: int, offset: int) -> bytes:
        reads.append(size)
        return real_pread(descriptor, size, offset)

    monkeypatch.setattr(os, "pread", observe)

    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        worker_codex._measure_forwarder_identity(
            str(forwarder),
            expected_digest=hashlib.sha256(prefix).hexdigest(),
            expected_size=len(prefix),
        )

    assert sum(reads) <= len(prefix) + 1


def test_forwarder_measurement_rejects_a_symlink(tmp_path: Path) -> None:
    """The staged forwarder is measured through a no-follow descriptor."""
    target = tmp_path / "forwarder-target"
    target.write_bytes(b"forwarder")
    target.chmod(0o700)
    link = tmp_path / "forwarder-link"
    link.symlink_to(target)

    with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
        worker_codex._measure_forwarder_identity(
            str(link),
            expected_digest=hashlib.sha256(target.read_bytes()).hexdigest(),
            expected_size=target.stat().st_size,
        )


def test_forwarder_measurement_checks_lock_digest_and_size(tmp_path: Path) -> None:
    """The staged forwarder must still match the locked digest and size."""
    forwarder = tmp_path / "forwarder"
    forwarder.write_bytes(b"forwarder-bytes")
    forwarder.chmod(0o700)
    digest = hashlib.sha256(forwarder.read_bytes()).hexdigest()
    size = forwarder.stat().st_size

    identity = worker_codex._measure_forwarder_identity(
        str(forwarder),
        expected_digest=digest,
        expected_size=size,
    )
    status = forwarder.stat()
    assert identity == (
        status.st_dev,
        status.st_ino,
        status.st_mode,
        status.st_uid,
        status.st_size,
        status.st_mtime_ns,
    )
    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        worker_codex._measure_forwarder_identity(
            str(forwarder),
            expected_digest="0" * 64,
            expected_size=size,
        )
    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        worker_codex._measure_forwarder_identity(
            str(forwarder),
            expected_digest=digest,
            expected_size=size + 1,
        )


def test_relay_close_before_start_does_not_touch_the_socket_path(relay_root: Path) -> None:
    """A relay that never started does not remove files at the bound path."""
    socket_path = relay_root / "existing" / "relay.sock"
    socket_path.parent.mkdir(mode=0o700)
    socket_path.write_text("keep", encoding="utf-8")
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=str(socket_path),
            nonce="a" * 64,
            endpoint="https://api.openai.com",
            max_body_bytes=1024,
        )
    )

    relay.close()

    assert socket_path.read_text(encoding="utf-8") == "keep"
    assert socket_path.parent.is_dir()


def test_relay_launcher_rejects_an_overlong_socket_path(tmp_path: Path) -> None:
    """A socket path beyond the relay contract limit fails closed."""
    socket_path = str(tmp_path / ("x" * 120) / "relay.sock")
    with pytest.raises(RelayServerError, match="relay_binding_invalid"):
        IsolationRelayServer(
            RelayServerBinding(
                socket_path=socket_path,
                nonce="a" * 64,
                endpoint="https://api.openai.com",
                max_body_bytes=1024,
            )
        )


def test_relay_launcher_spawn_failure_removes_the_socket_directory(relay_root: Path) -> None:
    """A missing relay command fails closed and removes the directory it created."""
    socket_path = relay_root / "relay-run" / "relay.sock"
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=str(socket_path),
            nonce="a" * 64,
            endpoint="https://api.openai.com",
            max_body_bytes=1024,
        ),
        command=(str(relay_root / "missing-relay-command"),),
    )

    with pytest.raises(RelayServerError, match="relay_spawn_failed"):
        relay.start("credential")

    assert not socket_path.exists()
    assert not socket_path.parent.exists()


def test_relay_launcher_rejects_an_existing_unsafe_socket_directory(relay_root: Path) -> None:
    """A pre-existing socket directory must be owner-only (0700)."""
    run_dir = relay_root / "relay-run"
    run_dir.mkdir(mode=0o755)
    relay = IsolationRelayServer(
        RelayServerBinding(
            socket_path=str(run_dir / "relay.sock"),
            nonce="a" * 64,
            endpoint="https://api.openai.com",
            max_body_bytes=1024,
        ),
        command=("/bin/true",),
    )

    with pytest.raises(RelayServerError, match="relay_socket_directory_invalid"):
        relay.start("credential")


@pytest.mark.parametrize(
    ("declared", "accepted"),
    [
        pytest.param((1, 3), True, id="accepts-3"),
        pytest.param((1,), False, id="missing-3"),
        pytest.param(None, False, id="missing-declaration"),
        pytest.param((1, "3"), False, id="malformed"),
    ],
)
def test_adapter_declaration_gate_for_v3(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    relay_root: Path,
    declared: object,
    accepted: bool,
) -> None:
    """A V3 lock reaches only an adapter that declares request schema 3."""
    wire = _build_wire(tmp_path, monkeypatch, relay_root)
    adapter: Any = SimpleNamespace(
        prepare=lambda request: None,
        invoke=lambda prepared, auth_path: None,
        destroy=lambda prepared: None,
    )
    if declared is not None:
        adapter.ACCEPTED_REQUEST_SCHEMA_VERSIONS = declared
    admission = CodexAdapterAdmission(
        lock=wire.lock,
        deployment_lock_sha256="a" * 64,
        factory=_Factory(adapter),
    )

    if accepted:
        assert worker_codex._initialize_codex_adapter(admission) is adapter
    else:
        with pytest.raises(CodexIsolationError, match="codex_adapter_protocol_mismatch"):
            worker_codex._initialize_codex_adapter(admission)


@pytest.mark.parametrize(
    ("declaration", "expected"),
    [
        pytest.param("    ACCEPTED_REQUEST_SCHEMA_VERSIONS = (1, 3)\n", (1, 3), id="declared"),
        pytest.param("", None, id="missing"),
        pytest.param("    ACCEPTED_REQUEST_SCHEMA_VERSIONS = (1, '3')\n", None, id="malformed"),
    ],
)
def test_isolated_bridge_exposes_accepted_schema_versions(
    tmp_path: Path,
    declaration: str,
    expected: tuple[int, ...] | None,
) -> None:
    """The isolated adapter bridge re-exposes the helper's schema declaration."""
    source = (
        "class Adapter:\n"
        "    adapter_distribution = 'example-adapter'\n"
        "    adapter_version = '1.0.0'\n"
        "    installed_tree_sha256 = 'a' * 64\n"
        + declaration
        + "    def prepare(self, request): return request\n"
        "    def invoke(self, prepared, auth_path): return prepared\n"
        "    def destroy(self, prepared): return None\n"
        "def factory(): return Adapter()\n"
    )
    tree = _VerifiedInstalledTree(
        root=tmp_path,
        files={"example_adapter/__init__.py": source.encode()},
    )
    factory = cast(Any, _default_importer(tree, "example_adapter", "factory"))
    adapter = factory()

    assert getattr(adapter, "ACCEPTED_REQUEST_SCHEMA_VERSIONS", None) == expected
    assert adapter_accepts_request_schema(adapter, 3) is (expected is not None and 3 in expected)
    assert relay_module.RELAY_SOCKET_PATH_MAX_BYTES == 100
