"""Behavior tests for the version-3 runtime session path."""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import pytest

from hephaestus.agents import runtime as agent_runtime
from hephaestus.agents.agent_isolation import (
    ISOLATION_RELAY_GUEST_LISTENER,
    ISOLATION_RELAY_GUEST_SOCKET,
    RELAY_TOKEN_DELIVERY,
    AgentIsolationError,
)
from hephaestus.agents.codex_isolation import (
    CODEX_HARNESS_ID,
    CODEX_VERSION_OUTPUT_PATTERN,
    CodexDescendantInventoryV1,
    CodexExecutionPolicyV1,
    CodexGitReceiptV1,
    CodexIsolationError,
    CodexIsolationPreparedV1,
    CodexIsolationResultV1,
    IsolationRequestV3,
    canonical_sha256,
    codex_version_probe,
)
from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)

_CREDENTIAL = "test-secret-bearer-token-value"
_RELAY_NONCE = "e" * 64
_HOST_SOCKET = "/tmp/hephaestus-relay-test/relay.sock"
_SESSION = (
    '{"allowed_tools":["Bash","Edit","Glob","Grep","Read","Write"],'
    '"lifecycle":"start_new","operation":"implement","session_id":null}'
)
_OUTPUT = '{"type":"thread.started","thread_id":"provider-v3"}\n'


def _git_receipt(worktree: Path, tmp_path: Path) -> CodexGitReceiptV1:
    """Return one valid Git receipt bound to *worktree*."""
    git_dir = tmp_path / "git-dir"
    return CodexGitReceiptV1(
        schema_version=1,
        canonical_worktree=str(worktree),
        git_dir=str(git_dir),
        common_dir=str(tmp_path / "common-dir"),
        index=str(git_dir / "index"),
        repository_config=str(git_dir / "config"),
        worktree_config=str(git_dir / "config.worktree"),
        fixed_environment=(
            ("GIT_ATTR_NOSYSTEM", "1"),
            ("GIT_CONFIG_GLOBAL", "/dev/null"),
            ("GIT_CONFIG_NOSYSTEM", "1"),
            ("GIT_DIR", str(git_dir)),
            ("GIT_INDEX_FILE", str(git_dir / "index")),
            ("GIT_NO_REPLACE_OBJECTS", "1"),
            ("GIT_OPTIONAL_LOCKS", "0"),
            ("GIT_WORK_TREE", str(worktree)),
        ),
        protected_paths=(str(worktree / ".git"),),
        read_only_paths=(str(git_dir),),
        read_write_paths=(str(worktree),),
        identities=(),
        digests=(),
    )


