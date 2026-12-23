"""Own contained exec-server lifecycle without authorizing Fleet model execution."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path, PurePosixPath
from typing import Any, cast

from hephaestus.fleet.journal import WorkerJournal

# These paths belong to the container mount namespace, not host temporary storage.
_CONTAINER_SCRATCH = str(PurePosixPath("/") / "tmp")
CONTAINER_WORKSPACE = "/workspace"
CONTAINER_TOOLCHAIN_ROOT = "/opt/toolchain"
CONTAINER_CODEX_HOME = "/home/agent/.codex"
# The managed Codex sandbox exposes /usr read-only. Keep the provider installation
# under /usr so sandboxed commands can execute the measured Codex binary.
CONTAINER_CODEX_BIN = "/usr/local/lib/codex"
PROVIDER_APP_SERVER_ARGS = [
    "app-server",
    "--listen",
    "stdio://",
    "--disable",
    "multi_agent",
    "--disable",
    "multi_agent_v2",
    "-c",
    "agents.enabled=false",
    "-c",
    'cli_auth_credentials_store="file"',
]
SELINUX_TOOL_TYPE = "container_userns_t"
SINGLE_ID_CAPABILITIES = ("SYS_ADMIN", "SETUID", "SETGID", "SETFCAP")
SINGLE_ID_SANDBOX_ARGS = ("--linux-sandbox-pid-namespace", "inherit")
TOOL_ENVIRONMENT = {
    "HOME": "/workspace/.fleet-runtime/home",
    "XDG_CONFIG_HOME": "/workspace/.fleet-runtime/xdg/config",
    "XDG_CACHE_HOME": "/workspace/.fleet-runtime/xdg/cache",
    "XDG_DATA_HOME": "/workspace/.fleet-runtime/xdg/data",
    "TMPDIR": _CONTAINER_SCRATCH,
    "TMP": _CONTAINER_SCRATCH,
    "TEMP": _CONTAINER_SCRATCH,
    "PATH": "/usr/bin:/bin",
    "SHELL": "/bin/sh",
    "LANG": "C.UTF-8",
    "TOKIO_WORKER_THREADS": "2",
    "HOSTNAME": "fleet-tool",
}
AGENT_ENVIRONMENT = {
    "HOME": "/workspace/.fleet-runtime/home",
    "CODEX_HOME": CONTAINER_CODEX_HOME,
    "XDG_CONFIG_HOME": "/workspace/.fleet-runtime/xdg/config",
    "XDG_CACHE_HOME": "/workspace/.fleet-runtime/xdg/cache",
    "XDG_DATA_HOME": "/workspace/.fleet-runtime/xdg/data",
    "TMPDIR": _CONTAINER_SCRATCH,
    "TMP": _CONTAINER_SCRATCH,
    "TEMP": _CONTAINER_SCRATCH,
    "PATH": "/usr/bin:/bin",
    "SHELL": "/bin/sh",
    "LANG": "C.UTF-8",
    "TOKIO_WORKER_THREADS": "2",
    "HOSTNAME": "fleet-agent",
}
_HISTORY_NAMES = frozenset(
    {
        "sessions",
        "history.jsonl",
        "session_index.jsonl",
        "shell_snapshots",
        "thread-writer-locks",
        "app-server-control",
        "app-server-daemon",
    }
)
_HISTORY_PREFIXES = ("state_", "logs_", "thread_history_", "goals_", "memories_", "queue_")
_TOOLCHAIN_EXCLUDED_NAMES = _HISTORY_NAMES | {".cache", "history", "confidential"}
_TOOLCHAIN_PATH_DELIMITERS = (":", ",", "\n", "\r")


def _reject_history_path(path: Path) -> None:
    """Reject global session or history material from an agent mount."""
    if any(name in _HISTORY_NAMES for name in path.parts):
        raise ValueError("provider_history_mount_rejected")
    if any(name.startswith(_HISTORY_PREFIXES) for name in (path.name,)):
        raise ValueError("provider_history_mount_rejected")


def _reject_toolchain_delimiters(path: Path, error: str) -> None:
    """Keep toolchain paths out of PATH, mount grammar, and parent traversal."""
    if ".." in path.parts or any(
        character in str(path) for character in _TOOLCHAIN_PATH_DELIMITERS
    ):
        raise ValueError(error)


def _reject_toolchain_private_path(path: Path, error: str = "invalid_toolchain_root") -> None:
    """Reject agent state or confidential content below a toolchain root."""
    for name in path.parts:
        lowered = name.lower()
        if lowered in _TOOLCHAIN_EXCLUDED_NAMES or lowered.startswith(_HISTORY_PREFIXES):
            raise ValueError(error)


def _validate_toolchain_descendants(root: Path, interpreter: Path, uv: Path) -> None:
    """Permit only the declared executables and their real parent directories."""
    allowed_files = {interpreter, uv}
    allowed_directories = {root}
    for executable in allowed_files:
        allowed_directories.update(
            parent for parent in executable.parents if parent.is_relative_to(root)
        )

    def raise_walk_error(error: OSError) -> None:
        raise error

    try:
        for current, directories, files in os.walk(
            root, topdown=True, onerror=raise_walk_error, followlinks=False
        ):
            for name in directories:
                descendant = Path(current) / name
                if (
                    descendant not in allowed_directories
                    or descendant.resolve(strict=True) not in allowed_directories
                ):
                    raise ValueError("invalid_toolchain_root")
            for name in files:
                descendant = Path(current) / name
                if (
                    descendant not in allowed_files
                    or descendant.resolve(strict=True) not in allowed_files
                ):
                    raise ValueError("invalid_toolchain_root")
    except OSError as error:
        raise ValueError("invalid_toolchain_root") from error


def provider_file_is_trusted(info: os.stat_result) -> bool:
    """Accept an owner file that only the owner's primary group may write."""
    return (
        info.st_uid == os.getuid()
        and info.st_mode & 0o002 == 0
        and (info.st_mode & 0o020 == 0 or info.st_gid == os.getgid())
    )


