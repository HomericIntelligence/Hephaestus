"""Check per-agent provider state, mounts, and runtime configuration."""

from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hephaestus.fleet import podman, runtime, worker as worker_module
from hephaestus.fleet.attachment import binding_digest
from hephaestus.fleet.containment import (
    AGENT_ENVIRONMENT,
    CONTAINER_CODEX_BIN,
    CONTAINER_CODEX_HOME,
    PROVIDER_APP_SERVER_ARGS,
    ContainerProvider,
    ContainerSpec,
    ProviderMount,
    validate_container,
)
from hephaestus.fleet.worker import FleetWorker
from tests.unit.fleet.test_fleet_containment import (
    Kernel,
    make_toolchain,
    trusted_toolchain_home_fixture,  # noqa: F401 - pytest fixture
)
from tests.unit.fleet.test_fleet_runtime import private_attachment_program

pytestmark = pytest.mark.precommit


def test_provider_installation_path_is_under_usr_for_managed_sandbox() -> None:
    """Keep the provider binary in /usr so the managed Codex sandbox can execute it."""
    assert CONTAINER_CODEX_BIN.startswith("/usr/")


def _version_script(path: Path, version: str = "0.172.0") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\nimport sys\nsys.stdout.write('codex-cli {version}\\n')\n")
    path.chmod(0o700)
    return path


def _host_codex(root: Path) -> tuple[Path, Path]:
    """Create the installed launcher layout without running a provider."""
    package = root / "host" / "node_modules" / "@openai" / "codex"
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
    return launcher, native


def _provider_spec(root: Path, agent_id: str = "agent-1") -> ContainerSpec:
    workspace = root / "workspace"
    workspace.mkdir(exist_ok=True)
    state_root = root / "odysseus"
    state_root.mkdir(mode=0o700, exist_ok=True)
    state = state_root / agent_id
    state.mkdir(mode=0o700, exist_ok=True)
    installation = root / "codex-install"
    installation.mkdir(exist_ok=True)
    executable = installation / "codex"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)
    config = root / "config.toml"
    config.write_text('model_provider = "comet"\n')
    config.chmod(0o600)
    auth = root / "auth.json"
    auth.write_text("{}\n")
    auth.chmod(0o600)
    return ContainerSpec(
        worker_id="worker-1",
        session_id="session-1",
        execution_id="execution-1",
        generation=1,
        workspace=workspace,
        image_digest="sha256:" + "a" * 64,
        cpus=1,
        memory_bytes=1024**3,
        pids_limit=128,
        provider=ContainerProvider(
            agent_id=agent_id,
            state=state,
            installation=installation,
            executable=f"{CONTAINER_CODEX_BIN}/codex",
            mounts=(
                ProviderMount(config, f"{CONTAINER_CODEX_HOME}/config.toml"),
                ProviderMount(auth, f"{CONTAINER_CODEX_HOME}/auth.json"),
            ),
        ),
    )


def test_provider_spec_round_trips_and_isolates_non_default_agent_state(
    tmp_path: Path,
) -> None:
    """Retain the selected agent, writable state, and read-only file mounts."""
    spec = _provider_spec(tmp_path, "agent-42")
    document = spec.document()
    retained = ContainerSpec.from_document(json.loads(json.dumps(document)))

    assert retained.provider is not None
    assert retained.agent_id == "agent-42"
    assert retained.provider.state == (tmp_path / "odysseus" / "agent-42").resolve()
    assert retained.provider.state.stat().st_mode & 0o077 == 0
    assert [mount.destination for mount in retained.provider.mounts] == [
        f"{CONTAINER_CODEX_HOME}/config.toml",
        f"{CONTAINER_CODEX_HOME}/auth.json",
    ]


def test_provider_spec_rejects_cross_agent_state_and_global_history(tmp_path: Path) -> None:
    """Do not let one agent reuse another home or mount global session history."""
    spec = _provider_spec(tmp_path, "agent-1")
    assert spec.provider is not None
    other = tmp_path / "odysseus" / "agent-2"
    other.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="invalid_agent_state"):
        replace(spec, provider=replace(spec.provider, state=other))

    history = tmp_path / "global" / "sessions" / "config.toml"
    history.parent.mkdir(parents=True)
    history.write_text("{}")
    history.chmod(0o600)
    with pytest.raises(ValueError, match="provider_history_mount_rejected"):
        ProviderMount(history, f"{CONTAINER_CODEX_HOME}/config.toml")

    writable = tmp_path / "writable.toml"
    writable.write_text("{}")
    writable.chmod(0o666)
    with pytest.raises(ValueError, match="provider_mount_not_private"):
        ProviderMount(writable, f"{CONTAINER_CODEX_HOME}/config.toml")