def _v3_request(
    tmp_path: Path,
    *,
    command_overrides: tuple[tuple[str, str], ...] = (
        ("model_provider", '"hephaestus-relay"'),
        ("model_providers.hephaestus-relay.base_url", '"http://127.0.0.1:8080/v1"'),
    ),
) -> tuple[IsolationRequestV3, Path]:
    """Build one valid V3 request and return it with the executable path."""
    worktree = (tmp_path / "worktree").resolve()
    worktree.mkdir(exist_ok=True)
    executable = (tmp_path / "codex-linux").resolve()
    executable.write_bytes(b"\x7fELF-v3-test-executable")
    executable.chmod(0o500)
    executable_status = executable.stat()
    forwarder = (tmp_path / "relay-forwarder").resolve()
    forwarder.write_bytes(b"\x7fELF-v3-test-forwarder")
    forwarder.chmod(0o700)
    forwarder_status = forwarder.stat()
    store = (tmp_path / "codex-sessions" / ("b" * 64)).resolve()
    runs = store / ".runs"
    runs.mkdir(parents=True, mode=0o700)
    runs.chmod(0o700)
    store.chmod(0o700)
    run_nonce = "a" * 64
    profile = runs / run_nonce / "profile"
    profile_read_only, profile_read_write = agent_runtime._codex_profile_policy_paths(
        profile,
        run_nonce,
        include_auth=False,
    )
    receipt = _git_receipt(worktree, tmp_path)
    policy = CodexExecutionPolicyV1(
        schema_version=1,
        read_only_mounts=tuple(sorted({*profile_read_only, str(executable)})),
        read_write_mounts=tuple(sorted({*profile_read_write, str(worktree)})),
        protected_overlay_mounts=(str(worktree / ".git"),),
        provider_relay="host-relay",
        command_network="deny",
        max_output_bytes=1024 * 1024,
        term_grace_seconds=0.2,
        kill_grace_seconds=0.2,
        pipe_close_grace_seconds=0.2,
        inventory_quiescence_seconds=0.001,
        total_deadline=60.0,
    )
    executable_bytes = executable.read_bytes()
    command = [
        str(executable),
        "exec",
        "-c",
        'hephaestus_automation.operation="implement"',
        "-c",
        'hephaestus_automation.allowed_tools=["Bash","Edit","Glob","Grep","Read","Write"]',
    ]
    for key, value in command_overrides:
        command.extend(("-c", f"{key}={value}"))
    command.extend(("--json", "-"))
    environment = tuple(sorted((("CODEX_HOME", str(profile)), ("PATH", "/usr/bin"))))
    prompt = "Bound issue prompt"
    session_identity = (
        "HomericIntelligence/Hephaestus",
        3923,
        "implementer",
        str(worktree),
        "gpt-6.2-sol",
        _SESSION,
    )
    request = IsolationRequestV3(
        schema_version=3,
        run_nonce=run_nonce,
        entry_point_name="podman-linux",
        adapter_api_version=1,
        package_version="1.0.0",
        deployment_lock_digest="b" * 64,
        wheel_digest="c" * 64,
        installed_tree_digest="d" * 64,
        guest_image_ref="ghcr.io/homericintelligence/achaean-lifeboat",
        guest_image_digest="f" * 64,
        repository=session_identity[0],
        issue=session_identity[1],
        role=session_identity[2],
        worktree_path=str(worktree),
        worktree_identity=str(worktree),
        private_profile_path=str(profile),
        command=tuple(command),
        command_digest=canonical_sha256(tuple(command)),
        environment=environment,
        environment_digest=canonical_sha256(environment),
        prompt=prompt,
        prompt_digest=canonical_sha256(prompt),
        monotonic_deadline=time.monotonic() + 60,
        harness_id=CODEX_HARNESS_ID,
        harness_version="codex-cli 0.172.0",
        harness_asset="codex-x86_64-unknown-linux-musl",
        harness_version_probe=codex_version_probe(str(executable)),
        harness_version_output_pattern=CODEX_VERSION_OUTPUT_PATTERN,
        harness_config_overrides=command_overrides,
        executable_platform="linux",
        executable_target="x86_64-unknown-linux-musl",
        executable_path=str(executable),
        executable_digest=hashlib.sha256(executable_bytes).hexdigest(),
        executable_file_identity=(
            executable_status.st_dev,
            executable_status.st_ino,
            executable_status.st_mode,
            executable_status.st_uid,
            executable_status.st_size,
            executable_status.st_mtime_ns,
        ),
        model=session_identity[4],
        session=_SESSION,
        session_identity_digest=canonical_sha256(session_identity),
        relay_socket_guest_path=ISOLATION_RELAY_GUEST_SOCKET,
        relay_socket_host_binding=(_HOST_SOCKET, _RELAY_NONCE),
        forwarder_executable_path=str(forwarder),
        forwarder_executable_digest=hashlib.sha256(forwarder.read_bytes()).hexdigest(),
        forwarder_file_identity=(
            forwarder_status.st_dev,
            forwarder_status.st_ino,
            forwarder_status.st_mode,
            forwarder_status.st_uid,
            forwarder_status.st_size,
            forwarder_status.st_mtime_ns,
        ),
        guest_listener_address=ISOLATION_RELAY_GUEST_LISTENER,
        token_delivery=RELAY_TOKEN_DELIVERY,
        policy=policy,
        policy_digest=canonical_sha256(policy),
        git_receipt=receipt,
        git_receipt_digest=canonical_sha256(receipt),
    )
    return request, executable


