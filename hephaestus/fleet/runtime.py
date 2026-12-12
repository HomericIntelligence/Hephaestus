"""Own local contained runtime resources without granting task admission."""

from __future__ import annotations

import json
import os
import re
import stat
import threading
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from hephaestus.agents.pi_plugins import run_bounded_command
from hephaestus.fleet import podman
from hephaestus.fleet.attachment import AttachmentEndpoint
from hephaestus.fleet.containment import (
    CONTAINER_CODEX_BIN,
    CONTAINER_CODEX_HOME,
    ContainedExecSupervisor,
    ContainerProvider,
    ContainerSpec,
    ContainerToolchain,
    ProviderMount,
    provider_file_is_trusted,
)
from hephaestus.fleet.environments import EnvironmentLease, EnvironmentRegistry
from hephaestus.fleet.isolation import provider_environment
from hephaestus.fleet.provider import (
    CodexAppServer,
    ProviderError,
    provider_version_number,
    read_provider_version,
    resolve_codex_installation,
    resolve_provider_command,
)
from hephaestus.fleet.worker import FleetWorker

_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_READY_TIMEOUT = 5.0
_JOIN_TIMEOUT = 45.0
_TOOLCHAIN_INTERPRETER_PROBE = (
    "import json,platform,sys;"
    "print(json.dumps({'implementation':platform.python_implementation(),"
    "'versionInfo':list(sys.version_info)}))"
)


def _path(value: Any) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("runtime_path_must_be_absolute")
    return Path(value)


def _private_root(value: Any) -> Path:
    path = _path(value)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("runtime_root_must_be_private")
    return path.resolve(strict=True)


def _close(action: Callable[[], None], failures: list[BaseException]) -> bool:
    try:
        action()
    except BaseException as error:
        failures.append(error)
        return False
    return True