@pytest.mark.parametrize(
    ("destination", "error"),
    [
        ("/", "invalid_container_destination"),
        ("/opt", "invalid_provider_mount_destination"),
        ("/opt/toolchain", "invalid_provider_mount_destination"),
        ("/opt/toolchain/bin/uv", "invalid_provider_mount_destination"),
        ("/opt/.", "invalid_container_destination"),
        ("/opt/./toolchain", "invalid_container_destination"),
    ],
)
def test_provider_mount_destinations_cannot_shadow_the_toolchain(
    tmp_path: Path, destination: str, error: str
) -> None:
    """Reserve the complete toolchain destination against later provider mounts."""
    source = tmp_path / "provider-file"
    source.write_text("read only\n")
    source.chmod(0o600)
    spec = _provider_spec(tmp_path, "agent-1")
    assert spec.provider is not None
    with pytest.raises(ValueError, match=error):
        replace(
            spec.provider,
            mounts=(*spec.provider.mounts, ProviderMount(source, destination)),
        )


@pytest.mark.parametrize("delimiter", [",", "\n", "\r"])
def test_provider_mount_destination_rejects_mount_grammar(tmp_path: Path, delimiter: str) -> None:
    """Keep provider destinations out of Podman mount grammar."""
    source = tmp_path / "provider-file"
    source.write_text("read only\n")
    source.chmod(0o600)
    with pytest.raises(ValueError, match="invalid_container_destination"):
        ProviderMount(source, f"{CONTAINER_CODEX_HOME}/config.toml{delimiter}rw")


def _provider_snapshot(
    spec: ContainerSpec, *, container_id: str = "b" * 64, lease_id: str = "c" * 32
) -> dict[str, Any]:
    assert spec.provider is not None
    mounts = [
        {
            "Type": "bind",
            "Source": str(spec.workspace),
            "Destination": "/workspace",
            "RW": True,
        },
        {
            "Type": "bind",
            "Source": str(spec.provider.state),
            "Destination": CONTAINER_CODEX_HOME,
            "RW": True,
        },
        {
            "Type": "bind",
            "Source": str(spec.provider.installation),
            "Destination": CONTAINER_CODEX_BIN,
            "RW": False,
        },
        *(
            {
                "Type": "bind",
                "Source": str(mount.source),
                "Destination": mount.destination,
                "RW": False,
            }
            for mount in spec.provider.mounts
        ),
    ]
    return {
        "Id": container_id,
        "Image": spec.image_digest,
        "Config": {
            "User": f"{os.getuid()}:{os.getgid()}",
            "Hostname": AGENT_ENVIRONMENT["HOSTNAME"],
            "Entrypoint": [spec.provider.executable],
            "Cmd": list(PROVIDER_APP_SERVER_ARGS),
            "Labels": {"hi.fleet.lease": lease_id},
            "Env": [f"{name}={value}" for name, value in AGENT_ENVIRONMENT.items()],
        },
        "HostConfig": {
            "ReadonlyRootfs": True,
            "Privileged": False,
            "NetworkMode": "slirp4netns",
            "PidMode": "private",
            "IpcMode": "private",
            "CgroupMode": "private",
            "UsernsMode": "keep-id",
            "Memory": spec.memory_bytes,
            "MemorySwap": spec.memory_bytes,
            "NanoCpus": spec.cpus * 10**9,
            "PidsLimit": spec.pids_limit,
            "Tmpfs": {"/tmp": "rw,nosuid,nodev,noexec,size=64m,mode=1777"},
            "SecurityOpt": ["no-new-privileges"],
            "CapAdd": [],
            "CapDrop": ["ALL"],
            "Devices": [],
            "PortBindings": {},
            "RestartPolicy": {"Name": "no"},
        },
        "EffectiveCaps": [],
        "Mounts": mounts,
    }


def test_provider_container_inspection_requires_read_only_config_mounts(
    tmp_path: Path,
) -> None:
    """Accept the per-agent provider only with writable state and read-only config."""
    spec = _provider_spec(tmp_path)
    lease = {
        "leaseId": "c" * 32,
        "containerId": "b" * 64,
        "spec": spec.document(),
        "engine": {},
    }
    snapshot = _provider_snapshot(spec)
    validate_container(snapshot, lease)

    snapshot["Mounts"][-2]["RW"] = True
    with pytest.raises(ValueError, match="container_policy_mismatch"):
        validate_container(snapshot, lease)


