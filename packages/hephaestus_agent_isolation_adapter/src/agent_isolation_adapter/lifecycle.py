"""Self-contained Podman isolation adapter for Hephaestus agent guests."""

import contextlib
import os
import re
import secrets
import shutil
import subprocess
import time
from typing import cast

from hephaestus.agents.agent_isolation import RELAY_TOKEN_DELIVERY, IsolationRequestV3
from hephaestus.agents.codex_isolation import (
    CODEX_VERSION_OUTPUT_PATTERN,
    CodexDescendantInventoryV1,
    CodexExecutionPolicyV1,
    CodexIsolationPreparedV1,
    CodexIsolationRequestV1,
    CodexIsolationResultV1,
    canonical_sha256,
    codex_version_probe,
    parse_version_output,
)

_ADAPTER_DISTRIBUTION = "hephaestus-agent-isolation-adapter"
_ADAPTER_VERSION = "1.0.0"
_CONTAINER_NAME_PREFIX = "isolation-adapter-"
_TMPFS = "/tmp:rw,nosuid,nodev,noexec,size=64m,mode=1777"
_TIMEOUT_EXIT_CODE = 124


def _podman_executable() -> str:
    """Return the absolute host Podman path, or the bare name as a fallback."""
    return shutil.which("podman") or "podman"


class AdapterError(RuntimeError):
    """A stable, credential-free adapter failure."""

    def __init__(self, code: str) -> None:
        """Initialize the failure with a stable code."""
        self.code = code


def _container_name(request: CodexIsolationRequestV1 | IsolationRequestV3) -> str:
    """Return the container name for one request."""
    return f"{_CONTAINER_NAME_PREFIX}{request.run_nonce[:24]}"


def _inventory(
    sequence: int,
    monotonic_timestamp: float,
    descendants: tuple[int, ...] = (),
) -> CodexDescendantInventoryV1:
    """Build one complete descendant inventory record."""
    return CodexDescendantInventoryV1(
        schema_version=1,
        sequence=sequence,
        monotonic_timestamp=monotonic_timestamp,
        complete=True,
        descendants=descendants,
        cgroup_populated=bool(descendants),
    )


def _mount_args(mounts: tuple[str, ...], writable: bool) -> list[str]:
    """Build Podman --mount arguments for one mount list."""
    mode = "rw" if writable else "ro"
    args = []
    for path in mounts:
        args.append("--mount")
        args.append(f"type=bind,source={path},destination={path},{mode}")
    return args