def _private_state_root(value: Any) -> Path:
    path = _path(value)
    if path.is_symlink():
        raise ValueError("provider_state_root_symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("provider_state_root_must_be_private")
    return path.resolve(strict=True)


def _provider_file(value: Any) -> Path:
    path = _path(value)
    try:
        resolved = path.resolve(strict=True)
    except OSError as error:
        raise ValueError("provider_file_missing") from error
    info = resolved.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("provider_file_not_regular")
    if not provider_file_is_trusted(info):
        raise ValueError("provider_file_not_private")
    return resolved


def _provider_command(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        result = (value,)
    elif isinstance(value, list) and value:
        result = tuple(value)
    else:
        raise ValueError("invalid_provider_command")
    if any(not isinstance(part, str) or not part for part in result):
        raise ValueError("invalid_provider_command")
    return result


def _provider_files(value: Any, *, kind: str) -> tuple[tuple[Path, str], ...]:
    if value is None:
        if kind == "config":
            raise ValueError("provider_config_required")
        return ()
    if not isinstance(value, list) or any(
        not isinstance(entry, str) or not Path(entry).is_absolute() for entry in value
    ):
        raise ValueError("invalid_provider_file_inventory")
    if any(Path(entry).is_symlink() for entry in value):
        raise ValueError("provider_file_symlink")
    files = tuple((_provider_file(entry), Path(entry).name) for entry in value)
    if len({source for source, _name in files}) != len(files):
        raise ValueError("duplicate_provider_file")
    names = {name for _source, name in files}
    if len(names) != len(files):
        raise ValueError("provider_file_name_conflict")
    if kind == "config" and "config.toml" not in names:
        raise ValueError("provider_config_required")
    return files


def _auth_prefix_mount(command: str) -> Path | None:
    """Return a self-contained auth helper prefix below the launcher home."""
    try:
        resolved = Path(command).resolve(strict=True)
    except OSError:
        return None
    prefix = resolved.parent.parent
    if (
        resolved.parent.name == "bin"
        and (prefix / "lib").is_dir()
        and prefix.is_relative_to(Path.home())
    ):
        return prefix
    return None


def _provider_config_closure(  # noqa: C901 - one explicit reference family per branch
    config_files: tuple[tuple[Path, str], ...],
) -> tuple[tuple[Path, str], ...]:
    """Return selected files referenced by the host Codex configuration.

    Only paths the configuration names explicitly are added. Global session,
    history, and log state never enters this closure. The original absolute
    path is retained as the container destination so absolute references in
    ``config.toml`` keep the same meaning.
    """
    references: list[tuple[Path, str]] = []
    for source, name in config_files:
        if name != "config.toml":
            continue
        try:
            value = tomllib.loads(source.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
            raise ValueError("invalid_provider_config") from error
        catalog = value.get("model_catalog_json")
        if isinstance(catalog, str) and Path(catalog).is_absolute():
            references.append((_provider_file(catalog), catalog))
        providers = value.get("model_providers")
        if not isinstance(providers, dict):
            continue
        for provider in providers.values():
            if not isinstance(provider, dict):
                continue
            auth = provider.get("auth")
            if not isinstance(auth, dict):
                continue
            command = auth.get("command")
            if isinstance(command, str) and Path(command).is_absolute():
                references.append((_provider_file(command), command))
                prefix = _auth_prefix_mount(command)
                if prefix is not None:
                    references.append((prefix, str(prefix)))
            arguments = auth.get("args")
            if not isinstance(arguments, list):
                continue
            for argument in arguments:
                if isinstance(argument, str) and Path(argument).is_absolute():
                    try:
                        references.append((_provider_file(argument), argument))
                    except ValueError:
                        continue
    return tuple(dict.fromkeys(references))


def _provider_mounts(
    config_files: tuple[tuple[Path, str], ...],
    credential_files: tuple[tuple[Path, str], ...],
) -> tuple[ProviderMount, ...]:
    mounts: list[ProviderMount] = []
    for source, name in (*config_files, *credential_files):
        mounts.append(ProviderMount(source, f"{CONTAINER_CODEX_HOME}/{name}"))
    for source, destination in _provider_config_closure(config_files):
        mounts.append(ProviderMount(source, destination))
    seen: set[tuple[Path, str]] = set()
    unique: list[ProviderMount] = []
    for mount in mounts:
        key = (mount.source, mount.destination)
        if key in seen:
            continue
        seen.add(key)
        unique.append(mount)
    # A read-only toolchain directory already contains its named helper files.
    return tuple(
        mount
        for mount in unique
        if not any(
            other is not mount
            and other.source.is_dir()
            and mount.source.is_relative_to(other.source)
            and mount.destination == str(mount.source)
            for other in unique
        )
    )


@dataclass(frozen=True)
class ProviderConfiguration:
    """Describe the installed host Codex shared by per-agent containers."""

    command: tuple[str, ...]
    executable: Path
    installation: Path
    container_executable: str
    state_root: Path
    config_files: tuple[Path, ...]
    credential_files: tuple[Path, ...]
    mounts: tuple[ProviderMount, ...]

    @classmethod
    def load(cls, value: Any) -> ProviderConfiguration:
        """Resolve the host launcher and selected configuration files once."""
        if not isinstance(value, dict):
            raise ValueError("invalid_provider_configuration")
        command = _provider_command(value.get("command", value.get("executable", ["codex"])))
        codex_home = _path(value.get("codexHome", str(Path.home() / ".codex")))
        default_config = codex_home / "config.toml"
        default_credentials = codex_home / "auth.json"
        config_files = _provider_files(
            value.get(
                "configFiles",
                [str(default_config)] if default_config.is_file() else [],
            ),
            kind="config",
        )
        credential_files = _provider_files(
            value.get(
                "credentialFiles",
                [str(default_credentials)] if default_credentials.is_file() else [],
            ),
            kind="credential",
        )
        state_root = _private_state_root(
            value.get("stateRoot", str(Path.home() / ".config" / "odysseus"))
        )
        try:
            installation = resolve_codex_installation(command)
        except ProviderError as error:
            raise ValueError(str(error)) from error
        mounts = _provider_mounts(config_files, credential_files)
        return cls(
            command=command,
            executable=installation.executable,
            installation=installation.directory,
            container_executable=f"{CONTAINER_CODEX_BIN}/{installation.executable.name}",
            state_root=state_root,
            config_files=tuple(source for source, _name in config_files),
            credential_files=tuple(source for source, _name in credential_files),
            mounts=mounts,
        )


def _agent_provider(
    provider: ProviderConfiguration, agent_id: str, workspace: Path
) -> ContainerProvider:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", agent_id):
        raise ValueError("invalid_agent_identity")
    state = provider.state_root / agent_id
    if state.is_relative_to(workspace) or workspace.is_relative_to(state):
        raise ValueError("provider_workspace_overlap")
    if state.is_symlink():
        raise ValueError("provider_state_symlink")
    state.mkdir(mode=0o700, exist_ok=True)
    return ContainerProvider(
        agent_id=agent_id,
        state=state,
        installation=provider.installation,
        executable=provider.container_executable,
        mounts=provider.mounts,
    )


def _measure_provider(provider: ProviderConfiguration, codex_home: Path) -> str:
    """Measure the host launcher and the native executable mounted in containers."""
    env = provider_environment(codex_home)
    try:
        command = resolve_provider_command(provider.command)
        launcher = read_provider_version(command, env=env, timeout=10)
        native = read_provider_version((str(provider.executable),), env=env, timeout=10)
    except ProviderError as error:
        raise ValueError(str(error)) from error
    if launcher != native:
        raise ValueError("provider_installation_version_mismatch")
    return provider_version_number(launcher)


def _measure_toolchain(toolchain: ContainerToolchain, codex_home: Path) -> None:
    """Fail before engine acquisition unless both declared Python tools are usable."""
    env = provider_environment(codex_home)
    try:
        uv = run_bounded_command(
            (str(toolchain.uv), "--version"),
            env=env,
            timeout=10,
        )
    except OSError as error:
        raise ValueError("toolchain_uv_unavailable") from error
    if (
        uv.returncode
        or uv.timed_out
        or uv.output_overflow
        or re.fullmatch(r"uv [0-9]+\.[0-9]+\.[0-9]+", uv.stdout.strip()) is None
    ):
        raise ValueError("toolchain_uv_unavailable")
    try:
        interpreter = run_bounded_command(
            (str(toolchain.interpreter), "-I", "-c", _TOOLCHAIN_INTERPRETER_PROBE),
            env=env,
            timeout=10,
        )
    except OSError as error:
        raise ValueError("toolchain_interpreter_unavailable") from error
    if interpreter.returncode or interpreter.timed_out or interpreter.output_overflow:
        raise ValueError("toolchain_interpreter_unavailable")
    try:
        measured = json.loads(interpreter.stdout)
        version = measured["versionInfo"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ValueError("toolchain_interpreter_version_mismatch") from error
    if (
        not isinstance(measured, dict)
        or set(measured) != {"implementation", "versionInfo"}
        or measured["implementation"] != "CPython"
        or not isinstance(version, list)
        or len(version) != 5
        or any(type(value) is not int or value < 0 for value in version[:3] + version[4:])
        or version[:2] != [3, 13]
        or version[3] != "final"
    ):
        raise ValueError("toolchain_interpreter_version_mismatch")


def _validate_runtime_assignment(identity: Any, spec: ContainerSpec, worker: FleetWorker) -> None:
    """Bind one declared environment to the current worker and a distinct workspace."""
    if (
        not isinstance(identity, str)
        or not _IDENTITY.fullmatch(identity)
        or not _IDENTITY.fullmatch(spec.worker_id)
        or not _IDENTITY.fullmatch(spec.session_id)
        or spec.worker_id != worker.identity["workerId"]
        or spec.generation != worker.generation
        or not spec.workspace.is_relative_to(worker.workspace_root)
        or spec.workspace == worker.workspace_root
    ):
        raise ValueError("runtime_assignment_mismatch")


def _validate_environment_lease(
    identity: str,
    spec: ContainerSpec,
    environments: list[tuple[str, ContainerSpec]],
) -> None:
    """Keep environment identities, workspaces, and provider state disjoint."""
    for other_id, other in environments:
        if (
            identity == other_id
            or spec.session_id == other.session_id
            or spec.execution_id == other.execution_id
            or (
                spec.agent_id is not None
                and other.agent_id is not None
                and spec.agent_id == other.agent_id
            )
            or spec.workspace.is_relative_to(other.workspace)
            or other.workspace.is_relative_to(spec.workspace)
        ):
            raise ValueError("environment_lease_overlap")
        if (
            spec.provider is not None
            and other.provider is not None
            and (
                spec.provider.state.is_relative_to(other.provider.state)
                or other.provider.state.is_relative_to(spec.provider.state)
            )
        ):
            raise ValueError("environment_lease_overlap")


def _environments(
    entries: Any,
    worker: FleetWorker,
    protected: tuple[Path, ...],
    provider: ProviderConfiguration | None = None,
    toolchain: ContainerToolchain | None = None,
) -> tuple[tuple[str, ContainerSpec], ...]:
    if not isinstance(entries, list) or not 1 <= len(entries) <= worker.capacity:
        raise ValueError("invalid_environment_capacity")
    environments: list[tuple[str, ContainerSpec]] = []
    for entry in entries:
        identity = entry["environmentId"]
        spec = ContainerSpec.from_document(entry["spec"])
        if spec.toolchain is not None:
            raise ValueError("invalid_toolchain_document")
        if toolchain is not None:
            spec = replace(spec, toolchain=toolchain)
        if any(character in str(spec.workspace) for character in (",", "\n", "\r")):
            raise ValueError("unsupported_container_workspace")
        _validate_runtime_assignment(identity, spec, worker)
        if provider is None:
            if "agentId" in entry:
                raise ValueError("provider_agent_without_provider")
        else:
            agent_id = entry.get("agentId")
            if not isinstance(agent_id, str) or not _IDENTITY.fullmatch(agent_id):
                raise ValueError("invalid_agent_identity")
            spec = replace(spec, provider=_agent_provider(provider, agent_id, spec.workspace))
        if any(
            spec.workspace.is_relative_to(root) or root.is_relative_to(spec.workspace)
            for root in protected
        ):
            raise ValueError("runtime_authority_overlap")
        _validate_environment_lease(identity, spec, environments)
        environments.append((identity, spec))
    return tuple(environments)


@dataclass(frozen=True)
class RuntimeConfiguration:
    """Describe one fixed local resource inventory, with no command authority."""

    supervisor_state: Path
    engine_executable: Path
    engine_socket: Path
    engine_home: Path
    attachment_program: Path
    protected_roots: tuple[Path, ...]
    environments: tuple[tuple[str, ContainerSpec], ...]
    provider: ProviderConfiguration | None = None
    toolchain: ContainerToolchain | None = None

    @classmethod
    def load(  # noqa: C901 - one complete private inventory is checked in order
        cls, path: Path, worker: FleetWorker
    ) -> RuntimeConfiguration:
        """Validate the complete private inventory before any engine effect."""
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_size > 1024 * 1024
            ):
                raise ValueError("runtime_configuration_must_be_private")
            raw = stream.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("runtime_configuration_limit")
        value = json.loads(raw)
        if not isinstance(value, dict) or value.get("schema") not in {
            "hi/fleet/contained-runtime/v1",
            "hi/fleet/contained-runtime/v2",
        }:
            raise ValueError("unsupported_runtime_configuration")
        provider = (
            None
            if value["schema"] == "hi/fleet/contained-runtime/v1"
            else ProviderConfiguration.load(value.get("provider"))
        )
        if value["schema"] == "hi/fleet/contained-runtime/v1" and "provider" in value:
            raise ValueError("unsupported_runtime_configuration")
        toolchain = None
        if "toolchain" in value:
            declaration = value["toolchain"]
            if (
                isinstance(declaration, dict)
                and isinstance(declaration.get("interpreter"), str)
                and Path(declaration["interpreter"]).is_absolute()
            ):
                raise ValueError("invalid_toolchain_document")
            toolchain = ContainerToolchain.from_document(declaration)
        supervisor_state = _private_root(value["supervisorState"])
        engine = value["engine"]
        engine_executable = _path(engine["executable"]).resolve(strict=True)
        engine_socket = _path(engine["socket"])
        engine_home = _private_root(engine["home"])
        program = _path(value["attachmentProgram"])
        program_target = program.resolve(strict=True)
        program_info = program_target.stat()
        if not stat.S_ISREG(program_info.st_mode) or not os.access(program_target, os.X_OK):
            raise ValueError("runtime_attachment_program_untrusted")
        authorities = value["authorityRoots"]
        if not isinstance(authorities, dict) or set(authorities) != {
            "controller",
            "gateway",
            "spool",
        }:
            raise ValueError("runtime_authority_inventory_required")
        protected: tuple[Path, ...] = (
            worker.codex_home,
            worker.journal.directory.resolve(),
            supervisor_state,
            engine_home,
            engine_socket.parent.resolve(strict=True),
            engine_executable,
            program.parent.resolve(strict=True) / program.name,
            program_target,
            _private_root(str(path.absolute().parent)),
            *(_private_root(root) for root in authorities.values()),
        )
        if provider is not None:
            provider_paths = (
                provider.state_root,
                provider.installation,
                *provider.config_files,
                *provider.credential_files,
                *(mount.source for mount in provider.mounts),
            )
            for path in provider_paths:
                for root in protected:
                    if not path.is_relative_to(root):
                        if path == provider.state_root and root.is_relative_to(path):
                            raise ValueError("runtime_authority_overlap")
                        continue
                    # A read-only provider mount of the exact helper executable
                    # is not a writable authority grant.
                    if root.is_file() and path == root:
                        continue
                    raise ValueError("runtime_authority_overlap")
            protected = (*protected, *provider_paths)
        if toolchain is not None:
            if any(
                toolchain.root.is_relative_to(root) or root.is_relative_to(toolchain.root)
                for root in protected
            ):
                raise ValueError("runtime_authority_overlap")
            protected = (*protected, toolchain.root)
        environments = _environments(value["environments"], worker, protected, provider, toolchain)
        if provider is not None and len(environments) != 1:
            raise ValueError("provider_container_requires_one_agent")
        return cls(
            supervisor_state=supervisor_state,
            engine_executable=engine_executable,
            engine_socket=engine_socket,
            engine_home=engine_home,
            attachment_program=program,
            protected_roots=protected,
            environments=environments,
            provider=provider,
            toolchain=toolchain,
        )


class ContainedRuntime:
    """Keep attachment owners alive until the shared worker stops."""

    def __init__(self, worker: FleetWorker, configuration_path: Path) -> None:
        """Retain an unstarted worker without acquiring container resources."""
        self.worker = worker
        self.configuration_path = configuration_path
        self.engine: podman.PodmanEngine | None = None
        self.supervisor: ContainedExecSupervisor | None = None
        self.endpoints: list[AttachmentEndpoint] = []
        self.threads: list[threading.Thread] = []
        self.failures: list[BaseException] = []
        self._closed = False

    def _retained_leases(self, config: RuntimeConfiguration) -> list[dict[str, Any]]:
        if self.supervisor is None or self.engine is None:
            raise RuntimeError("contained_runtime_not_prepared")
        retained = [
            self.supervisor.reconcile(lease["leaseId"]) for lease in self.supervisor.inventory()
        ]
        registry = self.worker.codex_home / "environments.toml"
        if not retained:
            if registry.exists() or registry.is_symlink():
                raise ValueError("environment_configuration_without_leases")
            return []
        if len(retained) != len(config.environments):
            raise RuntimeError("contained_runtime_restart_requires_reconciliation")
        by_session = {item["spec"]["sessionId"]: item for item in retained}
        current_identity = self.engine.identity()
        engine_identity = {
            **current_identity,
            "executionProfile": current_identity.get("executionProfile", "keep-id-cgroups"),
        }
        ordered = []
        for _identity, spec in config.environments:
            lease = by_session.get(spec.session_id)
            retained_engine = (
                None
                if lease is None
                else {
                    **lease["engine"],
                    "executionProfile": lease["engine"].get("executionProfile", "keep-id-cgroups"),
                }
            )
            if (
                lease is None
                or lease["phase"] != "created"
                or lease["spec"] != spec.document()
                or retained_engine != engine_identity
            ):
                raise RuntimeError("contained_runtime_restart_requires_reconciliation")
            ordered.append(lease)
        return ordered

    def _serve(self, endpoint: AttachmentEndpoint) -> None:
        try:
            endpoint.serve_once()
        except BaseException as error:
            self.failures.append(error)

    def start(self) -> None:
        """Start fixed attachment loops before the one provider runtime."""
        self.worker.preflight()
        config = RuntimeConfiguration.load(self.configuration_path, self.worker)
        provider_version = (
            None
            if config.provider is None
            else _measure_provider(config.provider, self.worker.codex_home)
        )
        if config.toolchain is not None:
            _measure_toolchain(config.toolchain, self.worker.codex_home)
        self.engine = podman.PodmanEngine(
            executable=config.engine_executable,
            socket_path=config.engine_socket,
            home=config.engine_home,
        )
        self.supervisor = ContainedExecSupervisor(
            config.supervisor_state,
            self.engine,
            podman.LinuxKernel(),
            protected_roots=config.protected_roots,
        )
        retained = self._retained_leases(config)
        leases = []
        for index, (identity, spec) in enumerate(config.environments):
            lease = retained[index] if retained else self.supervisor.create(spec)
            endpoint = AttachmentEndpoint(self.supervisor, lease["leaseId"])
            self.endpoints.append(endpoint)
            thread = threading.Thread(target=self._serve, args=(endpoint,), daemon=True)
            self.threads.append(thread)
            thread.start()
            deadline = time.monotonic() + _READY_TIMEOUT
            while not endpoint.ready.wait(0.01):
                if not thread.is_alive() or time.monotonic() >= deadline:
                    raise RuntimeError("attachment_server_not_ready")
            if not thread.is_alive() or self.failures:
                raise RuntimeError("attachment_server_not_ready")
            leases.append(
                EnvironmentLease.from_endpoint(endpoint, identity, config.attachment_program)
            )
        self.worker.environment_registry = EnvironmentRegistry(self.worker.codex_home, leases)
        self.worker.containment_supervisor = self.supervisor
        self.worker.toolchain = config.toolchain
        if config.provider is not None:
            if len(self.endpoints) != 1:
                raise ValueError("provider_container_requires_one_agent")
            endpoint = self.endpoints[0]
            self.worker.provider = CodexAppServer(
                [
                    str(config.attachment_program),
                    "-m",
                    "hephaestus.fleet.attachment",
                    "--socket",
                    str(endpoint.path),
                    "--lease-id",
                    endpoint.lease_id,
                    "--binding-digest",
                    endpoint.binding_digest,
                ],
                self.worker.codex_home,
                transport=True,
                version=provider_version,
            )
            self.worker.provider_container = True
        self.worker.start()

    def close(self) -> None:
        """Close acquired resources and retain all container disposal decisions."""
        if self._closed:
            return
        failures: list[BaseException] = []
        _close(self.worker.close, failures)
        for endpoint in self.endpoints:
            _close(endpoint.close, failures)
        deadline = time.monotonic() + _JOIN_TIMEOUT
        for thread in self.threads:
            if thread.ident is not None:
                thread.join(timeout=max(0, deadline - time.monotonic()))
        if any(thread.is_alive() for thread in self.threads):
            # A serving thread can still append a supervisor receipt. Keep its
            # writer and engine owned until this process stops or close retries.
            failures.append(RuntimeError("attachment_shutdown_requires_reconciliation"))
        else:
            engine_closed = self.engine is None or _close(self.engine.close, failures)
            if engine_closed:
                self._closed = self.supervisor is None or _close(self.supervisor.close, failures)
        failures.extend(self.failures)
        if failures:
            raise BaseExceptionGroup("contained_runtime_cleanup_failed", failures)