def test_provider_container_validates_dynamic_keep_id_mappings(tmp_path: Path) -> None:
    """Bind the user namespace to the launcher UID/GID, not a fixed 1000 pair."""
    spec = _provider_spec(tmp_path)
    lease = {
        "leaseId": "c" * 32,
        "containerId": "b" * 64,
        "spec": spec.document(),
        "engine": {},
    }
    snapshot = _provider_snapshot(spec)
    host = snapshot["HostConfig"]
    host["UsernsMode"] = "private"
    snapshot["Config"]["Annotations"] = {"io.podman.annotations.userns": "keep-id"}
    host["IDMappings"] = {
        name: [f"0:1:{identity}", f"{identity}:0:1", f"{identity + 1}:{identity + 1}:64535"]
        for name, identity in (("UidMap", os.getuid()), ("GidMap", os.getgid()))
    }
    validate_container(snapshot, lease)

    host["IDMappings"]["UidMap"][0] = f"0:1:{os.getuid() + 1}"
    with pytest.raises(ValueError, match="container_policy_mismatch"):
        validate_container(snapshot, lease)


def test_provider_spec_rejects_state_inside_a_workspace(tmp_path: Path) -> None:
    """Keep persistent provider state outside the agent's writable source."""
    spec = _provider_spec(tmp_path)
    assert spec.provider is not None
    state = spec.workspace / "agent-1"
    state.mkdir(mode=0o700)
    with pytest.raises(ValueError, match="provider_workspace_overlap"):
        replace(spec, provider=replace(spec.provider, state=state))


def _runtime_configuration(root: Path) -> dict[str, Any]:
    launcher, _native = _host_codex(root)
    workspace = root / "work" / "1"
    workspace.mkdir(parents=True, exist_ok=True)
    config = root / "host" / "config.toml"
    config.write_text('model_provider = "comet"\n')
    config.chmod(0o600)
    auth = root / "host" / "auth.json"
    auth.write_text("{}\n")
    auth.chmod(0o600)
    return {
        "schema": "hi/fleet/contained-runtime/v2",
        "supervisorState": str(root / "supervisor"),
        "engine": {
            "executable": str(Path(sys.executable).resolve()),
            "socket": str(root / "engine" / "engine.sock"),
            "home": str(root / "engine"),
        },
        "attachmentProgram": str(root / "control" / "attachment-python"),
        "authorityRoots": {
            "controller": str(root / "control"),
            "gateway": str(root / "gateway"),
            "spool": str(root / "spool"),
        },
        "provider": {
            "command": [str(launcher)],
            "stateRoot": str(root / "odysseus"),
            "configFiles": [str(config)],
            "credentialFiles": [str(auth)],
        },
        "environments": [
            {
                "environmentId": "env-1",
                "agentId": "agent-1",
                "spec": {
                    "workerId": "worker-a",
                    "sessionId": "session-1",
                    "executionId": "execution-1",
                    "generation": 1,
                    "workspace": str(workspace),
                    "imageDigest": "sha256:" + "a" * 64,
                    "cpus": 1,
                    "memoryBytes": 1024**3,
                    "pidsLimit": 64,
                },
            }
        ],
    }


def _runtime_worker(root: Path, *, capacity: int = 1) -> FleetWorker:
    for name in ("worker", "work", "codex-home"):
        (root / name).mkdir(mode=0o700, exist_ok=True)
    return FleetWorker(
        state_dir=root / "worker",
        workspace_root=root / "work",
        codex_home=root / "codex-home",
        worker_id="worker-a",
        pool_id="pool-a",
        host_id="host-a",
        generation=1,
        capacity=capacity,
        provider_command=[sys.executable, "-u", "-c", "import sys; sys.exit(1)"],
    )


def _write_runtime_configuration(root: Path, value: dict[str, Any]) -> Path:
    control = root / "control"
    control.mkdir(mode=0o700, exist_ok=True)
    private_attachment_program(root)
    path = control / "runtime.json"
    path.write_text(json.dumps(value))
    path.chmod(0o600)
    return path