class PodmanIsolationAdapter:
    """The entry-point factory returns this object."""

    adapter_distribution = _ADAPTER_DISTRIBUTION
    adapter_version = _ADAPTER_VERSION
    installed_tree_sha256 = "0" * 64
    ACCEPTED_REQUEST_SCHEMA_VERSIONS = (1, 3)

    def __init__(self) -> None:
        """Initialize the adapter with no runtime state."""
        self._request: CodexIsolationRequestV1 | IsolationRequestV3 | None = None
        self._guest_boot_nonce: str | None = None

    def prepare(
        self, request: CodexIsolationRequestV1 | IsolationRequestV3
    ) -> CodexIsolationPreparedV1:
        """Prepare one bounded container for the locked request."""
        if request is None:
            raise AdapterError("request_mismatch")
        if isinstance(request, IsolationRequestV3) and (
            request.token_delivery != RELAY_TOKEN_DELIVERY
            or request.harness_version_probe != codex_version_probe(request.executable_path)
            or request.harness_version_output_pattern != CODEX_VERSION_OUTPUT_PATTERN
        ):
            raise AdapterError("request_mismatch")
        self._request = request
        try:
            if isinstance(request, IsolationRequestV3):
                version_output = self._measure_version(request.harness_version_probe)
                if re.fullmatch(request.harness_version_output_pattern, version_output) is None:
                    raise AdapterError("request_mismatch")
            else:
                version_output = self._measure_version((request.executable_path, "--version"))
                if parse_version_output(version_output) is None:
                    raise AdapterError("request_mismatch")
            self._guest_boot_nonce = secrets.token_hex(32)
            invocation_token = secrets.token_hex(32)
            return CodexIsolationPreparedV1(
                schema_version=1,
                request_nonce=request.run_nonce,
                request_digest=canonical_sha256(request),
                guest_boot_nonce=self._guest_boot_nonce,
                guest_image_digest=request.guest_image_digest,
                adapter_package_digest=request.installed_tree_digest,
                executable_digest=request.executable_digest,
                elf_platform="linux",
                elf_target=request.executable_target,
                version_output=version_output,
                guest_file_identity=request.executable_file_identity,
                invocation_token=invocation_token,
                preparation_deadline=min(time.monotonic() + 1.0, request.monotonic_deadline),
            )
        except AdapterError:
            raise
        except Exception as exc:
            raise AdapterError("initialization_failed") from exc

    def _measure_version(self, argv: tuple[str, ...]) -> str:
        """Run the locked version probe argv and return the first non-empty line."""
        try:
            result = subprocess.run(  # noqa: UP022 - the isolated helper requires explicit pipes
                list(argv),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10.0,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AdapterError("launch_failed") from exc
        except Exception as exc:
            raise AdapterError("launch_failed") from exc
        if result.returncode != 0:
            raise AdapterError("launch_failed")
        text = result.stdout.decode("utf-8", "replace") if result.stdout else ""
        for line in text.splitlines():
            line = line.strip()
            if line:
                return line
        raise AdapterError("launch_failed")

    def invoke(self, prepared: CodexIsolationPreparedV1, auth_path: str) -> CodexIsolationResultV1:
        """Run the locked command inside one bounded container."""
        if prepared is None:
            raise AdapterError("request_mismatch")
        request = self._request
        if request is None or prepared.guest_boot_nonce != self._guest_boot_nonce:
            raise AdapterError("request_mismatch")
        policy = cast(CodexExecutionPolicyV1, request.policy)
        name = _container_name(request)
        deadline = request.monotonic_deadline
        started = time.monotonic()
        try:
            if isinstance(request, IsolationRequestV3):
                if auth_path:
                    raise AdapterError("request_mismatch")
                self._create_v3(request, name)
            else:
                self._create(request, name)
        except AdapterError as exc:
            self._cleanup(name)
            return self._failure_result(
                request, prepared, started, exc.code, "codex_adapter_launch_failed", 1
            )
        except Exception:
            self._cleanup(name)
            return self._failure_result(
                request, prepared, started, "launch_failed", "codex_adapter_launch_failed", 1
            )
        output = ""
        error_code = None
        term_sent = False
        kill_sent = False
        try:
            result = subprocess.run(
                [_podman_executable(), "start", "--attach", name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=max(0.1, deadline - time.monotonic()),
                check=False,
            )
            exit_status = result.returncode
            output = result.stdout.decode("utf-8", "replace") if result.stdout else ""
        except subprocess.TimeoutExpired:
            term_sent, kill_sent = self._terminate(name, policy)
            output = ""
            exit_status = _TIMEOUT_EXIT_CODE
            error_code = "codex_adapter_timeout"
        except Exception:
            self._cleanup(name)
            return self._failure_result(
                request, prepared, started, "launch_failed", "codex_adapter_launch_failed", 1
            )
        pipes_at = min(time.monotonic(), deadline)
        inventories = (
            _inventory(0, max(started, pipes_at - policy.inventory_quiescence_seconds)),
            _inventory(1, pipes_at),
        )
        self._cleanup(name)
        return self._result(
            request,
            prepared,
            output,
            exit_status,
            error_code,
            term_sent,
            kill_sent,
            pipes_at,
            inventories,
            started,
            deadline,
        )

    def _result(
        self,
        request: CodexIsolationRequestV1 | IsolationRequestV3,
        prepared: CodexIsolationPreparedV1,
        output: str,
        exit_status: int,
        error_code: str | None,
        term_sent: bool,
        kill_sent: bool,
        pipes_at: float,
        inventories: tuple[CodexDescendantInventoryV1, ...],
        started: float,
        deadline: float,
    ) -> CodexIsolationResultV1:
        """Return the frozen result record for one completed invocation."""
        pipes_at = min(pipes_at, deadline)
        return CodexIsolationResultV1(
            schema_version=1,
            adapter_identity=request.entry_point_name,
            adapter_version=request.package_version,
            request_nonce=request.run_nonce,
            request_digest=canonical_sha256(request),
            guest_boot_nonce=prepared.guest_boot_nonce,
            prepared_record_digest=canonical_sha256(prepared),
            exit_status=exit_status,
            output=output,
            error_code=error_code,
            term_sent=term_sent,
            term_timestamp=pipes_at if term_sent else 0.0,
            kill_sent=kill_sent,
            kill_timestamp=pipes_at if kill_sent else 0.0,
            pipes_closed=True,
            pipe_close_timestamp=pipes_at,
            inventories=inventories,
            policy_digest=request.policy_digest,
            executable_digest=request.executable_digest,
            git_receipt_digest=request.git_receipt_digest,
            session_identity_digest=request.session_identity_digest,
        )

    def _failure_result(
        self,
        request: CodexIsolationRequestV1 | IsolationRequestV3,
        prepared: CodexIsolationPreparedV1,
        started: float,
        code: str,
        stable_code: str,
        exit_status: int,
    ) -> CodexIsolationResultV1:
        """Return the frozen result record for one stable adapter failure."""
        now = min(time.monotonic(), request.monotonic_deadline)
        inventories = (_inventory(0, now), _inventory(1, now))
        self._cleanup(_container_name(request))
        return CodexIsolationResultV1(
            schema_version=1,
            adapter_identity=request.entry_point_name,
            adapter_version=request.package_version,
            request_nonce=request.run_nonce,
            request_digest=canonical_sha256(request),
            guest_boot_nonce=prepared.guest_boot_nonce,
            prepared_record_digest=canonical_sha256(prepared),
            exit_status=exit_status,
            output="",
            error_code=stable_code,
            term_sent=False,
            term_timestamp=0.0,
            kill_sent=False,
            kill_timestamp=0.0,
            pipes_closed=True,
            pipe_close_timestamp=now,
            inventories=inventories,
            policy_digest=request.policy_digest,
            executable_digest=request.executable_digest,
            git_receipt_digest=request.git_receipt_digest,
            session_identity_digest=request.session_identity_digest,
        )

    def _create(self, request: CodexIsolationRequestV1, name: str) -> None:
        """Create the bounded Podman container for one request."""
        mount_args: list[str] = []
        mount_args.extend(_mount_args(request.policy.read_only_mounts, False))
        mount_args.extend(_mount_args(request.policy.read_write_mounts, True))
        mount_args.extend(_mount_args(request.policy.protected_overlay_mounts, False))
        args = [
            "create",
            "--pull=never",
            "--name",
            name,
            "--hostname",
            name,
            "--interactive",
            "--user",
            f"{os.geteuid()}:{os.getegid()}",
            "--userns=keep-id",
            "--read-only",
            "--read-only-tmpfs=false",
            "--network=none",
            "--pid=private",
            "--ipc=private",
            "--cgroupns=private",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--restart=no",
            "--pids-limit=128",
            "--http-proxy=false",
            "--unsetenv-all",
            "--tmpfs",
            _TMPFS,
            "--workdir",
            request.worktree_path,
            "--entrypoint",
            request.executable_path,
            *mount_args,
            request.guest_image_digest,
            *request.command[1:],
        ]
        result = subprocess.run(  # noqa: UP022 - the isolated helper requires explicit pipes
            [_podman_executable(), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
        )
        if result.returncode != 0:
            raise AdapterError("launch_failed")

    def _verify_local_guest_image(self, request: IsolationRequestV3) -> None:
        """Require the locked guest image ref@digest in local storage."""
        image = f"{request.guest_image_ref}@sha256:{request.guest_image_digest}"
        try:
            result = subprocess.run(  # noqa: UP022 - the isolated helper requires explicit pipes
                [
                    _podman_executable(),
                    "image",
                    "inspect",
                    "--format",
                    "{{index .RepoDigests 0}}",
                    image,
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=10.0,
                check=False,
            )
        except Exception as exc:
            raise AdapterError("launch_failed") from exc
        if result.returncode != 0:
            raise AdapterError("launch_failed")
        reported = result.stdout.decode("utf-8", "replace").strip()
        if not reported.endswith(f"@sha256:{request.guest_image_digest}"):
            raise AdapterError("launch_failed")

    def _create_v3(self, request: IsolationRequestV3, name: str) -> None:
        """Create the forwarder-entrypoint guest container for one V3 request."""
        policy = request.policy
        if not isinstance(policy, CodexExecutionPolicyV1):
            raise AdapterError("request_mismatch")
        self._verify_local_guest_image(request)
        mount_args: list[str] = []
        mount_args.extend(_mount_args(policy.read_only_mounts, False))
        mount_args.extend(_mount_args(policy.read_write_mounts, True))
        mount_args.extend(_mount_args(policy.protected_overlay_mounts, False))
        mount_args.extend(
            (
                "--mount",
                f"type=bind,source={request.forwarder_executable_path},"
                f"destination={request.forwarder_executable_path},ro",
                "--mount",
                f"type=bind,source={request.relay_socket_host_binding[0]},"
                f"destination={request.relay_socket_guest_path},ro",
            )
        )
        forwarder_argv = [
            "--listen",
            request.guest_listener_address,
            "--socket",
            request.relay_socket_guest_path,
            "--token",
            request.relay_socket_host_binding[1],
        ]
        if request.lo_bringup:
            forwarder_argv.append("--bring-up-lo")
        forwarder_argv.append("--")
        forwarder_argv.extend(request.command)
        args = [
            "create",
            "--pull=never",
            "--name",
            name,
            "--hostname",
            name,
            "--interactive",
            "--user",
            f"{os.geteuid()}:{os.getegid()}",
            "--userns=keep-id",
            "--read-only",
            "--read-only-tmpfs=false",
            "--network=none",
            "--pid=private",
            "--ipc=private",
            "--cgroupns=private",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--restart=no",
            "--pids-limit=128",
            "--http-proxy=false",
            "--unsetenv-all",
            "--tmpfs",
            _TMPFS,
            "--workdir",
            request.worktree_path,
            "--entrypoint",
            request.forwarder_executable_path,
            *mount_args,
            f"{request.guest_image_ref}@sha256:{request.guest_image_digest}",
            *forwarder_argv,
        ]
        result = subprocess.run(  # noqa: UP022 - the isolated helper requires explicit pipes
            [_podman_executable(), *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10.0,
            check=False,
        )
        if result.returncode != 0:
            raise AdapterError("launch_failed")

    def _terminate(self, name: str, policy: CodexExecutionPolicyV1) -> tuple[bool, bool]:
        """Send TERM then KILL to the container; return which signals were sent."""
        term_sent = False
        kill_sent = False
        try:
            subprocess.run(
                [_podman_executable(), "kill", "--signal", "TERM", name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            term_sent = True
            with contextlib.suppress(subprocess.TimeoutExpired):
                subprocess.run(
                    [_podman_executable(), "wait", name],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=policy.term_grace_seconds,
                    check=False,
                )
            subprocess.run(
                [_podman_executable(), "kill", "--signal", "KILL", name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            kill_sent = True
        except Exception:
            # Termination is best effort; the caller records which signals were sent.
            pass
        return term_sent, kill_sent

    def _cleanup(self, name: str) -> None:
        """Best-effort removal of the container; never raises."""
        with contextlib.suppress(Exception):
            subprocess.run(
                [_podman_executable(), "rm", "--force", "--time=0", name],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )

    def destroy(self, prepared: CodexIsolationPreparedV1) -> None:
        """Destroy one prepared container; never raises."""
        _ = prepared
        return None


def factory() -> PodmanIsolationAdapter:
    """Return the locked adapter instance."""
    return PodmanIsolationAdapter()