def _execution_request() -> ExecutionRequest:
    """Return one host authority request matching the V3 session."""
    return ExecutionRequest(
        AgentRole.IMPLEMENTER,
        AgentOperation.IMPLEMENT,
        SessionLifecycle.START_NEW,
    )


class _V3Adapter:
    """Return valid V3 prepared and result evidence for one session."""

    def __init__(
        self,
        request: IsolationRequestV3,
        *,
        output: str = _OUTPUT,
        invoke_error: BaseException | None = None,
        destroy_error: BaseException | None = None,
    ) -> None:
        self.request = request
        self.output = output
        self.invoke_error = invoke_error
        self.destroy_error = destroy_error
        self.prepared: CodexIsolationPreparedV1 | None = None
        self.auth_paths: list[str] = []
        self.destroyed: list[CodexIsolationPreparedV1] = []

    def prepare(self, request: object) -> CodexIsolationPreparedV1:
        assert request is self.request
        self.prepared = CodexIsolationPreparedV1(
            schema_version=1,
            request_nonce=self.request.run_nonce,
            request_digest=canonical_sha256(self.request),
            guest_boot_nonce="9" * 64,
            guest_image_digest=self.request.guest_image_digest,
            adapter_package_digest=self.request.installed_tree_digest,
            executable_digest=self.request.executable_digest,
            elf_platform="linux",
            elf_target=self.request.executable_target,
            version_output="codex-cli 0.172.0",
            guest_file_identity=self.request.executable_file_identity,
            invocation_token="8" * 64,
            preparation_deadline=min(time.monotonic() + 1.0, self.request.monotonic_deadline),
        )
        return self.prepared

    def invoke(self, prepared: object, auth_path: str) -> CodexIsolationResultV1:
        assert prepared is self.prepared
        self.auth_paths.append(auth_path)
        if self.invoke_error is not None:
            raise self.invoke_error
        assert self.prepared is not None
        policy = cast(CodexExecutionPolicyV1, self.request.policy)
        now = time.monotonic()
        quiescence = policy.inventory_quiescence_seconds
        settled = now + quiescence + 0.001
        time.sleep(max(0.0, settled - time.monotonic()))
        inventories = (
            CodexDescendantInventoryV1(1, 0, now, True, (), False),
            CodexDescendantInventoryV1(1, 1, settled, True, (), False),
        )
        return CodexIsolationResultV1(
            schema_version=1,
            adapter_identity=self.request.entry_point_name,
            adapter_version=self.request.package_version,
            request_nonce=self.request.run_nonce,
            request_digest=canonical_sha256(self.request),
            guest_boot_nonce=self.prepared.guest_boot_nonce,
            prepared_record_digest=canonical_sha256(self.prepared),
            exit_status=0,
            output=self.output,
            error_code=None,
            term_sent=False,
            term_timestamp=0.0,
            kill_sent=False,
            kill_timestamp=0.0,
            pipes_closed=True,
            pipe_close_timestamp=now,
            inventories=inventories,
            policy_digest=self.request.policy_digest,
            executable_digest=self.request.executable_digest,
            git_receipt_digest=self.request.git_receipt_digest,
            session_identity_digest=self.request.session_identity_digest,
        )

    def destroy(self, prepared: object) -> None:
        assert prepared is self.prepared
        if self.destroy_error is not None:
            raise self.destroy_error
        assert self.prepared is not None
        self.destroyed.append(self.prepared)


class _RelaySpy:
    """Record relay start and close calls for one session."""

    def __init__(self, *, start_error: BaseException | None = None) -> None:
        self.start_error = start_error
        self.credentials: list[str] = []
        self.closed = 0

    def start(self, credential: str) -> None:
        self.credentials.append(credential)
        if self.start_error is not None:
            raise self.start_error

    def close(self) -> None:
        self.closed += 1


@dataclass
class _ProfileCalls:
    """Record preserved-state and rollout export calls."""

    preserved: list[Any]
    exported: list[Any]