def _container_destination(value: str) -> str:
    """Return a canonical absolute container path without traversal."""
    if not isinstance(value, str) or not value.startswith("/"):
        raise ValueError("invalid_container_destination")
    if any(character in value for character in (",", "\n", "\r")):
        raise ValueError("invalid_container_destination")
    parts = value.split("/")
    if any(part in {"..", "."} for part in parts) or "//" in value:
        raise ValueError("invalid_container_destination")
    if value == "/" or value.endswith("/"):
        raise ValueError("invalid_container_destination")
    return value


def _private_selinux_label(value: Any, prefix: str) -> str:
    if not isinstance(value, str):
        raise ValueError("container_policy_mismatch")
    match = re.fullmatch(re.escape(prefix) + r":s0:c([0-9]{1,4})([,.])c([0-9]{1,4})", value)
    if match is None:
        raise ValueError("container_policy_mismatch")
    first, second = int(match[1]), int(match[3])
    if first == second or max(first, second) >= 1024 or (match[2] == "." and second != first + 1):
        raise ValueError("container_policy_mismatch")
    return f"{prefix}:s0:c{min(first, second)},c{max(first, second)}"


def container_selinux_labels(snapshot: dict[str, Any], required: bool) -> tuple[str, str] | None:
    """Require the supported process domain and matching private Podman MCS pair."""
    process, mount = snapshot.get("ProcessLabel"), snapshot.get("MountLabel")
    if not required:
        if process not in (None, "") or mount not in (None, ""):
            raise ValueError("container_policy_mismatch")
        return None
    process = _private_selinux_label(process, f"system_u:system_r:{SELINUX_TOOL_TYPE}")
    mount = _private_selinux_label(mount, "system_u:object_r:container_file_t")
    if process.split(":", 3)[3] != mount.split(":", 3)[3]:
        raise ValueError("container_policy_mismatch")
    return process, mount


def _expected_environment(entries: Any, expected: dict[str, str]) -> bool:
    if not isinstance(entries, list) or len(entries) != len(expected):
        return False
    values = {}
    for entry in entries:
        if not isinstance(entry, str) or "=" not in entry:
            return False
        name, value = entry.split("=", 1)
        if name in values:
            return False
        values[name] = value
    return values == expected


def _expected_scratch(value: Any) -> bool:
    if not isinstance(value, dict) or set(value) != {_CONTAINER_SCRATCH}:
        return False
    if not isinstance(value[_CONTAINER_SCRATCH], str):
        return False
    options = value[_CONTAINER_SCRATCH].split(",")
    required = {"rw", "nosuid", "nodev", "noexec", "size=64m", "mode=1777"}
    return (
        len(set(options)) == len(options)
        and required <= set(options)
        and set(options) <= required | {"rprivate", "tmpcopyup"}
    )


def _expected_userns(host: dict[str, Any], config: dict[str, Any], profile: str) -> bool:
    if profile.startswith("single-id-"):
        return host.get("UsernsMode") == ""
    selected = "keep-id"
    if host.get("UsernsMode") == selected:
        return True
    if (
        host.get("UsernsMode") != "private"
        or config.get("Annotations", {}).get("io.podman.annotations.userns") != selected
    ):
        return False
    mappings = host.get("IDMappings", {})
    for name, identity in (("UidMap", os.getuid()), ("GidMap", os.getgid())):
        values = mappings.get(name)
        if (
            not isinstance(values, list)
            or len(values) != 3
            or values[:2] != [f"0:1:{identity}", f"{identity}:0:1"]
            or not isinstance(values[2], str)
            or re.fullmatch(rf"{identity + 1}:{identity + 1}:[1-9][0-9]{{0,9}}", values[2]) is None
        ):
            return False
    return True