def _prepare_runtime_root(root: Path) -> None:
    for name in ("supervisor", "engine", "control", "gateway", "spool", "codex-home"):
        (root / name).mkdir(mode=0o700, exist_ok=True)


def test_v2_runtime_loads_top_level_toolchain_into_provider_specs(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Use the same top-level declaration for v2 provider containers."""
    root = tmp_path.resolve()
    _prepare_runtime_root(root)
    value = _runtime_configuration(root)
    toolchain = make_toolchain(root / "toolchain")
    value["toolchain"] = {"root": str(toolchain.root), "interpreter": "bin/python3.13"}
    path = _write_runtime_configuration(root, value)
    instance = _runtime_worker(root)
    try:
        configuration = runtime.RuntimeConfiguration.load(path, instance)
    finally:
        instance.close()

    assert configuration.toolchain == toolchain
    assert [spec.toolchain for _identity, spec in configuration.environments] == [toolchain]
    assert configuration.environments[0][1].document()["toolchain"] == toolchain.document()


def test_runtime_v2_creates_one_private_agent_state_and_read_only_mounts(
    tmp_path: Path,
) -> None:
    """Select the host installation and per-agent state before engine acquisition."""
    root = tmp_path.resolve()
    _prepare_runtime_root(root)
    value = _runtime_configuration(root)
    path = _write_runtime_configuration(root, value)
    worker_instance = _runtime_worker(root)
    try:
        configuration = runtime.RuntimeConfiguration.load(path, worker_instance)
    finally:
        worker_instance.close()

    assert configuration.provider is not None
    assert configuration.provider.executable.name == "codex"
    assert configuration.provider.installation.name == "bin"
    assert configuration.provider.container_executable == f"{CONTAINER_CODEX_BIN}/codex"
    (identity, spec) = configuration.environments[0]
    assert identity == "env-1"
    assert spec.provider is not None
    assert spec.agent_id == "agent-1"
    assert spec.provider.state == (root / "odysseus" / "agent-1").resolve()
    assert spec.provider.state.stat().st_mode & 0o077 == 0
    destinations = {mount.destination for mount in spec.provider.mounts}
    assert f"{CONTAINER_CODEX_HOME}/config.toml" in destinations
    assert f"{CONTAINER_CODEX_HOME}/auth.json" in destinations
    assert not any("sessions" in mount.destination for mount in spec.provider.mounts)


def test_runtime_v2_rejects_global_history_and_duplicate_agents(tmp_path: Path) -> None:
    """Reject session history mounts and cross-agent identity reuse."""
    root = tmp_path.resolve()
    _prepare_runtime_root(root)
    value = _runtime_configuration(root)
    history = root / "host" / "sessions" / "config.toml"
    history.parent.mkdir()
    history.write_text("{}")
    history.chmod(0o600)
    value["provider"]["configFiles"] = [str(history)]
    path = _write_runtime_configuration(root, value)
    worker_instance = _runtime_worker(root)
    try:
        with pytest.raises(ValueError, match="provider_history_mount_rejected"):
            runtime.RuntimeConfiguration.load(path, worker_instance)
    finally:
        worker_instance.close()

    value = _runtime_configuration(root)
    second_workspace = root / "work" / "2"
    second_workspace.mkdir()
    duplicate = json.loads(json.dumps(value["environments"][0]))
    duplicate["environmentId"] = "env-2"
    duplicate["spec"]["sessionId"] = "session-2"
    duplicate["spec"]["executionId"] = "execution-2"
    duplicate["spec"]["workspace"] = str(second_workspace)
    value["environments"].append(duplicate)
    path = _write_runtime_configuration(root, value)
    worker_instance = _runtime_worker(root, capacity=2)
    try:
        with pytest.raises(ValueError, match="environment_lease_overlap"):
            runtime.RuntimeConfiguration.load(path, worker_instance)
    finally:
        worker_instance.close()


def test_provider_configuration_mounts_named_comet_dependencies_read_only(
    tmp_path: Path,
) -> None:
    """Reuse the configured model catalog and auth helper without copying history."""
    root = tmp_path.resolve()
    host = root / "host"
    host.mkdir()
    catalog = host / "comet-models.json"
    catalog.write_text('{"models": []}\n')
    catalog.chmod(0o600)
    helper = host / "auth-helper"
    helper.write_text("#!/bin/sh\nexit 0\n")
    helper.chmod(0o700)
    script = host / "refresh.py"
    script.write_text("print('not run during configuration loading')\n")
    script.chmod(0o600)
    config = host / "config.toml"
    config.write_text(
        f'model_catalog_json = "{catalog}"\n'
        "[model_providers.comet.auth]\n"
        f'command = "{helper}"\n'
        f'args = ["{script}"]\n'
    )
    config.chmod(0o600)
    state_root = root / "odysseus"
    state_root.mkdir(mode=0o700)

    provider = runtime.ProviderConfiguration.load(
        {
            "command": [str(_host_codex(root)[0])],
            "stateRoot": str(state_root),
            "configFiles": [str(config)],
            "credentialFiles": [],
        }
    )

    destinations = {mount.destination for mount in provider.mounts}
    assert str(config) not in destinations
    assert f"{CONTAINER_CODEX_HOME}/config.toml" in destinations
    assert str(catalog) in destinations
    assert str(helper) in destinations
    assert str(script) in destinations
    assert all(mount.source.is_file() for mount in provider.mounts)


def test_provider_container_requires_the_active_lease_before_a_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The container provider is active before the first session is created."""
    monkeypatch.setattr(worker_module, "sys", SimpleNamespace(platform="linux"))
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    (tmp_path / "state").mkdir(mode=0o700, exist_ok=True)
    (tmp_path / "codex").mkdir(mode=0o700, exist_ok=True)
    instance = FleetWorker(
        state_dir=tmp_path / "state",
        workspace_root=workspace,
        codex_home=tmp_path / "codex",
        worker_id="worker-a",
        pool_id="pool-a",
        host_id="host-a",
        generation=1,
        capacity=1,
        provider_command=[sys.executable, "-u", "-c", "import sys; sys.exit(1)"],
    )
    spec = _provider_spec(tmp_path)
    lease_id = "a" * 32
    lease = {
        "schema": "hi/fleet/containment/v1",
        "leaseId": lease_id,
        "spec": spec.document(),
        "engine": {"socket": "fixture-engine"},
        "containerId": "b" * 64,
    }
    digest = binding_digest(lease)
    observed: list[bool] = []

    class Lease:
        def __init__(self) -> None:
            self.lease_id = lease_id
            self.binding_digest = digest

    class Registry:
        def lease_for(self, _session: dict[str, Any]) -> Lease:
            return Lease()

    class Supervisor:
        operation_lock = threading.RLock()

        def inspect(self, _lease_id: str) -> dict[str, Any]:
            return lease

        def observe_execution(self, _lease_id: str, *, active: bool) -> dict[str, Any]:
            observed.append(active)
            return lease

    try:
        instance.provider_container = True
        instance.environment_registry = cast(Any, Registry())
        instance.containment_supervisor = cast(Any, Supervisor())
        instance._require_execution({"sessionId": "absent"}, False)
    finally:
        instance.close()

    assert observed == [True]


def test_provider_container_thread_parameters_use_outbound_network(
    tmp_path: Path,
) -> None:
    """A containerized provider sees /workspace and normal outbound networking."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "codex").mkdir(mode=0o700)
    instance = FleetWorker(
        state_dir=tmp_path / "state",
        workspace_root=workspace,
        codex_home=tmp_path / "codex",
        worker_id="worker-a",
        pool_id="pool-a",
        host_id="host-a",
        generation=1,
        capacity=1,
        provider_command=[sys.executable, "-u", "-c", "import sys; sys.exit(1)"],
    )
    try:
        instance.provider_container = True
        parameters = instance._thread_parameters({"workspace": str(workspace)})
    finally:
        instance.close()

    assert "environments" not in parameters
    assert parameters["cwd"] == "/workspace"
    assert parameters["runtimeWorkspaceRoots"] == ["/workspace"]
    assert parameters["config"]["permissions"]["fleet"]["network"] == {"enabled": True}
    assert parameters["config"]["shell_environment_policy"]["set"] == AGENT_ENVIRONMENT


def test_toolchain_provider_thread_parameters_prefix_agent_path(
    tmp_path: Path, trusted_toolchain_home: Path
) -> None:
    """Prefix the container toolchain bin directory for provider worker sessions."""
    instance = _runtime_worker(tmp_path)
    toolchain = make_toolchain(tmp_path / "toolchain")
    try:
        instance.toolchain = toolchain
        instance.provider_container = True
        parameters = instance._thread_parameters({"workspace": str(instance.workspace_root)})
    finally:
        instance.close()

    assert parameters["config"]["shell_environment_policy"]["set"] == {
        **AGENT_ENVIRONMENT,
        "PATH": f"{toolchain.container_bin}:{AGENT_ENVIRONMENT['PATH']}",
    }
    assert AGENT_ENVIRONMENT["PATH"] == "/usr/bin:/bin"


class ProviderRuntimeEngine:
    """Return a provider-container inspection without an engine process."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.snapshots: dict[str, dict[str, Any]] = {}
        self.closed = False

    def identity(self) -> dict[str, str]:
        return {"socket": "fixture-provider-engine", "home": "fixture-private-home"}

    def create(self, spec: ContainerSpec, lease_id: str) -> str:
        container_id = f"{len(self.snapshots) + 1:064x}"
        self.snapshots[container_id] = _provider_snapshot(
            spec, container_id=container_id, lease_id=lease_id
        )
        return container_id

    def inspect(self, container_id: str) -> dict[str, Any]:
        return json.loads(json.dumps(self.snapshots[container_id]))

    def attach(self, container_id: str):
        raise AssertionError("runtime_v2_wiring_test_does_not_attach")

    def close(self) -> None:
        self.closed = True


def test_runtime_v2_attaches_the_container_provider_through_the_private_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replace the shared host provider with one bound transport per agent."""
    with tempfile.TemporaryDirectory(prefix="hf-", dir="/tmp") as directory:
        root = Path(directory).resolve()
        _prepare_runtime_root(root)
        value = _runtime_configuration(root)
        path = _write_runtime_configuration(root, value)
        worker_instance = _runtime_worker(root)
        worker_instance.storage_guard = lambda: None
        engine = ProviderRuntimeEngine()
        provider_instances: list[Any] = []

        class FakeProvider:
            def __init__(
                self, command, codex_home, *, transport=False, version=None, timeout=30
            ) -> None:
                self.command = command
                self.codex_home = codex_home
                self.transport = transport
                self.version = version
                self.process = None
                provider_instances.append(self)

            def start(self) -> None:
                assert self.transport is True
                assert self.version == "0.172.0"
                self.process = type("Process", (), {"pid": os.getpid()})()

            def close(self) -> bool:
                return True

        monkeypatch.setattr(podman, "PodmanEngine", lambda **_: engine)
        monkeypatch.setattr(podman, "LinuxKernel", lambda: Kernel(engine))
        monkeypatch.setattr(runtime, "CodexAppServer", FakeProvider)
        monkeypatch.setattr(runtime, "_READY_TIMEOUT", 1.0)
        contained = runtime.ContainedRuntime(worker_instance, path)
        try:
            contained.start()
            assert contained.supervisor is not None
            lease = contained.supervisor.inventory()[0]
            endpoint = contained.endpoints[0]
            assert lease["phase"] == "created"
            assert worker_instance.provider_container is True
            assert provider_instances and provider_instances[0].command[:4] == [
                str(root / "control" / "attachment-python"),
                "-m",
                "hephaestus.fleet.attachment",
                "--socket",
            ]
            assert str(endpoint.path) in provider_instances[0].command
            assert endpoint.lease_id in provider_instances[0].command
            assert endpoint.binding_digest in provider_instances[0].command
            journal = json.loads((root / "worker" / "receipts.jsonl").read_text().splitlines()[-2])
            assert journal == {
                "kind": "provider",
                "value": {"name": "codex", "version": "0.172.0"},
            }
        finally:
            contained.close()
            engine.close()


def test_provider_container_requires_one_agent(tmp_path: Path) -> None:
    """A worker with a per-agent home cannot silently serve two agent homes."""
    root = tmp_path.resolve()
    _prepare_runtime_root(root)
    value = _runtime_configuration(root)
    second_workspace = root / "work" / "2"
    second_workspace.mkdir()
    duplicate = json.loads(json.dumps(value["environments"][0]))
    duplicate["environmentId"] = "env-2"
    duplicate["agentId"] = "agent-2"
    duplicate["spec"]["sessionId"] = "session-2"
    duplicate["spec"]["executionId"] = "execution-2"
    duplicate["spec"]["workspace"] = str(second_workspace)
    value["environments"].append(duplicate)
    path = _write_runtime_configuration(root, value)
    worker_instance = _runtime_worker(root, capacity=2)
    try:
        with pytest.raises(ValueError, match="provider_container_requires_one_agent"):
            runtime.RuntimeConfiguration.load(path, worker_instance)
    finally:
        worker_instance.close()