def _profile_helpers(
    monkeypatch: pytest.MonkeyPatch,
    request: IsolationRequestV3,
) -> _ProfileCalls:
    """Replace profile population and monitoring with small recorded spies."""
    calls = _ProfileCalls(preserved=[], exported=[])

    def populate(current: object) -> Path:
        assert current is request
        profile = Path(request.private_profile_path)
        profile.mkdir(parents=True, mode=0o700)
        profile.chmod(0o700)
        return profile

    def validate_preserved(current: object, **kwargs: Any) -> None:
        calls.preserved.append((current, kwargs))

    def export(current: Path, session_id: str, worktree: Path) -> None:
        calls.exported.append((current, session_id, worktree))

    monkeypatch.setattr(agent_runtime, "_populate_codex_implementation_profile", populate)
    monkeypatch.setattr(agent_runtime, "_validate_codex_profile_inventory", lambda *_a: None)
    monkeypatch.setattr(agent_runtime, "_codex_protected_profile_snapshot", lambda *_a: ())
    monkeypatch.setattr(agent_runtime, "_capture_codex_preserved_state", lambda *_a: {})
    monkeypatch.setattr(agent_runtime, "_validate_codex_preserved_state", validate_preserved)
    monkeypatch.setattr(agent_runtime, "_export_codex_rollout", export)
    return calls


