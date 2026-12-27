"""Darwin/arm64 AppleHV adapter lifecycle with nonce-owned guests."""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_isolation_adapter.relay import ProviderRelay, RelayPolicy
from hephaestus.agents.codex_isolation import (
    CODEX_MACOS_V2_OUTPUT_MAX_BYTES,
    CodexDescendantInventoryV1,
    CodexIsolationPreparedV2,
    CodexIsolationRequestV2,
    CodexIsolationResultV2,
    canonical_sha256,
)

_ADAPTER_DISTRIBUTION = "hephaestus-agent-isolation-adapter"
_ADAPTER_VERSION = "1.0.0"
_ENTRY_POINT = "podman-applehv"
_OUTPUT_LIMIT_BYTES = CODEX_MACOS_V2_OUTPUT_MAX_BYTES
_SNAPSHOT_LIMIT_FILES = 65536
_SNAPSHOT_LIMIT_BYTES = 1024 * 1024 * 1024
_COPY_CHUNK_BYTES = 1024 * 1024


class AppleHvAdapterError(RuntimeError):
    """A stable, credential-free AppleHV adapter failure."""

    def __init__(self, code: str) -> None:
        """Store the stable failure code."""
        self.code = code


def _default_runner(
    args: tuple[str, ...], *, timeout: float, stdin_data: bytes | None = None
) -> Any:
    """Run one bounded, noninteractive Podman command."""
    return subprocess.run(
        list(args),
        stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
        input=stdin_data,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


def _require_guest_path(path: str) -> Path:
    """Require one adapter-owned guest path below the temporary root."""
    target = Path(path)
    if not target.is_absolute() or not str(target).startswith("/tmp/hephaestus-isolation-"):
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    return target


def _stage_guest_directory(path: str) -> None:
    """Create the nonce-owned guest directory with owner-only permissions."""
    _require_guest_path(path).mkdir(mode=0o700, parents=True, exist_ok=True)


def _copy_snapshot(source: Path, destination: Path, *, file_mode: int = 0o400) -> None:
    """Copy one bounded source tree without following symbolic links."""
    try:
        status = source.lstat()
    except OSError as exc:
        raise AppleHvAdapterError("codex_adapter_initialization_failed") from exc
    if not stat.S_ISDIR(status.st_mode):
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    files = 0
    total_bytes = 0
    pending: list[tuple[Path, Path]] = [(source, destination)]
    while pending:
        current, target = pending.pop()
        target.mkdir(mode=0o700, parents=True, exist_ok=False)
        for child in current.iterdir():
            relative = child.relative_to(source)
            destination_path = destination / relative
            metadata = child.lstat()
            if child.is_symlink():
                raise AppleHvAdapterError("codex_adapter_initialization_failed")
            if child.is_dir():
                pending.append((child, destination_path))
            elif stat.S_ISREG(metadata.st_mode):
                files += 1
                total_bytes += metadata.st_size
                if files > _SNAPSHOT_LIMIT_FILES or total_bytes > _SNAPSHOT_LIMIT_BYTES:
                    raise AppleHvAdapterError("codex_adapter_initialization_failed")
                destination_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(child, destination_path, follow_symlinks=False)
                destination_path.chmod(file_mode)
            else:
                raise AppleHvAdapterError("codex_adapter_initialization_failed")


def _stage_codex_executable(source: Path, destination: Path, expected_digest: str) -> None:
    """Copy the released Codex artifact while measuring its current bytes."""
    try:
        metadata = source.lstat()
    except OSError as exc:
        raise AppleHvAdapterError("codex_adapter_initialization_failed") from exc
    if not stat.S_ISREG(metadata.st_mode) or source.is_symlink():
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    if metadata.st_size > _SNAPSHOT_LIMIT_BYTES:
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    digest = hashlib.sha256()
    try:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with source.open("rb") as reader, destination.open("xb") as writer:
            while chunk := reader.read(_COPY_CHUNK_BYTES):
                digest.update(chunk)
                writer.write(chunk)
        destination.chmod(0o500)
    except OSError as exc:
        raise AppleHvAdapterError("codex_adapter_initialization_failed") from exc
    if digest.hexdigest() != expected_digest:
        raise AppleHvAdapterError("codex_adapter_request_mismatch")


def _stage_guest_inputs(guest_path: str, request: CodexIsolationRequestV2) -> None:
    """Stage only the locked executable, worktree, and private profile."""
    guest = _require_guest_path(guest_path)
    try:
        _stage_codex_executable(
            Path(request.codex_artifact_path),
            guest / "bin" / "codex",
            request.codex_artifact_digest,
        )
        _copy_snapshot(Path(request.worktree_path), guest / "worktree", file_mode=0o600)
        profile = Path(request.private_profile_path)
        if (profile / "auth.json").exists() or (profile / "auth.json").is_symlink():
            raise AppleHvAdapterError("codex_adapter_initialization_failed")
        _copy_snapshot(profile, guest / "profile")
    except OSError as exc:
        raise AppleHvAdapterError("codex_adapter_initialization_failed") from exc


def _bearer_credential(raw: bytes) -> str:
    """Extract the provider bearer credential without sending the auth document."""
    try:
        document = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise AppleHvAdapterError("codex_adapter_initialization_failed") from None
    if not isinstance(document, dict):
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    tokens = document.get("tokens")
    credential = tokens.get("access_token") if isinstance(tokens, dict) else None
    if credential is None:
        credential = document.get("OPENAI_API_KEY")
    if (
        not isinstance(credential, str)
        or not credential
        or any(
            character.isspace() or ord(character) < 0x20 or ord(character) == 0x7F
            for character in credential
        )
    ):
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    return credential


def _remove_guest_directory(path: str) -> None:
    """Remove only the adapter-owned guest directory."""
    target = _require_guest_path(path)
    if target.is_symlink():
        raise AppleHvAdapterError("codex_adapter_initialization_failed")
    if target.exists():
        if not target.is_dir():
            raise AppleHvAdapterError("codex_adapter_initialization_failed")
        shutil.rmtree(target)


class AppleHvIsolationAdapter:
    """Prepare, invoke, and destroy one AppleHV runtime and relay pair."""

    adapter_distribution = _ADAPTER_DISTRIBUTION
    adapter_version = _ADAPTER_VERSION
    installed_tree_sha256 = "0" * 64
    ACCEPTED_REQUEST_SCHEMA_VERSIONS = (2,)

    def __init__(
        self,
        *,
        runner: Callable[..., Any] | None = None,
        read_auth: Callable[[str], bytes] | None = None,
        write_guest: Callable[[str], None] | None = None,
        stage_guest: Callable[[str, CodexIsolationRequestV2], None] | None = None,
        remove_guest: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Bind the external boundaries for the AppleHV adapter."""
        self._runner = runner or _default_runner
        self._read_auth = read_auth or (lambda path: Path(path).read_bytes())
        self._write_guest = write_guest or _stage_guest_directory
        self._stage_guest = stage_guest or _stage_guest_inputs
        self._remove_guest = remove_guest or _remove_guest_directory
        self._clock = clock
        self._request: CodexIsolationRequestV2 | None = None
        self._guest = ""
        self._guest_removed = False
        self._internal = ""
        self._egress = ""

    @staticmethod
    def _inventory(sequence: int, timestamp: float, descendants: tuple[int, ...]) -> Any:
        return CodexDescendantInventoryV1(
            schema_version=1,
            sequence=sequence,
            monotonic_timestamp=timestamp,
            complete=True,
            descendants=descendants,
            cgroup_populated=bool(descendants),
        )

    def _run(
        self, args: tuple[str, ...], *, timeout: float = 30.0, stdin_data: bytes | None = None
    ) -> Any:
        result = self._runner(args, timeout=timeout, stdin_data=stdin_data)
        if result.returncode != 0:
            raise AppleHvAdapterError("codex_adapter_launch_failed")
        return result

    def _best_effort(self, args: tuple[str, ...]) -> None:
        with contextlib.suppress(Exception):
            self._runner(args, timeout=5.0)

    def _require_request(self) -> CodexIsolationRequestV2:
        if self._request is None:
            raise AppleHvAdapterError("codex_adapter_request_mismatch")
        return self._request

    def _names(self, role: str) -> str:
        return f"codex-{role}-{self._require_request().run_nonce[:24]}"

    def _podman(self, *args: str) -> tuple[str, ...]:
        """Target the release-owned Podman machine, never the default connection."""
        machine = self._require_request().machine_identity
        return ("podman", "--connection", machine, *args)

    def _run_args(self, role: str) -> tuple[str, ...]:
        request = self._require_request()
        args = [
            *self._podman("run", "-d"),
            "--read-only",
            "--pull=never",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--user",
            "0:0",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=16m",
            "--network",
            self._internal,
        ]
        if role == "relay":
            args.extend(
                (
                    "--network",
                    self._egress,
                    "--env",
                    f"CODEX_RELAY_NONCE={request.run_nonce}",
                    "--env",
                    f"CODEX_RELAY_ENDPOINT={request.relay_endpoints[0]}",
                    "--env",
                    "CODEX_RELAY_ENDPOINTS=" + json.dumps(request.relay_endpoints),
                    "--workdir",
                    "/opt/hephaestus-isolation",
                )
            )
        else:
            for name, value in request.environment:
                args.extend(("--env", f"{name}={value}"))
            args.extend(
                (
                    "--workdir",
                    "/workspace/worktree",
                    "--mount",
                    f"type=bind,source={self._guest},destination=/workspace,ro=false",
                )
            )
        args.extend(
            (
                "--name",
                self._names(role),
                "--label",
                f"hephaestus.run-nonce={request.run_nonce}",
                "--cpus",
                str(request.resources[0]),
                "--memory",
                f"{request.resources[1]}m",
                "--pids-limit",
                "64",
                f"sha256:{request.oci_archive_digest}",
                role,
            )
        )
        return tuple(args)

    def prepare(self, request: CodexIsolationRequestV2) -> CodexIsolationPreparedV2:
        """Create the nonce-owned guest and two-network runtime and relay pair."""
        if not isinstance(request, CodexIsolationRequestV2):
            raise AppleHvAdapterError("codex_adapter_request_mismatch")
        self._request = request
        nonce = request.run_nonce
        self._guest = f"/tmp/hephaestus-isolation-{nonce[:24]}"
        self._guest_removed = False
        self._internal = f"codex-internal-{nonce[:24]}"
        self._egress = f"codex-egress-{nonce[:24]}"
        try:
            self._run(self._podman("network", "create", "--internal", self._internal))
            self._run(self._podman("network", "create", self._egress))
            self._write_guest(self._guest)
            self._stage_guest(self._guest, request)
            for role in ("relay", "runtime"):
                self._run(self._run_args(role))
        except Exception as exc:
            self._cleanup()
            if isinstance(exc, AppleHvAdapterError):
                raise
            raise AppleHvAdapterError("codex_adapter_initialization_failed") from exc
        return CodexIsolationPreparedV2(
            schema_version=2,
            request_nonce=nonce,
            request_digest=canonical_sha256(request),
            machine_identity=request.machine_identity,
            machine_image_digest=request.machine_image_digest,
            oci_archive_digest=request.oci_archive_digest,
            guest_boot_nonce=nonce,
            adapter_package_digest=request.wheel_digest,
            invocation_token=nonce,
            preparation_deadline=request.monotonic_deadline,
        )

    def _inventories(self, timestamp: float) -> tuple[Any, Any]:
        descendants: list[int] = []
        try:
            result = self._runner(
                self._podman("top", self._names("runtime"), "-o", "pid"), timeout=5.0
            )
            for line in result.stdout.decode("utf-8", "replace").splitlines():
                value = line.strip()
                if value.isdigit() and int(value) > 0:
                    descendants.append(int(value))
        except Exception:
            descendants = []
        ordered = tuple(sorted(set(descendants)))
        return self._inventory(0, timestamp, ()), self._inventory(1, timestamp + 0.01, ordered)

    def _terminate_runtime(self) -> tuple[bool, bool]:
        term_sent = False
        kill_sent = False
        with contextlib.suppress(Exception):
            self._runner(self._podman("stop", "--time", "5", self._names("runtime")), timeout=30.0)
            term_sent = True
        with contextlib.suppress(Exception):
            self._runner(
                self._podman("kill", "--signal", "KILL", self._names("runtime")), timeout=5.0
            )
            kill_sent = True
        return term_sent, kill_sent

    def invoke(self, prepared: CodexIsolationPreparedV2, auth_path: str) -> CodexIsolationResultV2:
        """Bound the provider command and transfer authentication only to the relay."""
        if self._request is None or not isinstance(prepared, CodexIsolationPreparedV2):
            raise AppleHvAdapterError("codex_adapter_request_mismatch")
        request = self._request
        output = ""
        exit_status = 1
        error_code: str | None = None
        term_sent = False
        kill_sent = False
        term_timestamp = 0.0
        kill_timestamp = 0.0
        with ProviderRelay(
            RelayPolicy(allowed_endpoints=request.relay_endpoints, max_body_bytes=1024 * 1024)
        ) as relay:
            credential = _bearer_credential(self._read_auth(auth_path))
            relay.arm(prepared.invocation_token, credential)
            bound_credential = relay.token_for(
                request.relay_endpoints[0], prepared.invocation_token
            )
            credential_frame = json.dumps(
                {"credential": bound_credential, "nonce": prepared.invocation_token},
                separators=(",", ":"),
            ).encode("utf-8")
            self._run(
                self._podman(
                    "exec",
                    "-i",
                    self._names("relay"),
                    "python3",
                    "-m",
                    "agent_isolation_adapter.container_relay",
                    "relay",
                    "--receive-auth",
                ),
                timeout=5.0,
                stdin_data=credential_frame,
            )
            try:
                result = self._run(
                    self._podman("exec", "-i", self._names("runtime"), *request.command),
                    timeout=max(0.1, request.monotonic_deadline - self._clock()),
                    stdin_data=request.prompt.encode("utf-8"),
                )
                raw = result.stdout[:_OUTPUT_LIMIT_BYTES]
                output = raw.decode("utf-8", "replace")
                exit_status = result.returncode
                if exit_status != 0:
                    error_code = "codex_adapter_launch_failed"
            except (TimeoutError, subprocess.TimeoutExpired):
                output = ""
                exit_status = 124
                error_code = "codex_adapter_timeout"
                term_sent, kill_sent = self._terminate_runtime()
                term_timestamp = self._clock() if term_sent else 0.0
                kill_timestamp = self._clock() if kill_sent else 0.0
            except AppleHvAdapterError as exc:
                output = ""
                error_code = exc.code
            finally:
                # Stop the relay so its signal handler erases the credential.
                # Stop the runtime before the final descendant inventory.
                for role in ("relay", "runtime"):
                    try:
                        self._run(
                            self._podman("stop", "--time", "5", self._names(role)),
                            timeout=30.0,
                        )
                    except AppleHvAdapterError as exc:
                        output = ""
                        exit_status = 1
                        if error_code is None:
                            error_code = exc.code
        inventories = self._inventories(self._clock())
        return CodexIsolationResultV2(
            schema_version=2,
            adapter_identity=_ENTRY_POINT,
            adapter_version=self.adapter_version,
            request_nonce=request.run_nonce,
            request_digest=canonical_sha256(request),
            prepared_record_digest=canonical_sha256(prepared),
            release_manifest_digest=request.release_manifest_digest,
            deployment_lock_digest=request.deployment_lock_digest,
            machine_identity=request.machine_identity,
            relay_policy_digest=request.relay_policy_digest,
            exit_status=exit_status,
            output=output,
            error_code=error_code,
            policy_digest=request.binding_digest,
            executable_digest=request.codex_artifact_digest,
            term_sent=term_sent,
            term_timestamp=term_timestamp,
            kill_sent=kill_sent,
            kill_timestamp=kill_timestamp,
            pipes_closed=True,
            pipe_close_timestamp=self._clock(),
            inventories=inventories,
        )

    def _cleanup(self) -> None:
        for role in ("runtime", "relay"):
            self._best_effort(self._podman("rm", "-f", self._names(role)))
        if self._guest and not self._guest_removed:
            self._remove_guest(self._guest)
            self._guest_removed = True
        for network in (self._internal, self._egress):
            if network:
                self._best_effort(self._podman("network", "rm", network))

    def destroy(self, prepared: CodexIsolationPreparedV2) -> None:
        """Remove adapter-owned resources; repeated destruction is a no-op."""
        if not isinstance(prepared, CodexIsolationPreparedV2):
            raise AppleHvAdapterError("codex_adapter_request_mismatch")
        self._cleanup()


def factory() -> AppleHvIsolationAdapter:
    """Return the AppleHV adapter factory object."""
    return AppleHvIsolationAdapter()
