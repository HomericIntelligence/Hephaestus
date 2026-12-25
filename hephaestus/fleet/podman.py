"""Control one explicit Podman context and observe its same-host Linux boundary."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from hephaestus.agents.pi_plugins import ProcessResult, run_bounded_command
from hephaestus.fleet.containment import (
    AGENT_ENVIRONMENT,
    CONTAINER_CODEX_BIN,
    CONTAINER_CODEX_HOME,
    CONTAINER_TOOLCHAIN_ROOT,
    CONTAINER_WORKSPACE,
    PROVIDER_APP_SERVER_ARGS,
    SELINUX_TOOL_TYPE,
    SINGLE_ID_CAPABILITIES,
    SINGLE_ID_SANDBOX_ARGS,
    TOOL_ENVIRONMENT,
    ContainerSpec,
    container_environment,
    container_selinux_labels,
)

_PROC = Path("/proc")
_CGROUP = Path("/sys/fs/cgroup")
_SELINUX_ENFORCE = Path("/sys/fs/selinux/enforce")
_CID = re.compile(r"[0-9a-f]{64}")
_SINGLE_ID_CAPABILITY_MASK = (1 << 6) | (1 << 7) | (1 << 21) | (1 << 31)


def _selinux_enabled() -> bool:
    try:
        enforcing = _read(_SELINUX_ENFORCE)
    except FileNotFoundError:
        return False
    if enforcing != "1":
        raise ValueError("selinux_enforcement_unconfirmed")
    return True


def _root_in_noninitial_userns() -> bool:
    """Return whether uid 0 is confined to a non-initial user namespace."""
    if os.getuid() != 0:
        return False
    try:
        mapping = [
            line.split()
            for line in Path("/proc/self/uid_map").read_text().splitlines()
            if line.strip()
        ]
    except OSError:
        return True
    return mapping != [["0", "0", "4294967295"]]


def _subordinate_ids_available() -> bool:
    """Return whether this launcher can use keep-id without external setup."""
    if os.getuid() == 0:
        return not _root_in_noninitial_userns()
    if not Path("/usr/bin/newuidmap").is_file() or not Path("/usr/bin/newgidmap").is_file():
        return False
    names = {str(os.getuid()), pwd.getpwuid(os.getuid()).pw_name}
    for path in (Path("/etc/subuid"), Path("/etc/subgid")):
        try:
            entries = path.read_text().splitlines()
        except OSError:
            return False
        if not any(
            len(parts) == 3
            and parts[0] in names
            and parts[1].isdecimal()
            and parts[2].isdecimal()
            and int(parts[2]) >= 65536
            for parts in (entry.split(":", 2) for entry in entries)
        ):
            return False
    return True


def _execution_profile() -> str:
    """Select only capabilities supported by the current host and user namespace."""
    identity = "keep-id" if _subordinate_ids_available() else "single-id"
    cgroups = "cgroups" if os.access(_CGROUP, os.W_OK) else "no-cgroups"
    return f"{identity}-{cgroups}"


def _container_id(value: Any) -> str:
    if not isinstance(value, str) or not _CID.fullmatch(value):
        raise ValueError("invalid_container_identity")
    return value


def _private_directory(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if path.is_symlink() or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("engine_directory_not_private")
    return path.resolve(strict=True)


def _bind_mount(
    source: str, destination: str, *, writable: bool = False, relabel: bool = False
) -> str:
    """Return one explicit bind mount; provider configuration stays read-only."""
    if any(character in source + destination for character in (",", "\n", "\r")):
        raise ValueError("unsupported_container_mount")
    options = ["rw" if writable else "ro", "bind-propagation=rprivate"]
    if relabel:
        options.append("relabel=private")
    return f"type=bind,src={source},dst={destination},{','.join(options)}"


def _stop_attachment(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)


class PodmanEngine:
    """Use a fixed executable, private environment, and explicit owned Unix socket."""

    def __init__(self, executable: Path, socket_path: Path, home: Path) -> None:
        """Reject implicit engine discovery and shared control storage."""
        if not executable.is_absolute() or not socket_path.is_absolute():
            raise ValueError("explicit_engine_context_required")
        self.executable = executable.resolve(strict=True)
        self.socket_path = socket_path
        self.home = _private_directory(home)
        self.environment = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "XDG_CONFIG_HOME": str(_private_directory(self.home / "config")),
            "XDG_DATA_HOME": str(_private_directory(self.home / "data")),
            "XDG_RUNTIME_DIR": str(_private_directory(self.home / "run")),
            "GOMAXPROCS": "2",
        }
        self.attachments: list[subprocess.Popen[bytes]] = []
        self.identity()

    def identity(self) -> dict[str, Any]:
        """Bind the control endpoint and executable bytes to retained ownership."""
        executable = self.executable.stat()
        endpoint = self.socket_path.lstat()
        if (
            not stat.S_ISREG(executable.st_mode)
            or not os.access(self.executable, os.X_OK)
            or not stat.S_ISSOCK(endpoint.st_mode)
        ):
            raise ValueError("engine_context_untrusted")
        private_parent = any(
            parent.stat().st_uid == os.getuid() and not parent.stat().st_mode & 0o077
            for parent in self.socket_path.parents
        )
        if not private_parent:
            raise ValueError("engine_context_untrusted")
        identity = {
            "executable": str(self.executable),
            "executableSha256": hashlib.sha256(self.executable.read_bytes()).hexdigest(),
            "socket": str(self.socket_path),
            "socketDevice": endpoint.st_dev,
            "socketInode": endpoint.st_ino,
            "ownerUid": endpoint.st_uid,
            "home": str(self.home),
            "executionProfile": _execution_profile(),
        }
        if _selinux_enabled():
            identity["selinuxType"] = SELINUX_TOOL_TYPE
        return identity

    def _argv(self, *arguments: str) -> list[str]:
        return [
            str(self.executable),
            "--remote",
            "--url",
            "unix://" + str(self.socket_path),
            *arguments,
        ]

    def _run(self, *arguments: str) -> ProcessResult:
        result = run_bounded_command(
            tuple(self._argv(*arguments)), env=self.environment, timeout=15
        )
        if result.timed_out:
            raise RuntimeError("engine_command_timeout")
        if result.output_overflow:
            raise RuntimeError("engine_response_limit")
        return result

    def _validate_create_request(self, spec: ContainerSpec, lease_id: str) -> None:
        if not re.fullmatch(r"[0-9a-f]{32}", lease_id):
            raise ValueError("invalid_container_lease")
        provider_paths = (
            ()
            if spec.provider is None
            else (
                spec.provider.state,
                spec.provider.installation,
                *(mount.source for mount in spec.provider.mounts),
            )
        )
        toolchain_paths = () if spec.toolchain is None else (spec.toolchain.root,)
        for protected in (self.home, self.socket_path.resolve(strict=True), self.executable):
            for path in (spec.workspace, *provider_paths, *toolchain_paths):
                if path.is_relative_to(protected) or protected.is_relative_to(path):
                    raise ValueError("engine_authority_overlap")
        if any(character in str(spec.workspace) for character in (",", "\n", "\r")):
            raise ValueError("unsupported_container_workspace")

    def create(self, spec: ContainerSpec, lease_id: str) -> str:
        """Create one inert agent endpoint with no inherited host authority."""
        self._validate_create_request(spec, lease_id)
        source = str(spec.workspace)
        selinux_enabled = _selinux_enabled()
        base_environment = TOOL_ENVIRONMENT if spec.provider is None else AGENT_ENVIRONMENT
        environment = container_environment(base_environment, spec.toolchain)
        hostname = environment["HOSTNAME"]
        profile = _execution_profile()
        arguments = [
            "create",
            "--pull=never",
            "--name=fleet-" + lease_id,
            "--hostname=" + hostname,
            "--label=hi.fleet.lease=" + lease_id,
            "--interactive",
            (
                f"--user={os.getuid()}:{os.getgid()}"
                if profile.startswith("keep-id-")
                else "--user=0:0"
            ),
            "--read-only",
            "--read-only-tmpfs=false",
            "--network=slirp4netns",
            "--pid=private",
            "--ipc=private",
            "--cgroupns=private",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--restart=no",
            "--http-proxy=false",
            "--unsetenv-all",
            "--mount",
            _bind_mount(source, CONTAINER_WORKSPACE, writable=True, relabel=True),
        ]
        if spec.toolchain is not None:
            arguments.extend(
                [
                    "--mount",
                    _bind_mount(str(spec.toolchain.root), CONTAINER_TOOLCHAIN_ROOT),
                ]
            )
        if profile.startswith("single-id-"):
            arguments.extend(f"--cap-add={capability}" for capability in SINGLE_ID_CAPABILITIES)
        if profile.startswith("keep-id-"):
            arguments.append("--userns=keep-id")
        if profile.endswith("-no-cgroups"):
            arguments.append("--cgroups=disabled")
        else:
            arguments.extend(
                [
                    "--cpus=" + str(spec.cpus),
                    "--memory=" + str(spec.memory_bytes),
                    "--memory-swap=" + str(spec.memory_bytes),
                    "--pids-limit=" + str(spec.pids_limit),
                ]
            )
        if spec.provider is not None:
            arguments.extend(
                [
                    "--mount",
                    _bind_mount(
                        str(spec.provider.state),
                        CONTAINER_CODEX_HOME,
                        writable=True,
                        relabel=True,
                    ),
                    "--mount",
                    _bind_mount(str(spec.provider.installation), CONTAINER_CODEX_BIN),
                ]
            )
            for mount in spec.provider.mounts:
                arguments.extend(["--mount", _bind_mount(str(mount.source), mount.destination)])
        arguments.extend(
            [
                "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777",
                "--workdir=" + CONTAINER_WORKSPACE,
                "--entrypoint="
                + ("/opt/codex-bin/codex" if spec.provider is None else spec.provider.executable),
            ]
        )
        if selinux_enabled:
            arguments.append("--security-opt=label=type:" + SELINUX_TOOL_TYPE)
        for name, value in environment.items():
            arguments.extend(["--env", f"{name}={value}"])
        command = (
            ["exec-server", "--listen", "stdio"]
            if spec.provider is None
            else list(PROVIDER_APP_SERVER_ARGS)
        )
        if spec.provider is None and profile.startswith("single-id-"):
            command.extend(SINGLE_ID_SANDBOX_ARGS)
        result = self._run(*arguments, spec.image_digest, *command)
        if result.returncode:
            raise RuntimeError("engine_command_failed")
        return _container_id(result.stdout.strip())

    def inspect(self, container_id: str) -> dict[str, Any]:
        """Return actual engine state for one full container identity."""
        result = self._run("container", "inspect", _container_id(container_id))
        if result.returncode:
            raise RuntimeError("engine_command_failed")
        value = json.loads(result.stdout)
        if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], dict):
            raise ValueError("invalid_engine_inspection")
        return value[0]

    def attach(self, container_id: str) -> subprocess.Popen[bytes]:
        """Attach to one retained endpoint without an implicit restart or shell."""
        process = subprocess.Popen(
            self._argv(
                "start",
                "--attach",
                "--interactive",
                "--sig-proxy=false",
                _container_id(container_id),
            ),
            env=self.environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        self.attachments.append(process)
        return process

    def remove(self, container_id: str) -> None:
        """Request disposal of one exact container; do not infer process absence."""
        if self._run("rm", "--force", "--time=0", _container_id(container_id)).returncode:
            raise RuntimeError("engine_command_failed")

    def exists(self, container_id: str) -> bool:
        """Distinguish an absent container from an unavailable engine."""
        result = self._run("container", "exists", _container_id(container_id))
        if result.returncode not in (0, 1):
            raise RuntimeError("engine_command_failed")
        return result.returncode == 0

    def close(self) -> None:
        """Close local attachment processes without declaring contained work stopped."""
        failures: list[BaseException] = []
        retained = []
        for process in self.attachments:
            process_failures: list[BaseException] = []
            try:
                _stop_attachment(process)
            except BaseException as error:
                process_failures.append(error)
            for stream in (process.stdin, process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except BaseException as error:
                        process_failures.append(error)
            if process_failures:
                retained.append(process)
                failures.extend(process_failures)
        self.attachments = retained
        if failures:
            raise BaseExceptionGroup("engine_attachment_cleanup_failed", failures)


def _read(path: Path) -> str:
    with path.open() as stream:
        value = stream.read(128 * 1024 + 1)
    if len(value) > 128 * 1024:
        raise ValueError("kernel_boundary_unconfirmed")
    return value.strip()


def _start_time(pid: int) -> str:
    value = _read(_PROC / str(pid) / "stat")
    return value[value.rindex(")") + 2 :].split()[19]


def _workspace_selinux_labels(
    snapshot: dict[str, Any], workspace: Path, required: bool
) -> tuple[str, str] | None:
    labels = container_selinux_labels(snapshot, required)
    if labels is None:
        return None
    getxattr = getattr(os, "getxattr", None)
    if not callable(getxattr):
        raise ValueError("kernel_boundary_unconfirmed")
    workspace_label = (
        getxattr(workspace, "security.selinux", follow_symlinks=False)
        .decode("ascii")
        .removesuffix("\0")
    )
    actual = container_selinux_labels(
        {"ProcessLabel": labels[0], "MountLabel": workspace_label}, True
    )
    if actual != labels:
        raise ValueError("kernel_boundary_unconfirmed")
    return labels


def _verify_process_selinux_label(process: Path, labels: tuple[str, str] | None) -> None:
    if labels is None:
        return
    process_label = _read(process / "attr/current").removesuffix("\0")
    actual = container_selinux_labels(
        {"ProcessLabel": process_label, "MountLabel": labels[1]}, True
    )
    if actual != labels:
        raise ValueError("kernel_boundary_unconfirmed")


class LinuxKernel:
    """Observe the same Linux host as the explicit engine, without a report override."""

    def _scope(self, container_id: str, value: str) -> Path:
        if not isinstance(value, str) or not value.startswith("/") or ".." in Path(value).parts:
            raise ValueError("kernel_boundary_unconfirmed")
        path = _CGROUP / value.lstrip("/")
        if path.name != f"libpod-{_container_id(container_id)}.scope":
            raise ValueError("kernel_boundary_unconfirmed")
        if path.resolve() != path.absolute():
            raise ValueError("kernel_boundary_unconfirmed")
        return path

    def capture(
        self,
        container_id: str,
        snapshot: dict[str, Any],
        spec: ContainerSpec,
        execution_profile: str = "keep-id-cgroups",
    ) -> dict[str, Any]:
        """Capture process identities, namespace separation, and cgroup budgets."""
        if sys.platform != "linux":
            raise ValueError("same_host_linux_observation_required")
        try:
            observation = self._capture(container_id, snapshot, spec, execution_profile)
            if _selinux_enabled() != ("selinux" in observation):
                raise ValueError("kernel_boundary_unconfirmed")
            return observation
        except (KeyError, IndexError, TypeError, OSError, ValueError) as error:
            raise ValueError("kernel_boundary_unconfirmed") from error

    def _cgroup_pids(self, scope: Path, spec: ContainerSpec) -> set[int]:
        limit_cpu = _read(scope / "cpu.max").split()
        if (
            _read(scope / "memory.max") != str(spec.memory_bytes)
            or _read(scope / "pids.max") != str(spec.pids_limit)
            or len(limit_cpu) != 2
            or int(limit_cpu[1]) <= 0
            or int(limit_cpu[0]) != spec.cpus * int(limit_cpu[1])
        ):
            raise ValueError("kernel_boundary_unconfirmed")
        paths = [scope, *scope.rglob("*")]
        if len(paths) > 4096:
            raise ValueError("kernel_boundary_unconfirmed")
        groups = [path for path in paths if path.is_dir()]
        if len(groups) > 64:
            raise ValueError("kernel_boundary_unconfirmed")
        return {int(value) for path in groups for value in _read(path / "cgroup.procs").split()}

    def _namespace_pids(self, pid: int) -> set[int]:
        namespace = os.readlink(_PROC / str(pid) / "ns" / "pid")
        candidates = [path for path in _PROC.iterdir() if path.name.isdecimal()]
        if len(candidates) > 4096:
            raise ValueError("kernel_boundary_unconfirmed")
        pids = set()
        for path in candidates:
            namespace_link = path / "ns" / "pid"
            if not namespace_link.is_symlink():
                continue
            try:
                candidate_namespace = os.readlink(namespace_link)
            except FileNotFoundError:
                continue
            except OSError as error:
                # An unrelated hidden process may be skipped. An owned or
                # otherwise ambiguous process must never disappear from proof.
                try:
                    owner = path.stat().st_uid
                except FileNotFoundError:
                    continue
                except OSError:
                    owner = None
                if owner not in {None, os.getuid()}:
                    continue
                raise ValueError("kernel_process_observation_unavailable") from error
            if candidate_namespace == namespace:
                pids.add(int(path.name))
        return pids

    def _capture_process(
        self,
        process_id: int,
        scope: Path | None,
        labels: tuple[str, str] | None,
        profile: str,
        *,
        primary: bool = False,
    ) -> dict[str, Any] | None:
        process = _PROC / str(process_id)
        _verify_process_selinux_label(process, labels)
        if scope is not None:
            group = _read(process / "cgroup").removeprefix("0::")
            if not (_CGROUP / group.lstrip("/")).is_relative_to(scope):
                raise ValueError("kernel_boundary_unconfirmed")
        try:
            status_text = _read(process / "status")
        except (FileNotFoundError, ProcessLookupError):
            if primary:
                raise
            return None
        status = dict(line.split(":", 1) for line in status_text.splitlines() if ":" in line)
        # A process that exited during the namespace scan may briefly remain a
        # zombie. It cannot execute; omit it from the live process inventory.
        if not primary and status.get("State", "").split()[:1] in (["Z"], ["X"]):
            return None
        expected_capabilities = (
            _SINGLE_ID_CAPABILITY_MASK if profile.startswith("single-id-") else 0
        )
        if (
            status.get("NoNewPrivs", "").strip() != "1"
            or "CapEff" not in status
            or int(status["CapEff"], 16) & ~expected_capabilities
            or (primary and int(status["CapEff"], 16) != expected_capabilities)
        ):
            raise ValueError("kernel_boundary_unconfirmed")
        try:
            for name in ("pid", "mnt", "net", "ipc"):
                if os.readlink(process / "ns" / name) == os.readlink(_PROC / "self/ns" / name):
                    raise ValueError("kernel_boundary_unconfirmed")
        except (FileNotFoundError, ProcessLookupError):
            if primary:
                raise
            return None
        return {"pid": process_id, "startTimeTicks": _start_time(process_id)}

    def _capture(
        self,
        container_id: str,
        snapshot: dict[str, Any],
        spec: ContainerSpec,
        execution_profile: str,
    ) -> dict[str, Any]:
        selinux_enabled = _selinux_enabled()
        labels = _workspace_selinux_labels(snapshot, spec.workspace, selinux_enabled)
        cgroup_path = snapshot["State"].get("CgroupPath", "")
        scope = self._scope(container_id, cgroup_path) if cgroup_path else None
        pid = snapshot["State"]["Pid"]
        if type(pid) is not int or pid <= 0:
            raise ValueError("kernel_boundary_unconfirmed")
        processes: list[dict[str, Any]] = []
        for _attempt in range(5):
            pids = self._namespace_pids(pid) if scope is None else self._cgroup_pids(scope, spec)
            if pid not in pids or len(pids) > 4096:
                raise ValueError("kernel_boundary_unconfirmed")
            captured: list[dict[str, Any]] = []
            retry = False
            for process_id in sorted(pids):
                try:
                    item = self._capture_process(
                        process_id,
                        scope,
                        labels,
                        execution_profile,
                        primary=process_id == pid,
                    )
                except (FileNotFoundError, ProcessLookupError):
                    if process_id == pid:
                        raise
                    retry = True
                    break
                if item is None:
                    if process_id == pid:
                        raise ValueError("kernel_boundary_unconfirmed")
                    continue
                captured.append(item)
            if not retry:
                processes = captured
                break
            time.sleep(0.01)
        else:
            raise ValueError("kernel_boundary_unconfirmed")
        observation: dict[str, Any] = {
            "bootId": _read(_PROC / "sys/kernel/random/boot_id"),
            "containerId": container_id,
            "cgroupPath": "" if scope is None else str(scope.relative_to(_CGROUP)),
            "cgroupInode": 0 if scope is None else scope.stat().st_ino,
            "processes": processes,
            "limitsEnforced": scope is not None,
            "limits": (
                {}
                if scope is None
                else {
                    "memoryBytes": spec.memory_bytes,
                    "cpus": spec.cpus,
                    "pidsLimit": spec.pids_limit,
                }
            ),
        }
        if labels is not None:
            observation["selinux"] = {"processLabel": labels[0], "workspaceLabel": labels[1]}
        return observation

    def absent(self, before: dict[str, Any]) -> bool:
        """Require the original boot, cgroup absence, and absence of every original process."""
        if sys.platform != "linux" or before["bootId"] != _read(
            _PROC / "sys/kernel/random/boot_id"
        ):
            return False
        if before["cgroupPath"]:
            scope = self._scope(before["containerId"], "/" + before["cgroupPath"].lstrip("/"))
            try:
                scope.stat()
            except FileNotFoundError:
                pass
            else:
                return False
        for process in before["processes"]:
            try:
                if _start_time(process["pid"]) == process["startTimeTicks"]:
                    return False
            except FileNotFoundError:
                continue
        return True