def _run_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    adapter: _V3Adapter | None = None,
    relay: _RelaySpy | None = None,
    request: IsolationRequestV3 | None = None,
    executable: Path | None = None,
    auth_payload: str = json.dumps({"tokens": {"access_token": _CREDENTIAL}}) + "\n",
) -> Any:
    """Call the private runtime boundary for one V3 request."""
    if request is None or executable is None:
        request, executable = _v3_request(tmp_path)
    if adapter is None:
        adapter = _V3Adapter(request)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text(auth_payload, encoding="utf-8")
    auth_source.chmod(0o600)
    descriptor = os.open(executable, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        return agent_runtime._run_admitted_codex_implementation_session(
            adapter=cast(Any, adapter),
            request=request,
            execution_request=_execution_request(),
            executable_descriptor=descriptor,
            auth_source=auth_source,
            relay=cast(Any, relay),
        )
    finally:
        os.close(descriptor)


def test_v3_session_uses_v3_validators_skips_auth_bridge_and_validates_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A valid V3 request runs the V3 validators with no auth bridge."""
    helpers = _profile_helpers_with_request(tmp_path, monkeypatch)
    request, executable = helpers.request, helpers.executable
    adapter = _V3Adapter(request)
    relay = _RelaySpy()
    bridge_calls: list[object] = []
    monkeypatch.setattr(
        agent_runtime,
        "_create_codex_authentication_bridge",
        lambda *args: bridge_calls.append(args),
    )

    result = _run_session(
        tmp_path,
        monkeypatch,
        adapter=adapter,
        relay=relay,
        request=request,
        executable=executable,
    )

    assert result.stdout == _OUTPUT
    assert result.session_id == "provider-v3"
    assert bridge_calls == []
    assert adapter.auth_paths == [""]
    assert adapter.destroyed == [adapter.prepared]
    assert relay.credentials == [_CREDENTIAL]
    assert relay.closed == 1
    assert helpers.calls.preserved
    preserved_args = helpers.calls.preserved[0][1]
    assert preserved_args["authentication_identity"] is None
    assert preserved_args["authentication"] is None
    assert helpers.calls.exported == [
        (Path(request.private_profile_path), "provider-v3", Path(request.worktree_path))
    ]
    transient_auth = (
        Path(request.private_profile_path).parent / ".transient-auth" / request.run_nonce
    )
    assert not transient_auth.exists()


@dataclass
class _ProfileContext:
    """Bundle the request, executable, and recorded helper calls."""

    request: IsolationRequestV3
    executable: Path
    calls: _ProfileCalls


def _profile_helpers_with_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> _ProfileContext:
    """Build the request, then install profile spies around it."""
    request, executable = _v3_request(tmp_path)
    spies = _profile_helpers(monkeypatch, request)
    return _ProfileContext(request=request, executable=executable, calls=spies)


@pytest.mark.parametrize(
    "leak",
    [
        pytest.param(_CREDENTIAL, id="credential"),
        pytest.param(_RELAY_NONCE, id="relay-nonce"),
        pytest.param(_HOST_SOCKET, id="host-socket"),
    ],
)
def test_v3_output_rejects_credential_nonce_and_socket_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    leak: str,
) -> None:
    """V3 result output cannot retain the credential, nonce, or socket path."""
    helpers = _profile_helpers_with_request(tmp_path, monkeypatch)
    adapter = _V3Adapter(
        helpers.request,
        output=f'{{"type":"thread.started","thread_id":"ok"}}\n{leak}\n',
    )
    relay = _RelaySpy()

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        _run_session(
            tmp_path,
            monkeypatch,
            adapter=adapter,
            relay=relay,
            request=helpers.request,
            executable=helpers.executable,
        )

    assert relay.closed == 1
    assert adapter.destroyed == [adapter.prepared]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param(json.dumps({"tokens": {"access_token": _CREDENTIAL}}), id="tokens"),
        pytest.param(json.dumps({"OPENAI_API_KEY": _CREDENTIAL}), id="api-key"),
    ],
)
def test_extract_codex_bearer_token_reads_both_codex_auth_shapes(
    tmp_path: Path,
    payload: str,
) -> None:
    """The credential extractor reads the ChatGPT token or API key value."""
    source = tmp_path / "auth.json"
    source.write_text(payload, encoding="utf-8")
    source.chmod(0o600)

    assert agent_runtime._extract_codex_bearer_token(source) == _CREDENTIAL


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("not-json", id="malformed"),
        pytest.param("[]", id="not-object"),
        pytest.param("{}", id="missing"),
        pytest.param(json.dumps({"tokens": {"access_token": ""}}), id="empty"),
        pytest.param(json.dumps({"tokens": {"access_token": 7}}), id="integer"),
        pytest.param(
            json.dumps({"tokens": {"access_token": "bad token"}}),
            id="whitespace",
        ),
    ],
)
def test_extract_codex_bearer_token_rejects_a_malformed_auth_file(
    tmp_path: Path,
    payload: str,
) -> None:
    """A malformed or empty credential fails closed without leaking the payload."""
    source = tmp_path / "auth.json"
    source.write_text(payload, encoding="utf-8")
    source.chmod(0o600)

    with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
        agent_runtime._extract_codex_bearer_token(source)


def test_v3_session_requires_relay_and_closes_it_on_start_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing or failed relay maps to initialization failure and cleans up."""
    helpers = _profile_helpers_with_request(tmp_path, monkeypatch)
    adapter = _V3Adapter(helpers.request)

    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        _run_session(
            tmp_path,
            monkeypatch,
            adapter=adapter,
            relay=None,
            request=helpers.request,
            executable=helpers.executable,
        )
    assert adapter.destroyed == [adapter.prepared]

    relay = _RelaySpy(start_error=RuntimeError("relay spawn failed"))
    with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
        _run_session(
            tmp_path,
            monkeypatch,
            adapter=adapter,
            relay=relay,
            request=helpers.request,
            executable=helpers.executable,
        )
    assert relay.credentials == [_CREDENTIAL]
    assert relay.closed == 1


def test_v3_failed_terminal_proof_skips_state_validation_and_rollout_export(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without terminal proof, V3 does not run the preserved-state or export path."""
    helpers = _profile_helpers_with_request(tmp_path, monkeypatch)
    adapter = _V3Adapter(
        helpers.request,
        destroy_error=CodexIsolationError("codex_adapter_inventory_uncertain"),
    )
    relay = _RelaySpy()

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        _run_session(
            tmp_path,
            monkeypatch,
            adapter=adapter,
            relay=relay,
            request=helpers.request,
            executable=helpers.executable,
        )

    assert helpers.calls.preserved == []
    assert helpers.calls.exported == []
    assert relay.closed == 1
    assert adapter.auth_paths == [""]
    assert adapter.destroyed == []


def test_v3_invalid_harness_binding_fails_before_guest_prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unbound harness asset is rejected before the adapter prepares a guest."""
    request, executable = _v3_request(tmp_path)
    bad_request = replace(request, harness_asset="codex-aarch64-unknown-linux-musl")
    adapter = _V3Adapter(bad_request)
    relay = _RelaySpy()

    with pytest.raises(AgentIsolationError, match="agent_isolation_harness_binding_invalid"):
        _run_session(
            tmp_path,
            monkeypatch,
            adapter=adapter,
            relay=relay,
            request=bad_request,
            executable=executable,
        )

    assert adapter.prepared is None
    assert adapter.auth_paths == []
    assert relay.credentials == []
    assert relay.closed == 0


def test_v3_preserved_state_scan_runs_without_authentication_patterns(
    tmp_path: Path,
) -> None:
    """The V3 preserved-state path accepts clean state without an auth bridge."""
    request, _executable = _v3_request(tmp_path)
    profile = Path(request.private_profile_path)
    profile.mkdir(parents=True, mode=0o700)
    profile.chmod(0o700)
    athena = profile / "plugins" / "cache" / "athena" / "athena" / "0.5.1"
    athena.mkdir(parents=True)
    package = athena / "package.json"
    package.write_text('{"version":"0.5.1"}', encoding="utf-8")
    config = profile / "config.toml"
    config.write_text("sealed configuration\n", encoding="utf-8")
    package.chmod(0o400)
    config.chmod(0o400)
    for directory in (
        athena,
        athena.parent,
        athena.parent.parent,
        athena.parent.parent.parent,
        athena.parent.parent.parent.parent,
    ):
        directory.chmod(0o500)
    protected = agent_runtime._codex_protected_profile_snapshot(profile)
    baseline = agent_runtime._capture_codex_preserved_state(request)
    (Path(request.worktree_path) / "note.txt").write_text("clean state\n", encoding="utf-8")

    agent_runtime._validate_codex_preserved_state(
        request,
        protected_snapshot=protected,
        authentication_identity=None,
        authentication=None,
        baseline=baseline,
    )

    assert profile.is_dir()
    assert (Path(request.worktree_path) / "note.txt").read_text(encoding="utf-8") == "clean state\n"


@dataclass(frozen=True, slots=True)
class _ForeignV3Policy:
    """One frozen policy record that is not a Codex execution policy."""

    read_only_mounts: tuple[str, ...] = ()


def test_v3_profile_policy_rejects_a_non_codex_policy_type(tmp_path: Path) -> None:
    """A V3 request with a foreign frozen policy fails with a stable code."""
    request, _executable = _v3_request(tmp_path)
    foreign = _ForeignV3Policy()
    request = replace(
        request,
        policy=foreign,
        policy_digest=canonical_sha256(foreign),
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_protocol_mismatch"):
        agent_runtime._validate_codex_profile_policy_v3(request)


def test_v3_profile_policy_rejects_a_transient_auth_mount(tmp_path: Path) -> None:
    """The V3 policy cannot mount a transient authentication path."""
    request, _executable = _v3_request(tmp_path)
    auth_path = agent_runtime._codex_authentication_path(
        Path(request.private_profile_path),
        request.run_nonce,
    )
    policy = cast(CodexExecutionPolicyV1, request.policy)
    bad_policy = CodexExecutionPolicyV1(
        schema_version=1,
        read_only_mounts=tuple(sorted({*policy.read_only_mounts, str(auth_path)})),
        read_write_mounts=policy.read_write_mounts,
        protected_overlay_mounts=policy.protected_overlay_mounts,
        provider_relay=policy.provider_relay,
        command_network="deny",
        max_output_bytes=policy.max_output_bytes,
        term_grace_seconds=policy.term_grace_seconds,
        kill_grace_seconds=policy.kill_grace_seconds,
        pipe_close_grace_seconds=policy.pipe_close_grace_seconds,
        inventory_quiescence_seconds=policy.inventory_quiescence_seconds,
        total_deadline=policy.total_deadline,
    )
    request = replace(
        request,
        policy=bad_policy,
        policy_digest=canonical_sha256(bad_policy),
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        agent_runtime._validate_codex_profile_policy_v3(request)