def _expected_capabilities(snapshot: dict[str, Any], host: dict[str, Any], profile: str) -> bool:
    """Accept no added capabilities normally and the measured nested-sandbox set in fallback."""
    expected = (
        {f"CAP_{name}" for name in SINGLE_ID_CAPABILITIES}
        if profile.startswith("single-id-")
        else set()
    )
    added = host.get("CapAdd")
    normalized = (
        {
            value if value.startswith("CAP_") else f"CAP_{value}"
            for value in added
            if isinstance(value, str)
        }
        if isinstance(added, list)
        else set()
    )
    if (
        not isinstance(added, list)
        or len(normalized) != len(added)
        or not normalized.issubset(expected)
    ):
        return False
    effective = snapshot.get("EffectiveCaps", [])
    if isinstance(effective, list):
        return not effective or set(effective) == expected
    # Podman can omit capability data even for running containers. This validates
    # the requested drop policy only; active attachment always needs kernel proof.
    dropped = host.get("CapDrop")
    known_default_caps = {
        "CAP_CHOWN",
        "CAP_DAC_OVERRIDE",
        "CAP_FOWNER",
        "CAP_FSETID",
        "CAP_KILL",
        "CAP_NET_BIND_SERVICE",
        "CAP_SETFCAP",
        "CAP_SETGID",
        "CAP_SETPCAP",
        "CAP_SETUID",
        "CAP_SYS_CHROOT",
    }
    return (
        effective is None
        and isinstance(dropped, list)
        and all(isinstance(value, str) for value in dropped)
        and (dropped == ["ALL"] or set(dropped) == known_default_caps)
    )


@dataclass(frozen=True)
class ProviderMount:
    """Bind one selected host file or directory read-only into the agent home."""

    source: Path
    destination: str

    def __post_init__(self) -> None:
        """Reject implicit, mutable, or history-bearing provider mounts."""
        if not self.source.is_absolute():
            raise ValueError("provider_mount_must_be_absolute")
        if self.source.is_symlink():
            raise ValueError("provider_mount_symlink")
        resolved = self.source.resolve(strict=True)
        if not resolved.is_file() and not resolved.is_dir():
            raise ValueError("provider_mount_missing")
        _reject_history_path(resolved)
        if not provider_file_is_trusted(resolved.stat()):
            raise ValueError("provider_mount_not_private")
        object.__setattr__(self, "source", resolved)
        object.__setattr__(self, "destination", _container_destination(self.destination))

    def document(self) -> dict[str, Any]:
        """Return one read-only mount with no writable selector."""
        return {"source": str(self.source), "destination": self.destination}

    @classmethod
    def from_document(cls, value: Any) -> ProviderMount:
        """Revalidate a retained read-only mount."""
        if not isinstance(value, dict) or set(value) != {"source", "destination"}:
            raise ValueError("invalid_provider_mount")
        return cls(Path(value["source"]), value["destination"])


