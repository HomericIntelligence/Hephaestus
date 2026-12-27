"""Behavior tests for the darwin/arm64 AppleHV adapter lifecycle."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from agent_isolation_adapter.applehv import (
    AppleHvAdapterError,
    AppleHvIsolationAdapter,
    factory,
)

_NONCE = "a" * 64
_MACHINE = "hephaestus-isolation-1111"
_PODMAN_PREFIX = ("podman", "--connection", _MACHINE)


def _request(tmp_path: Path) -> Any:
    iso = __import__("hephaestus.agents.codex_isolation", fromlist=["object"])
    codex_artifact = tmp_path / "release" / "codex"
    codex_artifact.parent.mkdir()
    codex_artifact.write_bytes(b"\x7fELF" + b"test-codex" * 16)
    bindings = (
        "1" * 64,
        "2" * 64,
        "hephaestus-isolation-1111",
        "3" * 64,
        "4" * 64,
        "5" * 64,
        ("darwin", "arm64", "applehv"),
        (4, 8192, 20),
        str(codex_artifact.resolve()),
        iso.canonical_sha256(codex_artifact.read_bytes()),
        ("https://provider.example.invalid/v1/messages",),
        "6" * 64,
        "7" * 64,
    )
    command = ("codex", "exec", "--json", "bound prompt")
    environment = (("CODEX_HOME", "/guest"), ("LANG", "C.UTF-8"))
    identity = ("HomericIntelligence/Hephaestus", 3062, "implementer", "/guest", "model", "s1")
    return iso.CodexIsolationRequestV2(
        schema_version=2,
        run_nonce=_NONCE,
        entry_point_name="podman-applehv",
        adapter_api_version=1,
        package_version="1.0.0",
        release_manifest_digest=bindings[0],
        deployment_lock_digest=bindings[1],
        machine_identity=bindings[2],
        machine_image_digest=bindings[3],
        oci_archive_digest=bindings[4],
        relay_policy_digest=bindings[5],
        supported_host=bindings[6],
        resources=bindings[7],
        codex_artifact_path=bindings[8],
        codex_artifact_digest=bindings[9],
        relay_endpoints=bindings[10],
        wheel_digest=bindings[11],
        installed_tree_digest=bindings[12],
        binding_digest=iso.canonical_sha256(bindings),
        command=command,
        command_digest=iso.canonical_sha256(command),
        environment=environment,
        environment_digest=iso.canonical_sha256(environment),
        prompt="Bound macOS issue prompt",
        prompt_digest=iso.canonical_sha256("Bound macOS issue prompt"),
        worktree_path=str((tmp_path / "worktree").resolve()),
        private_profile_path=str((tmp_path / "profile").resolve()),
        repository=identity[0],
        issue=identity[1],
        role=identity[2],
        worktree_identity=identity[3],
        model=identity[4],
        session=identity[5],
        session_identity_digest=iso.canonical_sha256(identity),
        monotonic_deadline=900.0,
    )


class FakeSeams:
    """Record every external boundary call for lifecycle assertions."""

    def __init__(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.stdin_frames: list[bytes | None] = []
        self.auth_reads: list[str] = []
        self.auth_payload = b'{"tokens":{"access_token":"not-a-real-credential"}}'
        self.written: list[str] = []
        self.staged: list[tuple[str, str, str, str]] = []
        self.removed: list[str] = []
        self._fail_network_creates = False

    def fail_network_creates(self) -> None:
        self._fail_network_creates = True

    def run(self, args: tuple[str, ...], *, timeout: float, stdin_data: bytes | None = None) -> Any:
        from types import SimpleNamespace

        self.commands.append(args)
        self.stdin_frames.append(stdin_data)
        if self._fail_network_creates and args[3:5] == ("network", "create"):
            return SimpleNamespace(returncode=125, stdout=b"", stderr=b"network failed")
        if "top" in args:
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"completed output", stderr=b"")

    def read_auth(self, path: str) -> bytes:
        self.auth_reads.append(path)
        return self.auth_payload

    def write_guest(self, path: str) -> None:
        self.written.append(path)

    def stage_guest(self, guest: str, request: Any) -> None:
        self.staged.append(
            (
                guest,
                request.codex_artifact_path,
                request.worktree_path,
                request.private_profile_path,
            )
        )

    def remove_guest(self, path: str) -> None:
        self.removed.append(path)


def _adapter(seams: FakeSeams) -> AppleHvIsolationAdapter:
    return AppleHvIsolationAdapter(
        runner=seams.run,
        read_auth=seams.read_auth,
        write_guest=seams.write_guest,
        stage_guest=seams.stage_guest,
        remove_guest=seams.remove_guest,
        clock=lambda: 100.0,
    )


def test_prepare_uses_two_networks_nonce_ownership_and_no_host_mounts(
    tmp_path: Path,
) -> None:
    """Preparation keeps the runtime internal and the relay on internal+egress."""
    seams = FakeSeams()
    request = _request(tmp_path)

    prepared = _adapter(seams).prepare(request)

    networks = [c for c in seams.commands if c[3:5] == ("network", "create")]
    assert networks == [
        (*_PODMAN_PREFIX, "network", "create", "--internal", f"codex-internal-{_NONCE[:24]}"),
        (*_PODMAN_PREFIX, "network", "create", f"codex-egress-{_NONCE[:24]}"),
    ]
    runtime = next(
        c for c in seams.commands if c[:5] == (*_PODMAN_PREFIX, "run", "-d") and "runtime" in c
    )
    assert seams.staged == [
        (
            f"/tmp/hephaestus-isolation-{_NONCE[:24]}",
            request.codex_artifact_path,
            request.worktree_path,
            request.private_profile_path,
        )
    ]
    relay = next(
        c for c in seams.commands if c[:5] == (*_PODMAN_PREFIX, "run", "-d") and "relay" in c
    )
    network_index = runtime.index("--network")
    assert runtime[network_index : network_index + 2] == (
        "--network",
        f"codex-internal-{_NONCE[:24]}",
    )
    assert f"codex-egress-{_NONCE[:24]}" not in runtime
    assert f"codex-egress-{_NONCE[:24]}" in relay
    assert "--cap-drop=ALL" in runtime
    assert "--security-opt=no-new-privileges" in runtime
    assert f"sha256:{request.oci_archive_digest}" in runtime
    assert f"sha256:{request.oci_archive_digest}" in relay
    relay_nonce = f"CODEX_RELAY_NONCE={request.run_nonce}"
    relay_endpoint = f"CODEX_RELAY_ENDPOINT={request.relay_endpoints[0]}"
    assert relay_nonce in " ".join(relay)
    assert relay_endpoint in " ".join(relay)
    assert relay[-1] == "relay"
    assert runtime[-1] == "runtime"
    environment = " ".join(runtime)
    for name, value in request.environment:
        assert f"{name}={value}" in environment
    assert all(c[:3] == _PODMAN_PREFIX for c in seams.commands)
    for command in seams.commands:
        joined = " ".join(command)
        assert "--privileged" not in joined
        assert "--cap-add" not in joined
        assert str(tmp_path) not in joined
        assert "registry.invalid" not in joined
    assert "--workdir /workspace/worktree" in " ".join(runtime)
    assert "--workdir /opt/hephaestus-isolation" in " ".join(relay)
    assert not any(part.startswith("--mount") for part in relay)
    assert all(_NONCE[:24] in " ".join(c) for c in seams.commands if "run" in c)
    assert seams.written == [f"/tmp/hephaestus-isolation-{_NONCE[:24]}"]
    assert prepared.machine_identity == request.machine_identity
    assert prepared.machine_image_digest == request.machine_image_digest
    assert prepared.oci_archive_digest == request.oci_archive_digest
    assert prepared.adapter_package_digest == request.wheel_digest
    assert prepared.guest_boot_nonce == _NONCE
    assert len(prepared.invocation_token) == 64
    assert prepared.preparation_deadline == request.monotonic_deadline


def test_prepare_failure_cleans_up_containers_and_networks(tmp_path: Path) -> None:
    """A failed network creation leaves no adapter-owned resources."""
    seams = FakeSeams()
    seams.fail_network_creates()
    adapter = _adapter(seams)

    with pytest.raises(AppleHvAdapterError):
        adapter.prepare(_request(tmp_path))

    destroyed = [c for c in seams.commands if c[3:5] in {("rm", "-f"), ("network", "rm")}]
    assert any(f"codex-internal-{_NONCE[:24]}" in c for c in destroyed)
    assert all(c[:3] == _PODMAN_PREFIX for c in seams.commands)
    assert seams.written == []


def test_invoke_transfers_auth_to_relay_only_and_returns_v2_evidence(
    tmp_path: Path,
) -> None:
    """Invocation never gives the credential to the runtime container."""
    seams = FakeSeams()
    adapter = _adapter(seams)
    request = _request(tmp_path)
    prepared = adapter.prepare(request)
    api_v2 = __import__("hephaestus.agents.codex_isolation", fromlist=["object"])

    result = adapter.invoke(prepared, "/auth/temporary.json")

    assert seams.auth_reads == ["/auth/temporary.json"]
    relay_exec = seams.commands.index(
        (
            *_PODMAN_PREFIX,
            "exec",
            "-i",
            f"codex-relay-{_NONCE[:24]}",
            "python3",
            "-m",
            "agent_isolation_adapter.container_relay",
            "relay",
            "--receive-auth",
        )
    )
    import json

    credential_frame = json.loads(seams.stdin_frames[relay_exec] or b"{}")
    assert credential_frame == {
        "credential": "not-a-real-credential",
        "nonce": prepared.invocation_token,
    }
    runtime_exec_index = next(
        index
        for index, command in enumerate(seams.commands)
        if command[3:5] == ("exec", "-i") and f"codex-runtime-{_NONCE[:24]}" in command
    )
    runtime_exec = seams.commands[runtime_exec_index]
    assert runtime_exec[-1] == "bound prompt"
    assert seams.stdin_frames[runtime_exec_index] == request.prompt.encode("utf-8")
    assert all(c[:3] == _PODMAN_PREFIX for c in seams.commands)
    assert "not-a-real-credential" not in " ".join(" ".join(c) for c in seams.commands)
    api_v2.validate_result_v2(request, prepared, result)
    assert result.output == "completed output"
    assert result.exit_status == 0
    assert result.adapter_identity == "podman-applehv"
    assert result.executable_digest == request.codex_artifact_digest
    assert result.policy_digest == request.binding_digest
    assert not result.term_sent and not result.kill_sent
    assert result.term_timestamp == 0.0 and result.kill_timestamp == 0.0


@pytest.mark.parametrize(
    "auth",
    [b"not-json", b"{}", b'{"tokens":{"access_token":"two words"}}'],
    ids=["invalid-json", "missing-token", "unsafe-token"],
)
def test_invoke_rejects_invalid_authentication_before_relay_exec(
    tmp_path: Path, auth: bytes
) -> None:
    """An invalid auth document cannot start a relay or runtime exec call."""
    seams = FakeSeams()
    seams.auth_payload = auth
    adapter = _adapter(seams)
    prepared = adapter.prepare(_request(tmp_path))

    with pytest.raises(AppleHvAdapterError, match="initialization"):
        adapter.invoke(prepared, "/auth/temporary.json")

    assert not any(command[3] == "exec" for command in seams.commands)


def test_destroy_is_idempotent_and_removes_guest_directory(tmp_path: Path) -> None:
    """Destroy removes containers, networks, and the nonce-owned guest directory."""
    seams = FakeSeams()
    adapter = _adapter(seams)
    prepared = adapter.prepare(_request(tmp_path))

    adapter.destroy(prepared)
    adapter.destroy(prepared)

    assert seams.removed == [f"/tmp/hephaestus-isolation-{_NONCE[:24]}"]
    assert len([c for c in seams.commands if c[3:5] == ("network", "rm")]) == 4
    assert all(c[:3] == _PODMAN_PREFIX for c in seams.commands)


def test_invoke_caps_output_and_terminates_on_timeout(tmp_path: Path) -> None:
    """A timed-out command records bounded output, termination, and empty inventories."""
    import subprocess

    timeouts: list[float] = []

    def timeout_run(
        args: tuple[str, ...], *, timeout: float, stdin_data: bytes | None = None
    ) -> Any:
        if args[3:5] == ("exec", "-i") and f"codex-runtime-{_NONCE[:24]}" in args:
            timeouts.append(timeout)
            raise subprocess.TimeoutExpired(args, 1.0)
        return seams.run(args, timeout=timeout)

    seams = FakeSeams()
    adapter = AppleHvIsolationAdapter(
        runner=timeout_run,
        read_auth=seams.read_auth,
        write_guest=seams.write_guest,
        stage_guest=seams.stage_guest,
        remove_guest=seams.remove_guest,
        clock=lambda: 100.0,
    )
    prepared = adapter.prepare(_request(tmp_path))

    result = adapter.invoke(prepared, "/auth/temporary.json")

    assert timeouts == [prepared.preparation_deadline - 100.0]
    assert result.exit_status == 124
    assert result.error_code == "codex_adapter_timeout"
    assert result.term_sent and result.kill_sent
    assert result.pipes_closed
    assert len(result.inventories) == 2
    assert all(not item.descendants and item.complete for item in result.inventories)
    assert result.term_timestamp > 0.0
    assert result.kill_timestamp > 0.0


def test_factory_returns_applehv_adapter() -> None:
    """The entry-point factory returns the AppleHV adapter."""
    adapter = factory()
    assert isinstance(adapter, AppleHvIsolationAdapter)
    assert adapter.adapter_distribution == "hephaestus-agent-isolation-adapter"
    assert adapter.adapter_version == "1.0.0"
    assert adapter.installed_tree_sha256 == "0" * 64
    assert adapter.ACCEPTED_REQUEST_SCHEMA_VERSIONS == (2,)


def test_default_guest_seams_stage_and_remove_only_owned_paths() -> None:
    """The factory defaults create and remove only nonce-owned guest directories."""
    import tempfile

    from agent_isolation_adapter.applehv import (
        _remove_guest_directory,
        _stage_guest_directory,
    )

    with tempfile.TemporaryDirectory(prefix="hephaestus-isolation-", dir="/tmp") as root:
        guest = str(Path(root) / "guest")
        _stage_guest_directory(guest)
        assert Path(guest).stat().st_mode & 0o777 == 0o700
        _remove_guest_directory(guest)
        assert not Path(guest).exists()

    with pytest.raises(AppleHvAdapterError):
        _stage_guest_directory("/tmp/unrelated-guest")


def test_guest_staging_copies_the_locked_artifact_and_allowed_snapshots(
    tmp_path: Path,
) -> None:
    """Guest staging verifies the artifact and never follows source symlinks."""
    import hashlib
    import tempfile

    from agent_isolation_adapter.applehv import _stage_guest_directory, _stage_guest_inputs

    request = _request(tmp_path)
    worktree = Path(request.worktree_path)
    profile = Path(request.private_profile_path)
    worktree.mkdir()
    profile.mkdir()
    (worktree / "change.py").write_text("print('bound')\n", encoding="utf-8")
    (profile / "config.toml").write_text("model = 'bound'\n", encoding="utf-8")
    with tempfile.TemporaryDirectory(prefix="hephaestus-isolation-", dir="/tmp") as root:
        guest = str(Path(root) / "guest")
        _stage_guest_directory(guest)
        _stage_guest_inputs(guest, request)
        staged = Path(guest)
        executable = staged / "bin" / "codex"
        assert executable.stat().st_mode & 0o777 == 0o500
        assert hashlib.sha256(executable.read_bytes()).hexdigest() == (
            request.codex_artifact_digest
        )
        assert (staged / "worktree" / "change.py").read_text(encoding="utf-8") == (
            "print('bound')\n"
        )
        assert (staged / "worktree" / "change.py").stat().st_mode & 0o777 == 0o600
        assert (staged / "profile" / "config.toml").stat().st_mode & 0o777 == 0o400

        (worktree / "escape").symlink_to(tmp_path / "release" / "codex")
        with pytest.raises(AppleHvAdapterError, match="initialization"):
            _stage_guest_inputs(guest, request)