@dataclass(frozen=True)
class ContainerProvider:
    """Bind one agent to its persistent Codex home and host installation."""

    agent_id: str
    state: Path
    installation: Path
    executable: str
    mounts: tuple[ProviderMount, ...] = ()

    def __post_init__(self) -> None:
        """Reject cross-agent state, writable configuration, and global history."""
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", self.agent_id):
            raise ValueError("invalid_agent_identity")
        if not self.state.is_absolute() or self.state.is_symlink():
            raise ValueError("invalid_agent_state")
        state = self.state.resolve(strict=True)
        info = state.stat()
        if (
            self.state.name != self.agent_id
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("invalid_agent_state")
        object.__setattr__(self, "state", state)
        if not self.installation.is_absolute() or self.installation.is_symlink():
            raise ValueError("invalid_provider_installation")
        installation = self.installation.resolve(strict=True)
        if not installation.is_dir():
            raise ValueError("invalid_provider_installation")
        object.__setattr__(self, "installation", installation)
        executable = PurePosixPath(self.executable)
        if (
            executable.parent != PurePosixPath(CONTAINER_CODEX_BIN)
            or not executable.name
            or executable.name in {".", ".."}
        ):
            raise ValueError("invalid_provider_executable")
        if state.is_relative_to(installation) or installation.is_relative_to(state):
            raise ValueError("provider_state_overlap")
        destinations: set[str] = set()
        for mount in self.mounts:
            if mount.destination in destinations:
                raise ValueError("duplicate_provider_mount")
            destinations.add(mount.destination)
            if (
                mount.destination
                in {
                    CONTAINER_CODEX_HOME,
                    CONTAINER_CODEX_BIN,
                    CONTAINER_WORKSPACE,
                    CONTAINER_TOOLCHAIN_ROOT,
                }
                or mount.destination.startswith(CONTAINER_CODEX_BIN + "/")
                or mount.destination.startswith(CONTAINER_WORKSPACE + "/")
                or mount.destination.startswith(CONTAINER_TOOLCHAIN_ROOT + "/")
                or CONTAINER_TOOLCHAIN_ROOT.startswith(mount.destination + "/")
                or mount.source.is_relative_to(state)
                or state.is_relative_to(mount.source)
            ):
                raise ValueError("invalid_provider_mount_destination")

    def document(self) -> dict[str, Any]:
        """Return bounded provider ownership metadata."""
        return {
            "agentId": self.agent_id,
            "state": str(self.state),
            "installation": str(self.installation),
            "executable": self.executable,
            "mounts": [mount.document() for mount in self.mounts],
        }

    @classmethod
    def from_document(cls, value: Any) -> ContainerProvider:
        """Revalidate a retained provider identity before an engine operation."""
        if not isinstance(value, dict) or set(value) != {
            "agentId",
            "state",
            "installation",
            "executable",
            "mounts",
        }:
            raise ValueError("invalid_provider_document")
        mounts = value["mounts"]
        if not isinstance(mounts, list):
            raise ValueError("invalid_provider_document")
        return cls(
            agent_id=value["agentId"],
            state=Path(value["state"]),
            installation=Path(value["installation"]),
            executable=value["executable"],
            mounts=tuple(ProviderMount.from_document(mount) for mount in mounts),
        )


def _container_toolchain_bin(root: Path, interpreter: Path) -> str:
    """Map the resolved interpreter directory into the fixed toolchain mount."""
    _reject_toolchain_delimiters(root, "invalid_toolchain_root")
    _reject_toolchain_delimiters(interpreter, "invalid_toolchain_interpreter")
    container_bin = str(
        PurePosixPath(CONTAINER_TOOLCHAIN_ROOT) / interpreter.relative_to(root).parent
    )
    _reject_toolchain_delimiters(Path(container_bin), "invalid_toolchain_interpreter")
    return container_bin


@dataclass(frozen=True)
class ContainerToolchain:
    """Expose one trusted host Python interpreter and adjacent uv read-only."""

    root: Path
    interpreter: Path

    def __post_init__(self) -> None:
        """Resolve and validate every executable below a non-home root."""
        _reject_toolchain_delimiters(self.root, "invalid_toolchain_root")
        _reject_toolchain_delimiters(self.interpreter, "invalid_toolchain_interpreter")
        if not self.root.is_absolute() or self.root.is_symlink():
            raise ValueError("invalid_toolchain_root")
        try:
            root = self.root.resolve(strict=True)
            info = root.stat()
        except OSError as error:
            raise ValueError("invalid_toolchain_root") from error
        home = Path.home().resolve(strict=True)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or root.is_relative_to(home)
            or home.is_relative_to(root)
        ):
            raise ValueError("invalid_toolchain_root")
        _reject_toolchain_delimiters(root, "invalid_toolchain_root")
        _reject_toolchain_private_path(root)
        object.__setattr__(self, "root", root)

        candidate = self.interpreter if self.interpreter.is_absolute() else root / self.interpreter
        try:
            interpreter = candidate.resolve(strict=True)
            info = interpreter.stat()
        except OSError as error:
            raise ValueError("invalid_toolchain_interpreter") from error
        if (
            interpreter.name != "python3.13"
            or not interpreter.is_relative_to(root)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or not os.access(interpreter, os.X_OK)
        ):
            raise ValueError("invalid_toolchain_interpreter")
        _reject_toolchain_delimiters(interpreter, "invalid_toolchain_interpreter")
        _reject_toolchain_private_path(interpreter, "invalid_toolchain_interpreter")
        object.__setattr__(self, "interpreter", interpreter)

        try:
            uv = self.uv.resolve(strict=True)
            info = uv.stat()
        except OSError as error:
            raise ValueError("invalid_toolchain_uv") from error
        if (
            not uv.is_relative_to(root)
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o022
            or not os.access(uv, os.X_OK)
        ):
            raise ValueError("invalid_toolchain_uv")
        _reject_toolchain_delimiters(uv, "invalid_toolchain_uv")
        _reject_toolchain_private_path(uv, "invalid_toolchain_uv")
        _validate_toolchain_descendants(root, interpreter, uv)
        _container_toolchain_bin(root, interpreter)

    @property
    def uv(self) -> Path:
        """Return uv beside the resolved interpreter."""
        return self.interpreter.parent / "uv"

    @property
    def container_bin(self) -> str:
        """Return the container directory that exposes both executables."""
        return _container_toolchain_bin(self.root, self.interpreter)

    def document(self) -> dict[str, str]:
        """Serialize the resolved host paths for retained-lease validation."""
        return {"root": str(self.root), "interpreter": str(self.interpreter)}

    @classmethod
    def from_document(cls, value: Any) -> ContainerToolchain:
        """Parse and revalidate one retained toolchain document."""
        if (
            not isinstance(value, dict)
            or set(value) != {"root", "interpreter"}
            or not isinstance(value["root"], str)
            or not isinstance(value["interpreter"], str)
        ):
            raise ValueError("invalid_toolchain_document")
        return cls(Path(value["root"]), Path(value["interpreter"]))


def container_environment(
    base: dict[str, str], toolchain: ContainerToolchain | dict[str, Any] | None
) -> dict[str, str]:
    """Return an independent finite environment with an optional toolchain PATH."""
    environment = dict(base)
    if toolchain is None:
        return environment
    container_bin = (
        toolchain.container_bin
        if isinstance(toolchain, ContainerToolchain)
        else _container_toolchain_bin(Path(toolchain["root"]), Path(toolchain["interpreter"]))
    )
    environment["PATH"] = container_bin + ":" + environment["PATH"]
    return environment


@dataclass(frozen=True)
class ContainerSpec:
    """Bind an execution to one source mount and a fixed resource budget."""

    worker_id: str
    session_id: str
    execution_id: str
    generation: int
    workspace: Path
    image_digest: str
    cpus: int
    memory_bytes: int
    pids_limit: int
    provider: ContainerProvider | None = None
    toolchain: ContainerToolchain | None = None

    def __post_init__(self) -> None:
        """Reject ambiguous owners, image tags, and unbounded resource requests."""
        for value in (self.worker_id, self.session_id, self.execution_id):
            if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value):
                raise ValueError("invalid_container_owner")
        for budget, low, high in (
            (self.generation, 1, 2**31 - 1),
            (self.cpus, 1, 72),
            (self.memory_bytes, 64 * 1024**2, 288 * 1024**3),
            (self.pids_limit, 32, 4096),
        ):
            if type(budget) is not int or not low <= budget <= high:
                raise ValueError("invalid_container_budget")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image_digest):
            raise ValueError("immutable_container_image_required")
        if self.workspace.is_symlink() or not self.workspace.is_dir():
            raise ValueError("invalid_container_workspace")
        workspace = self.workspace.resolve(strict=True)
        object.__setattr__(self, "workspace", workspace)
        if self.provider is not None and any(
            path.is_relative_to(workspace) or workspace.is_relative_to(path)
            for path in (self.provider.state, self.provider.installation)
        ):
            raise ValueError("provider_workspace_overlap")
        if self.toolchain is not None and (
            self.toolchain.root.is_relative_to(workspace)
            or workspace.is_relative_to(self.toolchain.root)
        ):
            raise ValueError("toolchain_workspace_overlap")

    @property
    def agent_id(self) -> str | None:
        """Return the selected agent identity for a provider container."""
        return None if self.provider is None else self.provider.agent_id

    def document(self) -> dict[str, Any]:
        """Return bounded ownership metadata for private durable storage."""
        value = {
            "workerId": self.worker_id,
            "sessionId": self.session_id,
            "executionId": self.execution_id,
            "generation": self.generation,
            "workspace": str(self.workspace),
            "imageDigest": self.image_digest,
            "cpus": self.cpus,
            "memoryBytes": self.memory_bytes,
            "pidsLimit": self.pids_limit,
        }
        if self.provider is not None:
            value["provider"] = self.provider.document()
        if self.toolchain is not None:
            value["toolchain"] = self.toolchain.document()
        return value

    @classmethod
    def from_document(cls, value: dict[str, Any]) -> ContainerSpec:
        """Revalidate retained ownership before an engine operation."""
        provider = value.get("provider")
        toolchain = value.get("toolchain")
        return cls(
            worker_id=value["workerId"],
            session_id=value["sessionId"],
            execution_id=value["executionId"],
            generation=value["generation"],
            workspace=Path(value["workspace"]),
            image_digest=value["imageDigest"],
            cpus=value["cpus"],
            memory_bytes=value["memoryBytes"],
            pids_limit=value["pidsLimit"],
            provider=None if provider is None else ContainerProvider.from_document(provider),
            toolchain=None if toolchain is None else ContainerToolchain.from_document(toolchain),
        )


def _expected_mounts(spec: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every mount the selected topology requires and nothing else."""
    mounts = [
        {
            "Type": "bind",
            "Source": spec["workspace"],
            "Destination": CONTAINER_WORKSPACE,
            "RW": True,
        }
    ]
    toolchain = spec.get("toolchain")
    if toolchain is not None:
        mounts.append(
            {
                "Type": "bind",
                "Source": toolchain["root"],
                "Destination": CONTAINER_TOOLCHAIN_ROOT,
                "RW": False,
            }
        )
    provider = spec.get("provider")
    if provider is None:
        return mounts
    mounts.append(
        {
            "Type": "bind",
            "Source": provider["state"],
            "Destination": CONTAINER_CODEX_HOME,
            "RW": True,
        }
    )
    mounts.append(
        {
            "Type": "bind",
            "Source": provider["installation"],
            "Destination": CONTAINER_CODEX_BIN,
            "RW": False,
        }
    )
    mounts.extend(
        {
            "Type": "bind",
            "Source": mount["source"],
            "Destination": mount["destination"],
            "RW": False,
        }
        for mount in provider["mounts"]
    )
    return mounts


def _mounts_match(actual: Any, expected: list[dict[str, Any]]) -> bool:
    if not isinstance(actual, list) or len(actual) != len(expected):
        return False

    def identity(mount: Any) -> tuple[Any, Any, Any, bool] | None:
        if not isinstance(mount, dict):
            return None
        return (
            mount.get("Type"),
            mount.get("Source"),
            mount.get("Destination"),
            mount.get("RW") is True,
        )

    actual_values = [identity(mount) for mount in actual]
    expected_values = [identity(mount) for mount in expected]
    return (
        None not in actual_values
        and None not in expected_values
        and set(actual_values) == set(expected_values)
    )


def _provider_configuration(
    spec: dict[str, Any], profile: str = "keep-id-cgroups"
) -> tuple[list[str], list[str], dict[str, str], str]:
    """Return the entrypoint, arguments, environment, and hostname for one spec."""
    provider = spec.get("provider")
    base = TOOL_ENVIRONMENT if provider is None else AGENT_ENVIRONMENT
    environment = container_environment(base, spec.get("toolchain"))
    if provider is None:
        command = ["exec-server", "--listen", "stdio"]
        if profile.startswith("single-id-"):
            command.extend(SINGLE_ID_SANDBOX_ARGS)
        return (
            ["/opt/codex-bin/codex"],
            command,
            environment,
            base["HOSTNAME"],
        )
    return (
        [provider["executable"]],
        list(PROVIDER_APP_SERVER_ARGS),
        environment,
        base["HOSTNAME"],
    )


def validate_container(snapshot: dict[str, Any], lease: dict[str, Any]) -> None:
    """Check actual engine state against the complete owned boundary policy."""
    spec = lease["spec"]
    config = snapshot.get("Config", {})
    host = snapshot.get("HostConfig", {})
    selinux_type = lease["engine"].get("selinuxType")
    profile = lease["engine"].get("executionProfile", "keep-id-cgroups")
    if profile not in {
        "keep-id-cgroups",
        "keep-id-no-cgroups",
        "single-id-cgroups",
        "single-id-no-cgroups",
    }:
        raise ValueError("container_policy_mismatch")
    if selinux_type not in (None, SELINUX_TOOL_TYPE):
        raise ValueError("container_policy_mismatch")
    container_selinux_labels(snapshot, selinux_type is not None)
    security_options = host.get("SecurityOpt", [])
    expected_security_options = {"no-new-privileges"}
    if selinux_type is not None:
        expected_security_options.add("label=type:" + SELINUX_TOOL_TYPE)
    expected = {
        "ReadonlyRootfs": True,
        "Privileged": False,
        "NetworkMode": "slirp4netns",
        "PidMode": "private",
        "IpcMode": "private",
        "CgroupMode": "private",
    }
    if profile in {"keep-id-cgroups", "single-id-cgroups"}:
        expected.update(
            Memory=spec["memoryBytes"],
            MemorySwap=spec["memoryBytes"],
            NanoCpus=spec["cpus"] * 10**9,
            PidsLimit=spec["pidsLimit"],
        )
    else:
        expected.update(Memory=0, MemorySwap=0, NanoCpus=0, PidsLimit=0)
    entrypoint, command, environment, hostname = _provider_configuration(spec, profile)
    checks = [
        all(host.get(key) == value for key, value in expected.items()),
        _expected_userns(host, config, profile),
        snapshot.get("Id") == lease["containerId"],
        snapshot.get("Image") in (spec["imageDigest"], spec["imageDigest"].removeprefix("sha256:")),
        config.get("User")
        == (f"{os.getuid()}:{os.getgid()}" if profile.startswith("keep-id-") else "0:0"),
        config.get("Hostname") == hostname,
        config.get("Entrypoint") in (entrypoint, entrypoint[0]),
        config.get("Cmd") == command,
        config.get("Labels", {}).get("hi.fleet.lease") == lease["leaseId"],
        isinstance(security_options, list)
        and len(security_options) == len(expected_security_options)
        and all(isinstance(value, str) for value in security_options)
        and set(security_options) == expected_security_options,
        _expected_capabilities(snapshot, host, profile),
        not host.get("Devices"),
        not host.get("PortBindings"),
        host.get("PublishAllPorts") is not True,
        host.get("RestartPolicy", {}).get("Name") == "no",
        _expected_environment(config.get("Env"), environment),
        _expected_scratch(host.get("Tmpfs")),
        _mounts_match(snapshot.get("Mounts", []), _expected_mounts(spec)),
    ]
    if not all(checks):
        raise ValueError("container_policy_mismatch")


def _serialized[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    @wraps(method)
    def invoke(*args: P.args, **kwargs: P.kwargs) -> R:
        owner = cast(ContainedExecSupervisor, args[0])
        with owner.operation_lock:
            return method(*args, **kwargs)

    return invoke


class ContainedExecSupervisor:
    """Keep creation, attachment, and causal disposal behind one private writer."""

    def __init__(
        self, state_dir: Path, engine: Any, kernel: Any, *, protected_roots: tuple[Path, ...] = ()
    ) -> None:
        """Load unresolved leases without restarting or removing their containers."""
        requested_roots = tuple(root.resolve(strict=True) for root in protected_roots)
        self.journal = WorkerJournal(state_dir)
        self.operation_lock = threading.RLock()
        self.engine = engine
        self.kernel = kernel
        self.leases: dict[str, dict[str, Any]] = {}
        self.attachments: dict[str, Any] = {}
        try:
            retained_roots: list[str] = []
            for record in self.journal.records:
                if record["kind"] == "containment":
                    self.leases[record["value"]["leaseId"]] = record["value"]
                elif record["kind"] == "containment_authority":
                    retained_roots = record["value"]["protectedRoots"]
            if not isinstance(retained_roots, list) or any(
                not isinstance(root, str) or not Path(root).is_absolute() for root in retained_roots
            ):
                raise ValueError("invalid_protected_roots")
            paths = sorted(
                set(retained_roots)
                | {str(self.journal.directory.resolve()), *(str(root) for root in requested_roots)}
            )
            if len(paths) > 128:
                raise ValueError("protected_root_limit")
            self.protected_roots = tuple(Path(root) for root in paths)
            for lease in self.leases.values():
                if lease["phase"] != "disposed":
                    self._check_workspace(Path(lease["spec"]["workspace"]))
            if paths != retained_roots:
                self.journal.append("containment_authority", {"protectedRoots": paths})
        except BaseException:
            self.journal.close()
            raise

    def _check_workspace(self, workspace: Path) -> None:
        if any(
            root.is_relative_to(workspace) or workspace.is_relative_to(root)
            for root in self.protected_roots
        ):
            raise ValueError("supervisor_storage_overlap")

    def _save(self, lease: dict[str, Any]) -> dict[str, Any]:
        value = json.loads(json.dumps(lease))
        self.journal.append("containment", value)
        self.leases[value["leaseId"]] = value
        return cast(dict[str, Any], json.loads(json.dumps(value)))

    @_serialized
    def inspect(self, lease_id: str) -> dict[str, Any]:
        """Return retained metadata without implying an engine observation."""
        return cast(dict[str, Any], json.loads(json.dumps(self.leases[lease_id])))

    @_serialized
    def inventory(self) -> list[dict[str, Any]]:
        """Return all retained leases, including uncertain and disposed outcomes."""
        return [self.inspect(lease_id) for lease_id in self.leases]

    def _check_context(self, lease: dict[str, Any]) -> None:
        # Leases written before execution profiles existed used the original
        # keep-id/cgroup boundary. Compare that meaning without changing the
        # retained identity or any attachment binding derived from it.
        retained_engine = {
            **lease["engine"],
            "executionProfile": lease["engine"].get("executionProfile", "keep-id-cgroups"),
        }
        current_identity = self.engine.identity()
        current_engine = {
            **current_identity,
            "executionProfile": current_identity.get("executionProfile", "keep-id-cgroups"),
        }
        if current_engine != retained_engine:
            raise ValueError("engine_context_changed")

    def _capture(self, lease: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
        spec = ContainerSpec.from_document(lease["spec"])
        value = self.kernel.capture(
            lease["containerId"],
            snapshot,
            spec,
            lease["engine"].get("executionProfile", "keep-id-cgroups"),
        )
        if (
            not isinstance(value, dict)
            or value.get("containerId") != lease["containerId"]
            or not isinstance(value.get("bootId"), str)
            or not value["bootId"]
            or not isinstance(value.get("cgroupPath"), str)
            or (
                value["cgroupPath"] == ""
                and not lease["engine"].get("executionProfile", "").endswith("-no-cgroups")
            )
            or (
                value["cgroupPath"] != ""
                and f"libpod-{lease['containerId']}.scope" not in Path(value["cgroupPath"]).parts
            )
            or not isinstance(value.get("processes"), list)
            or not 1 <= len(value["processes"]) <= 4096
        ):
            raise ValueError("kernel_observation_invalid")
        for process in value["processes"]:
            if (
                not isinstance(process, dict)
                or type(process.get("pid")) is not int
                or process["pid"] <= 0
                or not isinstance(process.get("startTimeTicks"), str)
                or not process["startTimeTicks"].isdecimal()
            ):
                raise ValueError("kernel_observation_invalid")
        return cast(dict[str, Any], value)

    @_serialized
    def observe_execution(self, lease_id: str, *, active: bool) -> dict[str, Any]:
        """Check the current boundary without starting or disposing of its container."""
        try:
            lease = self.inspect(lease_id)
            if lease["phase"] != ("active" if active else "created"):
                raise ValueError("container_phase_not_ready")
            self._check_context(lease)
            self._check_workspace(ContainerSpec.from_document(lease["spec"]).workspace)
            snapshot = self.engine.inspect(lease["containerId"])
            validate_container(snapshot, lease)
            if snapshot["State"].get("Running") is not active:
                raise ValueError("container_running_state_changed")
            if active:
                current = self._capture(lease, snapshot)
                previous = lease.get("runtime", {})
                if any(
                    previous.get(key) != current[key]
                    for key in ("bootId", "containerId", "cgroupPath")
                ):
                    raise ValueError("kernel_observation_changed")
            return lease
        except (KeyError, TypeError, OSError, RuntimeError) as error:
            raise ValueError("container_observation_unavailable") from error

    @_serialized
    def create(self, spec: ContainerSpec) -> dict[str, Any]:
        """Persist creation intent before requesting an immutable contained endpoint."""
        self._check_workspace(spec.workspace)
        active = [item for item in self.leases.values() if item["phase"] != "disposed"]
        if len(active) >= 24:
            raise ValueError("supervisor_capacity")
        for existing in active:
            other = Path(existing["spec"]["workspace"])
            if (
                spec.session_id == existing["spec"]["sessionId"]
                or spec.workspace.is_relative_to(other)
                or other.is_relative_to(spec.workspace)
            ):
                raise ValueError("container_workspace_owned")
        lease = {
            "schema": "hi/fleet/containment/v1",
            "leaseId": uuid.uuid4().hex,
            "spec": spec.document(),
            "engine": self.engine.identity(),
            "phase": "creating",
            "containerId": None,
        }
        self._save(lease)
        try:
            container_id = self.engine.create(spec, lease["leaseId"])
            if not re.fullmatch(r"[0-9a-f]{64}", container_id):
                raise ValueError("invalid_container_identity")
            lease["containerId"] = container_id
            self._save(lease)
            validate_container(self.engine.inspect(container_id), lease)
        except (OSError, ValueError, RuntimeError):
            self._uncertain(lease, "container_creation_unconfirmed")
            raise
        lease["phase"] = "created"
        return self._save(lease)

    @_serialized
    def start(self, lease_id: str) -> Any:
        """Attach once and record the actual same-host kernel boundary before returning."""
        lease = self.inspect(lease_id)
        if lease["phase"] != "created":
            raise ValueError("container_start_requires_reconciliation")
        self._check_context(lease)
        validate_container(self.engine.inspect(lease["containerId"]), lease)
        lease["phase"] = "starting"
        self._save(lease)
        try:
            attachment = self.engine.attach(lease["containerId"])
            self.attachments[lease_id] = attachment
            deadline = time.monotonic() + 5
            while True:
                snapshot = self.engine.inspect(lease["containerId"])
                validate_container(snapshot, lease)
                if snapshot["State"].get("Running"):
                    break
                if time.monotonic() >= deadline:
                    raise ValueError("container_start_unconfirmed")
                time.sleep(0.05)
            lease["runtime"] = self._capture(lease, snapshot)
        except (OSError, ValueError, RuntimeError):
            self._uncertain(lease, "container_start_unconfirmed")
            raise
        lease["phase"] = "active"
        self._save(lease)
        return attachment

    def _uncertain(self, lease: dict[str, Any], reason: str) -> dict[str, Any]:
        lease["phase"] = "uncertain"
        lease["waitingReason"] = reason
        lease.pop("disposal", None)
        return self._save(lease)

    def _confirm_disposal(self, lease: dict[str, Any]) -> dict[str, Any]:
        before = lease.get("disposalBefore")
        if (
            not before
            or self.engine.exists(lease["containerId"]) is not False
            or self.kernel.absent(before) is not True
        ):
            return self._uncertain(lease, "container_disposal_unconfirmed")
        disposal = {
            "confirmed": True,
            "containerId": lease["containerId"],
            "leaseId": lease["leaseId"],
            "spec": lease["spec"],
            "before": before,
            "observedAt": datetime.now(UTC).isoformat(),
        }
        disposal["digest"] = hashlib.sha256(
            json.dumps(disposal, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        lease["disposal"] = disposal
        lease["phase"] = "disposed"
        lease.pop("waitingReason", None)
        return self._save(lease)

    @_serialized
    def dispose(self, lease_id: str) -> dict[str, Any]:
        """Remove only the owned container and independently observe process/cgroup absence."""
        lease = self.inspect(lease_id)
        if lease["phase"] == "disposed":
            return lease
        try:
            self._check_context(lease)
            snapshot = self.engine.inspect(lease["containerId"])
            validate_container(snapshot, lease)
            current = self._capture(lease, snapshot)
            previous = lease.get("runtime")
            if previous is not None:
                for key in ("bootId", "containerId", "cgroupPath"):
                    if previous[key] != current[key]:
                        raise ValueError("kernel_observation_changed")
                processes = {
                    (item["pid"], item["startTimeTicks"]): item
                    for item in [*previous["processes"], *current["processes"]]
                }
                current["processes"] = [processes[key] for key in sorted(processes)]
            lease["disposalBefore"] = current
            lease["phase"] = "disposing"
            self._save(lease)
            self.engine.remove(lease["containerId"])
            return self._confirm_disposal(lease)
        except (OSError, ValueError, RuntimeError):
            return self._uncertain(lease, "container_disposal_unconfirmed")

    @_serialized
    def reconcile(self, lease_id: str) -> dict[str, Any]:
        """Observe a retained lease after restart without repeating create/start/remove."""
        lease = self.inspect(lease_id)
        if lease["phase"] == "disposed":
            return lease
        try:
            self._check_context(lease)
            if lease.get("disposalBefore"):
                return self._confirm_disposal(lease)
            snapshot = self.engine.inspect(lease["containerId"])
            validate_container(snapshot, lease)
            if lease["phase"] == "created" and not snapshot["State"].get("Running"):
                return lease
        except (OSError, ValueError, RuntimeError):
            pass
        return self._uncertain(lease, "container_restart_requires_reconciliation")

    def close(self) -> None:
        """Release the writer without treating attachment detachment as container disposal."""
        self.journal.close()
