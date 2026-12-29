"""Tests for provider-neutral agent runtime helpers."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import inspect
import json
import logging
import os
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from hephaestus.agents import codex_isolation, runtime as agent_runtime
from hephaestus.agents.codex_isolation import (
    CodexIsolationAdapterV1,
    CodexIsolationError,
    CodexIsolationResultV1,
)
from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionPolicy,
    ExecutionPolicyError,
    ExecutionRequest,
    SessionLifecycle,
)
from hephaestus.io.scoped_files import OwnedFileCleanupError

PI_SMOKE_COMMAND_PREFIX = [
    "pi",
    "--mode",
    "json",
    "--print",
    "--no-session",
    "--no-approve",
    "--no-context-files",
    "--no-extensions",
    "--no-skills",
    "--no-prompt-templates",
    "--no-themes",
    "--offline",
    "--no-tools",
]


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_durable_model_selection_rejects_unversioned_metadata(provider: str) -> None:
    """A durable model selection requires its current format marker."""
    with pytest.raises(ValueError, match="invalid durable provider model selection"):
        agent_runtime.validate_durable_model_selection(provider, "model", None)


@pytest.mark.parametrize("provider", agent_runtime.AGENT_CHOICES)
@pytest.mark.parametrize("model", ["", "model:medium"])
def test_durable_model_selection_accepts_current_format_defaults(provider: str, model: str) -> None:
    """The current format accepts provider defaults and explicit model selections."""
    agent_runtime.validate_durable_model_selection(provider, model, 1)


@pytest.fixture
def private_pi_temp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Isolate prompt storage and ACL commands when a test mocks Pi itself."""
    temp_dir = tmp_path / "private-pi-temp"
    temp_dir.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_dir))
    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", lambda *_args, **_kwargs: None)
    return temp_dir


def test_pi_capability_contract_separates_native_packages_and_unsupported_controls() -> None:
    """Pi's runtime boundary must expose its fail-closed parity contract."""
    capabilities = agent_runtime.AGENT_CAPABILITIES["pi"]

    assert capabilities.core_capabilities == frozenset(
        {
            agent_runtime.AgentCapability.FILE_READ,
            agent_runtime.AgentCapability.FILE_WRITE,
            agent_runtime.AgentCapability.SHELL,
            agent_runtime.AgentCapability.SEARCH,
            agent_runtime.AgentCapability.SESSION,
            agent_runtime.AgentCapability.RESUME,
            agent_runtime.AgentCapability.SKILL,
            agent_runtime.AgentCapability.TOOL_ALLOWLIST,
        }
    )
    assert capabilities.package_capabilities == frozenset(
        {
            agent_runtime.AgentCapability.SUBAGENT,
            agent_runtime.AgentCapability.WEB_ACCESS,
        }
    )
    assert capabilities.unavailable_capabilities == frozenset(
        {
            agent_runtime.AgentCapability.INTERACTIVE_APPROVAL,
            agent_runtime.AgentCapability.OS_SANDBOX,
        }
    )
    assert capabilities.core_capabilities.isdisjoint(capabilities.package_capabilities)
    assert capabilities.core_capabilities.isdisjoint(capabilities.unavailable_capabilities)
    assert capabilities.package_capabilities.isdisjoint(capabilities.unavailable_capabilities)
    assert (
        capabilities.core_capabilities
        | capabilities.package_capabilities
        | capabilities.unavailable_capabilities
    ) == frozenset(agent_runtime.AgentCapability)
    assert capabilities.direct_runner is True
    assert capabilities.supports_approval is False
    assert capabilities.supports_sandbox is False
    assert capabilities.supports_sessions is True


def _write_pi_models_config(home: Path) -> None:
    """Create a minimal Pi model config under a fake home directory."""
    config_path = home / ".pi" / "agent" / "models.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text('{"models": {"local-test": {}}}', encoding="utf-8")


def test_parse_codex_json_events_extracts_session_id_and_messages() -> None:
    """Codex JSONL exposes the resumable UUID in the session_meta event."""
    text = "\n".join(
        [
            '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}',
            '{"type":"agent_message","message":"first"}',
            '{"type":"agent_message","message":"second"}',
        ]
    )

    session_id, output = agent_runtime._parse_codex_json_events(text)

    assert session_id == "019e1e57-7652-7892-b1ca-c31c93d4b160"
    assert output == "first\nsecond"


def test_parse_codex_json_events_extracts_nested_agent_message() -> None:
    """Current Codex JSONL nests user-visible messages inside event_msg payloads."""
    text = "\n".join(
        [
            '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}',
            '{"type":"event_msg","payload":{"type":"agent_message","message":"nested"}}',
        ]
    )

    session_id, output = agent_runtime._parse_codex_json_events(text)

    assert session_id == "019e1e57-7652-7892-b1ca-c31c93d4b160"
    assert output == "nested"


def test_parse_pi_json_events_extracts_session_id_and_final_message() -> None:
    """Pi JSON mode starts with a session header and emits final assistant messages."""
    text = "\n".join(
        [
            '{"type":"session","version":3,"id":"pi-session-123","cwd":"/repo"}',
            (
                '{"type":"message_end","message":{"role":"assistant",'
                '"content":[{"type":"text","text":"final answer"}]}}'
            ),
        ]
    )

    session_id, output = agent_runtime._parse_pi_json_events(text)

    assert session_id == "pi-session-123"
    assert output == "final answer"


def test_parse_pi_json_events_prefers_turn_end_message() -> None:
    """The parser should handle the canonical turn_end event shape too."""
    text = "\n".join(
        [
            '{"type":"session","id":"pi-session-456"}',
            (
                '{"type":"turn_end","message":{"role":"assistant",'
                '"content":[{"type":"text","text":"turn answer"}]},'
                '"toolResults":[]}'
            ),
        ]
    )

    session_id, output = agent_runtime._parse_pi_json_events(text)

    assert session_id == "pi-session-456"
    assert output == "turn answer"


def test_parse_pi_json_events_keeps_final_message_once() -> None:
    """Pi may emit the same assistant response at multiple terminal event levels."""
    text = "\n".join(
        [
            '{"type":"session","id":"pi-session-456"}',
            (
                '{"type":"message_end","message":{"role":"assistant",'
                '"content":[{"type":"text","text":"draft answer"}]}}'
            ),
            (
                '{"type":"turn_end","message":{"role":"assistant",'
                '"content":[{"type":"text","text":"final answer"}]}}'
            ),
            (
                '{"type":"agent_end","messages":[{"role":"assistant",'
                '"content":[{"type":"text","text":"final answer"}]}]}'
            ),
        ]
    )

    session_id, output = agent_runtime._parse_pi_json_events(text)

    assert session_id == "pi-session-456"
    assert output == "final answer"


class _FakeCodexPopen:
    def __init__(
        self,
        cmd: list[str],
        *,
        proc_stdout: str,
        proc_stderr: str = "",
        final_message: str = "",
        hang: bool = False,
        returncode: int = 0,
        captured_input: list[str | None] | None = None,
        **_: Any,
    ) -> None:
        self.cmd = cmd
        self.stdout = proc_stdout
        self.stderr = proc_stderr
        self.hang = hang
        self.returncode = returncode
        self.killed = False
        self.terminated = False
        self._captured_input = captured_input
        output_path = Path(cmd[cmd.index("--output-last-message") + 1])
        output_path.write_text(final_message, encoding="utf-8")

    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        if self._captured_input is not None:
            self._captured_input.append(input)
        del timeout
        if self.hang and not (self.killed or self.terminated):
            raise subprocess.TimeoutExpired(self.cmd, 1)
        return self.stdout, self.stderr

    def poll(self) -> int | None:
        if self.hang and not (self.killed or self.terminated):
            return None
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9


def test_run_codex_session_returns_session_id_and_last_message(tmp_path: Path) -> None:
    """The runtime should prefer --output-last-message and preserve session id."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = (
            '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}\n'
            '{"type":"agent_message","message":"fallback"}\n'
        )
        return _FakeCodexPopen(cmd, proc_stdout=stdout, final_message="final answer", **kwargs)

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )

    assert result.session_id == "019e1e57-7652-7892-b1ca-c31c93d4b160"
    assert result.stdout == "final answer"


def test_codex_implementation_runtime_seam_is_available() -> None:
    """Only automation can use the private implementation-isolation entry point."""
    assert callable(getattr(agent_runtime, "_run_admitted_codex_implementation_session", None))
    assert not hasattr(agent_runtime, "run_codex_implementation_session")


def test_public_session_apis_do_not_accept_adapter_or_frozen_request() -> None:
    """Public direct Codex APIs cannot bypass automation admission."""
    for function in (agent_runtime.run_agent_session, agent_runtime.resume_agent_session):
        parameters = inspect.signature(function).parameters
        assert "codex_isolation_adapter" not in parameters
        assert "codex_isolation_request" not in parameters


@pytest.mark.parametrize(
    ("operation", "tools", "accepted"),
    [
        (AgentOperation.REBASE_CONFLICT, ["Edit", "Glob", "Grep", "Read", "Write"], True),
        (AgentOperation.IMPLEMENT, ["Edit", "Glob", "Grep", "Read", "Write"], False),
        (AgentOperation.IMPLEMENT, ["Glob", "Grep", "Read", "Write"], False),
        (AgentOperation.IMPLEMENT, ["Edit", "Glob", "Grep", "Read", "Unknown", "Write"], False),
        (AgentOperation.TEST_FIX, ["Edit", "Glob", "Grep", "Read", "Write"], False),
    ],
)
def test_codex_rebase_conflict_tool_grant_is_closed(
    tmp_path: Path, operation: AgentOperation, tools: list[str], accepted: bool
) -> None:
    """Accept the exact dedicated rebase-conflict grant without a shell tool."""
    request = _codex_implementation_request(tmp_path)
    request.session = json.dumps(
        {
            "allowed_tools": tools,
            "lifecycle": "start_new",
            "operation": operation.value,
            "session_id": None,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    request.command = (
        "codex",
        "exec",
        "-c",
        f"hephaestus_automation.operation={json.dumps(operation.value)}",
        "-c",
        "hephaestus_automation.allowed_tools=" + json.dumps(tools, separators=(",", ":")),
        "--json",
        "-",
    )
    execution = ExecutionRequest(AgentRole.IMPLEMENTER, operation, SessionLifecycle.START_NEW)
    if accepted:
        assert agent_runtime._validate_codex_session_authority(request, execution) is None
    else:
        with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
            agent_runtime._validate_codex_session_authority(request, execution)


@pytest.mark.parametrize("resume_session", [False, True])
@pytest.mark.parametrize("wrong_session_argument", [False, True])
@pytest.mark.parametrize(
    "model",
    [
        "resume",
        "-c",
        'hephaestus_automation.operation="implement"',
        'hephaestus_automation.allowed_tools=["Bash","Edit","Glob","Grep","Read","Write"]',
    ],
)
def test_codex_literal_resume_model_does_not_select_session_lifecycle(
    tmp_path: Path, resume_session: bool, wrong_session_argument: bool, model: str
) -> None:
    """Model values cannot select a subcommand or supply the resume identity."""
    request = _codex_implementation_request(tmp_path)
    authority = json.loads(request.session)
    lifecycle = SessionLifecycle.RESUME_REQUIRED if resume_session else SessionLifecycle.START_NEW
    authority.update(
        lifecycle=lifecycle.value, session_id="provider-session" if resume_session else None
    )
    request.session = json.dumps(authority)
    prefix: tuple[str, ...] = ("codex", "exec")
    if resume_session:
        prefix += ("resume", "wrong-session" if wrong_session_argument else "provider-session")
    model = "provider-session" if wrong_session_argument else model
    request.command = (*prefix, "--model", model, *request.command[2:])
    execution = ExecutionRequest(AgentRole.IMPLEMENTER, AgentOperation.IMPLEMENT, lifecycle)
    if resume_session and wrong_session_argument:
        with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
            agent_runtime._validate_codex_session_authority(request, execution)
    else:
        assert (
            agent_runtime._validate_codex_session_authority(request, execution)
            == authority["session_id"]
        )


def test_codex_v1_session_field_binds_exact_lifecycle_and_resume_id(tmp_path: Path) -> None:
    """The existing V1 session field binds all host operation authority."""
    request = _codex_implementation_request(tmp_path)
    start = ExecutionRequest(
        AgentRole.IMPLEMENTER,
        AgentOperation.IMPLEMENT,
        SessionLifecycle.START_NEW,
    )
    resume = ExecutionRequest(
        AgentRole.IMPLEMENTER,
        AgentOperation.IMPLEMENT,
        SessionLifecycle.RESUME_REQUIRED,
    )

    assert agent_runtime._validate_codex_session_authority(request, start) is None
    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        agent_runtime._validate_codex_session_authority(request, resume)

    request.session = (
        '{"allowed_tools":["Bash","Edit","Glob","Grep","Read","Write"],'
        '"lifecycle":"resume_required","operation":"implement",'
        '"session_id":"provider-3019"}'
    )
    request.command = (
        "codex",
        "exec",
        "resume",
        "provider-3019",
        "-c",
        'hephaestus_automation.operation="implement"',
        "-c",
        'hephaestus_automation.allowed_tools=["Bash","Edit","Glob","Grep","Read","Write"]',
        "--json",
        "-",
    )
    assert agent_runtime._validate_codex_session_authority(request, resume) == "provider-3019"
    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        agent_runtime._validate_codex_session_authority(request, start)

    mismatched_operation = ExecutionRequest(
        AgentRole.IMPLEMENTER,
        AgentOperation.ADDRESS_REVIEW,
        SessionLifecycle.RESUME_REQUIRED,
    )
    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        agent_runtime._validate_codex_session_authority(request, mismatched_operation)

    request.session = request.session.replace('"Write"]', '"Write","Unknown"]')
    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        agent_runtime._validate_codex_session_authority(request, resume)


class _CodexImplementationAdapter:
    """Supply controlled two-phase results for the runtime boundary tests."""

    def __init__(self, invoke_result: object) -> None:
        self.prepared = SimpleNamespace(
            preparation_deadline=time.monotonic() + 60,
            guest_boot_nonce="a" * 64,
        )
        if isinstance(invoke_result, SimpleNamespace) and not hasattr(invoke_result, "exit_status"):
            invoke_result.exit_status = 0
        self.invoke_result = invoke_result
        self.auth_paths: list[Path] = []

    def prepare(self, _request: object) -> object:
        return self.prepared

    def invoke(self, prepared: object, auth_path: str) -> object:
        assert prepared is self.prepared
        path = Path(auth_path)
        assert path.is_file()
        self.auth_paths.append(path)
        if isinstance(self.invoke_result, BaseException):
            raise self.invoke_result
        return self.invoke_result

    def destroy(self, _prepared: object) -> None:
        """Destroy a prepared test guest that did not start."""


def _codex_implementation_request(tmp_path: Path) -> Any:
    """Return the runtime fields used by a controlled request."""
    executable = tmp_path / "controlled-codex-linux"
    executable.write_bytes(b"trusted executable")
    executable.chmod(0o500)
    executable_status = executable.stat()
    run_nonce = "a" * 64
    store = (tmp_path / "codex-sessions" / ("b" * 64)).resolve()
    runs = store / ".runs"
    runs.mkdir(parents=True, mode=0o700)
    runs.chmod(0o700)
    store.chmod(0o700)
    profile = runs / run_nonce / "profile"
    worktree = tmp_path / "worktree"
    worktree.mkdir(exist_ok=True)
    profile_read_only, profile_read_write = agent_runtime._codex_profile_policy_paths(
        profile,
        run_nonce,
    )
    return SimpleNamespace(
        repository="HomericIntelligence/Hephaestus",
        issue=3019,
        private_profile_path=str(profile),
        worktree_path=str(worktree),
        run_nonce=run_nonce,
        session_identity_digest="b" * 64,
        session=(
            '{"allowed_tools":["Bash","Edit","Glob","Grep","Read","Write"],'
            '"lifecycle":"start_new","operation":"implement","session_id":null}'
        ),
        command=(
            "codex",
            "exec",
            "-c",
            'hephaestus_automation.operation="implement"',
            "-c",
            'hephaestus_automation.allowed_tools=["Bash","Edit","Glob","Grep","Read","Write"]',
            "--json",
        ),
        executable_path=str(executable.resolve()),
        executable_descriptor=os.open(executable, os.O_RDONLY | os.O_NOFOLLOW),
        executable_digest=hashlib.sha256(b"trusted executable").hexdigest(),
        executable_file_identity=(
            executable_status.st_dev,
            executable_status.st_ino,
            executable_status.st_mode,
            executable_status.st_uid,
            executable_status.st_size,
            executable_status.st_mtime_ns,
        ),
        monotonic_deadline=time.monotonic() + 60,
        policy=SimpleNamespace(
            read_only_mounts=profile_read_only,
            read_write_mounts=profile_read_write,
            term_grace_seconds=0.1,
            kill_grace_seconds=0.1,
            pipe_close_grace_seconds=0.1,
            inventory_quiescence_seconds=0.05,
        ),
    )


def _run_codex_implementation_session(
    *,
    adapter: CodexIsolationAdapterV1,
    request: Any,
    auth_source: Path | None = None,
    execution_request: ExecutionRequest | None = None,
    terminal_reaper: Callable[[], None] | None = None,
) -> Any:
    """Call the private automation boundary with controlled host authority."""
    return agent_runtime._run_admitted_codex_implementation_session(
        adapter=adapter,
        request=request,
        execution_request=execution_request
        or ExecutionRequest(
            AgentRole.IMPLEMENTER,
            AgentOperation.IMPLEMENT,
            SessionLifecycle.START_NEW,
        ),
        executable_descriptor=getattr(request, "executable_descriptor", -1),
        auth_source=auth_source,
        terminal_reaper=terminal_reaper,
    )


def _patch_codex_profile_source(
    monkeypatch: pytest.MonkeyPatch,
    request: Any,
    *,
    verify_executable: bool = False,
) -> None:
    """Replace the admitted package copy with one controlled package marker."""

    def populate(current_request: Any) -> Path:
        assert current_request is request
        profile = Path(current_request.private_profile_path)
        profile.parent.mkdir(mode=0o700)
        profile.mkdir(mode=0o700)
        package = profile / "plugins" / "cache" / "athena" / "athena" / "0.5.1"
        package.mkdir(parents=True)
        (package / "package.json").write_text('{"version":"0.5.1"}', encoding="utf-8")
        return profile

    monkeypatch.setattr(
        agent_runtime,
        "_populate_codex_implementation_profile",
        populate,
        raising=False,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_codex_protected_profile_snapshot",
        lambda *_args: (),
        raising=False,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_validate_codex_profile_inventory",
        lambda *_args: None,
        raising=False,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_validate_codex_preserved_state",
        lambda *_args, **_kwargs: None,
        raising=False,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_capture_codex_preserved_state",
        lambda *_args: {},
        raising=False,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_export_codex_rollout",
        lambda *_args: None,
        raising=False,
    )
    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_args: None, raising=False)
    monkeypatch.setattr(
        agent_runtime,
        "_validate_codex_result_window",
        lambda *_args: None,
        raising=False,
    )
    if not verify_executable:
        monkeypatch.setattr(
            agent_runtime,
            "_verify_codex_implementation_executable",
            lambda *_args: None,
            raising=False,
        )


def _sealed_codex_profile(request: Any) -> tuple[Path, Any]:
    """Create one small sealed profile and return its protected snapshot."""
    profile = Path(request.private_profile_path)
    athena = profile / "plugins" / "cache" / "athena" / "athena" / "0.5.1"
    athena.mkdir(parents=True)
    (athena / "package.json").write_text('{"version":"0.5.1"}', encoding="utf-8")
    (profile / "config.toml").write_text("sealed configuration\n", encoding="utf-8")
    for relative in (
        "home",
        "tmp",
        "appdata",
        "localappdata",
        "xdg/config",
        "xdg/cache",
        "xdg/data",
        "sessions",
    ):
        state = profile / relative
        state.mkdir(parents=True, exist_ok=True)
        state.chmod(0o700)
    (profile / "xdg").chmod(0o700)
    (athena / "package.json").chmod(0o400)
    (profile / "config.toml").chmod(0o400)
    for directory in (
        athena,
        athena.parent,
        athena.parent.parent,
        athena.parent.parent.parent,
        athena.parent.parent.parent.parent,
    ):
        directory.chmod(0o500)
    profile.chmod(0o700)
    return profile, agent_runtime._codex_protected_profile_snapshot(profile)


@pytest.mark.parametrize("retention", ["copy", "scalar", "hard-link", "rename"])
def test_codex_preserved_state_rejects_each_authentication_retention_form(
    tmp_path: Path,
    retention: str,
) -> None:
    """Retained state cannot keep full, scalar, linked, or renamed authentication."""
    request = _codex_implementation_request(tmp_path)
    profile, protected = _sealed_codex_profile(request)
    auth_path = agent_runtime._codex_authentication_path(profile, request.run_nonce)
    authentication = '{"access_token":"test-secret-value"}\n'
    bridge = agent_runtime._create_codex_authentication_bridge(auth_path, authentication)
    retained = profile / "sessions" / "retained"
    if retention == "copy":
        retained.write_text(authentication, encoding="utf-8")
    elif retention == "scalar":
        retained.write_text("test-secret-value", encoding="utf-8")
    elif retention == "hard-link":
        os.link(auth_path, retained)
    else:
        auth_path.rename(retained)
    if auth_path.exists():
        agent_runtime._remove_codex_authentication(auth_path, bridge)
    else:
        os.close(bridge.auth_descriptor)
        os.close(bridge.run_descriptor)
        os.close(bridge.root_descriptor)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=bridge.auth_identity,
            authentication=authentication,
        )

    assert not profile.exists()


def test_codex_preserved_state_rejects_athena_mutation_and_special_file(tmp_path: Path) -> None:
    """Changed Athena bytes or an uncertain state object invalidates the profile."""
    request = _codex_implementation_request(tmp_path)
    profile, protected = _sealed_codex_profile(request)
    athena_file = profile / "plugins" / "cache" / "athena" / "athena" / "0.5.1/package.json"
    athena_file.chmod(0o600)
    athena_file.write_text("changed", encoding="utf-8")
    authentication = '{"access_token":"test-secret-value"}\n'

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication=authentication,
        )
    assert not profile.exists()


@pytest.mark.parametrize("uncertainty", ["symlink", "special", "count"])
def test_codex_preserved_state_rejects_scan_uncertainty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    uncertainty: str,
) -> None:
    """A link or count-limit uncertainty invalidates the durable profile."""
    request = _codex_implementation_request(tmp_path)
    profile, protected = _sealed_codex_profile(request)
    state = profile / "sessions" / "uncertain"
    if uncertainty == "symlink":
        state.symlink_to("outside")
    elif uncertainty == "special":
        os.mkfifo(state)
    else:
        state.write_text("clean", encoding="utf-8")
        monkeypatch.setattr(agent_runtime, "CODEX_PRESERVED_STATE_MAX_FILES", 0)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
        )

    assert not profile.exists()


def test_codex_preserved_state_accepts_clean_resume_state(tmp_path: Path) -> None:
    """Clean provider session state survives the complete post-run proof."""
    request = _codex_implementation_request(tmp_path)
    profile, protected = _sealed_codex_profile(request)
    (Path(request.worktree_path) / "metadata.json").write_text(
        '{"auth_mode":"chatgpt","updated_at":"2026-09-07"}\n',
        encoding="utf-8",
    )
    (Path(request.worktree_path) / "metadata-link").symlink_to("metadata.json")
    baseline = agent_runtime._capture_codex_preserved_state(request)
    (profile / "sessions" / "provider.jsonl").write_text("clean state\n", encoding="utf-8")

    agent_runtime._validate_codex_preserved_state(
        request,
        protected_snapshot=protected,
        authentication_identity=(1, 2, 0, 0, 0, 0),
        authentication='{"access_token":"test-secret-value"}\n',
        baseline=baseline,
    )

    assert (profile / "sessions" / "provider.jsonl").read_text(encoding="utf-8") == "clean state\n"


def test_codex_delta_scan_does_not_read_unchanged_sparse_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The pre-auth baseline avoids a full read of unchanged worktree data."""
    request = _codex_implementation_request(tmp_path)
    _profile, protected = _sealed_codex_profile(request)
    sparse = Path(request.worktree_path) / "large-existing-object"
    with sparse.open("wb") as stream:
        stream.truncate(2 * 1024 * 1024)
    baseline = agent_runtime._capture_codex_preserved_state(request)
    original_pread = os.pread
    sparse_reads = 0

    def observe(descriptor: int, size: int, offset: int) -> bytes:
        nonlocal sparse_reads
        if os.fstat(descriptor).st_ino == sparse.stat().st_ino:
            sparse_reads += 1
        return original_pread(descriptor, size, offset)

    monkeypatch.setattr(os, "pread", observe)
    agent_runtime._validate_codex_preserved_state(
        request,
        protected_snapshot=protected,
        authentication_identity=(1, 2, 0, 0, 0, 0),
        authentication='{"access_token":"test-secret-value"}\n',
        baseline=baseline,
    )

    assert sparse_reads == 0


def test_codex_delta_scan_reads_and_removes_changed_credential_copy(tmp_path: Path) -> None:
    """The terminal delta scan reads and removes one changed credential copy."""
    request = _codex_implementation_request(tmp_path)
    _profile, protected = _sealed_codex_profile(request)
    changed = Path(request.worktree_path) / "changed.txt"
    changed.write_text("clean", encoding="utf-8")
    baseline = agent_runtime._capture_codex_preserved_state(request)
    changed.write_text("test-secret-value", encoding="utf-8")

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
            baseline=baseline,
        )

    assert not changed.exists()
    assert Path(request.worktree_path).is_dir()


def test_codex_worktree_scrub_precedes_a_protected_profile_rejection(tmp_path: Path) -> None:
    """A profile mismatch cannot leave a later worktree credential copy."""
    request = _codex_implementation_request(tmp_path)
    profile, protected = _sealed_codex_profile(request)
    leaked = Path(request.worktree_path) / "z-secret"
    leaked.write_text("clean", encoding="utf-8")
    baseline = agent_runtime._capture_codex_preserved_state(request)
    config = profile / "config.toml"
    config.chmod(0o600)
    config.write_text("changed configuration\n", encoding="utf-8")
    leaked.write_text("test-secret-value", encoding="utf-8")

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
            baseline=baseline,
        )

    assert not leaked.exists()


def _set_test_xattr(
    path: Path,
    name: bytes,
    value: bytes,
    *,
    follow_symlinks: bool = True,
) -> None:
    """Set one test extended attribute through the platform C interface."""
    library = ctypes.CDLL(None, use_errno=True)
    set_xattr = library.setxattr
    buffer = ctypes.create_string_buffer(value)
    if sys.platform == "darwin":
        options = 0 if follow_symlinks else 0x0001
        result = set_xattr(os.fsencode(path), name, buffer, len(value), 0, options)
    else:
        selected = set_xattr if follow_symlinks else library.lsetxattr
        result = selected(os.fsencode(path), name, buffer, len(value), 0)
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


@pytest.mark.parametrize("credential_location", ["name", "value"])
def test_codex_delta_scan_removes_a_credential_in_a_changed_xattr(
    tmp_path: Path,
    credential_location: str,
) -> None:
    """A changed extended attribute cannot retain an authentication value."""
    request = _codex_implementation_request(tmp_path)
    _profile, protected = _sealed_codex_profile(request)
    changed = Path(request.worktree_path) / "changed.txt"
    changed.write_text("clean", encoding="utf-8")
    baseline = agent_runtime._capture_codex_preserved_state(request)
    try:
        name = (
            b"user.test-secret-value" if credential_location == "name" else b"user.hephaestus-test"
        )
        value = b"test-secret-value" if credential_location == "value" else b"metadata"
        _set_test_xattr(changed, name, value)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            pytest.skip("the test file system does not support extended attributes")
        raise

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
            baseline=baseline,
        )

    assert not changed.exists()


@pytest.mark.parametrize("credential_location", ["name", "value"])
def test_codex_delta_scan_rejects_a_credential_in_a_worktree_root_xattr(
    tmp_path: Path,
    credential_location: str,
) -> None:
    """Authentication data in worktree-root metadata invalidates the run."""
    request = _codex_implementation_request(tmp_path)
    _profile, protected = _sealed_codex_profile(request)
    worktree = Path(request.worktree_path)
    baseline = agent_runtime._capture_codex_preserved_state(request)
    name = b"user.test-secret-value" if credential_location == "name" else b"user.hephaestus-test"
    value = b"test-secret-value" if credential_location == "value" else b"metadata"
    try:
        _set_test_xattr(worktree, name, value)
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            pytest.skip("the test file system does not support extended attributes")
        raise

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
            baseline=baseline,
        )

    descriptor = os.open(worktree, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert b"test-secret-value" not in agent_runtime._codex_descriptor_xattrs(descriptor)
    finally:
        os.close(descriptor)


def test_codex_delta_scan_accepts_a_clean_changed_xattr(tmp_path: Path) -> None:
    """A bounded changed extended attribute can contain non-secret metadata."""
    request = _codex_implementation_request(tmp_path)
    _profile, protected = _sealed_codex_profile(request)
    changed = Path(request.worktree_path) / "changed.txt"
    changed.write_text("clean", encoding="utf-8")
    baseline = agent_runtime._capture_codex_preserved_state(request)
    try:
        _set_test_xattr(changed, b"user.hephaestus-test", b"ordinary-metadata")
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP}:
            pytest.skip("the test file system does not support extended attributes")
        raise

    agent_runtime._validate_codex_preserved_state(
        request,
        protected_snapshot=protected,
        authentication_identity=(1, 2, 0, 0, 0, 0),
        authentication='{"access_token":"test-secret-value"}\n',
        baseline=baseline,
    )

    assert changed.is_file()


def test_codex_delta_scan_rejects_a_changed_symlink_before_xattr_retention(
    tmp_path: Path,
) -> None:
    """An xattr-only symlink change cannot retain authentication data."""
    request = _codex_implementation_request(tmp_path)
    _profile, protected = _sealed_codex_profile(request)
    target = Path(request.worktree_path) / "target.txt"
    target.write_text("clean", encoding="utf-8")
    changed = Path(request.worktree_path) / "changed-link"
    changed.symlink_to(target.name)
    baseline = agent_runtime._capture_codex_preserved_state(request)
    initial = changed.lstat()
    try:
        _set_test_xattr(
            changed,
            b"user.hephaestus-test",
            b"test-secret-value",
            follow_symlinks=False,
        )
    except OSError as exc:
        if exc.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EPERM}:
            pytest.skip("the test file system does not support symlink attributes")
        raise
    changed_status = changed.lstat()
    assert os.readlink(changed) == target.name
    assert (changed_status.st_dev, changed_status.st_ino, changed_status.st_mode) == (
        initial.st_dev,
        initial.st_ino,
        initial.st_mode,
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
            baseline=baseline,
        )

    assert not changed.exists()
    assert not changed.is_symlink()


@pytest.mark.parametrize("race", ["list", "value"])
def test_codex_xattr_size_race_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    race: str,
) -> None:
    """A changed attribute list or value size invalidates the scan."""

    def list_xattrs(
        _fd: int,
        buffer: ctypes.Array[Any] | None,
        _size: int,
        *_extra: int,
    ) -> int:
        if buffer is None:
            return 5
        ctypes.memmove(buffer, b"name\0", 5)
        return 4 if race == "list" else 5

    def get_xattr(
        _fd: int,
        _name: bytes,
        buffer: ctypes.Array[Any] | None,
        _size: int,
        *_extra: int,
    ) -> int:
        if buffer is None:
            return 4
        ctypes.memmove(buffer, b"data", 4)
        return 3

    library = SimpleNamespace(flistxattr=list_xattrs, fgetxattr=get_xattr)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: library)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._codex_descriptor_xattrs(1)


@pytest.mark.parametrize("oversize", ["list", "value"])
def test_codex_xattr_local_size_bound_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    oversize: str,
) -> None:
    """One attribute list or value cannot exceed the local 64 KiB bound."""

    def list_xattrs(
        _fd: int,
        buffer: ctypes.Array[Any] | None,
        _size: int,
        *_extra: int,
    ) -> int:
        if oversize == "list":
            return 64 * 1024 + 1
        if buffer is None:
            return 5
        ctypes.memmove(buffer, b"name\0", 5)
        return 5

    def get_xattr(
        _fd: int,
        _name: bytes,
        _buffer: object,
        _size: int,
        *_extra: int,
    ) -> int:
        return 64 * 1024 + 1

    library = SimpleNamespace(flistxattr=list_xattrs, fgetxattr=get_xattr)
    monkeypatch.setattr(ctypes, "CDLL", lambda *_args, **_kwargs: library)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._codex_descriptor_xattrs(1)


def test_codex_xattr_bytes_use_the_aggregate_state_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Many small attributes cannot exceed the total retained-state bound."""
    request = _codex_implementation_request(tmp_path)
    _sealed_codex_profile(request)
    monkeypatch.setattr(agent_runtime, "CODEX_PRESERVED_STATE_MAX_BYTES", 8)
    monkeypatch.setattr(agent_runtime, "_codex_descriptor_xattrs", lambda _fd: b"12345")

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._capture_codex_preserved_state(request)


def test_codex_directory_inventory_consumes_only_one_entry_past_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A high-fanout directory cannot be materialized before its bound."""

    class CountingEntries:
        consumed = 0

        def __enter__(self) -> CountingEntries:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def __iter__(self) -> CountingEntries:
            return self

        def __next__(self) -> object:
            self.consumed += 1
            return SimpleNamespace(name=f"entry-{self.consumed}")

    entries = CountingEntries()
    monkeypatch.setattr(agent_runtime, "CODEX_PRESERVED_STATE_MAX_FILES", 3)
    monkeypatch.setattr(os, "scandir", lambda _fd: entries)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._bounded_codex_directory_entries(
            1,
            agent_runtime._CodexStateScanBudget(),
        )

    assert entries.consumed == 4


def test_codex_authentication_cleanup_removes_renamed_per_run_entry(tmp_path: Path) -> None:
    """Cleanup removes a renamed credential and rejects the uncertain run."""
    request = _codex_implementation_request(tmp_path)
    profile = Path(request.private_profile_path)
    profile.parent.mkdir(mode=0o700)
    auth_path = agent_runtime._codex_authentication_path(profile, request.run_nonce)
    bridge = agent_runtime._create_codex_authentication_bridge(
        auth_path,
        '{"access_token":"test-secret-value"}\n',
    )
    os.rename(
        auth_path.name,
        "renamed.json",
        src_dir_fd=bridge.run_descriptor,
        dst_dir_fd=bridge.run_descriptor,
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._remove_codex_authentication(auth_path, bridge)

    assert not auth_path.parent.exists()


def test_codex_preserved_state_removes_worktree_authentication_copy(tmp_path: Path) -> None:
    """A worktree credential copy is removed before the request is rejected."""
    request = _codex_implementation_request(tmp_path)
    profile, protected = _sealed_codex_profile(request)
    leaked = Path(request.worktree_path) / "generated.txt"
    leaked.write_text("prefix test-secret-value suffix", encoding="utf-8")

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_preserved_state(
            request,
            protected_snapshot=protected,
            authentication_identity=(1, 2, 0, 0, 0, 0),
            authentication='{"access_token":"test-secret-value"}\n',
        )

    assert not leaked.exists()
    assert not profile.exists()


@pytest.mark.parametrize("ancestor", ["profile-parent", "auth-parent"])
def test_codex_profile_policy_rejects_writable_protected_ancestor(
    tmp_path: Path,
    ancestor: str,
) -> None:
    """A writable ancestor cannot cover a protected profile or authentication path."""
    request = _codex_implementation_request(tmp_path)
    profile = Path(request.private_profile_path)
    auth = agent_runtime._codex_authentication_path(profile, request.run_nonce)
    writable = profile.parent if ancestor == "profile-parent" else auth.parent
    request.policy.read_write_mounts = (*request.policy.read_write_mounts, str(writable))

    with pytest.raises(CodexIsolationError, match="codex_adapter_request_mismatch"):
        agent_runtime._validate_codex_profile_policy(request)


def test_codex_profile_policy_does_not_confuse_a_sibling_prefix(tmp_path: Path) -> None:
    """A sibling name prefix is not a path ancestor."""
    request = _codex_implementation_request(tmp_path)
    profile = Path(request.private_profile_path)
    sibling = profile.with_name(profile.name + "-other")
    request.policy.read_write_mounts = (*request.policy.read_write_mounts, str(sibling))

    assert agent_runtime._validate_codex_profile_policy(request).name == "auth.json"


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(RuntimeError("invoke failed"), id="exception"),
        pytest.param(KeyboardInterrupt(), id="keyboard-interrupt"),
        pytest.param(SystemExit(2), id="system-exit"),
    ],
)
def test_codex_implementation_unlinks_auth_for_every_base_exception(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: BaseException,
) -> None:
    """Each adapter failure removes the transient authentication bridge."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    adapter = _CodexImplementationAdapter(failure)

    def populate(_request: object) -> Path:
        return _sealed_codex_profile(request)[0]

    monkeypatch.setattr(agent_runtime, "_populate_codex_implementation_profile", populate)
    monkeypatch.setattr(agent_runtime, "_verify_codex_implementation_executable", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_runtime, "_validate_codex_result_window", lambda *_: None)

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_launch_failed",
    ):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    assert len(adapter.auth_paths) == 1
    assert not adapter.auth_paths[0].exists()
    assert not adapter.auth_paths[0].parent.exists()


def test_codex_implementation_destroys_guest_before_authentication_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Terminal guest cleanup completes before authentication is removed."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    events: list[str] = []

    class OrderedAdapter(_CodexImplementationAdapter):
        def destroy(self, prepared: object) -> None:
            assert prepared is self.prepared
            assert self.auth_paths[0].exists()
            events.append("destroy")

    adapter = OrderedAdapter(
        SimpleNamespace(output='{"type":"thread.started","thread_id":"provider-3019"}\n')
    )
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)
    real_remove = agent_runtime._remove_codex_authentication

    def remove(auth_path: Path, bridge: Any) -> None:
        events.append("remove-auth")
        real_remove(auth_path, bridge)

    monkeypatch.setattr(agent_runtime, "_remove_codex_authentication", remove)

    _run_codex_implementation_session(
        adapter=cast(CodexIsolationAdapterV1, adapter),
        request=request,
        auth_source=auth_source,
    )

    assert events == ["destroy", "remove-auth"]


def test_codex_failed_state_contains_no_authentication_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A result-validation failure leaves no credential in the private profile."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    adapter = _CodexImplementationAdapter(SimpleNamespace(output="unsafe"))
    _patch_codex_profile_source(monkeypatch, request)

    def reject_initial_result(*_args: object, **kwargs: object) -> None:
        if kwargs.get("accept_error") is not True:
            raise CodexIsolationError("codex_adapter_result_invalid")

    monkeypatch.setattr(
        agent_runtime,
        "validate_result_evidence",
        reject_initial_result,
        raising=False,
    )

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_result_invalid",
    ):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    profile = Path(request.private_profile_path)
    assert not (profile / "auth.json").exists()
    assert not any(path.name.startswith("auth") for path in profile.rglob("*"))


def test_codex_authentication_creation_interruption_removes_partial_bridge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An interruption during authentication creation removes partial data."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    adapter = _CodexImplementationAdapter(SimpleNamespace(output="unused"))
    _patch_codex_profile_source(monkeypatch, request)

    def interrupt_write(_descriptor: int, _data: bytes) -> int:
        raise KeyboardInterrupt

    monkeypatch.setattr("hephaestus.agents.runtime.os.write", interrupt_write)

    with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    assert not (Path(request.private_profile_path) / "auth.json").exists()
    profile = Path(request.private_profile_path)
    assert not profile.parent.exists()
    assert not (profile.parent / ".transient-auth").exists()
    assert not agent_runtime._codex_active_receipt_path(profile).exists()


def test_codex_auth_cleanup_failure_still_scrubs_worktree_and_auth_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A terminal auth-cleanup error cannot bypass independent state cleanup."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    leaked = Path(request.worktree_path) / "z-secret"

    class RetainingAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            result = super().invoke(prepared, auth_path)
            leaked.write_text("test-secret", encoding="utf-8")
            return result

    adapter = RetainingAdapter(
        SimpleNamespace(output='{"type":"thread.started","thread_id":"provider-3019"}\n')
    )

    def populate(_request: object) -> Path:
        return _sealed_codex_profile(request)[0]

    monkeypatch.setattr(agent_runtime, "_populate_codex_implementation_profile", populate)
    monkeypatch.setattr(agent_runtime, "_verify_codex_implementation_executable", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "_validate_codex_result_window", lambda *_: None)
    monkeypatch.setattr(
        agent_runtime,
        "_remove_codex_authentication",
        lambda *_: (_ for _ in ()).throw(CodexIsolationError("codex_adapter_result_invalid")),
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    profile = Path(request.private_profile_path)
    assert not leaked.exists()
    assert not profile.exists()
    assert not (profile.parent / ".transient-auth").exists()
    assert agent_runtime._codex_active_receipt_path(profile).with_name(".quarantine.json").is_file()


def test_codex_scan_limit_creates_terminal_cleanup_quarantine(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A bounded scan failure prevents reuse and authorizes terminal cleanup."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    first = Path(request.worktree_path) / "a-clean"
    later = Path(request.worktree_path) / "z-secret"
    first.write_text("before", encoding="utf-8")
    later.write_text("before", encoding="utf-8")

    class ScanLimitAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            result = super().invoke(prepared, auth_path)
            first.write_text("changed", encoding="utf-8")
            later.write_text("test-secret", encoding="utf-8")
            monkeypatch.setattr(agent_runtime, "CODEX_PRESERVED_STATE_MAX_FILES", 1)
            return result

    adapter = ScanLimitAdapter(
        SimpleNamespace(output='{"type":"thread.started","thread_id":"provider-3019"}\n')
    )

    def populate(_request: object) -> Path:
        return _sealed_codex_profile(request)[0]

    monkeypatch.setattr(agent_runtime, "_populate_codex_implementation_profile", populate)
    monkeypatch.setattr(agent_runtime, "_verify_codex_implementation_executable", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_: None)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agent_runtime, "_validate_codex_result_window", lambda *_: None)

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    store = agent_runtime._codex_profile_store(Path(request.private_profile_path))
    assert not (store / ".active.json").exists()
    quarantine = json.loads((store / ".quarantine.json").read_text(encoding="utf-8"))
    assert quarantine["status"] == "terminal-state-invalid"
    assert quarantine["worktree_path"] == request.worktree_path


def test_codex_result_rejects_authentication_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Adapter output cannot carry a value from authentication state."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    adapter = _CodexImplementationAdapter(SimpleNamespace(output="token=test-secret"))
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    assert not (Path(request.private_profile_path) / "auth.json").exists()


def test_codex_authentication_output_allows_noncredential_metadata(tmp_path: Path) -> None:
    """Normal authentication metadata text is not a secret-match pattern."""
    authentication = (
        '{"auth_mode":"chatgpt","updated_at":"2026-09-07","access_token":"test-secret"}\n'
    )
    auth_path = tmp_path / ".transient-auth" / ("a" * 64) / "auth.json"

    agent_runtime._validate_codex_authentication_output(
        "provider=chatgpt updated=2026-09-07",
        authentication,
        auth_path,
    )


@pytest.mark.parametrize("leak", ["secret", "path", "root"])
def test_codex_authentication_output_rejects_secret_or_private_path(
    tmp_path: Path,
    leak: str,
) -> None:
    """Provider output cannot retain a credential or its private path."""
    authentication = '{"auth_mode":"chatgpt","access_token":"test-secret"}\n'
    auth_path = tmp_path / ".transient-auth" / ("a" * 64) / "auth.json"
    output = {
        "secret": "test-secret",
        "path": str(auth_path),
        "root": str(auth_path.parent),
    }[leak]

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._validate_codex_authentication_output(
            output,
            authentication,
            auth_path,
        )


def test_codex_implementation_returns_emitted_provider_session_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A new session returns the provider id instead of a host job key."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    adapter = _CodexImplementationAdapter(
        SimpleNamespace(output='{"type":"thread.started","thread_id":"provider-session-3019"}\n')
    )
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    result = _run_codex_implementation_session(
        adapter=cast(CodexIsolationAdapterV1, adapter),
        request=request,
        auth_source=auth_source,
    )

    assert result.session_id == "provider-session-3019"


@pytest.fixture
def codex_deadline_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[[Any, int], Callable[[], None]]:
    """Expire the host clock only after the selected adapter call enters."""

    def configure(request: Any, call_number: int) -> Callable[[], None]:
        now = [100.0]
        request.monotonic_deadline = 110.0
        entered = threading.Event()
        release = threading.Event()
        original_wait = agent_runtime._wait_for_codex_adapter_call
        waits = 0

        def wait_for_call(call: Any, deadline: float) -> bool:
            nonlocal waits
            waits += 1
            if waits != call_number:
                return original_wait(call, deadline)
            assert entered.wait(timeout=5), "the selected adapter call did not enter"
            now[0] = request.monotonic_deadline + 0.001
            try:
                return original_wait(call, deadline)
            finally:
                release.set()

        def enter() -> None:
            entered.set()
            assert release.wait(timeout=5), "the host did not observe the adapter deadline"

        monkeypatch.setattr(agent_runtime, "time", SimpleNamespace(monotonic=lambda: now[0]))
        monkeypatch.setattr(agent_runtime, "_wait_for_codex_adapter_call", wait_for_call)
        return enter

    return configure


def test_codex_invoke_return_after_host_deadline_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """The host rejects a result that returns after its request deadline."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 2)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)

    class LateAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            result = super().invoke(prepared, auth_path)
            enter_deadline()
            return result

    adapter = LateAdapter(SimpleNamespace(output="done", session_id="provider-session-3019"))
    adapter.prepared.preparation_deadline = request.monotonic_deadline
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    with pytest.raises(CodexIsolationError, match="codex_adapter_timeout"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    assert len(adapter.auth_paths) == 1
    assert not (Path(request.private_profile_path) / "auth.json").exists()


def test_codex_blocked_invoke_is_destroyed_by_host_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """A host timer destroys one guest and waits for terminal completion."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 2)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    released = threading.Event()
    destroy_calls: list[object] = []
    result = SimpleNamespace(output="stopped")

    class BlockingAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            super().invoke(prepared, auth_path)
            enter_deadline()
            released.wait(timeout=0.6)
            return result

        def destroy(self, prepared: object) -> None:
            assert prepared is self.prepared
            destroy_calls.append(prepared)
            released.set()

    adapter = BlockingAdapter(result)
    adapter.prepared.preparation_deadline = request.monotonic_deadline
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    with pytest.raises(CodexIsolationError, match="codex_adapter_timeout"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    assert destroy_calls == [adapter.prepared]
    assert not (Path(request.private_profile_path) / "auth.json").exists()


def test_codex_timeout_has_one_destroy_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """A timed-out control call does not start a second destroy call."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 2)
    request.policy = SimpleNamespace(
        read_only_mounts=request.policy.read_only_mounts,
        read_write_mounts=request.policy.read_write_mounts,
        term_grace_seconds=0.01,
        kill_grace_seconds=0.01,
        pipe_close_grace_seconds=0.01,
        inventory_quiescence_seconds=0.005,
    )
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    release = threading.Event()
    destroy_calls: list[object] = []

    class BlockingCleanupAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            super().invoke(prepared, auth_path)
            enter_deadline()
            release.wait(timeout=1)
            return SimpleNamespace(output="stopped")

        def destroy(self, prepared: object) -> None:
            destroy_calls.append(prepared)
            release.wait(timeout=1)

    adapter = BlockingCleanupAdapter(SimpleNamespace(output="stopped"))
    adapter.prepared.preparation_deadline = request.monotonic_deadline
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    try:
        with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
            _run_codex_implementation_session(
                adapter=cast(CodexIsolationAdapterV1, adapter),
                request=request,
                auth_source=auth_source,
            )
    finally:
        release.set()

    assert destroy_calls == [adapter.prepared]
    profile = Path(request.private_profile_path)
    assert profile.is_dir()
    assert agent_runtime._codex_active_receipt_path(profile).is_file()


def test_codex_dup_failure_still_unlinks_auth_before_uncertain_return(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """A backup-descriptor failure cannot skip normal authentication removal."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 2)
    request.policy = SimpleNamespace(
        read_only_mounts=request.policy.read_only_mounts,
        read_write_mounts=request.policy.read_write_mounts,
        term_grace_seconds=0.01,
        kill_grace_seconds=0.01,
        pipe_close_grace_seconds=0.01,
        inventory_quiescence_seconds=0.005,
    )
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    release = threading.Event()

    class UncertainAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            super().invoke(prepared, auth_path)
            enter_deadline()
            release.wait(timeout=1)
            return SimpleNamespace(output="stopped")

        def destroy(self, _prepared: object) -> None:
            release.wait(timeout=1)

    adapter = UncertainAdapter(SimpleNamespace(output="stopped"))
    adapter.prepared.preparation_deadline = request.monotonic_deadline
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        os,
        "dup",
        lambda _descriptor: (_ for _ in ()).throw(OSError("dup failed")),
    )

    try:
        with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
            _run_codex_implementation_session(
                adapter=cast(CodexIsolationAdapterV1, adapter),
                request=request,
                auth_source=auth_source,
            )
    finally:
        release.set()

    profile = Path(request.private_profile_path)
    assert not agent_runtime._codex_authentication_path(profile, request.run_nonce).exists()
    assert agent_runtime._codex_active_receipt_path(profile).is_file()


def test_codex_helper_reaper_does_not_claim_guest_terminal_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """Broker exit cannot authorize guest state reuse or publication."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 2)
    request.policy = SimpleNamespace(
        read_only_mounts=request.policy.read_only_mounts,
        read_write_mounts=request.policy.read_write_mounts,
        term_grace_seconds=0.01,
        kill_grace_seconds=0.01,
        pipe_close_grace_seconds=0.01,
        inventory_quiescence_seconds=0.005,
    )
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)
    release = threading.Event()
    invoke_finished = threading.Event()
    destroy_finished = threading.Event()
    late_copy = Path(request.worktree_path) / "late-secret.txt"

    class UncertainAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            super().invoke(prepared, auth_path)
            authentication = Path(auth_path).read_text(encoding="utf-8")
            enter_deadline()
            release.wait(timeout=1)
            late_copy.write_text(authentication, encoding="utf-8")
            invoke_finished.set()
            return SimpleNamespace(output="stopped")

        def destroy(self, _prepared: object) -> None:
            release.wait(timeout=1)
            destroy_finished.set()

    adapter = UncertainAdapter(SimpleNamespace(output="stopped"))
    adapter.prepared.preparation_deadline = request.monotonic_deadline
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    def reap_helper() -> None:
        release.set()
        assert invoke_finished.wait(timeout=1)
        assert destroy_finished.wait(timeout=1)

    monkeypatch.setattr(
        agent_runtime,
        "_validate_codex_preserved_state",
        lambda *_args, **_kwargs: pytest.fail("broker exit is not guest terminal proof"),
    )

    try:
        with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
            _run_codex_implementation_session(
                adapter=cast(CodexIsolationAdapterV1, adapter),
                request=request,
                auth_source=auth_source,
                terminal_reaper=reap_helper,
            )
    finally:
        release.set()

    profile = Path(request.private_profile_path)
    assert profile.is_dir()
    assert late_copy.is_file()
    assert agent_runtime._codex_active_receipt_path(profile).is_file()
    assert not agent_runtime._codex_authentication_path(profile, request.run_nonce).exists()


def test_codex_pre_auth_snapshot_failure_removes_the_ephemeral_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A pre-auth profile failure removes the fresh run and active receipt."""
    request = _codex_implementation_request(tmp_path)
    adapter = _CodexImplementationAdapter(SimpleNamespace(output="unused"))
    _patch_codex_profile_source(monkeypatch, request)

    def reject_snapshot(_profile: Path) -> object:
        raise CodexIsolationError("codex_adapter_result_invalid")

    monkeypatch.setattr(agent_runtime, "_codex_protected_profile_snapshot", reject_snapshot)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=tmp_path / "unused-auth.json",
        )

    profile = Path(request.private_profile_path)
    assert not profile.exists()
    assert not profile.parent.exists()
    assert not agent_runtime._codex_active_receipt_path(profile).exists()


def test_codex_profile_copy_failure_removes_the_partial_ephemeral_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A package-copy failure removes all state from its fresh run."""
    request = _codex_implementation_request(tmp_path)
    source_home = tmp_path / "source-home"
    source_home.mkdir()
    files = (
        (
            Path(".codex-marketplace-install.json"),
            0o400,
            json.dumps(
                {
                    "source": agent_runtime.CODEX_ATHENA_MARKETPLACE_SOURCE,
                    "revision": agent_runtime.CODEX_ATHENA_MARKETPLACE_REF,
                }
            ).encode(),
        ),
        (
            Path("package.json"),
            0o400,
            json.dumps({"version": agent_runtime.CODEX_ATHENA_VERSION}).encode(),
        ),
    )
    calls = 0

    def snapshot(_root: Path) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return files
        raise CodexIsolationError("codex_adapter_initialization_failed")

    monkeypatch.setattr(agent_runtime, "_codex_child_env", lambda: {"CODEX_HOME": str(source_home)})
    monkeypatch.setattr(agent_runtime, "_codex_athena_snapshot", snapshot)
    monkeypatch.setattr(
        agent_runtime,
        "_codex_athena_snapshot_digest",
        lambda _files: agent_runtime.CODEX_ATHENA_ARTIFACT_SHA256,
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
        agent_runtime._populate_codex_implementation_profile(request)

    profile = Path(request.private_profile_path)
    assert not profile.exists()
    assert not profile.parent.exists()


def test_codex_late_prepare_is_destroyed_with_typed_terminal_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """A late prepare result is destroyed before the timeout returns."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 1)
    prepared = SimpleNamespace(
        preparation_deadline=request.monotonic_deadline,
        guest_boot_nonce="b" * 64,
    )
    destroy_calls: list[object] = []

    class BlockingPrepareAdapter:
        def prepare(self, _request: object) -> object:
            enter_deadline()
            return prepared

        def invoke(self, _prepared: object, _auth_path: str) -> object:
            raise AssertionError("invoke must not run")

        def destroy(self, supplied: object) -> None:
            destroy_calls.append(supplied)

    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_args: None)
    monkeypatch.setattr(
        agent_runtime,
        "_verify_codex_implementation_executable",
        lambda *_args: None,
    )
    receipts: list[object] = []
    complete = agent_runtime._complete_timed_out_codex_call

    def capture_receipt(**kwargs: object) -> object:
        receipt = complete(**kwargs)  # type: ignore[arg-type]
        receipts.append(receipt)
        return receipt

    monkeypatch.setattr(agent_runtime, "_complete_timed_out_codex_call", capture_receipt)

    with pytest.raises(CodexIsolationError, match="codex_adapter_timeout"):
        _run_codex_implementation_session(
            adapter=BlockingPrepareAdapter(),  # type: ignore[arg-type]
            request=request,
            auth_source=tmp_path / "unused-auth.json",
        )

    assert destroy_calls == [prepared]
    assert len(receipts) == 1
    assert type(receipts[0]).__name__ == "_CodexTerminalReceipt"
    assert not Path(request.private_profile_path).exists()


def test_codex_late_mismatched_prepare_is_destroyed_once_before_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """A late mismatched prepare result cannot bypass one guest cleanup."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 1)
    request.policy = SimpleNamespace(
        read_only_mounts=request.policy.read_only_mounts,
        read_write_mounts=request.policy.read_write_mounts,
        term_grace_seconds=0.01,
        kill_grace_seconds=0.01,
        pipe_close_grace_seconds=0.01,
        inventory_quiescence_seconds=0.005,
    )
    prepared = SimpleNamespace(
        preparation_deadline=request.monotonic_deadline,
        guest_boot_nonce="b" * 64,
    )
    destroy_calls: list[object] = []
    invoke_calls: list[object] = []
    cleanup_release = threading.Event()

    class MismatchedPrepareAdapter:
        def prepare(self, _request: object) -> object:
            enter_deadline()
            return prepared

        def invoke(self, supplied: object, _auth_path: str) -> object:
            invoke_calls.append(supplied)
            return None

        def destroy(self, supplied: object) -> None:
            destroy_calls.append(supplied)
            cleanup_release.wait(timeout=1)

    monkeypatch.setattr(
        agent_runtime,
        "_verify_codex_implementation_executable",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_populate_codex_implementation_profile",
        lambda *_args: pytest.fail("profile publication must not run"),
    )

    try:
        with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
            _run_codex_implementation_session(
                adapter=MismatchedPrepareAdapter(),  # type: ignore[arg-type]
                request=request,
                auth_source=tmp_path / "unused-auth.json",
            )
        assert destroy_calls == [prepared]
        assert invoke_calls == []
        assert not Path(request.private_profile_path).exists()
    finally:
        cleanup_release.set()


def test_codex_late_unencodable_prepare_uses_one_bounded_cleanup_owner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    codex_deadline_gate: Callable[[Any, int], Callable[[], None]],
) -> None:
    """A late unencodable result issues one bounded opaque cleanup request."""
    request = _codex_implementation_request(tmp_path)
    enter_deadline = codex_deadline_gate(request, 1)
    request.policy = SimpleNamespace(
        read_only_mounts=request.policy.read_only_mounts,
        read_write_mounts=request.policy.read_write_mounts,
        term_grace_seconds=0.01,
        kill_grace_seconds=0.01,
        pipe_close_grace_seconds=0.01,
        inventory_quiescence_seconds=0.005,
    )
    cleanup_started = threading.Event()
    cleanup_release = threading.Event()
    cleanup_calls: list[str] = []
    invoke_calls: list[object] = []

    def cleanup() -> None:
        cleanup_calls.append("opaque-prepare-handle")
        cleanup_started.set()
        cleanup_release.wait(timeout=1)

    cleanup_error_type = codex_isolation._CodexPrepareCleanupError

    class UnencodablePrepareAdapter:
        def prepare(self, _request: object) -> object:
            enter_deadline()
            raise cleanup_error_type(cleanup)

        def invoke(self, supplied: object, _auth_path: str) -> object:
            invoke_calls.append(supplied)
            return None

        def destroy(self, _supplied: object) -> None:
            raise AssertionError("opaque cleanup must own destruction")

    monkeypatch.setattr(
        agent_runtime,
        "_verify_codex_implementation_executable",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_populate_codex_implementation_profile",
        lambda *_args: pytest.fail("profile publication must not run"),
    )

    try:
        with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
            _run_codex_implementation_session(
                adapter=UnencodablePrepareAdapter(),  # type: ignore[arg-type]
                request=request,
                auth_source=tmp_path / "unused-auth.json",
            )
        assert cleanup_started.is_set()
        assert cleanup_calls == ["opaque-prepare-handle"]
        assert invoke_calls == []
        assert not Path(request.private_profile_path).exists()
    finally:
        cleanup_release.set()


def test_codex_early_unencodable_prepare_is_cleaned_before_rejection(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An early unencodable prepare result cannot leave its guest active."""
    request = _codex_implementation_request(tmp_path)
    cleanup_calls: list[str] = []

    class UnencodablePrepareAdapter:
        def prepare(self, _request: object) -> object:
            raise codex_isolation._CodexPrepareCleanupError(
                lambda: cleanup_calls.append("opaque-prepare-handle")
            )

        def invoke(self, _prepared: object, _auth_path: str) -> object:
            raise AssertionError("invoke must not run")

        def destroy(self, _prepared: object) -> None:
            raise AssertionError("opaque cleanup must own destruction")

    monkeypatch.setattr(
        agent_runtime,
        "_verify_codex_implementation_executable",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_populate_codex_implementation_profile",
        lambda *_args: pytest.fail("profile publication must not run"),
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        _run_codex_implementation_session(
            adapter=UnencodablePrepareAdapter(),  # type: ignore[arg-type]
            request=request,
            auth_source=tmp_path / "unused-auth.json",
        )

    assert cleanup_calls == ["opaque-prepare-handle"]
    assert not Path(request.private_profile_path).exists()


def test_codex_v1_cleanup_evidence_is_bound_to_host_invoke_window() -> None:
    """Stale or pre-pipe inventories cannot satisfy one host invocation."""
    call = SimpleNamespace(started_at=10.0, returned_at=20.0)
    valid = SimpleNamespace(
        pipe_close_timestamp=15.0,
        inventories=(
            SimpleNamespace(monotonic_timestamp=16.0),
            SimpleNamespace(monotonic_timestamp=17.0),
        ),
    )
    agent_runtime._validate_codex_result_window(
        cast(CodexIsolationResultV1, valid),
        cast(agent_runtime._CodexAdapterCall, call),
    )

    for changed in (
        SimpleNamespace(
            pipe_close_timestamp=9.0,
            inventories=valid.inventories,
        ),
        SimpleNamespace(
            pipe_close_timestamp=15.0,
            inventories=(
                SimpleNamespace(monotonic_timestamp=14.0),
                SimpleNamespace(monotonic_timestamp=17.0),
            ),
        ),
        SimpleNamespace(
            pipe_close_timestamp=15.0,
            inventories=(
                SimpleNamespace(monotonic_timestamp=16.0),
                SimpleNamespace(monotonic_timestamp=21.0),
            ),
        ),
    ):
        with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
            agent_runtime._validate_codex_result_window(
                cast(CodexIsolationResultV1, changed),
                cast(agent_runtime._CodexAdapterCall, call),
            )


def test_codex_adapter_requires_destroy_before_prepare(
    tmp_path: Path,
) -> None:
    """An adapter without destruction cannot prepare a guest."""

    class AdapterWithoutDestroy:
        prepared = False

        def prepare(self, _request: object) -> object:
            self.prepared = True
            return object()

        def invoke(self, _prepared: object, _auth_path: str) -> object:
            raise AssertionError("invoke must not run")

    adapter = AdapterWithoutDestroy()

    with pytest.raises(CodexIsolationError, match="codex_adapter_protocol_mismatch"):
        _run_codex_implementation_session(
            adapter=adapter,  # type: ignore[arg-type]
            request=_codex_implementation_request(tmp_path),
            auth_source=tmp_path / "unused-auth.json",
        )

    assert adapter.prepared is False


def test_codex_authentication_replacement_fails_cleanup_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An auth-path replacement cannot produce a successful adapter result."""
    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)

    class ReplacingAuthAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            result = super().invoke(prepared, auth_path)
            path = Path(auth_path)
            path.unlink()
            path.write_text("replacement", encoding="utf-8")
            path.chmod(0o600)
            return result

    adapter = ReplacingAuthAdapter(SimpleNamespace(output="unsafe"))
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )

    assert not adapter.auth_paths[0].exists()
    assert (
        agent_runtime._codex_active_receipt_path(Path(request.private_profile_path))
        .with_name(".quarantine.json")
        .is_file()
    )


def test_codex_prepare_failure_creates_no_profile_or_authentication(
    tmp_path: Path,
) -> None:
    """A prepare failure remains stable and does not read credential state."""

    class PrepareFailure:
        def prepare(self, _request: object) -> object:
            raise RuntimeError("prepare failed")

        def invoke(self, _prepared: object, _auth_path: str) -> object:
            raise AssertionError("invoke must not run")

        def destroy(self, _prepared: object) -> None:
            raise AssertionError("destroy must not run without a prepared guest")

    request = _codex_implementation_request(tmp_path)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_launch_failed",
    ):
        _run_codex_implementation_session(
            adapter=PrepareFailure(),  # type: ignore[arg-type]
            request=request,
            auth_source=auth_source,
        )

    assert not Path(request.private_profile_path).exists()


def test_codex_quarantine_blocks_prepare_and_new_run_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A stale quarantine receipt blocks all later adapter preparation."""
    request = _codex_implementation_request(tmp_path)
    profile = Path(request.private_profile_path)
    quarantine = agent_runtime._codex_profile_store(profile) / ".quarantine.json"
    quarantine.write_bytes(b"malformed quarantine")
    quarantine.chmod(0o400)
    adapter = _CodexImplementationAdapter(SimpleNamespace(output="unused"))
    prepare_calls = 0

    def prepare(_request: object) -> object:
        nonlocal prepare_calls
        prepare_calls += 1
        return adapter.prepared

    monkeypatch.setattr(adapter, "prepare", prepare)
    monkeypatch.setattr(agent_runtime, "_verify_codex_implementation_executable", lambda *_: None)

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=tmp_path / "unused-auth.json",
        )

    assert prepare_calls == 0
    assert quarantine.read_bytes() == b"malformed quarantine"
    assert not agent_runtime._codex_active_receipt_path(profile).exists()
    assert not profile.exists()


def test_codex_quarantine_race_cannot_coexist_with_a_new_active_receipt(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A quarantine that appears during receipt creation cancels the new run."""
    request = _codex_implementation_request(tmp_path)
    profile = Path(request.private_profile_path)
    quarantine = agent_runtime._codex_profile_store(profile) / ".quarantine.json"
    real_stat = os.stat
    observations = 0

    def insert_quarantine(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes] | int,
        *args: Any,
        **kwargs: Any,
    ) -> os.stat_result:
        nonlocal observations
        if path != ".quarantine.json":
            return real_stat(path, *args, **kwargs)
        observations += 1
        if observations == 1:
            raise FileNotFoundError
        if observations == 2:
            quarantine.write_bytes(b"concurrent quarantine")
            quarantine.chmod(0o400)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", insert_quarantine)

    with pytest.raises(CodexIsolationError, match="codex_adapter_inventory_uncertain"):
        agent_runtime._create_codex_active_receipt(request)

    assert observations == 2
    assert quarantine.is_file()
    assert not agent_runtime._codex_active_receipt_path(profile).exists()


def test_codex_expired_prepare_is_destroyed_before_profile_or_invoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An expired prepared guest is destroyed before credential work."""

    class ExpiredAdapter:
        def __init__(self) -> None:
            self.prepared = SimpleNamespace(
                preparation_deadline=time.monotonic() - 1,
                guest_boot_nonce="c" * 64,
            )
            self.destroyed: list[object] = []
            self.invoked = False

        def prepare(self, _request: object) -> object:
            return self.prepared

        def invoke(self, _prepared: object, _auth_path: str) -> object:
            self.invoked = True
            return SimpleNamespace(output="unexpected")

        def destroy(self, prepared: object) -> None:
            self.destroyed.append(prepared)

    request = _codex_implementation_request(tmp_path)
    request.monotonic_deadline = time.monotonic() + 60
    adapter = ExpiredAdapter()
    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_args: None)

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_timeout",
    ):
        _run_codex_implementation_session(
            adapter=adapter,  # type: ignore[arg-type]
            request=request,
            auth_source=tmp_path / "unused-auth.json",
        )

    assert adapter.destroyed == [adapter.prepared]
    assert adapter.invoked is False
    assert not Path(request.private_profile_path).exists()


def test_codex_profile_failure_destroys_the_uninvoked_guest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A profile failure destroys the prepared guest without an auth copy."""

    class PreparedAdapter:
        def __init__(self) -> None:
            self.prepared = SimpleNamespace(
                preparation_deadline=time.monotonic() + 60,
                guest_boot_nonce="d" * 64,
            )
            self.destroyed: list[object] = []

        def prepare(self, _request: object) -> object:
            return self.prepared

        def invoke(self, _prepared: object, _auth_path: str) -> object:
            raise AssertionError("invoke must not run after a profile failure")

        def destroy(self, prepared: object) -> None:
            self.destroyed.append(prepared)

    request = _codex_implementation_request(tmp_path)
    request.monotonic_deadline = time.monotonic() + 60
    adapter = PreparedAdapter()
    monkeypatch.setattr(agent_runtime, "validate_prepared", lambda *_args: None)
    monkeypatch.setattr(
        agent_runtime,
        "_verify_codex_implementation_executable",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        agent_runtime,
        "_populate_codex_implementation_profile",
        lambda _request: (_ for _ in ()).throw(
            CodexIsolationError("codex_adapter_initialization_failed")
        ),
    )

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_initialization_failed",
    ):
        _run_codex_implementation_session(
            adapter=adapter,  # type: ignore[arg-type]
            request=request,
            auth_source=tmp_path / "unused-auth.json",
        )

    assert adapter.destroyed == [adapter.prepared]
    assert not Path(request.private_profile_path).exists()


def test_codex_executable_replacement_after_invoke_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A staged executable change after invocation invalidates the result."""
    executable = tmp_path / "codex-linux"
    executable.write_bytes(b"trusted executable")
    executable.chmod(0o500)
    status = executable.stat()
    request = _codex_implementation_request(tmp_path)
    request.executable_path = str(executable.resolve())
    request.executable_digest = hashlib.sha256(b"trusted executable").hexdigest()
    request.executable_file_identity = (
        status.st_dev,
        status.st_ino,
        status.st_mode,
        status.st_uid,
        status.st_size,
        status.st_mtime_ns,
    )
    request.executable_descriptor = os.open(executable, os.O_RDONLY | os.O_NOFOLLOW)
    request.monotonic_deadline = time.monotonic() + 60

    class ReplacingAdapter(_CodexImplementationAdapter):
        def invoke(self, prepared: object, auth_path: str) -> object:
            result = super().invoke(prepared, auth_path)
            executable.unlink()
            executable.write_bytes(b"replaced executable")
            executable.chmod(0o500)
            return result

    adapter = ReplacingAdapter(SimpleNamespace(output="unsafe"))
    _patch_codex_profile_source(monkeypatch, request, verify_executable=True)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_args, **_kwargs: None)
    auth_source = tmp_path / "trusted-auth.json"
    auth_source.write_text('{"access_token":"test-secret"}\n', encoding="utf-8")
    auth_source.chmod(0o600)

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_request_mismatch",
    ):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter),
            request=request,
            auth_source=auth_source,
        )
    os.close(request.executable_descriptor)


def test_codex_implementation_profile_admits_only_validated_athena(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The private profile copies no operator state other than Athena."""
    source_home = tmp_path / "source-codex-home"
    athena = source_home / "plugins" / "cache" / "athena" / "athena" / "0.5.1"
    athena.mkdir(parents=True)
    athena.chmod(0o700)
    (athena / ".codex-marketplace-install.json").write_text(
        json.dumps(
            {
                "revision": "5df1b2f9fd8037fe0655edb36a37e0189eaab8c9",
                "source": "https://github.com/HomericIntelligence/Athena.git",
            }
        ),
        encoding="utf-8",
    )
    (athena / "package.json").write_text(
        json.dumps({"version": "0.5.1"}),
        encoding="utf-8",
    )
    (athena / "skill.md").write_text("validated Athena\n", encoding="utf-8")
    for artifact in athena.iterdir():
        artifact.chmod(0o600)
    (source_home / "sessions").mkdir()
    (source_home / "sessions" / "old.jsonl").write_text("private history", encoding="utf-8")
    (source_home / "logs").mkdir()
    (source_home / "logs" / "codex.log").write_text("private log", encoding="utf-8")
    (source_home / "trust.db").write_text("private trust", encoding="utf-8")
    (source_home / "plugins" / "other").mkdir()
    request = _codex_implementation_request(tmp_path)
    monkeypatch.setattr(
        agent_runtime,
        "_codex_child_env",
        lambda: {"CODEX_HOME": str(source_home)},
    )
    monkeypatch.setattr(
        agent_runtime,
        "CODEX_ATHENA_ARTIFACT_SHA256",
        agent_runtime._codex_athena_artifact_digest(athena),
    )

    profile = agent_runtime._populate_codex_implementation_profile(request)

    copied = profile / "plugins" / "cache" / "athena" / "athena" / "0.5.1"
    assert (copied / "skill.md").read_text(encoding="utf-8") == "validated Athena\n"
    assert not (profile / "auth.json").exists()
    assert not any((profile / "sessions").iterdir())
    assert not (profile / "logs").exists()
    assert not (profile / "trust.db").exists()
    assert not (profile / "plugins" / "other").exists()
    config = (profile / "config.toml").read_text(encoding="utf-8")
    assert "operation" not in config
    assert "allowed_tools" not in config
    assert stat.S_IMODE((profile / "config.toml").stat().st_mode) == 0o400
    assert stat.S_IMODE(copied.stat().st_mode) == 0o500
    assert all(stat.S_IMODE(path.stat().st_mode) in {0o400, 0o500} for path in copied.rglob("*"))

    session_id = "provider-session-3019"
    generated_session = profile / "sessions" / "2026" / "09" / "07"
    generated_session.mkdir(parents=True)
    for directory in (
        profile / "sessions" / "2026",
        profile / "sessions" / "2026" / "09",
        generated_session,
    ):
        directory.chmod(0o700)
    generated_rollout = generated_session / f"rollout-test-{session_id}.jsonl"
    generated_rollout.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"cwd": request.worktree_path, "id": session_id},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    generated_rollout.chmod(0o600)
    agent_runtime._export_codex_rollout(
        profile,
        session_id,
        Path(request.worktree_path),
    )
    agent_runtime._discard_codex_ephemeral_profile(profile)
    store = agent_runtime._codex_profile_store(profile)
    resume_nonce = "c" * 64
    request.run_nonce = resume_nonce
    request.private_profile_path = str(store / ".runs" / resume_nonce / "profile")
    request.session = (
        '{"allowed_tools":["Bash","Edit","Glob","Grep","Read","Write"],'
        '"lifecycle":"resume_required","operation":"implement",'
        '"session_id":"provider-session-3019"}'
    )

    resumed_profile = agent_runtime._populate_codex_implementation_profile(request)
    agent_runtime._import_codex_rollout(
        resumed_profile,
        session_id,
        Path(request.worktree_path),
    )
    imported = list((resumed_profile / "sessions").rglob("*.jsonl"))
    assert len(imported) == 1
    assert json.loads(imported[0].read_text(encoding="utf-8"))["payload"]["id"] == session_id
    assert not (resumed_profile / "auth.json").exists()
    with imported[0].open("a", encoding="utf-8") as rollout:
        rollout.write('{"type":"event","payload":"resumed"}\n')
    agent_runtime._export_codex_rollout(
        resumed_profile,
        session_id,
        Path(request.worktree_path),
    )
    durable = list((store / "sessions").rglob("*.jsonl"))
    assert len(durable) == 1
    assert durable[0].read_text(encoding="utf-8").endswith('{"type":"event","payload":"resumed"}\n')

    for operation, allowed_tools in (
        (AgentOperation.TEST_FIX, ["Bash", "Edit", "Glob", "Grep", "Read", "Write"]),
        (
            AgentOperation.ADDRESS_REVIEW,
            ["Bash", "Edit", "Glob", "Grep", "Read", "Write"],
        ),
    ):
        request.session = json.dumps(
            {
                "allowed_tools": allowed_tools,
                "lifecycle": "resume_required",
                "operation": operation.value,
                "session_id": "provider-session-3019",
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        request.command = (
            "codex",
            "exec",
            "resume",
            "provider-session-3019",
            "-c",
            f"hephaestus_automation.operation={json.dumps(operation.value)}",
            "-c",
            "hephaestus_automation.allowed_tools="
            + json.dumps(allowed_tools, separators=(",", ":")),
            "--json",
            "-",
        )
        execution = ExecutionRequest(
            AgentRole.IMPLEMENTER,
            operation,
            SessionLifecycle.RESUME_REQUIRED,
        )
        assert (
            agent_runtime._validate_codex_session_authority(request, execution)
            == "provider-session-3019"
        )
        resumed_config = (resumed_profile / "config.toml").read_text(encoding="utf-8")
        assert "operation" not in resumed_config
        assert "allowed_tools" not in resumed_config

    auth_path = agent_runtime._codex_authentication_path(resumed_profile, request.run_nonce)
    auth_path.parent.mkdir(mode=0o700, parents=True)
    auth_path.symlink_to(resumed_profile / "missing-auth-source")
    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_result_invalid",
    ):
        agent_runtime._create_codex_authentication_bridge(auth_path, '{"token":"x"}')


def test_codex_profile_rejects_unreviewed_athena_digest(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The private profile rejects an Athena tree that differs from the reviewed digest."""
    source_home = tmp_path / "source-codex-home"
    athena = source_home / "plugins" / "cache" / "athena" / "athena" / "0.5.1"
    athena.mkdir(parents=True)
    athena.chmod(0o700)
    (athena / ".codex-marketplace-install.json").write_text(
        json.dumps(
            {
                "revision": "5df1b2f9fd8037fe0655edb36a37e0189eaab8c9",
                "source": "https://github.com/HomericIntelligence/Athena.git",
            }
        ),
        encoding="utf-8",
    )
    (athena / "package.json").write_text(
        json.dumps({"version": "0.5.1"}),
        encoding="utf-8",
    )
    (athena / "skill.md").write_text("unreviewed Athena\n", encoding="utf-8")
    for artifact in athena.iterdir():
        artifact.chmod(0o600)
    request = _codex_implementation_request(tmp_path)
    monkeypatch.setattr(
        agent_runtime,
        "_codex_child_env",
        lambda: {"CODEX_HOME": str(source_home)},
    )
    monkeypatch.setattr(agent_runtime, "CODEX_ATHENA_ARTIFACT_SHA256", "0" * 64)

    with pytest.raises(
        CodexIsolationError,
        match="codex_adapter_initialization_failed",
    ):
        agent_runtime._populate_codex_implementation_profile(request)

    profile = Path(request.private_profile_path)
    assert not profile.exists()
    assert not profile.parent.exists()


def test_codex_rollout_export_rejects_a_symlinked_store_ancestor(tmp_path: Path) -> None:
    """A durable rollout cannot escape through a replaced date directory."""
    identity = tmp_path / "identity"
    profile = identity / ".runs" / ("b" * 64) / "profile"
    source = profile / "sessions" / "2026" / "09" / "07"
    source.mkdir(parents=True, mode=0o700)
    session_id = "provider-session-3019"
    rollout = source / f"rollout-test-{session_id}.jsonl"
    rollout.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"cwd": str(tmp_path / "worktree"), "id": session_id},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    rollout.chmod(0o600)
    durable = identity / "sessions"
    durable.mkdir(mode=0o700)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o755)
    (durable / "2026").symlink_to(outside, target_is_directory=True)
    outside_mode = stat.S_IMODE(outside.stat().st_mode)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._export_codex_rollout(
            profile,
            session_id,
            tmp_path / "worktree",
        )

    assert list(outside.iterdir()) == []
    assert stat.S_IMODE(outside.stat().st_mode) == outside_mode


@pytest.mark.parametrize("entry_point", ["session", "text", "resume"])
def test_codex_implementation_uses_native_runner_without_adapter(
    tmp_path: Path,
    entry_point: str,
) -> None:
    """An implementation can use the native runner without an adapter."""
    request = ExecutionRequest(
        AgentRole.IMPLEMENTER,
        AgentOperation.IMPLEMENT,
        SessionLifecycle.RESUME_REQUIRED if entry_point == "resume" else SessionLifecycle.START_NEW,
    )
    native_name = {
        "session": "run_codex_session",
        "text": "run_codex_text",
        "resume": "resume_codex_session",
    }[entry_point]
    expected = agent_runtime.AgentRunResult("done", "", "session-3059")
    result: agent_runtime.AgentRunResult | subprocess.CompletedProcess[str]
    with patch(f"hephaestus.agents.runtime.{native_name}", return_value=expected) as native:
        if entry_point == "resume":
            result = agent_runtime.resume_agent_session(
                "codex",
                "session-3059",
                "implement",
                cwd=tmp_path,
                timeout=30,
                execution_request=request,
            )
        elif entry_point == "session":
            result = agent_runtime.run_agent_session(
                "codex", "implement", cwd=tmp_path, timeout=30, execution_request=request
            )
        else:
            result = agent_runtime.run_agent_text(
                "codex", "implement", cwd=tmp_path, timeout=30, execution_request=request
            )

    assert result is expected
    native.assert_called_once()
    assert native.call_args.kwargs["sandbox"] == "workspace-write"
    assert native.call_args.kwargs["approval"] == "never"


def test_non_implementation_codex_does_not_load_isolation_adapter(
    tmp_path: Path,
) -> None:
    """A Codex planning request keeps the direct session behavior."""
    request = ExecutionRequest(
        AgentRole.PLANNER,
        AgentOperation.PLAN,
        SessionLifecycle.START_NEW,
    )
    expected = agent_runtime.AgentRunResult("planned", "", "session-plan")
    with patch(
        "hephaestus.agents.runtime.run_codex_session",
        return_value=expected,
    ) as direct_session:
        result = agent_runtime.run_agent_session(
            "codex",
            "plan",
            cwd=tmp_path,
            timeout=30,
            execution_request=request,
        )

    assert result is expected
    direct_session.assert_called_once()


def test_run_codex_session_tracks_a_dedicated_process_group(tmp_path: Path) -> None:
    """An automation caller can reap the complete Codex process group on shutdown."""
    popen_kwargs: dict[str, Any] = {}
    tracker_events: list[tuple[str, int]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        popen_kwargs.update(kwargs)
        proc = _FakeCodexPopen(cmd, proc_stdout="", final_message="done", **kwargs)
        proc.pid = 2468  # type: ignore[attr-defined]
        return proc

    @contextmanager
    def track_process_group(pid: int) -> Any:
        tracker_events.append(("enter", pid))
        try:
            yield
        finally:
            tracker_events.append(("exit", pid))

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
            process_tracker=track_process_group,
        )

    assert popen_kwargs["start_new_session"] is True
    assert tracker_events == [("enter", 2468), ("exit", 2468)]


def test_resume_codex_session_reaps_a_process_that_starts_during_cancellation(
    tmp_path: Path,
) -> None:
    """A cancellation after process start stops and reaps the Codex child."""
    process: _FakeCodexPopen | None = None

    def remaining_timeout() -> int:
        if process is not None:
            raise InterruptedError("compact operation cancelled")
        return 30

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        nonlocal process
        process = _FakeCodexPopen(
            cmd,
            proc_stdout="",
            final_message="done",
            hang=True,
            **kwargs,
        )
        process.pid = 2468  # type: ignore[attr-defined]
        return process

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        patch(
            "hephaestus.agents.runtime._terminate_process_group", return_value=("", "")
        ) as terminate,
        pytest.raises(InterruptedError, match="compact operation cancelled"),
    ):
        agent_runtime.resume_agent_session(
            "codex",
            "codex-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            remaining_timeout=remaining_timeout,
        )

    assert process is not None
    terminate.assert_called_once_with(process)


def test_resume_codex_session_does_not_recover_a_deadline_race_as_success(
    tmp_path: Path,
) -> None:
    """A final-message file cannot hide a deadline that expires after start."""
    process: _FakeCodexPopen | None = None

    def remaining_timeout() -> int:
        if process is not None:
            raise subprocess.TimeoutExpired("compact operation deadline", 0)
        return 30

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        nonlocal process
        process = _FakeCodexPopen(
            cmd,
            proc_stdout="",
            final_message="stale final message",
            hang=True,
            **kwargs,
        )
        process.pid = 2468  # type: ignore[attr-defined]
        return process

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        patch(
            "hephaestus.agents.runtime._terminate_process_group", return_value=("", "")
        ) as terminate,
        pytest.raises(subprocess.TimeoutExpired, match="compact operation deadline"),
    ):
        agent_runtime.resume_agent_session(
            "codex",
            "codex-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            remaining_timeout=remaining_timeout,
        )

    assert process is not None
    terminate.assert_called_once_with(process)


@pytest.mark.parametrize(
    ("boundary_error", "error_type", "error_match"),
    [
        (
            InterruptedError("compact operation cancelled"),
            InterruptedError,
            "compact operation",
        ),
        (
            subprocess.TimeoutExpired("compact operation deadline", 0),
            subprocess.TimeoutExpired,
            "compact operation",
        ),
    ],
    ids=("cancellation", "deadline"),
)
def test_resume_codex_session_stops_before_process_creation(
    tmp_path: Path,
    boundary_error: BaseException,
    error_type: type[BaseException],
    error_match: str,
) -> None:
    """An exhausted operation bound prevents the Codex process."""

    def remaining_timeout() -> int:
        raise boundary_error

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen") as popen,
        pytest.raises(error_type, match=error_match),
    ):
        agent_runtime.resume_agent_session(
            "codex",
            "codex-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            remaining_timeout=remaining_timeout,
        )

    popen.assert_not_called()


def test_run_codex_session_strips_null_byte_from_stdin(tmp_path: Path) -> None:
    """#1661: a NUL in the prompt must not crash the Codex stdin path."""
    captured_input: list[str | None] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = (
            '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}\n'
            '{"type":"agent_message","message":"fallback"}\n'
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="final answer",
            captured_input=captured_input,
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        agent_runtime.run_codex_session(
            "plan this\x00issue",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )

    assert captured_input == ["plan thisissue"]


def test_run_codex_session_recovers_last_message_on_wrapper_timeout(tmp_path: Path) -> None:
    """If Codex writes the final answer but its wrapper hangs, keep the answer."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = (
            '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}\n'
            '{"type":"agent_message","message":"fallback"}\n'
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="final answer",
            hang=True,
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
            _final_message_grace_seconds=0,
        )

    assert result.session_id == "019e1e57-7652-7892-b1ca-c31c93d4b160"
    assert result.stdout == "final answer"
    assert "final message" in result.stderr


def test_run_codex_session_timeout_without_last_message_still_raises(tmp_path: Path) -> None:
    """A real Codex timeout with no completed message must still fail."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        return _FakeCodexPopen(cmd, proc_stdout="", final_message="", hang=True, **kwargs)

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        with pytest.raises(subprocess.TimeoutExpired):
            agent_runtime.run_codex_session(
                "prompt",
                cwd=tmp_path,
                timeout=1,
                sandbox="workspace-write",
            )


def test_run_codex_session_rejects_nested_sandbox_tool_failure_with_no_edits(
    tmp_path: Path,
) -> None:
    """A failed nested-worktree sandbox must not look like a no-edit success."""
    worktree = tmp_path / "repo" / "build" / ".worktrees" / "issue-2634"
    git_common_dir = tmp_path / "repo" / ".git"
    worktree.mkdir(parents=True)
    git_common_dir.mkdir(parents=True)
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        captured_cmd.extend(cmd)
        stdout = "\n".join(
            [
                '{"type":"thread.started","thread_id":"codex-session"}',
                (
                    '{"type":"item.completed","item":{"id":"item_1",'
                    '"type":"command_execution","status":"failed","exit_code":-1,'
                    '"aggregated_output":"sandbox_apply: Operation not permitted"}}'
                ),
                '{"type":"turn.completed","usage":{}}',
            ]
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="No edits were made.",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch(
            "hephaestus.agents.runtime._codex_extra_writable_dirs",
            return_value=[git_common_dir],
        ),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(
            agent_runtime.AgentExecutionError,
            match="codex_nested_sandbox_unsupported",
        ),
    ):
        agent_runtime.run_codex_session(
            "implement",
            cwd=worktree,
            timeout=30,
            sandbox="workspace-write",
        )

    assert captured_cmd[captured_cmd.index("--cd") + 1] == str(worktree)
    assert captured_cmd[captured_cmd.index("--sandbox") + 1] == "workspace-write"
    assert captured_cmd[captured_cmd.index("--add-dir") + 1] == str(git_common_dir)
    assert "danger-full-access" not in captured_cmd


@pytest.mark.parametrize(
    ("event", "expected_detail"),
    [
        ({"type": "error", "message": "provider unavailable"}, "provider unavailable"),
        (
            {"type": "turn.failed", "error": {"message": "turn failed"}},
            "turn failed",
        ),
        (
            {
                "type": "item.completed",
                "item": {"id": "item_1", "type": "error", "message": "tool item failed"},
            },
            "tool item failed",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "error",
                    "message": "Skill descriptions failed to load: invalid context budget",
                },
            },
            "Skill descriptions failed to load: invalid context budget",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "error",
                    "message": (
                        "Skill descriptions were shortened to fit the invalid% skills context "
                        "budget."
                    ),
                },
            },
            "Skill descriptions were shortened to fit the invalid% skills context budget",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "error",
                    "message": (
                        "Skill descriptions were shortened to fit the skills context budget "
                        "but could not be loaded."
                    ),
                },
            },
            "Skill descriptions were shortened to fit the skills context budget but could not",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "error",
                    "message": (
                        "Skill descriptions were shortened to fit the skills context budget. "
                        "Skills could not be loaded."
                    ),
                },
            },
            "Skill descriptions were shortened to fit the skills context budget. Skills could",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "file_change",
                    "status": "failed",
                    "changes": [],
                },
            },
            "file_change status=failed",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "mcp_tool_call",
                    "status": "failed",
                    "error": {"message": "MCP unavailable"},
                },
            },
            "MCP unavailable",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "collab_tool_call",
                    "status": "failed",
                },
            },
            "collab_tool_call status=failed",
        ),
        (
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "web_search_call",
                    "status": "failed",
                },
            },
            "web_search_call status=failed",
        ),
    ],
)
def test_run_codex_session_rejects_structured_fatal_events(
    tmp_path: Path,
    event: dict[str, Any],
    expected_detail: str,
) -> None:
    """Terminal provider and non-shell tool events are explicit failures."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        return _FakeCodexPopen(
            cmd,
            proc_stdout=json.dumps(event),
            final_message="No edits were made.",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(
            agent_runtime.AgentExecutionError,
            match=f"codex_tool_or_provider_failure: {expected_detail}",
        ),
    ):
        agent_runtime.run_codex_session(
            "implement",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )


def test_run_codex_session_rejects_nonzero_nested_sandbox_failure(tmp_path: Path) -> None:
    """A nonzero Codex process should retain the actionable sandbox diagnosis."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        return _FakeCodexPopen(
            cmd,
            proc_stdout="",
            proc_stderr="sandbox_apply: Operation not permitted",
            final_message="No edits were made.",
            returncode=1,
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(
            agent_runtime.AgentExecutionError,
            match="codex_nested_sandbox_unsupported",
        ),
    ):
        agent_runtime.run_codex_session(
            "implement",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )


def test_run_codex_session_rejects_failure_before_timeout_recovered_no_edits(
    tmp_path: Path,
) -> None:
    """A recovered final message cannot override an earlier fatal tool event."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "id": "item_1",
                    "type": "command_execution",
                    "status": "failed",
                    "aggregated_output": "sandbox_apply: Operation not permitted",
                },
            }
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="No edits were made.",
            hang=True,
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(
            agent_runtime.AgentExecutionError,
            match="codex_nested_sandbox_unsupported",
        ),
    ):
        agent_runtime.run_codex_session(
            "implement",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
            _final_message_grace_seconds=0,
        )


def test_run_codex_session_allows_recovered_command_failure(tmp_path: Path) -> None:
    """A task command may fail before the agent successfully completes its work."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = "\n".join(
            [
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_1",
                            "type": "command_execution",
                            "status": "failed",
                            "exit_code": 1,
                            "aggregated_output": "one test failed",
                        },
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="Implemented the fix after correcting the test.",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "implement",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )

    assert result.stdout == "Implemented the fix after correcting the test."


def test_run_codex_session_allows_app_server_stream_lag_after_successful_edits(
    tmp_path: Path,
) -> None:
    """A nonfatal app-server lag notice does not override turn completion."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "codex-session"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_1",
                            "type": "file_change",
                            "status": "completed",
                            "changes": [{"path": "fixed.py", "kind": "update"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_2",
                            "type": "error",
                            "message": (
                                "in-process app-server event stream lagged; dropped 17 events"
                            ),
                        },
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="Implemented and verified the fix.",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "implement",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )

    assert result.stdout == "Implemented and verified the fix."


def test_run_codex_session_allows_bounded_reconnect_after_successful_turn(
    tmp_path: Path,
) -> None:
    """A bounded provider reconnect notice does not discard a completed turn."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "codex-session"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_1",
                            "type": "error",
                            "message": (
                                "Reconnecting... 1/5 (stream disconnected before completion: "
                                "idle timeout waiting for SSE)"
                            ),
                        },
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="Implemented and verified the fix.",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "implement",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )

    assert result.stdout == "Implemented and verified the fix."


@pytest.mark.parametrize(
    "notice",
    [
        (
            "Skill descriptions were shortened to fit the 2% skills context budget. "
            "Codex can still see every skill, but some descriptions are shorter. "
            "Disable unused skills or plugins to leave more room for the rest."
        ),
        (
            "Skill descriptions were shortened to fit the 7.5% skills context budget. "
            "Some descriptions use compact summaries."
        ),
        (
            "Skill descriptions were shortened to fit the skills context budget. "
            "Codex can still see every skill, but some descriptions are shorter. "
            "Disable unused skills or plugins to leave more room for the rest."
        ),
    ],
)
def test_run_codex_session_allows_skills_budget_notice_after_successful_turn(
    tmp_path: Path,
    notice: str,
) -> None:
    """Skills-budget format and guidance changes do not discard final output."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "codex-session"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_1",
                            "type": "error",
                            "message": notice,
                        },
                    }
                ),
                json.dumps({"type": "turn.completed", "usage": {}}),
            ]
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message='{"grade":"A","summary":"Reviewed.","comments":[]}',
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "review",
            cwd=tmp_path,
            timeout=30,
            sandbox="read-only",
        )

    assert result.stdout == '{"grade":"A","summary":"Reviewed.","comments":[]}'


def test_codex_approval_args_uses_config_override_for_current_cli() -> None:
    """Current Codex exposes approval policy through -c config overrides."""
    help_text = """
Options:
  -c, --config <key=value>
          Override a configuration value from config.toml.
"""

    with patch(
        "subprocess.run",
        return_value=subprocess.CompletedProcess(["codex"], 0, stdout=help_text, stderr=""),
    ):
        assert agent_runtime.codex_approval_args("never") == [
            "-c",
            'approval_policy="never"',
        ]


def test_codex_approval_args_preserves_legacy_flag() -> None:
    """Older Codex CLIs with a native flag should keep using it."""
    help_text = "Options:\n      --approval-policy <APPROVAL>\n"

    with patch(
        "subprocess.run",
        return_value=subprocess.CompletedProcess(["codex"], 0, stdout=help_text, stderr=""),
    ):
        assert agent_runtime.codex_approval_args("never") == [
            "--approval-policy",
            "never",
        ]


@pytest.mark.parametrize(
    "model",
    [
        "claude-fable-5",
        "claude-opus-4-7",
        "claude-sonnet-4-6",
        "sol",
        "terra",
        "luna",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "astra",
        "gpt-6-astra",
        "MyPrivateModel",
        "vendor/Model",
    ],
)
def test_codex_base_cmd_preserves_literal_models(tmp_path: Path, model: str) -> None:
    """Codex receives the literal model without an implicit effort."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model=model)

    assert cmd[cmd.index("--model") + 1] == model
    assert not any(arg.startswith("model_reasoning_effort=") for arg in cmd)


def test_codex_base_cmd_keeps_claude_model_without_reasoning_override(
    tmp_path: Path,
) -> None:
    """A Claude model name remains literal when the selected tool is Codex."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model="claude-haiku-4-5")

    assert cmd[cmd.index("--model") + 1] == "claude-haiku-4-5"
    assert "model_reasoning_effort" not in cmd


@pytest.mark.parametrize("model", ["terra:default", "gpt-5.6-terra:default"])
def test_codex_base_cmd_allows_terra_default_reasoning(model: str, tmp_path: Path) -> None:
    """An explicit default suffix must omit the Codex reasoning override."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model=model)

    assert cmd[cmd.index("--model") + 1] == model.removesuffix(":default")
    assert "model_reasoning_effort" not in cmd


def test_codex_base_cmd_accepts_arbitrary_short_names(tmp_path: Path) -> None:
    """The provider owns model name validation."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model="unknown:high")
    assert cmd[cmd.index("--model") + 1] == "unknown"
    assert 'model_reasoning_effort="high"' in cmd


@pytest.mark.parametrize(
    ("model", "expected_model", "reasoning_effort", "expected_reasoning"),
    [
        ("sol", "sol", "medium", "medium"),
        ("gpt-5.6-terra", "gpt-5.6-terra", "xhigh", "xhigh"),
        ("gpt-5.6-luna", "gpt-5.6-luna", "default", ""),
        ("gpt-5.6", "gpt-5.6", "default", ""),
        ("gpt-5.6", "gpt-5.6", "high", "high"),
        ("gpt-6-astra", "gpt-6-astra", "future-effort", "future-effort"),
    ],
)
def test_codex_base_cmd_honors_explicit_reasoning_override(
    model: str,
    expected_model: str,
    reasoning_effort: str,
    expected_reasoning: str,
    tmp_path: Path,
) -> None:
    """An explicit effort is passed through to Codex."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model=f"{model}:{reasoning_effort}")

    assert cmd[cmd.index("--model") + 1] == expected_model
    reasoning_args = [arg for arg in cmd if arg.startswith("model_reasoning_effort=")]
    assert bool(reasoning_args) is bool(expected_reasoning)
    if expected_reasoning:
        assert reasoning_args == [f"model_reasoning_effort={json.dumps(expected_reasoning)}"]


@pytest.mark.parametrize(
    ("reference", "expected_reasoning"),
    [
        (":future-effort", "future-effort"),
        (":default", ""),
    ],
)
def test_codex_base_cmd_uses_tool_model_for_effort_only_selection(
    reference: str,
    expected_reasoning: str,
    tmp_path: Path,
) -> None:
    """An effort-only selection uses the configured tool model."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model=reference)

    assert "--model" not in cmd
    reasoning_args = [arg for arg in cmd if arg.startswith("model_reasoning_effort=")]
    assert bool(reasoning_args) is bool(expected_reasoning)
    if expected_reasoning:
        assert reasoning_args == [f"model_reasoning_effort={json.dumps(expected_reasoning)}"]


@pytest.mark.parametrize(
    "native_model",
    ["gpt-5.4-mini", "gpt-5.5", "gpt-5.6"],
)
def test_codex_base_cmd_keeps_native_codex_model_ids(
    tmp_path: Path,
    native_model: str,
) -> None:
    """Explicit native Codex model overrides should still pass through unchanged."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path, model=native_model)

    assert cmd[cmd.index("--model") + 1] == native_model
    assert "model_reasoning_effort" not in cmd


def test_codex_base_cmd_uses_tool_defaults_for_new_sessions(tmp_path: Path) -> None:
    """A fresh Codex session uses the configured tool defaults."""
    with patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]):
        cmd = agent_runtime._codex_base_cmd(cwd=tmp_path)

    assert "--model" not in cmd
    assert not any(arg.startswith("model_reasoning_effort=") for arg in cmd)


@pytest.mark.parametrize(
    ("model", "expected_model", "expected_effort"),
    [
        ("gpt-6-astra:future-effort", "gpt-6-astra", "future-effort"),
        ("astra:high", "astra", "high"),
        ("MyPrivateModel:medium", "MyPrivateModel", "medium"),
    ],
)
def test_run_codex_session_retries_an_unsupported_effective_effort_with_default(
    tmp_path: Path,
    model: str,
    expected_model: str,
    expected_effort: str,
) -> None:
    """An exact pre-work effort rejection causes one run without the override."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        if len(commands) == 1:
            provider_error = {
                "error": {
                    "message": (
                        "[ReasoningEffortParam] [reasoning.effort] "
                        "[invalid_enum_value] Invalid value: 'future-effort'."
                    ),
                    "type": "invalid_request_error",
                    "param": None,
                    "code": None,
                },
                "status": 400,
            }
            event = {
                "type": "error",
                "message": f"unexpected status 400 Bad Request: {json.dumps(provider_error)}",
            }
            return _FakeCodexPopen(
                cmd,
                proc_stdout="\n".join(
                    [
                        json.dumps({"type": "session_meta", "payload": {"id": "session-astra"}}),
                        json.dumps({"type": "thread.started", "thread_id": "session-astra"}),
                        json.dumps({"type": "turn.started"}),
                        json.dumps(event),
                    ]
                ),
                returncode=1,
                final_message="",
                **kwargs,
            )
        stdout = '{"type":"session_meta","payload":{"id":"session-astra"}}\n'
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            final_message="used default",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model=model,
        )

    assert result.stdout == "used default"
    assert len(commands) == 2
    assert all(command[command.index("--model") + 1] == expected_model for command in commands)
    assert f"model_reasoning_effort={json.dumps(expected_effort)}" in commands[0]
    assert not any(part.startswith("model_reasoning_effort=") for part in commands[1])


def test_run_codex_session_retries_effort_rejection_with_plain_stderr(
    tmp_path: Path,
) -> None:
    """Normal stderr diagnostics do not make a safe stdout rejection ambiguous."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        if len(commands) == 1:
            event = {
                "type": "turn.failed",
                "error": {
                    "type": "invalid_request_error",
                    "param": "reasoning.effort",
                    "code": "unsupported_value",
                    "message": "The model does not accept this effort.",
                },
            }
            return _FakeCodexPopen(
                cmd,
                proc_stdout=json.dumps(event),
                proc_stderr="provider emitted a normal diagnostic\n",
                returncode=1,
                final_message="",
                **kwargs,
            )
        return _FakeCodexPopen(
            cmd,
            proc_stdout='{"type":"session_meta","payload":{"id":"session-astra"}}\n',
            final_message="used default",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
        )

    assert result.stdout == "used default"
    assert len(commands) == 2
    assert 'model_reasoning_effort="future-effort"' in commands[0]
    assert not any(part.startswith("model_reasoning_effort=") for part in commands[1])


def test_run_codex_session_does_not_retry_an_unrelated_provider_error(
    tmp_path: Path,
) -> None:
    """A model rejection is not an effort rejection and stays a single run."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        event = {
            "type": "error",
            "error": {
                "status": 400,
                "type": "invalid_request_error",
                "param": "model",
                "code": "invalid_enum_value",
                "message": "Invalid model.",
            },
        }
        return _FakeCodexPopen(
            cmd,
            proc_stdout=json.dumps(event),
            returncode=1,
            final_message="",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(agent_runtime.AgentExecutionError, match="Invalid model"),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
        )

    assert len(commands) == 1


def test_run_codex_session_retries_an_exit_zero_effort_error(tmp_path: Path) -> None:
    """A structured error event is authoritative when the wrapper exits zero."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        if len(commands) == 1:
            event = {
                "type": "turn.failed",
                "error": {
                    "type": "invalid_request_error",
                    "param": "reasoning.effort",
                    "code": "unsupported_value",
                    "message": "The model does not accept this effort.",
                },
            }
            return _FakeCodexPopen(
                cmd,
                proc_stdout=json.dumps(event),
                returncode=0,
                final_message="",
                **kwargs,
            )
        return _FakeCodexPopen(
            cmd,
            proc_stdout="",
            final_message="used default",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        result = agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
        )

    assert result.stdout == "used default"
    assert len(commands) == 2


def test_run_codex_session_does_not_retry_without_an_effective_effort(
    tmp_path: Path,
) -> None:
    """An explicit provider default cannot cause an effort-removal retry."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        event = {
            "type": "turn.failed",
            "error": {
                "type": "invalid_request_error",
                "param": "reasoning.effort",
                "code": "unsupported_value",
                "message": "Unexpected effort diagnostic.",
            },
        }
        return _FakeCodexPopen(
            cmd,
            proc_stdout=json.dumps(event),
            returncode=1,
            final_message="",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(agent_runtime.AgentExecutionError, match="Unexpected effort diagnostic"),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:default",
        )

    assert len(commands) == 1


@pytest.mark.parametrize(
    "rejection_code",
    ["invalid_enum_value", "unsupported_value", "unsupported_parameter"],
)
def test_resume_codex_session_retries_structured_effort_rejection_once(
    tmp_path: Path,
    rejection_code: str,
) -> None:
    """Resume keeps its session and policy when it removes a rejected effort."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        if len(commands) == 1:
            event = {
                "type": "turn.failed",
                "error": {
                    "type": "invalid_request_error",
                    "param": "reasoning.effort",
                    "code": rejection_code,
                    "message": "The model does not accept this effort.",
                },
            }
            return _FakeCodexPopen(
                cmd,
                proc_stdout=json.dumps(event),
                returncode=1,
                final_message="",
                **kwargs,
            )
        stdout = '{"type":"session_meta","payload":{"id":"session-astra"}}\n'
        return _FakeCodexPopen(cmd, proc_stdout=stdout, final_message="resumed", **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.resume_codex_session(
            "session-astra",
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
            sandbox="read-only",
        )

    assert result.stdout == "resumed"
    assert len(commands) == 2
    assert all(command[:4] == ["codex", "exec", "resume", "session-astra"] for command in commands)
    assert all('sandbox_mode="read-only"' in command for command in commands)
    assert 'model_reasoning_effort="future-effort"' in commands[0]
    assert not any(part.startswith("model_reasoning_effort=") for part in commands[1])


def test_codex_effort_rejection_after_a_work_event_does_not_retry(tmp_path: Path) -> None:
    """An effort error cannot replay a turn after Codex reports work."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        stdout = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "session-astra"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "file_change",
                            "status": "completed",
                            "changes": [{"path": "changed.py", "kind": "update"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "turn.failed",
                        "error": {
                            "status": 400,
                            "type": "invalid_request_error",
                            "param": "reasoning.effort",
                            "code": "invalid_enum_value",
                            "message": "The model rejected the effort after work.",
                        },
                    }
                ),
            ]
        )
        return _FakeCodexPopen(
            cmd,
            proc_stdout=stdout,
            returncode=1,
            final_message="",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(
            agent_runtime.AgentExecutionError,
            match="rejected the effort after work",
        ),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
        )

    assert len(commands) == 1


def test_codex_effort_rejection_after_a_final_message_does_not_retry(tmp_path: Path) -> None:
    """A completed response file prevents replay when JSON events are incomplete."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        event = {
            "type": "turn.failed",
            "error": {
                "status": 400,
                "type": "invalid_request_error",
                "param": "reasoning.effort",
                "code": "invalid_enum_value",
                "message": "The model rejected the effort after its response.",
            },
        }
        return _FakeCodexPopen(
            cmd,
            proc_stdout=json.dumps(event),
            returncode=1,
            final_message="work completed",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(agent_runtime.AgentExecutionError, match="after its response"),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
        )

    assert len(commands) == 1


def test_codex_effort_fallback_does_not_repeat_a_second_rejection(tmp_path: Path) -> None:
    """The fallback has one attempt and cannot start a retry loop."""
    commands: list[list[str]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        commands.append(list(cmd))
        event = {
            "type": "error",
            "error": {
                "status_code": 400,
                "type": "invalid_request_error",
                "param": "reasoning_effort",
                "code": "unsupported_value",
                "message": "Unsupported effort.",
            },
        }
        return _FakeCodexPopen(
            cmd,
            proc_stdout=json.dumps(event),
            returncode=1,
            final_message="",
            **kwargs,
        )

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(agent_runtime.AgentExecutionError, match="unsupported_reasoning_effort"),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="gpt-6-astra:future-effort",
        )

    assert len(commands) == 2


def test_codex_effort_fallback_does_not_chain_the_rejected_selection(
    tmp_path: Path,
) -> None:
    """A fallback failure does not retain the rejected provider diagnostic."""
    rejected = agent_runtime._CodexReasoningEffortRejectedError("private-model:private-effort")
    fallback_failure = agent_runtime.AgentExecutionError("fallback failed")
    with (
        patch("hephaestus.agents.runtime.time.monotonic", return_value=100.0),
        patch("hephaestus.agents.runtime._codex_base_cmd", return_value=["codex", "exec"]),
        patch(
            "hephaestus.agents.runtime._run_codex_command",
            side_effect=[rejected, fallback_failure],
        ),
        pytest.raises(agent_runtime.AgentExecutionError) as exc_info,
    ):
        agent_runtime._run_codex_session_with_effort_fallback(
            prompt="prompt",
            cwd=tmp_path,
            timeout=10,
            model="private-model:private-effort",
            sandbox="workspace-write",
            approval="never",
        )

    assert exc_info.value is fallback_failure
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize(
    "event",
    [
        {"type": []},
        {"type": "error", "status": []},
        {
            "type": "error",
            "status": 400,
            "error": {
                "type": "invalid_request_error",
                "param": [],
                "code": "invalid_enum_value",
            },
        },
    ],
)
def test_codex_effort_classifier_ignores_malformed_json_values(
    event: dict[str, Any],
) -> None:
    """Malformed provider values use the normal bounded failure path."""
    assert agent_runtime._codex_reasoning_effort_rejection(event) is None


def test_codex_effort_classifier_ignores_excessively_nested_values() -> None:
    """Deep provider values cannot fail the rejection classifier."""
    nested: object = "not a rejection"
    for _ in range(1_200):
        nested = [nested]

    assert (
        agent_runtime._codex_reasoning_effort_rejection({"type": "error", "error": nested}) is None
    )


def test_codex_effort_classifier_ignores_an_oversized_json_integer() -> None:
    """A provider integer outside the JSON parser limit is malformed input."""
    stdout = '{"type":"error","status":' + ("9" * 5_000) + "}"

    assert agent_runtime._codex_reasoning_effort_failure(stdout) is None
    assert agent_runtime._codex_failure_diagnostic(stdout, "") is None


def test_codex_effort_classifier_bounds_embedded_json_scans(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One provider message cannot bypass the diagnostic scan bound."""
    scan_limit = 8
    decode_calls = 0
    raw_decode = json.JSONDecoder.raw_decode

    def counted_raw_decode(
        decoder: json.JSONDecoder,
        text: str,
        index: int = 0,
    ) -> tuple[Any, int]:
        nonlocal decode_calls
        decode_calls += 1
        return raw_decode(decoder, text, index)

    monkeypatch.setattr(agent_runtime, "_CODEX_ERROR_SCAN_MAX_VALUES", scan_limit)
    monkeypatch.setattr(json.JSONDecoder, "raw_decode", counted_raw_decode)

    assert (
        agent_runtime._codex_reasoning_effort_rejection({"type": "error", "message": "{}" * 100})
        is None
    )
    assert decode_calls <= scan_limit


def test_codex_tagged_effort_rejection_requires_status_400() -> None:
    """A tag-only compatibility diagnostic is not sufficient without status 400."""
    event = {
        "type": "error",
        "message": json.dumps(
            {
                "error": {
                    "message": (
                        "[ReasoningEffortParam] [reasoning.effort] "
                        "[invalid_enum_value] Invalid value."
                    ),
                    "type": "invalid_request_error",
                    "param": None,
                    "code": None,
                }
            }
        ),
    }

    assert agent_runtime._codex_reasoning_effort_rejection(event) is None


def test_codex_effort_classifier_allows_a_lifecycle_only_turn_start() -> None:
    """The Codex lifecycle event precedes the first provider request."""
    stdout = "\n".join(
        [
            json.dumps({"type": "thread.started", "thread_id": "session-astra"}),
            json.dumps({"type": "turn.started"}),
            json.dumps(
                {
                    "type": "turn.failed",
                    "error": {
                        "type": "invalid_request_error",
                        "param": "reasoning.effort",
                        "code": "invalid_enum_value",
                    },
                }
            ),
        ]
    )

    assert agent_runtime._codex_reasoning_effort_failure(stdout) is not None


@pytest.mark.parametrize("unexpected_line", ["not-json", "[]", "{malformed"])
def test_codex_effort_classifier_does_not_retry_a_malformed_event_stream(
    unexpected_line: str,
) -> None:
    """An incomplete provider event stream cannot prove that replay is safe."""
    rejection = json.dumps(
        {
            "type": "turn.failed",
            "error": {
                "type": "invalid_request_error",
                "param": "reasoning.effort",
                "code": "invalid_enum_value",
            },
        }
    )

    assert agent_runtime._codex_reasoning_effort_failure(f"{unexpected_line}\n{rejection}") is None


def test_codex_effort_fallback_shares_one_timeout_and_redacts_the_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Both attempts share one deadline and logs omit free-form selections."""
    success = agent_runtime.AgentRunResult(stdout="ok", stderr="", session_id="session")
    with (
        patch(
            "hephaestus.agents.runtime.time.monotonic",
            side_effect=[100.0, 100.0, 100.0, 105.2, 105.2],
        ),
        patch("hephaestus.agents.runtime._codex_base_cmd", return_value=["codex", "exec"]),
        patch(
            "hephaestus.agents.runtime._run_codex_command",
            side_effect=[
                agent_runtime._CodexReasoningEffortRejectedError("rejected"),
                success,
            ],
        ) as run_command,
        caplog.at_level(logging.WARNING, logger=agent_runtime.__name__),
    ):
        result = agent_runtime._run_codex_session_with_effort_fallback(
            prompt="prompt",
            cwd=tmp_path,
            timeout=10,
            model="private-model:private-effort",
            sandbox="workspace-write",
            approval="never",
        )

    assert result is success
    assert [call.kwargs["timeout"] for call in run_command.call_args_list] == [
        10,
        pytest.approx(4.8),
    ]
    assert "private-model" not in caplog.text
    assert "private-effort" not in caplog.text


def test_codex_effort_fallback_counts_command_construction_in_the_deadline(
    tmp_path: Path,
) -> None:
    """Codex does not launch after command construction exhausts the budget."""
    with (
        patch("hephaestus.agents.runtime.time.monotonic", side_effect=[100.0, 100.0, 111.0]),
        patch("hephaestus.agents.runtime._codex_base_cmd", return_value=["codex", "exec"]),
        patch("hephaestus.agents.runtime._run_codex_command") as run_command,
        pytest.raises(subprocess.TimeoutExpired),
    ):
        agent_runtime._run_codex_session_with_effort_fallback(
            prompt="prompt",
            cwd=tmp_path,
            timeout=10,
            model="private-model:private-effort",
            sandbox="workspace-write",
            approval="never",
        )

    run_command.assert_not_called()


def test_run_codex_session_does_not_inherit_parent_thread_id(tmp_path: Path) -> None:
    """Automation child sessions must not inherit the interactive Codex thread."""
    captured_env: dict[str, str] = {}

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        captured_env.update(kwargs["env"])
        stdout = (
            '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}\n'
            '{"type":"agent_message","message":"fallback"}\n'
        )
        return _FakeCodexPopen(cmd, proc_stdout=stdout, final_message="final answer", **kwargs)

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime._codex_extra_writable_dirs", return_value=[]),
        patch.dict("os.environ", {"CODEX_THREAD_ID": "parent-thread"}, clear=False),
        patch("subprocess.Popen", side_effect=fake_popen),
    ):
        agent_runtime.run_codex_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            sandbox="workspace-write",
        )

    assert "CODEX_THREAD_ID" not in captured_env
    assert captured_env["CODEX_HOME"]


def test_codex_base_cmd_adds_git_common_dir_for_worktree_metadata(tmp_path: Path) -> None:
    """Codex worktree sessions need write access to the main clone's git dir."""
    worktree = tmp_path / "repo" / "build" / ".worktrees" / "issue-1"
    git_common_dir = tmp_path / "repo" / ".git"
    worktree.mkdir(parents=True)
    git_common_dir.mkdir(parents=True)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        assert cmd == ["git", "-C", str(worktree), "rev-parse", "--git-common-dir"]
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{git_common_dir}\n", stderr="")

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime.subprocess.run", side_effect=fake_run),
    ):
        cmd = agent_runtime._codex_base_cmd(cwd=worktree)

    assert "--add-dir" in cmd
    add_dir_index = cmd.index("--add-dir")
    assert cmd[add_dir_index + 1] == str(git_common_dir)


def test_codex_base_cmd_does_not_add_git_common_dir_for_read_only(
    tmp_path: Path,
) -> None:
    """Read-only Codex sessions must not receive writable git metadata roots."""
    worktree = tmp_path / "repo" / "build" / ".worktrees" / "issue-1"
    worktree.mkdir(parents=True)

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime.subprocess.run") as run_mock,
    ):
        cmd = agent_runtime._codex_base_cmd(cwd=worktree, sandbox="read-only")

    assert "--add-dir" not in cmd
    run_mock.assert_not_called()


def test_codex_base_cmd_omits_add_dir_when_git_common_dir_is_inside_cwd(
    tmp_path: Path,
) -> None:
    """Normal checkouts already have their git dir inside the writable root."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=".git\n", stderr="")

    with (
        patch("hephaestus.agents.runtime.codex_approval_args", return_value=[]),
        patch("hephaestus.agents.runtime.subprocess.run", side_effect=fake_run),
    ):
        cmd = agent_runtime._codex_base_cmd(cwd=repo)

    assert "--add-dir" not in cmd


def test_codex_base_cmd_resume_without_model_preserves_session_model() -> None:
    """Resume should not force the default model unless a model is requested."""
    cmd = agent_runtime._codex_base_cmd(resume_id="session-123", sandbox=None)

    assert cmd == [
        "codex",
        "exec",
        "resume",
        "session-123",
        "-c",
        'approval_policy="never"',
        "--json",
    ]


def test_resume_codex_session_uses_exec_resume(tmp_path: Path) -> None:
    """Codex feedback loops must resume the captured non-interactive session."""
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        captured_cmd.extend(cmd)
        stdout = '{"type":"session_meta","payload":{"id":"019e1e57-7652-7892-b1ca-c31c93d4b160"}}\n'
        return _FakeCodexPopen(cmd, proc_stdout=stdout, final_message="resumed", **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.resume_codex_session(
            "019e1e57-7652-7892-b1ca-c31c93d4b160",
            "feedback",
            cwd=tmp_path,
            timeout=1,
        )

    assert captured_cmd[:4] == [
        "codex",
        "exec",
        "resume",
        "019e1e57-7652-7892-b1ca-c31c93d4b160",
    ]
    assert result.stdout == "resumed"
    assert result.session_id == "019e1e57-7652-7892-b1ca-c31c93d4b160"


def test_resume_codex_session_applies_the_requested_sandbox_and_approval(tmp_path: Path) -> None:
    """A resumed read-only session must override permissive local defaults."""
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeCodexPopen:
        captured_cmd.extend(cmd)
        stdout = '{"type":"session_meta","payload":{"id":"session-123"}}\\n'
        return _FakeCodexPopen(cmd, proc_stdout=stdout, final_message="resumed", **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        agent_runtime.resume_codex_session(
            "session-123",
            "review again",
            cwd=tmp_path,
            timeout=1,
            sandbox="read-only",
            approval="never",
        )

    assert 'sandbox_mode="read-only"' in captured_cmd
    assert 'approval_policy="never"' in captured_cmd


class _FakeOpenCodePopen:
    def __init__(
        self,
        cmd: list[str],
        *,
        proc_stdout: str,
        proc_stderr: str = "",
        returncode: int = 0,
        captured_input: list[str | None] | None = None,
        **_: Any,
    ) -> None:
        self.cmd = cmd
        self.stdout = proc_stdout
        self.stderr = proc_stderr
        self.returncode = returncode
        self.pid = 1357
        self.terminated = False
        self._captured_input = captured_input

    def communicate(
        self, input: str | None = None, timeout: float | None = None
    ) -> tuple[str, str]:
        if self._captured_input is not None:
            self._captured_input.append(input)
        del timeout
        return self.stdout, self.stderr

    def poll(self) -> int | None:
        return -15 if self.terminated else self.returncode

    def terminate(self) -> None:
        self.terminated = True


def test_opencode_registry_contract() -> None:
    """OpenCode registers as a direct runner with sessions but no CLI sandbox."""
    assert "opencode" in agent_runtime.AGENT_CHOICES
    assert agent_runtime.is_opencode("opencode")
    assert agent_runtime.agent_display_name("opencode") == "OpenCode"
    assert agent_runtime.AGENT_AUTH_STATUS_COMMANDS["opencode"] == (
        ("opencode", "providers", "list"),
    )

    capabilities = agent_runtime.AGENT_CAPABILITIES["opencode"]
    assert capabilities.direct_runner is True
    assert capabilities.supports_sessions is True
    assert capabilities.supports_approval is False
    assert capabilities.supports_sandbox is True
    assert agent_runtime.uses_direct_agent_runner("opencode") is True


def test_opencode_base_cmd_passes_model_through_and_omits_empty(tmp_path: Path) -> None:
    """Model selections pass through; --dir pins the project anchor."""
    assert agent_runtime._opencode_base_cmd(cwd=tmp_path) == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--format",
        "json",
    ]
    assert agent_runtime._opencode_base_cmd(cwd=tmp_path, model="anthropic/claude-sonnet-4-5") == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--format",
        "json",
        "--model",
        "anthropic/claude-sonnet-4-5",
    ]
    assert agent_runtime._opencode_base_cmd(cwd=tmp_path, session_id="ses_abc") == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--format",
        "json",
        "--session",
        "ses_abc",
    ]

    assert agent_runtime._opencode_base_cmd(cwd=tmp_path, sandbox="read-only") == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--format",
        "json",
        "--pure",
        "--agent",
        "plan",
    ]


@pytest.mark.parametrize(
    "model", ["k2-horizon-0.9", "gpt-6-astra", "MyPrivateModel", "vendor/Model"]
)
def test_opencode_base_cmd_keeps_literal_model_and_variant(tmp_path: Path, model: str) -> None:
    """OpenCode receives the literal model and a separate variant."""
    assert agent_runtime._opencode_base_cmd(
        cwd=tmp_path,
        model=f"{model}:high",
    ) == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--format",
        "json",
        "--model",
        model,
        "--variant",
        "high",
    ]


def test_opencode_base_cmd_passes_an_arbitrary_effort_to_variant(tmp_path: Path) -> None:
    """OpenCode receives an arbitrary provider variant."""
    assert agent_runtime._opencode_base_cmd(
        cwd=tmp_path,
        model="private/provider:model:future-effort",
    )[-4:] == [
        "--model",
        "private/provider:model",
        "--variant",
        "future-effort",
    ]


def test_opencode_base_cmd_applies_variant_to_configured_default(tmp_path: Path) -> None:
    """OpenCode can apply a role variant without an explicit model."""
    command = agent_runtime._opencode_base_cmd(cwd=tmp_path, model=":high")

    assert "--model" not in command
    assert command[-2:] == ["--variant", "high"]


def test_opencode_base_cmd_omits_an_explicit_default_variant(tmp_path: Path) -> None:
    """The default suffix selects the OpenCode model default."""
    command = agent_runtime._opencode_base_cmd(
        cwd=tmp_path,
        model="private/provider:model:default",
    )

    assert command[command.index("--model") + 1] == "private/provider:model"
    assert "--variant" not in command


def test_parse_opencode_json_events_extracts_session_id_and_final_text() -> None:
    """Every event carries sessionID; the last text part is the final message."""
    text = "\n".join(
        [
            '{"type":"step_start","sessionID":"ses_fd61","part":{"type":"step-start"}}',
            '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"partial"}}',
            "not-json",
            '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"final answer"}}',
            '{"type":"step_finish","sessionID":"ses_fd61","part":{"reason":"stop"}}',
        ]
    )
    session_id, message = agent_runtime._parse_opencode_json_events(text)
    assert session_id == "ses_fd61"
    assert message == "final answer"


def test_parse_opencode_json_events_handles_empty_and_malformed_output() -> None:
    """No JSON events yields no session id and no assistant text."""
    assert agent_runtime._parse_opencode_json_events("") == (None, None)
    assert agent_runtime._parse_opencode_json_events("garbage\n\n[1,2]") == (None, None)


@pytest.mark.parametrize(
    ("trailing_text", "case"),
    [
        pytest.param("", "empty", id="empty"),
        pytest.param("   \n\t ", "whitespace-only", id="whitespace-only"),
    ],
)
def test_parse_opencode_json_events_keeps_the_last_text_that_carried_content(
    trailing_text: str, case: str
) -> None:
    """A later empty text event must not replace an earlier answer.

    The recorded incident assigned the selected text on every text event with
    no guard. A stream whose last text event carried no content therefore
    discarded the earlier answer, and the contract parser received an empty
    string.
    """
    answer = '{"disposition":"REQUIREMENTS","requirements":"keep the default"}'
    text = "\n".join(
        [
            '{"type":"step_start","sessionID":"ses_fd61","part":{}}',
            json.dumps(
                {
                    "type": "text",
                    "sessionID": "ses_fd61",
                    "part": {"type": "text", "text": f"```json\n{answer}\n```"},
                }
            ),
            '{"type":"step_finish","sessionID":"ses_fd61","part":{}}',
            json.dumps(
                {
                    "type": "text",
                    "sessionID": "ses_fd61",
                    "part": {"type": "text", "text": trailing_text},
                }
            ),
        ]
    )

    session_id, message = agent_runtime._parse_opencode_json_events(text)

    assert session_id == "ses_fd61"
    assert message == f"```json\n{answer}\n```", case


def test_parse_opencode_json_events_keeps_the_last_of_several_answers() -> None:
    """The last event that carried content wins, not the first one."""
    text = "\n".join(
        [
            json.dumps({"type": "text", "sessionID": "s", "part": {"text": "first"}}),
            json.dumps({"type": "text", "sessionID": "s", "part": {"text": "second"}}),
            json.dumps({"type": "text", "sessionID": "s", "part": {"text": ""}}),
        ]
    )

    _session_id, message = agent_runtime._parse_opencode_json_events(text)

    assert message == "second"


def test_parse_opencode_json_events_reports_absent_assistant_text() -> None:
    """A stream with no assistant text must be distinguishable from empty text.

    ``None`` means the stream carried no text with any content. An empty
    string means a text event carried content that was then discarded. The
    first is a transport fact. The second is a contract fact. The caller needs
    to tell them apart.
    """
    only_tools = "\n".join(
        [
            '{"type":"step_start","sessionID":"ses_fd61","part":{}}',
            '{"type":"tool_use","sessionID":"ses_fd61","part":{"tool":"read"}}',
            '{"type":"step_finish","sessionID":"ses_fd61","part":{}}',
        ]
    )
    empty_text = json.dumps({"type": "text", "sessionID": "ses_fd61", "part": {"text": ""}})
    null_text = json.dumps({"type": "text", "sessionID": "ses_fd61", "part": {"text": None}})

    assert agent_runtime._parse_opencode_json_events(only_tools) == ("ses_fd61", None)
    assert agent_runtime._parse_opencode_json_events(empty_text) == ("ses_fd61", None)
    assert agent_runtime._parse_opencode_json_events(null_text) == ("ses_fd61", None)


def test_run_opencode_session_returns_session_id_and_final_text(tmp_path: Path) -> None:
    """The runtime parses JSONL events into a session id plus final text."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"step_start","sessionID":"ses_fd61","part":{"type":"step-start"}}\n'
            '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"OK"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)

    assert result.session_id == "ses_fd61"
    assert result.stdout == "OK"
    assert result.assistant_text_missing is False


def test_run_opencode_session_keeps_the_answer_a_trailing_empty_event_would_discard(
    tmp_path: Path,
) -> None:
    """The recorded incident: a trailing empty text event must not win."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"step_start","sessionID":"ses_fd61","part":{"type":"step-start"}}\n'
            '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"the answer"}}\n'
            '{"type":"step_finish","sessionID":"ses_fd61","part":{"reason":"stop"}}\n'
            '{"type":"step_start","sessionID":"ses_fd61","part":{"type":"step-start"}}\n'
            '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":""}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)

    assert result.stdout == "the answer"
    assert result.assistant_text_missing is False


def test_run_opencode_session_returns_empty_when_events_carry_no_text(tmp_path: Path) -> None:
    """A well-formed event stream without assistant text must not leak JSONL."""
    captured: dict[str, Any] = {}

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        captured["cmd"] = cmd
        stdout = (
            '{"type":"step_start","sessionID":"ses_fd61","part":{"type":"step-start"}}\n'
            '{"type":"step_finish","sessionID":"ses_fd61","part":{"reason":"stop"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)

    assert result.session_id == "ses_fd61"
    assert result.stdout == ""
    assert result.assistant_text_missing is True


def test_run_opencode_session_reports_absent_text_as_a_transport_fact(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A stream with events but no text must be distinguishable in the log.

    The caller receives an empty string either way. Only the runtime knows that
    the stream carried events and no assistant text, so it must say so.
    """

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"step_start","sessionID":"ses_fd61","part":{"type":"step-start"}}\n'
            '{"type":"tool_use","sessionID":"ses_fd61","part":{"tool":"read"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with caplog.at_level("WARNING", logger="hephaestus.agents.runtime"):
        with patch("subprocess.Popen", side_effect=fake_popen):
            result = agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)

    assert result.stdout == ""
    assert result.assistant_text_missing is True
    assert "no assistant text" in caplog.text
    assert "ses_fd61" in caplog.text


def test_run_opencode_session_raises_on_structured_error_event(tmp_path: Path) -> None:
    """Observed v1.18.21 provider failures emit type:error JSON with rc=1."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"error","timestamp":1787434544443,"sessionID":"ses_fd61",'
            '"error":{"name":"UnknownError","data":{"message":"Unexpected server error."},'
            '"ref":"err_4889701c"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, returncode=1, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(agent_runtime.AgentExecutionError) as excinfo:
            agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)

    message = str(excinfo.value)
    assert "opencode_fatal_error_event: UnknownError" in message
    assert "Unexpected server error." in message
    assert "[err_4889701c]" in message


def test_run_opencode_session_raises_on_exit0_error_event(tmp_path: Path) -> None:
    """An exit-0 stream that reports an error must not masquerade as success."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"error","sessionID":"ses_fd61",'
            '"error":{"name":"ProviderAuthError","data":{"message":"bad key"}}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, returncode=0, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(agent_runtime.AgentExecutionError, match="ProviderAuthError"):
            agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)


def test_run_opencode_session_preserves_plain_text_stderr_failures(tmp_path: Path) -> None:
    """Resume failures surface as plain stderr text; keep CalledProcessError."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        return _FakeOpenCodePopen(
            cmd,
            proc_stdout="",
            proc_stderr="Error: Session not found",
            returncode=1,
            **kwargs,
        )

    with patch("subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(subprocess.CalledProcessError) as excinfo:
            agent_runtime.resume_opencode_session("ses_missing", "prompt", cwd=tmp_path, timeout=30)

    assert excinfo.value.stderr == "Error: Session not found"


def test_resume_opencode_session_passes_model_through(tmp_path: Path) -> None:
    """Verified v1.18.21 behavior: --model is honored on resumed sessions."""
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        captured_cmd.extend(cmd)
        stdout = '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"ok"}}\n'
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        agent_runtime.resume_opencode_session(
            "ses_fd61",
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="opencode/hy3-free",
        )

    assert "--model" in captured_cmd
    assert captured_cmd[captured_cmd.index("--model") + 1] == "opencode/hy3-free"
    assert "--session" in captured_cmd


def test_run_opencode_session_strips_null_byte_from_stdin(tmp_path: Path) -> None:
    """#1661: a NUL in the prompt must not crash the OpenCode stdin path."""
    captured_input: list[str | None] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        return _FakeOpenCodePopen(
            cmd,
            proc_stdout="",
            captured_input=captured_input,
            **kwargs,
        )

    with patch("subprocess.Popen", side_effect=fake_popen):
        agent_runtime.run_opencode_session("plan this\x00issue", cwd=tmp_path, timeout=30)

    assert captured_input == ["plan thisissue"]


def test_run_opencode_session_tracks_a_dedicated_process_group(tmp_path: Path) -> None:
    """An automation caller can reap the OpenCode process group on shutdown."""
    popen_kwargs: dict[str, Any] = {}
    tracker_events: list[tuple[str, int]] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        popen_kwargs.update(kwargs)
        proc = _FakeOpenCodePopen(cmd, proc_stdout="", **kwargs)
        proc.pid = 2468
        return proc

    @contextmanager
    def track_process_group(pid: int) -> Any:
        tracker_events.append(("enter", pid))
        try:
            yield
        finally:
            tracker_events.append(("exit", pid))

    with patch("subprocess.Popen", side_effect=fake_popen):
        agent_runtime.run_opencode_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            process_tracker=track_process_group,
        )

    assert popen_kwargs["start_new_session"] is True
    assert tracker_events == [("enter", 2468), ("exit", 2468)]


def test_resume_opencode_session_reaps_a_process_that_starts_during_cancellation(
    tmp_path: Path,
) -> None:
    """A cancellation after process start stops and reaps the OpenCode child."""
    process: _FakeOpenCodePopen | None = None

    def remaining_timeout() -> int:
        if process is not None:
            raise InterruptedError("compact operation cancelled")
        return 30

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        nonlocal process
        process = _FakeOpenCodePopen(cmd, proc_stdout="", **kwargs)
        process.pid = 2468
        return process

    with (
        patch("subprocess.Popen", side_effect=fake_popen),
        patch(
            "hephaestus.agents.runtime._terminate_process_group", return_value=("", "")
        ) as terminate,
        pytest.raises(InterruptedError, match="compact operation cancelled"),
    ):
        agent_runtime.resume_agent_session(
            "opencode",
            "opencode-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            remaining_timeout=remaining_timeout,
        )

    assert process is not None
    terminate.assert_called_once_with(process)


@pytest.mark.parametrize(
    ("boundary_error", "error_type", "error_match"),
    [
        (
            InterruptedError("compact operation cancelled"),
            InterruptedError,
            "compact operation",
        ),
        (
            subprocess.TimeoutExpired("compact operation deadline", 0),
            subprocess.TimeoutExpired,
            "compact operation",
        ),
    ],
    ids=("cancellation", "deadline"),
)
def test_resume_opencode_session_stops_before_process_creation(
    tmp_path: Path,
    boundary_error: BaseException,
    error_type: type[BaseException],
    error_match: str,
) -> None:
    """An exhausted operation bound prevents the OpenCode process."""

    def remaining_timeout() -> int:
        raise boundary_error

    with (
        patch("subprocess.Popen") as popen,
        pytest.raises(error_type, match=error_match),
    ):
        agent_runtime.resume_agent_session(
            "opencode",
            "opencode-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            remaining_timeout=remaining_timeout,
        )

    popen.assert_not_called()


def test_run_opencode_session_raises_on_nonzero_exit(tmp_path: Path) -> None:
    """A failed OpenCode run surfaces as CalledProcessError with both streams."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        return _FakeOpenCodePopen(
            cmd,
            proc_stdout="partial stdout",
            proc_stderr="boom",
            returncode=1,
            **kwargs,
        )

    with patch("subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(subprocess.CalledProcessError) as excinfo:
            agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30)

    assert excinfo.value.returncode == 1
    assert excinfo.value.output == "partial stdout"
    assert excinfo.value.stderr == "boom"


def test_resume_opencode_session_uses_the_session_flag(tmp_path: Path) -> None:
    """Resumption passes the opaque id via --session and still parses events."""
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        captured_cmd.extend(cmd)
        stdout = '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"resumed"}}\n'
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.resume_opencode_session(
            "ses_fd61",
            "review again",
            cwd=tmp_path,
            timeout=30,
        )

    assert "--session" in captured_cmd
    assert captured_cmd[captured_cmd.index("--session") + 1] == "ses_fd61"
    assert result.stdout == "resumed"
    assert result.session_id == "ses_fd61"


def test_run_opencode_read_only_enforces_via_plan_agent(tmp_path: Path) -> None:
    """sandbox=read-only runs under the edit-denying plan built-in."""
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        captured_cmd.extend(cmd)
        stdout = '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"ok"}}\n'
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.run_opencode_session(
            "prompt", cwd=tmp_path, timeout=30, sandbox="read-only"
        )

    assert "--agent" in captured_cmd
    assert captured_cmd[captured_cmd.index("--agent") + 1] == "plan"
    assert result.stdout == "ok"


def test_agent_dispatch_routes_opencode_sessions(tmp_path: Path) -> None:
    """run_agent_session/resume dispatch OpenCode through its own runners."""
    stdout = '{"type":"text","sessionID":"ses_fd61","part":{"type":"text","text":"OK"}}\n'

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        session = agent_runtime.run_agent_session(
            "opencode",
            "prompt",
            cwd=tmp_path,
            timeout=30,
        )
        resumed = agent_runtime.resume_agent_session(
            "opencode",
            "ses_fd61",
            "prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert session.session_id == "ses_fd61"
    assert resumed.session_id == "ses_fd61"

    with patch("subprocess.Popen", side_effect=fake_popen):
        text = agent_runtime.run_agent_text(
            "opencode",
            "prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert isinstance(text, subprocess.CompletedProcess)
    assert text.args == ["opencode", "run", "--format", "json"]
    assert text.stdout == "OK"


@pytest.mark.parametrize(
    "runner",
    ["session", "resume", "agent_session", "agent_resume", "agent_text"],
)
def test_opencode_runners_reject_unenforceable_sandboxes(tmp_path: Path, runner: str) -> None:
    """danger-full-access has no OpenCode surface; unsupported modes fail closed."""
    sandbox = "danger-full-access"

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        raise AssertionError("no provider process may start for an unenforceable sandbox")

    with (
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(agent_runtime.AgentExecutionError, match="cannot enforce sandbox"),
    ):
        if runner == "session":
            agent_runtime.run_opencode_session("prompt", cwd=tmp_path, timeout=30, sandbox=sandbox)
        elif runner == "resume":
            agent_runtime.resume_opencode_session(
                "ses_fd61", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )
        elif runner == "agent_session":
            agent_runtime.run_agent_session(
                "opencode", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )
        elif runner == "agent_resume":
            agent_runtime.resume_agent_session(
                "opencode", "ses_fd61", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )
        else:
            agent_runtime.run_agent_text(
                "opencode", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )


def test_resolve_agent_accepts_explicit_authenticated_opencode() -> None:
    """An explicit --agent opencode resolves after `opencode providers list` exits 0."""
    with patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/opencode"):
        with patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["opencode", "providers", "list"], 0, stdout="", stderr=""
            ),
        ):
            assert agent_runtime.resolve_agent("opencode") == "opencode"


def test_opencode2_registry_contract() -> None:
    """OpenCode 2 registers as a direct runner on the shared opencode binary."""
    assert "opencode2" in agent_runtime.AGENT_CHOICES
    assert agent_runtime.is_opencode2("opencode2")
    assert not agent_runtime.is_opencode2("opencode")
    assert not agent_runtime.is_opencode("opencode2")
    assert agent_runtime.agent_cli_name("opencode2") == "opencode"
    assert agent_runtime.agent_display_name("opencode2") == "OpenCode 2"
    assert agent_runtime.AGENT_AUTH_STATUS_COMMANDS["opencode2"] == (("opencode", "--version"),)

    capabilities = agent_runtime.AGENT_CAPABILITIES["opencode2"]
    assert capabilities.direct_runner is True
    assert capabilities.supports_sessions is True
    assert capabilities.supports_approval is False
    assert capabilities.supports_sandbox is True
    assert agent_runtime.uses_direct_agent_runner("opencode2") is True


def test_opencode2_base_cmd_omits_dir_and_passes_model_through(tmp_path: Path) -> None:
    """V2 removed --dir; the subprocess working directory stays the anchor."""
    assert agent_runtime._opencode2_base_cmd() == [
        "opencode",
        "run",
        "--format",
        "json",
        "--agent",
        "build",
    ]
    assert agent_runtime._opencode2_base_cmd(model="anthropic/claude-sonnet-4-5") == [
        "opencode",
        "run",
        "--format",
        "json",
        "--model",
        "anthropic/claude-sonnet-4-5",
        "--agent",
        "build",
    ]
    assert agent_runtime._opencode2_base_cmd(session_id="ses_abc") == [
        "opencode",
        "run",
        "--format",
        "json",
        "--session",
        "ses_abc",
        "--agent",
        "build",
    ]

    command = agent_runtime._opencode2_base_cmd(sandbox="read-only")
    assert command[command.index("--agent") + 1] == "plan"
    assert "--pure" not in command


def test_opencode2_base_cmd_joins_a_nondefault_effort_with_hash() -> None:
    """V2 joins model and effort in provider/model#effort form."""
    assert agent_runtime._opencode2_base_cmd(model="vendor/Model:high") == [
        "opencode",
        "run",
        "--format",
        "json",
        "--model",
        "vendor/Model#high",
        "--agent",
        "build",
    ]


def test_opencode2_base_cmd_omits_an_explicit_default_effort() -> None:
    """The default suffix selects the OpenCode 2 effort default."""
    command = agent_runtime._opencode2_base_cmd(model="vendor/Model:default")

    assert command[command.index("--model") + 1] == "vendor/Model"


def test_opencode2_base_cmd_rejects_an_effort_without_a_model() -> None:
    """The V2 CLI has no separate effort flag; fail fast instead of dropping it."""
    with pytest.raises(agent_runtime.AgentExecutionError, match="without an explicit model"):
        agent_runtime._opencode2_base_cmd(model=":high")


def test_opencode2_failure_diagnostic_parses_the_v2_error_shape() -> None:
    """Observed v2.0.24 provider failures emit error.type plus error.message."""
    message = "Model unavailable: ledger/no-such-model"
    text = (
        '{"type":"error","timestamp":1791325683202,"sessionID":"ses_eecab",'
        f'"error":{{"type":"provider.no-route","message":"{message}"}}}}\n'
    )

    diagnostic = agent_runtime._opencode2_failure_diagnostic(text, None)

    assert diagnostic is not None
    assert "opencode2_fatal_error_event: provider.no-route" in diagnostic
    assert "Model unavailable: ledger/no-such-model" in diagnostic


def test_opencode2_failure_diagnostic_ignores_other_output() -> None:
    """V1 errors, malformed lines, and prose carry no V2 diagnostic."""
    v1_shape = (
        '{"type":"error","error":{"name":"UnknownError",'
        '"data":{"message":"Unexpected server error."},"ref":"err_1"}}\n'
    )

    assert agent_runtime._opencode2_failure_diagnostic(v1_shape) is None
    assert agent_runtime._opencode2_failure_diagnostic("garbage\n") is None
    assert agent_runtime._opencode2_failure_diagnostic(None, "") is None


def test_run_opencode2_session_returns_session_id_and_final_text(tmp_path: Path) -> None:
    """The V2 backend parses JSONL events into a session id plus final text."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"step_start","sessionID":"ses_v2","part":{"type":"step-start"}}\n'
            '{"type":"text","sessionID":"ses_v2","part":{"type":"text","text":"OK"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        result = agent_runtime.run_opencode2_session("prompt", cwd=tmp_path, timeout=30)

    assert result.session_id == "ses_v2"
    assert result.stdout == "OK"


def test_run_opencode2_session_raises_on_a_v2_error_event(tmp_path: Path) -> None:
    """Observed v2.0.24 no-route failures emit type:error JSON with rc=1."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"error","sessionID":"ses_v2",'
            '"error":{"type":"provider.no-route","message":"Model unavailable: m"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, returncode=1, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(agent_runtime.AgentExecutionError) as excinfo:
            agent_runtime.run_opencode2_session("prompt", cwd=tmp_path, timeout=30)

    message = str(excinfo.value)
    assert "opencode2_fatal_error_event: provider.no-route" in message
    assert "Model unavailable: m" in message


def test_run_opencode2_session_raises_on_an_exit0_v2_error_event(tmp_path: Path) -> None:
    """An exit-0 stream that reports an error must not masquerade as success."""

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        stdout = (
            '{"type":"error","sessionID":"ses_v2",'
            '"error":{"type":"session.busy","message":"session in use"}}\n'
        )
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, returncode=0, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        with pytest.raises(agent_runtime.AgentExecutionError, match=r"session\.busy"):
            agent_runtime.run_opencode2_session("prompt", cwd=tmp_path, timeout=30)


def test_resume_opencode2_session_uses_the_session_flag(tmp_path: Path) -> None:
    """V2 resume passes --session and the requested model."""
    captured_cmd: list[str] = []

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        captured_cmd.extend(cmd)
        stdout = '{"type":"text","sessionID":"ses_v2","part":{"type":"text","text":"ok"}}\n'
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        agent_runtime.resume_opencode2_session(
            "ses_v2",
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="ledger/kimi-k3",
        )

    assert captured_cmd[captured_cmd.index("--session") + 1] == "ses_v2"
    assert captured_cmd[captured_cmd.index("--model") + 1] == "ledger/kimi-k3"
    assert "--dir" not in captured_cmd


def test_agent_dispatch_routes_opencode2_sessions(tmp_path: Path) -> None:
    """run_agent_session/resume dispatch OpenCode 2 through its own runners."""
    stdout = '{"type":"text","sessionID":"ses_v2","part":{"type":"text","text":"OK"}}\n'

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        return _FakeOpenCodePopen(cmd, proc_stdout=stdout, **kwargs)

    with patch("subprocess.Popen", side_effect=fake_popen):
        session = agent_runtime.run_agent_session(
            "opencode2",
            "prompt",
            cwd=tmp_path,
            timeout=30,
        )
        resumed = agent_runtime.resume_agent_session(
            "opencode2",
            "ses_v2",
            "prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert session.session_id == "ses_v2"
    assert resumed.session_id == "ses_v2"

    with patch("subprocess.Popen", side_effect=fake_popen):
        text = agent_runtime.run_agent_text(
            "opencode2",
            "prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert isinstance(text, subprocess.CompletedProcess)
    assert text.args == ["opencode", "run", "--format", "json"]
    assert text.stdout == "OK"


@pytest.mark.parametrize(
    "runner",
    ["session", "resume", "agent_session", "agent_resume", "agent_text"],
)
def test_opencode2_runners_reject_unenforceable_sandboxes(tmp_path: Path, runner: str) -> None:
    """danger-full-access has no OpenCode 2 surface; unsupported modes fail closed."""
    sandbox = "danger-full-access"

    def fake_popen(cmd: list[str], **kwargs: Any) -> _FakeOpenCodePopen:
        raise AssertionError("no provider process may start for an unenforceable sandbox")

    with (
        patch("subprocess.Popen", side_effect=fake_popen),
        pytest.raises(agent_runtime.AgentExecutionError, match="cannot enforce sandbox"),
    ):
        if runner == "session":
            agent_runtime.run_opencode2_session("prompt", cwd=tmp_path, timeout=30, sandbox=sandbox)
        elif runner == "resume":
            agent_runtime.resume_opencode2_session(
                "ses_v2", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )
        elif runner == "agent_session":
            agent_runtime.run_agent_session(
                "opencode2", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )
        elif runner == "agent_resume":
            agent_runtime.resume_agent_session(
                "opencode2", "ses_v2", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )
        else:
            agent_runtime.run_agent_text(
                "opencode2", "prompt", cwd=tmp_path, timeout=30, sandbox=sandbox
            )


def test_resolve_agent_accepts_explicit_authenticated_opencode2() -> None:
    """An explicit --agent opencode2 resolves after `opencode --version` exits 0."""
    with patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/opencode"):
        with patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["opencode", "--version"], 0, stdout="", stderr=""
            ),
        ):
            assert agent_runtime.resolve_agent("opencode2") == "opencode2"


def test_private_pi_helpers_reject_unadmitted_execution(tmp_path: Path) -> None:
    """Reflective private-helper access cannot bypass the Pi admission boundary."""
    with (
        patch("subprocess.run") as run,
        patch(
            "hephaestus.agents.runtime._require_pi_automation_admission",
            side_effect=RuntimeError("Pi automation preflight is unavailable"),
        ),
    ):
        with pytest.raises(RuntimeError, match="Pi automation preflight is unavailable"):
            agent_runtime._invoke_pi_session(
                "prompt",
                cwd=tmp_path,
                timeout=30,
                model="",
                sandbox="no-tools",
            )
        with pytest.raises(RuntimeError, match="Pi automation preflight is unavailable"):
            agent_runtime._run_pi_command(
                ["pi", "--mode", "json"],
                prompt="prompt",
                cwd=tmp_path,
                timeout=30,
                sandbox="no-tools",
            )

    run.assert_not_called()


def test_run_pi_smoke_session_is_noninteractive_and_tool_free(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """The only unadmitted Pi seam is fixed, ephemeral, and tool-free."""
    captured_cmd: list[str] = []
    stdout = "\n".join(
        [
            '{"type":"session","id":"pi-session-789"}',
            '{"type":"message_end","message":{"role":"assistant","content":"OK"}}',
        ]
    )

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        captured_cmd.extend(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=stdout,
            stderr="",
        )

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "smoke prompt",
            cwd=tmp_path,
            timeout=30,
            model="local-alias",
        )

    assert captured_cmd[:-1] == PI_SMOKE_COMMAND_PREFIX
    assert result.session_id is None
    assert result.stdout == "OK"


def test_run_pi_smoke_session_accepts_sessionless_terminal_response(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """The ``--no-session`` smoke seam must not require a session header."""
    captured_cmd: list[str] = []
    stdout = '{"type":"message_end","message":{"role":"assistant","content":"OK"}}'

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        captured_cmd.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "smoke prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert captured_cmd[:-1] == PI_SMOKE_COMMAND_PREFIX
    assert result.session_id is None
    assert result.stdout == "OK"


def test_run_pi_smoke_session_redacts_generated_session_from_diagnostics(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """A generated session id must not escape through a smoke result payload."""
    session_id = "pi-session-789"
    stdout = "\n".join(
        [
            f'{{"type":"session","id":"{session_id}"}}',
            (
                '{"type":"message_end","message":{"role":"assistant","content":'
                f'"completed {session_id}"}}}}'
            ),
        ]
    )

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=session_id)

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "smoke prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert result.session_id is None
    assert session_id not in result.stdout
    assert session_id not in result.stderr
    assert agent_runtime.PI_PRIVATE_REDACTION in result.stdout
    assert agent_runtime.PI_PRIVATE_REDACTION in result.stderr


def test_run_pi_smoke_session_redacts_every_observed_session_from_diagnostics(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """A multi-event response must not retain an earlier generated session id."""
    first_session_id = "pi-session-first"
    final_session_id = "pi-session-final"
    stdout = "\n".join(
        [
            f'{{"type":"session","id":"{first_session_id}"}}',
            f'{{"type":"session","id":"{final_session_id}"}}',
            (
                '{"type":"message_end","message":{"role":"assistant","content":'
                f'"completed {first_session_id} and {final_session_id}"}}}}'
            ),
        ]
    )

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=stdout,
            stderr=f"diagnostics {first_session_id} and {final_session_id}",
        )

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "smoke prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert result.session_id is None
    assert first_session_id not in result.stdout
    assert first_session_id not in result.stderr
    assert final_session_id not in result.stdout
    assert final_session_id not in result.stderr
    assert result.stdout.count(agent_runtime.PI_PRIVATE_REDACTION) == 2
    assert result.stderr.count(agent_runtime.PI_PRIVATE_REDACTION) == 2


def test_run_pi_smoke_session_uses_json_mode_without_retaining_session(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """The constrained smoke seam must discard an ephemeral Pi session id."""
    captured: dict[str, Any] = {}
    stdout = "\n".join(
        [
            '{"type":"session","id":"pi-session-789"}',
            '{"type":"message_end","message":{"role":"assistant","content":"pi output"}}',
        ]
    )

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["kwargs"] = kwargs
        prompt_arg = next(arg for arg in cmd if arg.startswith("@"))
        prompt_path = Path(prompt_arg[1:])
        captured["prompt_text"] = prompt_path.read_text(encoding="utf-8")
        captured["prompt_mode"] = prompt_path.stat().st_mode & 0o777
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "private prompt content",
            cwd=tmp_path,
            timeout=30,
            model="private-alias",
        )

    assert result.session_id is None
    assert result.stdout == "pi output"
    assert captured["cmd"][:-1] == PI_SMOKE_COMMAND_PREFIX
    assert captured["cmd"][-1].startswith("@")
    assert "--model" not in captured["cmd"]
    assert "private-alias" not in captured["cmd"]
    assert "private prompt content" not in captured["cmd"]
    assert captured["prompt_text"] == "private prompt content"
    assert captured["prompt_mode"] == 0o600
    assert captured["kwargs"]["cwd"] == tmp_path
    assert captured["kwargs"]["timeout"] == 30
    assert captured["kwargs"]["check"] is True
    assert "private-alias" not in captured["kwargs"]["env"].values()
    assert captured["kwargs"]["env"]["PI_TELEMETRY"] == "0"
    assert captured["kwargs"]["env"]["PI_SKIP_VERSION_CHECK"] == "1"


def test_run_pi_smoke_session_detaches_parent_stdin(tmp_path: Path) -> None:
    """The fixed smoke prompt must not absorb data piped to its parent process."""
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"type":"message_end","message":{"role":"assistant","content":"OK"}}',
            stderr="",
        )

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "smoke prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert result.stdout == "OK"
    assert captured["kwargs"].get("stdin") is subprocess.DEVNULL


def test_run_pi_smoke_session_removes_prompt_after_write_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A prompt encoding failure must not strand its private temporary file."""
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))

    with pytest.raises(UnicodeEncodeError):
        agent_runtime.run_pi_smoke_session("\ud800", cwd=tmp_path, timeout=30)

    assert list(tmp_path.rglob("pi-prompt-*.md")) == []


def test_run_pi_smoke_session_preserves_replaced_prompt_and_reports_cleanup(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """A replaced prompt path is preserved and reported after the run."""
    replaced: dict[str, Path] = {}

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        prompt_path = Path(next(arg[1:] for arg in cmd if arg.startswith("@")))
        prompt_path.unlink()
        prompt_path.write_text("foreign", encoding="utf-8")
        replaced["path"] = prompt_path
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"type":"message_end","message":{"role":"assistant","content":"OK"}}',
            stderr="",
        )

    with patch("subprocess.run", side_effect=fake_run):
        with pytest.raises(OwnedFileCleanupError) as exc_info:
            agent_runtime.run_pi_smoke_session("smoke prompt", cwd=tmp_path, timeout=30)

    path = replaced["path"]
    assert path.read_text(encoding="utf-8") == "foreign"
    assert any(item.path == path for item in exc_info.value.retained)


def test_run_pi_smoke_session_rejects_an_unsafe_temp_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Ambient temporary roots writable by peers cannot host Pi prompt files."""
    unsafe_root = tmp_path / "unsafe-temp"
    unsafe_root.mkdir()
    unsafe_root.chmod(0o777)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(unsafe_root))

    with patch("subprocess.run") as run:
        run.return_value = subprocess.CompletedProcess(
            ["pi"],
            0,
            stdout='{"type":"message_end","message":{"role":"assistant","content":"OK"}}',
            stderr="",
        )
        with pytest.raises(OSError, match="writable by another user"):
            agent_runtime.run_pi_smoke_session("smoke prompt", cwd=tmp_path, timeout=30)

    run.assert_not_called()


def test_run_pi_smoke_session_uses_an_isolated_private_temp_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pi and its prompt file share a fresh owner-only temporary directory."""
    ambient_temp = tmp_path / "ambient-temp"
    ambient_temp.mkdir()
    ambient_temp.chmod(0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(ambient_temp))
    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", lambda *_args, **_kwargs: None)
    monkeypatch.setenv("TMPDIR", str(ambient_temp))
    monkeypatch.setenv("TMP", str(ambient_temp))
    monkeypatch.setenv("TEMP", str(ambient_temp))
    captured: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        prompt_path = Path(next(arg[1:] for arg in cmd if arg.startswith("@")))
        captured["prompt_path"] = prompt_path
        captured["env"] = kwargs["env"]
        captured["temp_mode"] = stat.S_IMODE(prompt_path.parent.stat().st_mode)
        (prompt_path.parent / "pi-created-temp").write_text("temporary", encoding="utf-8")
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout='{"type":"message_end","message":{"role":"assistant","content":"OK"}}',
            stderr="",
        )

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session("smoke prompt", cwd=tmp_path, timeout=30)

    private_temp = Path(captured["env"]["TMPDIR"])
    assert result.stdout == "OK"
    assert private_temp != ambient_temp
    assert private_temp.parent.parent == ambient_temp
    assert captured["env"]["TMP"] == str(private_temp)
    assert captured["env"]["TEMP"] == str(private_temp)
    assert captured["prompt_path"].parent == private_temp
    assert captured["temp_mode"] == 0o700
    assert not private_temp.exists()


def test_pi_child_environment_excludes_ambient_credentials_and_forces_privacy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pi receives only the explicit runtime environment, never ambient credentials."""
    monkeypatch.setenv("GH_TOKEN", "github-secret")
    monkeypatch.setenv("GITHUB_TOKEN", "github-actions-secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "aws-secret")
    monkeypatch.setenv("PI_TELEMETRY", "1")
    monkeypatch.setenv("PI_SKIP_VERSION_CHECK", "0")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", "/operator/pi-agent")
    monkeypatch.setenv("NPM_CONFIG_PACKAGE_LOCK", "true")
    monkeypatch.setenv("TMPDIR", "/untrusted-temp")
    monkeypatch.setenv("TMP", "/untrusted-temp")
    monkeypatch.setenv("TEMP", "/untrusted-temp")

    env = agent_runtime._pi_env(model="private-model-alias")

    assert env["PI_TELEMETRY"] == "0"
    assert env["PI_SKIP_VERSION_CHECK"] == "1"
    assert "PI_CODING_AGENT_DIR" not in env
    assert "NPM_CONFIG_PACKAGE_LOCK" not in env
    for name in (
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "AWS_SECRET_ACCESS_KEY",
        "TMPDIR",
        "TMP",
        "TEMP",
    ):
        assert name not in env


@pytest.mark.parametrize(
    ("stdout", "error"),
    [
        ("not Pi JSON output", "JSON event"),
        ("{}", "JSON event"),
        ('{"type":"session","id":"pi-session-789"}', "terminal assistant JSON event"),
        ('{"type":"error","message":"provider failed"}', "terminal assistant JSON event"),
        ('{"type":"message_end","message":null}', "terminal assistant JSON event"),
        ('{"type":"message_end","message":{"content":"OK"}}', "terminal assistant JSON event"),
    ],
)
def test_run_pi_smoke_session_rejects_incomplete_event_stdout(
    tmp_path: Path,
    stdout: str,
    error: str,
) -> None:
    """The smoke seam must receive a terminal assistant response, not arbitrary JSON."""

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    with (
        patch("subprocess.run", side_effect=fake_run),
        pytest.raises(RuntimeError, match=error),
    ):
        agent_runtime.run_pi_smoke_session(
            "smoke prompt",
            cwd=tmp_path,
            timeout=30,
        )


def _assert_pi_exception_chain_is_redacted(exc: BaseException) -> None:
    """Structured exception chains must not retain unredacted Pi diagnostics."""
    assert exc.__cause__ is None
    for chained in (exc, exc.__cause__, exc.__context__):
        if chained is None:
            continue
        diagnostics = " ".join(
            [
                str(chained),
                repr(chained.args),
                *(
                    str(getattr(chained, attribute, ""))
                    for attribute in ("cmd", "output", "stdout", "stderr")
                ),
            ]
        )
        for private_value in (
            "private-provider-alias",
            "private-test-alias",
            "PRIVATE_ENDPOINT_TOKEN",
            "private-session-id",
        ):
            assert private_value not in diagnostics


def test_run_pi_smoke_session_redacts_private_values_from_failures(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """Pi subprocess failure diagnostics should not leak local aliases or tokens."""
    (tmp_path / ".heph-private-denylist").write_text(
        "PRIVATE_ENDPOINT_TOKEN\nprivate-session-id\n",
        encoding="utf-8",
    )

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(
            7,
            [*cmd, "private-session-id"],
            output="private-provider-alias private-test-alias PRIVATE_ENDPOINT_TOKEN",
            stderr="private-provider-alias private-test-alias PRIVATE_ENDPOINT_TOKEN",
        )

    with (
        patch("subprocess.run", side_effect=fake_run),
        pytest.raises(subprocess.CalledProcessError) as exc_info,
    ):
        agent_runtime.run_pi_smoke_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="private-test-alias",
            provider="private-provider-alias",
        )

    exc = exc_info.value
    assert "private-provider-alias" not in str(exc.cmd)
    assert "private-test-alias" not in str(exc.cmd)
    assert "private-provider-alias" not in (exc.stdout or "")
    assert "private-test-alias" not in (exc.stdout or "")
    assert "private-provider-alias" not in (exc.stderr or "")
    assert "private-test-alias" not in (exc.stderr or "")
    assert "PRIVATE_ENDPOINT_TOKEN" not in (exc.stdout or "")
    assert "PRIVATE_ENDPOINT_TOKEN" not in (exc.stderr or "")
    assert "private-session-id" not in str(exc.cmd)
    assert agent_runtime.PI_PRIVATE_REDACTION in (exc.stderr or "")
    _assert_pi_exception_chain_is_redacted(exc)


def test_run_pi_smoke_session_redacts_private_values_from_timeouts(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """Pi timeout diagnostics should redact cmd, partial stdout, and stderr."""
    (tmp_path / ".heph-private-denylist").write_text(
        "PRIVATE_ENDPOINT_TOKEN\nprivate-session-id\n",
        encoding="utf-8",
    )

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            [*cmd, "private-session-id"],
            7,
            output="private-provider-alias private-test-alias PRIVATE_ENDPOINT_TOKEN",
            stderr="PRIVATE_ENDPOINT_TOKEN private-test-alias private-provider-alias",
        )

    with (
        patch("subprocess.run", side_effect=fake_run),
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        agent_runtime.run_pi_smoke_session(
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="private-test-alias",
            provider="private-provider-alias",
        )

    exc = exc_info.value
    assert "private-provider-alias" not in str(exc)
    assert "private-test-alias" not in str(exc)
    assert "private-provider-alias" not in str(exc.cmd)
    assert "private-test-alias" not in str(exc.cmd)
    assert "private-provider-alias" not in (exc.output or "")
    assert "private-test-alias" not in (exc.output or "")
    assert "PRIVATE_ENDPOINT_TOKEN" not in (exc.output or "")
    assert "private-provider-alias" not in (exc.stdout or "")
    assert "private-test-alias" not in (exc.stdout or "")
    assert "PRIVATE_ENDPOINT_TOKEN" not in (exc.stdout or "")
    assert "private-provider-alias" not in (exc.stderr or "")
    assert "private-test-alias" not in (exc.stderr or "")
    assert "PRIVATE_ENDPOINT_TOKEN" not in (exc.stderr or "")
    assert "private-session-id" not in str(exc.cmd)
    assert agent_runtime.PI_PRIVATE_REDACTION in (exc.output or "")
    assert agent_runtime.PI_PRIVATE_REDACTION in (exc.stderr or "")
    _assert_pi_exception_chain_is_redacted(exc)


def test_run_pi_smoke_session_redacts_generated_session_from_nonzero_failure(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """A failed smoke command must not disclose a just-created Pi session id."""
    session_id = "generated-pi-session-id"
    partial_stdout = f'{{"type":"session","id":"{session_id}"}}\n{{"type":"error"}}'

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(
            7,
            cmd,
            output=partial_stdout,
            stderr=f"provider failed after {session_id}",
        )

    with (
        patch("subprocess.run", side_effect=fake_run),
        pytest.raises(subprocess.CalledProcessError) as exc_info,
    ):
        agent_runtime.run_pi_smoke_session("prompt", cwd=tmp_path, timeout=30)

    diagnostics = " ".join(
        str(value)
        for value in (
            exc_info.value,
            exc_info.value.args,
            exc_info.value.cmd,
            exc_info.value.output,
            exc_info.value.stderr,
        )
    )
    assert session_id not in diagnostics
    assert agent_runtime.PI_PRIVATE_REDACTION in diagnostics


def test_run_pi_smoke_session_redacts_generated_session_from_timeout(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """A timed-out smoke command must not disclose a just-created Pi session id."""
    session_id = "generated-pi-session-id"
    partial_stdout = f'{{"type":"session","id":"{session_id}"}}\n{{"type":"error"}}'

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(
            cmd,
            7,
            output=partial_stdout,
            stderr=f"provider timed out after {session_id}",
        )

    with (
        patch("subprocess.run", side_effect=fake_run),
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        agent_runtime.run_pi_smoke_session("prompt", cwd=tmp_path, timeout=30)

    diagnostics = " ".join(
        str(value)
        for value in (
            exc_info.value,
            exc_info.value.args,
            exc_info.value.cmd,
            exc_info.value.output,
            exc_info.value.stderr,
        )
    )
    assert session_id not in diagnostics
    assert agent_runtime.PI_PRIVATE_REDACTION in diagnostics


def test_pi_private_redaction_tokens_merge_project_and_local_denylists(
    tmp_path: Path,
) -> None:
    """The committed policy and local policy must both protect Pi diagnostics."""
    (tmp_path / ".heph-project-denylist").write_text(
        "PROJECT_DENYLIST_TOKEN\nSHARED_DENYLIST_TOKEN\n",
        encoding="utf-8",
    )
    (tmp_path / ".heph-private-denylist").write_text(
        "LOCAL_DENYLIST_TOKEN\nSHARED_DENYLIST_TOKEN\n",
        encoding="utf-8",
    )

    tokens = agent_runtime.pi_private_redaction_tokens(tmp_path)

    assert "PROJECT_DENYLIST_TOKEN" in tokens
    assert "LOCAL_DENYLIST_TOKEN" in tokens
    assert tokens.count("SHARED_DENYLIST_TOKEN") == 1


def test_pi_automation_command_uses_only_its_explicit_model(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pi automation must not recover provider or model selection from ambient state."""
    monkeypatch.delenv("HEPH_PI_MODEL", raising=False)
    monkeypatch.delenv("HEPH_PI_PROVIDER", raising=False)

    command = agent_runtime._pi_automation_cmd(
        tmp_path / "pi",
        model="operator-local-alias",
        lifecycle=SessionLifecycle.ONE_SHOT,
    )

    assert command == [
        str(tmp_path / "pi"),
        "--mode",
        "json",
        "--no-session",
        "--print",
        "--offline",
        "--no-approve",
        "--no-context-files",
        "--no-prompt-templates",
        "--no-themes",
        "--model",
        "operator-local-alias",
    ]


@pytest.mark.parametrize(
    "model", ["k2-horizon-0.9", "gpt-6-astra", "MyPrivateModel", "vendor/Model"]
)
def test_pi_automation_command_keeps_literal_model_and_thinking(tmp_path: Path, model: str) -> None:
    """Pi receives the literal model and a separate thinking level."""
    command = agent_runtime._pi_automation_cmd(
        tmp_path / "pi",
        model=f"{model}:high",
        lifecycle=SessionLifecycle.ONE_SHOT,
    )

    assert command[-4:] == [
        "--model",
        model,
        "--thinking",
        "high",
    ]


def test_pi_automation_command_passes_an_arbitrary_thinking_level(tmp_path: Path) -> None:
    """Pi receives an arbitrary provider thinking level."""
    command = agent_runtime._pi_automation_cmd(
        tmp_path / "pi",
        model="private/provider:model:future-effort",
        lifecycle=SessionLifecycle.ONE_SHOT,
    )

    assert command[-4:] == [
        "--model",
        "private/provider:model",
        "--thinking",
        "future-effort",
    ]


def test_run_agent_text_keeps_a_colon_bearing_pi_model_separate(
    tmp_path: Path,
) -> None:
    """The public Pi path does not parse the model again after effort resolution."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    executable = tmp_path / "pi"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)
    commands: list[list[str]] = []

    class CapturingAdapter:
        def invoke(self, **kwargs: Any) -> agent_runtime.AgentRunResult:
            commands.append(list(kwargs["command"]))
            return agent_runtime.AgentRunResult(stdout="done", stderr="")

    @contextmanager
    def profile(*_args: object, **_kwargs: object) -> Any:
        yield tmp_path, {}

    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.PR_REVIEW,
        SessionLifecycle.ONE_SHOT,
    )
    with (
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", CapturingAdapter()),
        patch(
            "hephaestus.agents.runtime._require_pi_automation_admission",
            return_value=PiPreflightResult.ready_result(executable=executable),
        ),
        patch("hephaestus.agents.runtime._pi_automation_profile", side_effect=profile),
        patch("hephaestus.agents.runtime._pi_policy_args", return_value=[]),
    ):
        result = agent_runtime.run_agent_text(
            "pi",
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="private/provider:model:future-effort",
            execution_request=request,
        )

    assert result.stdout == "done"
    assert commands[0][commands[0].index("--model") + 1] == "private/provider:model"
    assert commands[0][commands[0].index("--thinking") + 1] == "future-effort"


@pytest.mark.parametrize(
    ("boundary_error", "error_type", "error_match"),
    [
        (
            InterruptedError("compact operation cancelled"),
            InterruptedError,
            "compact operation cancelled",
        ),
        (
            subprocess.TimeoutExpired("compact operation deadline", 0),
            subprocess.TimeoutExpired,
            "compact operation deadline",
        ),
    ],
    ids=("cancellation", "deadline"),
)
def test_resume_pi_session_reaps_a_process_that_starts_at_operation_boundary(
    tmp_path: Path,
    boundary_error: BaseException,
    error_type: type[BaseException],
    error_match: str,
) -> None:
    """A stop boundary after process start stops and reaps the Pi child."""
    from hephaestus.agents.pi_plugins import PiPreflightResult
    from hephaestus.agents.pi_session import create_pi_binding

    executable = tmp_path / "pi"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)
    process_started = False
    received_boundary: agent_runtime.RemainingTimeout | None = None
    events: list[str] = []

    class FakeProcess:
        """Record adapter-owned termination and reaping for one child."""

        pid = 2468

        def __init__(self) -> None:
            self.stopped = False
            self.reaped = False

        def terminate_group(self) -> None:
            events.append("terminate")
            self.stopped = True

        def reap(self) -> None:
            assert self.stopped is True
            events.append("reap")
            self.reaped = True

    process = FakeProcess()

    class StartingAdapter:
        def invoke(
            self,
            *,
            policy: ExecutionPolicy,
            command: list[str],
            environment: dict[str, str],
            prompt: str,
            cwd: Path,
            timeout: int,
            model: str,
            session_id: str | None,
            process_tracker: agent_runtime.ProcessTracker | None,
            remaining_timeout: agent_runtime.RemainingTimeout | None,
        ) -> agent_runtime.AgentRunResult:
            nonlocal process_started, received_boundary
            del policy, command, environment, prompt, cwd, model, session_id
            assert remaining_timeout is not None
            received_boundary = remaining_timeout
            wait_timeout = min(timeout, remaining_timeout())
            events.append("spawn")
            process_started = True
            assert process_tracker is not None
            with process_tracker(process.pid):
                try:
                    wait_timeout = min(wait_timeout, remaining_timeout())
                except BaseException:
                    process.terminate_group()
                    process.reap()
                    raise
                del wait_timeout
            raise AssertionError("cancellation check did not stop Pi")

    @contextmanager
    def profile(*_args: object, **_kwargs: object) -> Any:
        yield tmp_path, {}

    def remaining_timeout() -> int:
        events.append("check_after" if process_started else "check_before")
        if process_started:
            raise boundary_error
        return 30

    @contextmanager
    def track_process_group(pid: int) -> Any:
        assert pid == 2468
        events.append("track_enter")
        try:
            yield
        finally:
            events.append("track_exit")

    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.COMPACT,
        SessionLifecycle.RESUME_REQUIRED,
    )
    binding = create_pi_binding(
        session_id="pi-session",
        cwd=tmp_path,
        role=request.role,
        model="private/provider-model:high",
    )
    result: agent_runtime.AgentRunResult | None = None
    with (
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", StartingAdapter()),
        patch(
            "hephaestus.agents.runtime._require_pi_automation_admission",
            return_value=PiPreflightResult.ready_result(executable=executable),
        ),
        patch("hephaestus.agents.runtime._pi_automation_profile", side_effect=profile),
        patch("hephaestus.agents.runtime._pi_policy_args", return_value=[]),
        pytest.raises(error_type, match=error_match),
    ):
        result = agent_runtime.resume_agent_session(
            "pi",
            "pi-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            model="private/provider-model:high",
            execution_request=request,
            resume_binding=binding,
            process_tracker=track_process_group,
            remaining_timeout=remaining_timeout,
        )

    assert result is None
    assert received_boundary is remaining_timeout
    assert process.stopped is True
    assert process.reaped is True
    assert events == [
        "check_before",
        "spawn",
        "track_enter",
        "check_after",
        "terminate",
        "reap",
        "track_exit",
    ]


@pytest.mark.parametrize(
    ("boundary_error", "error_type", "error_match"),
    [
        (
            InterruptedError("compact operation cancelled"),
            InterruptedError,
            "compact operation cancelled",
        ),
        (
            subprocess.TimeoutExpired("compact operation deadline", 0),
            subprocess.TimeoutExpired,
            "compact operation deadline",
        ),
    ],
    ids=("cancellation", "deadline"),
)
def test_resume_pi_session_stops_before_adapter_process_creation(
    tmp_path: Path,
    boundary_error: BaseException,
    error_type: type[BaseException],
    error_match: str,
) -> None:
    """A stop boundary before spawn keeps the Pi adapter from launching."""
    from hephaestus.agents.pi_plugins import PiPreflightResult
    from hephaestus.agents.pi_session import create_pi_binding

    executable = tmp_path / "pi"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)
    spawned = False
    tracked: list[int] = []
    received_boundary: agent_runtime.RemainingTimeout | None = None

    class PreSpawnAdapter:
        """Check the operation bound before spawning the provider."""

        def invoke(
            self,
            *,
            policy: ExecutionPolicy,
            command: list[str],
            environment: dict[str, str],
            prompt: str,
            cwd: Path,
            timeout: int,
            model: str,
            session_id: str | None,
            process_tracker: agent_runtime.ProcessTracker | None,
            remaining_timeout: agent_runtime.RemainingTimeout | None,
        ) -> agent_runtime.AgentRunResult:
            nonlocal spawned, received_boundary
            del policy, command, environment, prompt, cwd, timeout, model, session_id
            assert remaining_timeout is not None
            received_boundary = remaining_timeout
            remaining_timeout()  # the adapter checks its bound before spawn
            spawned = True
            raise AssertionError("a stop boundary must prevent adapter spawn")

    def remaining_timeout() -> int:
        raise boundary_error

    @contextmanager
    def track_process_group(pid: int) -> Any:
        tracked.append(pid)
        yield

    @contextmanager
    def profile(*_args: object, **_kwargs: object) -> Any:
        yield tmp_path, {}

    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.COMPACT,
        SessionLifecycle.RESUME_REQUIRED,
    )
    binding = create_pi_binding(
        session_id="pi-session",
        cwd=tmp_path,
        role=request.role,
        model="private/provider-model:high",
    )
    with (
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", PreSpawnAdapter()),
        patch(
            "hephaestus.agents.runtime._require_pi_automation_admission",
            return_value=PiPreflightResult.ready_result(executable=executable),
        ),
        patch("hephaestus.agents.runtime._pi_automation_profile", side_effect=profile),
        patch("hephaestus.agents.runtime._pi_policy_args", return_value=[]),
        pytest.raises(error_type, match=error_match),
    ):
        agent_runtime.resume_agent_session(
            "pi",
            "pi-session",
            "/compact",
            cwd=tmp_path,
            timeout=30,
            model="private/provider-model:high",
            execution_request=request,
            resume_binding=binding,
            process_tracker=track_process_group,
            remaining_timeout=remaining_timeout,
        )

    assert spawned is False
    assert tracked == []
    assert received_boundary is remaining_timeout


def test_run_agent_text_preserves_ordinary_effort_words_in_pi_output(
    tmp_path: Path,
) -> None:
    """Pi output keeps ordinary text that matches the selected effort."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    executable = tmp_path / "pi"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)

    class OutputAdapter:
        def invoke(self, **_kwargs: object) -> agent_runtime.AgentRunResult:
            return agent_runtime.AgentRunResult(
                stdout="Review result: GO with high confidence.",
                stderr="The high-effort request completed.",
            )

    @contextmanager
    def profile(*_args: object, **_kwargs: object) -> Any:
        yield tmp_path, {}

    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.PR_REVIEW,
        SessionLifecycle.ONE_SHOT,
    )
    with (
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", OutputAdapter()),
        patch(
            "hephaestus.agents.runtime._require_pi_automation_admission",
            return_value=PiPreflightResult.ready_result(executable=executable),
        ),
        patch("hephaestus.agents.runtime._pi_automation_profile", side_effect=profile),
        patch("hephaestus.agents.runtime._pi_policy_args", return_value=[]),
    ):
        result = agent_runtime.run_agent_text(
            "pi",
            "prompt",
            cwd=tmp_path,
            timeout=30,
            model="private/provider-model:high",
            execution_request=request,
        )

    assert result.stdout == "Review result: GO with high confidence."
    assert result.stderr == "The high-effort request completed."


def test_pi_command_keeps_a_native_configured_thinking_level_separate(tmp_path: Path) -> None:
    """A Pi-native thinking level does not become part of the model ID."""
    command = agent_runtime._pi_automation_cmd(
        tmp_path / "pi",
        model="IFM/K2-Horizon-0.9B",
        thinking="off",
        lifecycle=SessionLifecycle.ONE_SHOT,
    )

    assert command[-4:] == [
        "--model",
        "IFM/K2-Horizon-0.9B",
        "--thinking",
        "off",
    ]


def test_pi_default_model_resolves_from_operator_settings(tmp_path: Path) -> None:
    """An omitted Pi model becomes an explicit operator-global selection."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    settings_path = pi_dir / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "defaultProvider": "IFM",
                "defaultModel": "K2-Horizon-0.9B",
                "defaultThinkingLevel": "high",
            }
        ),
        encoding="utf-8",
    )
    settings_path.chmod(0o600)

    assert agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir) == (
        "IFM/K2-Horizon-0.9B:high"
    )


def test_pi_default_reasoning_replaces_an_inline_reasoning_value(tmp_path: Path) -> None:
    """The default selector removes an inline value and uses Pi settings."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    settings_path = pi_dir / "settings.json"
    settings_path.write_text(
        '{"defaultProvider":"IFM","defaultModel":"K2-Horizon-7B","defaultThinkingLevel":"medium"}',
        encoding="utf-8",
    )
    settings_path.chmod(0o600)

    assert (
        agent_runtime.resolve_pi_model_reference("IFM/K2-Horizon-0.9B:default", pi_dir=pi_dir)
        == "IFM/K2-Horizon-0.9B:medium"
    )


@pytest.mark.parametrize("model", ["IFM/K2-Horizon-7B", "MyPrivateModel", "astra"])
def test_pi_configured_thinking_applies_to_an_explicit_model(tmp_path: Path, model: str) -> None:
    """Pi fingerprints configured thinking when the model has no inline effort."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    settings_path = pi_dir / "settings.json"
    settings_path.write_text(
        '{"defaultProvider":"private","defaultModel":"operator-model",'
        '"defaultThinkingLevel":"high"}',
        encoding="utf-8",
    )
    settings_path.chmod(0o600)

    assert agent_runtime.resolve_pi_model_reference(model, pi_dir=pi_dir) == f"{model}:high"


def test_pi_default_model_rejects_a_settings_symlink(tmp_path: Path) -> None:
    """Pi does not resolve a default through a settings-file symlink."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    target = tmp_path / "settings.json"
    target.write_text(
        '{"defaultProvider":"IFM","defaultModel":"K2-Horizon-0.9B"}',
        encoding="utf-8",
    )
    (pi_dir / "settings.json").symlink_to(target)

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)


def test_pi_default_model_rejects_an_oversized_settings_file(tmp_path: Path) -> None:
    """Pi does not read a settings file above the configuration size limit."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text(
        " " * (agent_runtime.PI_CONFIG_MAX_BYTES + 1), encoding="utf-8"
    )

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)


def test_pi_default_model_rejects_a_non_regular_settings_file(tmp_path: Path) -> None:
    """Pi must reject a directory in place of the global settings file."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").mkdir()

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)


def test_pi_default_model_reads_settings_with_any_permission_bits(tmp_path: Path) -> None:
    """Settings ownership and mode are host policy and do not stop the reader."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    settings_path = pi_dir / "settings.json"
    settings_path.write_text(
        '{"defaultProvider":"IFM","defaultModel":"K2-Horizon-0.9B"}',
        encoding="utf-8",
    )
    settings_path.chmod(0o666)

    assert agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir) == "IFM/K2-Horizon-0.9B"


@pytest.mark.parametrize(
    "raw_settings",
    [
        b'{"defaultProvider":"private-provider-alias","defaultModel":"private-test-alias"',
        b"\xffprivate-provider-alias/private-test-alias",
    ],
)
def test_pi_malformed_settings_do_not_remain_in_exception_chain(
    tmp_path: Path,
    raw_settings: bytes,
) -> None:
    """Pi settings failures must not retain private configuration bytes."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_bytes(raw_settings)

    with pytest.raises(agent_runtime.AgentExecutionError) as exc_info:
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)

    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__context__ is None
    diagnostics = " ".join(
        [
            str(exc),
            repr(exc.args),
            str(getattr(exc, "doc", "")),
            str(getattr(exc, "object", "")),
        ]
    )
    assert "private-provider-alias" not in diagnostics
    assert "private-test-alias" not in diagnostics


@pytest.mark.parametrize(
    "raw_settings",
    [
        "{",
        "null",
        "[]",
        '{"defaultProvider":1,"defaultModel":"model"}',
        '{"defaultProvider":"provider","defaultModel":1}',
        '{"defaultProvider":"","defaultModel":"model"}',
        '{"defaultProvider":"provider","defaultModel":""}',
        '{"defaultProvider":" provider","defaultModel":"model"}',
        '{"defaultProvider":"provider","defaultModel":"model "}',
    ],
)
def test_pi_default_model_rejects_malformed_or_non_string_settings(
    tmp_path: Path,
    raw_settings: str,
) -> None:
    """Pi must reject malformed, non-string, blank, or padded default values."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text(raw_settings, encoding="utf-8")

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)


def test_pi_default_model_does_not_read_project_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pi must use only the operator-global settings file."""
    home_dir = tmp_path / "home"
    pi_dir = home_dir / ".pi" / "agent"
    pi_dir.mkdir(parents=True)
    settings_path = pi_dir / "settings.json"
    settings_path.write_text(
        '{"defaultProvider":"global","defaultModel":"model"}', encoding="utf-8"
    )
    settings_path.chmod(0o600)
    project_dir = tmp_path / "project"
    (project_dir / ".pi").mkdir(parents=True)
    (project_dir / ".pi" / "settings.json").write_text(
        '{"defaultProvider":"project","defaultModel":"poison"}', encoding="utf-8"
    )
    monkeypatch.setattr(Path, "home", lambda: home_dir)
    monkeypatch.chdir(project_dir)

    assert agent_runtime.resolve_pi_model_reference("") == "global/model"


def test_pi_adapter_failure_redacts_default_provider_and_model_components(
    tmp_path: Path,
) -> None:
    """An adapter failure must not expose either part of the Pi default."""
    from hephaestus.agents.execution_policy import (
        AgentOperation,
        AgentRole,
        ExecutionRequest,
        resolve_policy,
    )
    from hephaestus.agents.pi_plugins import PiPreflightResult

    executable = tmp_path / "pi"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)

    class FailingAdapter:
        def invoke(self, **_kwargs: object) -> agent_runtime.AgentRunResult:
            raise RuntimeError("private-provider-alias private-test-alias")

    @contextmanager
    def profile(*_args: object, **_kwargs: object) -> Any:
        yield tmp_path, {}

    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.PR_REVIEW,
        SessionLifecycle.ONE_SHOT,
    )
    with (
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", FailingAdapter()),
        patch("hephaestus.agents.runtime._pi_automation_profile", side_effect=profile),
        patch("hephaestus.agents.runtime._pi_policy_args", return_value=[]),
        pytest.raises(agent_runtime.AgentExecutionError) as exc_info,
    ):
        agent_runtime._run_pi_with_policy(
            prompt="review",
            cwd=tmp_path,
            timeout=30,
            model="private-provider-alias/private-test-alias",
            policy=resolve_policy(request),
            preflight=PiPreflightResult.ready_result(executable=executable),
            lifecycle=SessionLifecycle.ONE_SHOT,
        )

    _assert_pi_exception_chain_is_redacted(exc_info.value)


def test_pi_adapter_timeout_preserves_type_and_redacts_diagnostics(
    tmp_path: Path,
) -> None:
    """A Pi adapter timeout keeps its type and removes private diagnostics."""
    from hephaestus.agents.execution_policy import resolve_policy
    from hephaestus.agents.pi_plugins import PiPreflightResult

    executable = tmp_path / "pi"
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o700)

    class TimingOutAdapter:
        def invoke(self, **_kwargs: object) -> agent_runtime.AgentRunResult:
            raise subprocess.TimeoutExpired(
                ["pi", "--model", "private-provider-alias/private-test-alias"],
                7,
                output="private-provider-alias private-test-alias",
                stderr="private-test-alias private-provider-alias",
            )

    @contextmanager
    def profile(*_args: object, **_kwargs: object) -> Any:
        yield tmp_path, {}

    request = ExecutionRequest(
        AgentRole.PR_REVIEWER,
        AgentOperation.PR_REVIEW,
        SessionLifecycle.ONE_SHOT,
    )
    with (
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", TimingOutAdapter()),
        patch("hephaestus.agents.runtime._pi_automation_profile", side_effect=profile),
        patch("hephaestus.agents.runtime._pi_policy_args", return_value=[]),
        pytest.raises(subprocess.TimeoutExpired) as exc_info,
    ):
        agent_runtime._run_pi_with_policy(
            prompt="review",
            cwd=tmp_path,
            timeout=30,
            model="private-provider-alias/private-test-alias",
            policy=resolve_policy(request),
            preflight=PiPreflightResult.ready_result(executable=executable),
            lifecycle=SessionLifecycle.ONE_SHOT,
        )

    exc = exc_info.value
    assert isinstance(exc, subprocess.TimeoutExpired)
    assert exc.timeout == 7
    for diagnostic in (str(exc.cmd), str(exc.stdout), str(exc.stderr)):
        assert "private-provider-alias" not in diagnostic
        assert "private-test-alias" not in diagnostic
        assert agent_runtime.PI_PRIVATE_REDACTION in diagnostic


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"defaultProvider": "IFM"},
        {"defaultModel": "K2-Horizon-0.9B"},
    ],
)
def test_pi_default_model_rejects_incomplete_operator_settings(
    tmp_path: Path,
    settings: dict[str, str],
) -> None:
    """Pi fails before launch when its operator-global default is invalid."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text(json.dumps(settings), encoding="utf-8")

    with pytest.raises(agent_runtime.AgentExecutionError, match="Pi default model configuration"):
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)


def test_pi_default_model_rejects_an_unknown_configured_thinking_level(
    tmp_path: Path,
) -> None:
    """Pi settings reject a thinking level outside the supported set."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "settings.json").write_text(
        '{"defaultProvider":"private","defaultModel":"model",'
        '"defaultThinkingLevel":"future-effort"}',
        encoding="utf-8",
    )
    (pi_dir / "settings.json").chmod(0o600)

    with pytest.raises(agent_runtime.AgentExecutionError, match="defaultThinkingLevel"):
        agent_runtime.resolve_pi_model_reference("", pi_dir=pi_dir)


def test_pi_private_redaction_tokens_fail_closed_on_broken_policy_link(tmp_path: Path) -> None:
    """A configured-but-unreadable privacy policy cannot silently disable redaction."""
    (tmp_path / ".heph-project-denylist").symlink_to("missing-policy-file")

    with pytest.raises(OSError, match="not a regular file"):
        agent_runtime.pi_private_redaction_tokens(tmp_path, require_readable=True)


def test_prepare_pi_private_log_dir_creates_unique_owner_only_run_directories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Each smoke run must receive a distinct private directory below its safe root."""
    assert hasattr(agent_runtime, "prepare_pi_private_log_dir")
    verify_calls: list[tuple[Path, bool]] = []
    monkeypatch.setattr(
        agent_runtime,
        "_verify_pi_private_acl",
        lambda path, *, clear: verify_calls.append((path, clear)),
    )
    root = tmp_path / "logs"

    first = agent_runtime.prepare_pi_private_log_dir(root)
    second = agent_runtime.prepare_pi_private_log_dir(root)

    assert first.parent == root
    assert second.parent == root
    assert first != second
    assert first.name.startswith("pi-smoke-")
    assert second.name.startswith("pi-smoke-")
    assert stat.S_IMODE(first.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(second.stat().st_mode) & 0o077 == 0
    assert (first, True) in verify_calls
    assert (second, True) in verify_calls


def test_prepare_pi_private_log_dir_accepts_a_sticky_ancestor_after_atomic_creation(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A sticky ancestor cannot replace a newly owned private run directory."""
    assert hasattr(agent_runtime, "prepare_pi_private_log_dir")
    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", lambda *_args, **_kwargs: None)
    sticky_parent = tmp_path / "sticky"
    sticky_parent.mkdir()
    sticky_parent.chmod(0o1777)

    run_dir = agent_runtime.prepare_pi_private_log_dir(sticky_parent / "logs")

    assert run_dir.parent == sticky_parent / "logs"
    assert stat.S_IMODE(run_dir.stat().st_mode) & 0o077 == 0


def test_prepare_pi_private_log_dir_rejects_nonsticky_writable_ancestor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """An artifact root under a replaceable directory must fail before use."""
    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", lambda *_args, **_kwargs: None)
    unsafe_parent = tmp_path / "unsafe"
    unsafe_parent.mkdir()
    unsafe_parent.chmod(0o777)

    with pytest.raises(OSError, match="writable by another user"):
        agent_runtime.prepare_pi_private_log_dir(unsafe_parent / "logs")


def test_prepare_pi_private_log_dir_accepts_a_safe_ancestor_with_an_access_acl(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Inherited ancestor ACLs do not invalidate a freshly private leaf directory."""
    acl_ancestor = tmp_path / "acl-ancestor"
    acl_ancestor.mkdir()
    acl_ancestor.chmod(0o755)

    def verify_acl(path: Path, *, clear: bool) -> None:
        if path == acl_ancestor:
            raise OSError("inherited access ACL")

    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", verify_acl)

    run_dir = agent_runtime.prepare_pi_private_log_dir(acl_ancestor / "logs")

    assert run_dir.is_dir()
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700


def test_prepare_pi_private_temp_dir_canonicalizes_a_system_temp_symlink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The canonical system temp target is verified instead of its alias path."""
    real_temp_root = tmp_path / "real-temp"
    real_temp_root.mkdir(mode=0o700)
    temp_alias = tmp_path / "temp-alias"
    temp_alias.symlink_to(real_temp_root, target_is_directory=True)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(temp_alias))
    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", lambda *_args, **_kwargs: None)

    private_temp = agent_runtime._prepare_pi_private_temp_dir()

    assert private_temp.parent.parent == real_temp_root
    assert stat.S_IMODE(private_temp.stat().st_mode) == 0o700


def test_verify_pi_private_prompt_file_rejects_a_replaced_symlink(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A prompt replacement must be rejected before its path reaches Pi."""
    target = tmp_path / "target.md"
    target.write_text("private prompt", encoding="utf-8")
    prompt_path = tmp_path / "pi-prompt.md"
    prompt_path.symlink_to(target)
    monkeypatch.setattr(agent_runtime, "_verify_pi_private_acl", lambda *_args, **_kwargs: None)

    with pytest.raises(OSError, match="regular file, not a symlink"):
        agent_runtime._verify_pi_private_prompt_file(prompt_path)


def test_linux_pi_private_filesystem_type_uses_the_most_specific_mount(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ACL policy follows the deepest escaped mount path from mountinfo."""
    mountinfo = "\n".join(
        (
            "36 25 0:31 / / rw,relatime - overlay overlay rw",
            "42 36 0:32 / /safe\\040root rw,relatime - nfs server:/share rw",
        )
    )
    monkeypatch.setattr(Path, "read_text", lambda *_args, **_kwargs: mountinfo)

    assert agent_runtime._linux_pi_private_filesystem_type(Path("/safe root/worktree")) == "nfs"


def test_verify_pi_private_acl_fails_closed_for_nfs_style_acl_filesystems(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Linux filesystems with non-POSIX ACL semantics must not be trusted by omission."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        agent_runtime,
        "_linux_pi_private_filesystem_type",
        lambda _path: "nfs",
        raising=False,
    )

    def absent_posix_acl(*_args: Any, **_kwargs: Any) -> bytes:
        raise OSError(errno.ENODATA, "missing POSIX ACL")

    monkeypatch.setattr(os, "getxattr", absent_posix_acl, raising=False)

    with pytest.raises(OSError, match="local filesystem with verifiable POSIX ACLs"):
        agent_runtime._verify_pi_private_acl(tmp_path, clear=False)


def test_prepare_pi_private_log_dir_fails_closed_without_acl_verification(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Private artifacts cannot be created when ACL grants cannot be verified."""
    monkeypatch.setattr(agent_runtime, "_pi_private_log_permissions_supported", lambda: False)

    with pytest.raises(OSError, match="requires verifiable private artifact permissions"):
        agent_runtime.prepare_pi_private_log_dir(tmp_path / "logs")


def test_redact_pi_private_values_replaces_all_tokens() -> None:
    """The standalone redactor should replace each configured private value."""
    text = "private-test-alias uses PRIVATE_ENDPOINT_TOKEN"

    redacted = agent_runtime.redact_pi_private_values(
        text,
        ("private-test-alias", "PRIVATE_ENDPOINT_TOKEN"),
    )

    assert redacted == (
        f"{agent_runtime.PI_PRIVATE_REDACTION} uses {agent_runtime.PI_PRIVATE_REDACTION}"
    )


def test_run_pi_smoke_session_disables_tools(
    tmp_path: Path,
    private_pi_temp: Path,
) -> None:
    """The unadmitted smoke seam should disable every built-in and extension tool."""
    captured_cmd: list[str] = []
    stdout = "\n".join(
        [
            '{"type":"session","id":"pi-session-789"}',
            '{"type":"message_end","message":{"role":"assistant","content":"pi output"}}',
        ]
    )

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        captured_cmd.extend(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        result = agent_runtime.run_pi_smoke_session(
            "review prompt",
            cwd=tmp_path,
            timeout=30,
        )

    assert result.stdout == "pi output"
    assert "--no-tools" in captured_cmd
    assert "--tools" not in captured_cmd
    assert captured_cmd[-1].startswith("@")
    assert "review prompt" not in captured_cmd


def test_agent_json_stdout_wraps_direct_agent_text() -> None:
    """Direct-agent text output should use a provider-neutral JSON wrapper."""
    assert agent_runtime.agent_json_stdout("learned", "pi-session") == (
        '{"result": "learned", "session_id": "pi-session", "is_error": false}'
    )


def test_run_agent_text_rejects_unadmitted_pi_before_dispatch(tmp_path: Path) -> None:
    """The shared text boundary requires a scoped execution request."""
    with (
        patch("hephaestus.agents.runtime._require_pi_automation_admission"),
        patch("hephaestus.agents.runtime._run_pi_command") as run_pi_command,
    ):
        with pytest.raises(
            ExecutionPolicyError,
            match="Pi automation requires an ExecutionRequest",
        ):
            agent_runtime.run_agent_text("pi", "prompt", cwd=tmp_path, timeout=30)

    run_pi_command.assert_not_called()


def test_run_agent_session_rejects_unadmitted_pi_before_dispatch(tmp_path: Path) -> None:
    """The shared session boundary requires a scoped execution request."""
    with (
        patch("hephaestus.agents.runtime._require_pi_automation_admission"),
        patch("hephaestus.agents.runtime._run_pi_command") as run_pi_command,
    ):
        with pytest.raises(
            ExecutionPolicyError,
            match="Pi automation requires an ExecutionRequest",
        ):
            agent_runtime.run_agent_session("pi", "prompt", cwd=tmp_path, timeout=30)

    run_pi_command.assert_not_called()


def test_resume_agent_session_rejects_unadmitted_pi_before_dispatch(tmp_path: Path) -> None:
    """The shared resume boundary requires a scoped execution request."""
    with (
        patch("hephaestus.agents.runtime._require_pi_automation_admission"),
        patch("hephaestus.agents.runtime._run_pi_command") as run_pi_command,
    ):
        with pytest.raises(
            ExecutionPolicyError,
            match="Pi automation requires an ExecutionRequest",
        ):
            agent_runtime.resume_agent_session(
                "pi",
                "pi-session-123",
                "prompt",
                cwd=tmp_path,
                timeout=30,
            )

    run_pi_command.assert_not_called()


def test_resolve_agent_prefers_claude_when_both_are_authenticated() -> None:
    """Omitted --agent prefers Claude only when both CLIs are authenticated."""
    with patch("hephaestus.agents.runtime.shutil.which") as mock_which:
        mock_which.side_effect = lambda name, path=None: (
            f"/bin/{name}" if name in {"claude", "codex"} else None
        )

        with patch("hephaestus.agents.runtime.run_subprocess") as mock_run:
            mock_run.return_value = subprocess.CompletedProcess(
                ["auth", "status"], 0, stdout="logged in", stderr=""
            )

            assert agent_runtime.resolve_agent(None) == "claude"


def test_resolve_agent_uses_authenticated_codex_when_claude_absent() -> None:
    """Codex is the fallback when Claude is not installed and Codex is authenticated."""
    with patch("hephaestus.agents.runtime.shutil.which") as mock_which:
        mock_which.side_effect = lambda name, path=None: "/bin/codex" if name == "codex" else None

        with patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["codex", "login", "status"], 0, stdout="Logged in using ChatGPT", stderr=""
            ),
        ):
            assert agent_runtime.resolve_agent(None) == "codex"


def test_resolve_agent_uses_codex_when_only_codex_is_authenticated() -> None:
    """An installed but unauthenticated Claude CLI should not beat authenticated Codex."""
    with patch("hephaestus.agents.runtime.shutil.which") as mock_which:
        mock_which.side_effect = lambda name, path=None: (
            f"/bin/{name}" if name in {"claude", "codex"} else None
        )

        def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd == ["claude", "auth", "status"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Not logged in")
            if cmd == ["codex", "login", "status"]:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="Logged in using ChatGPT", stderr=""
                )
            raise AssertionError(f"unexpected command: {cmd}")

        with patch("hephaestus.agents.runtime.run_subprocess", side_effect=fake_run):
            assert agent_runtime.resolve_agent(None) == "codex"


def test_is_agent_authenticated_pi_rejects_missing_model_config(tmp_path: Path) -> None:
    """Pi is not ready for automation until a local model alias is configured."""
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/pi"),
        patch("hephaestus.agents.runtime.Path.home", return_value=tmp_path),
        patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["pi", "--version"], 0, stdout="pi 1.0.0", stderr=""
            ),
        ),
    ):
        assert not agent_runtime.is_agent_authenticated("pi")


def test_is_agent_authenticated_uses_explicit_status_timeout() -> None:
    """Auth status probes use the timeout resolved at the CLI boundary."""
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/claude"),
        patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["claude", "auth", "status"], 0, stdout="", stderr=""
            ),
        ) as mock_run,
    ):
        assert agent_runtime.is_agent_authenticated("claude", auth_status_timeout=77)

    assert mock_run.call_args.kwargs["timeout"] == 77


def test_is_agent_authenticated_propagates_a_cancelled_guarded_probe() -> None:
    """Keep cancellation distinct when it prevents authentication."""
    shutdown = threading.Event()
    shutdown.set()
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/codex"),
        patch("subprocess.Popen") as popen,
    ):
        with pytest.raises(InterruptedError, match="cancelled before start"):
            agent_runtime.is_agent_authenticated(
                "codex",
                auth_status_timeout=10,
                remaining_timeout=lambda: 3,
                shutdown=shutdown,
            )

    popen.assert_not_called()


def test_resolve_agent_rejects_pi_auto_detection_until_preflight_exists(tmp_path: Path) -> None:
    """Pi cannot enter normal automation before the required preflight exists."""
    _write_pi_models_config(tmp_path)
    with patch("hephaestus.agents.runtime.shutil.which") as mock_which:
        mock_which.side_effect = lambda name, path=None: "/bin/pi" if name == "pi" else None

        with (
            patch("hephaestus.agents.runtime.Path.home", return_value=tmp_path),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    ["pi", "--version"], 0, stdout="pi 1.0.0", stderr=""
                ),
            ),
        ):
            with pytest.raises(RuntimeError, match="Pi automation preflight is unavailable"):
                agent_runtime.resolve_agent(None)


def test_resolve_agent_explicit_pi_fails_closed_until_preflight_exists(tmp_path: Path) -> None:
    """A local Pi model alias is insufficient evidence for automation admission."""
    _write_pi_models_config(tmp_path)
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/pi"),
        patch("hephaestus.agents.runtime.Path.home", return_value=tmp_path),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["pi", "--version"], 0, stdout="pi 1.0.0", stderr=""
            ),
        ),
    ):
        with pytest.raises(RuntimeError, match="Pi automation preflight is unavailable"):
            agent_runtime.resolve_agent("pi")


def test_resolve_pi_reports_package_preflight_remediation(tmp_path: Path) -> None:
    """A failed package gate names the bootstrap command and effective cwd."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    failure = PiPreflightResult(
        ready=False,
        status="package_inventory_mismatch",
        remediation="Run hephaestus-install-pi-plugins --global --yes --no-approve",
    )
    with patch(
        "hephaestus.agents.runtime.preflight_pi_environment", return_value=failure
    ) as preflight:
        with pytest.raises(RuntimeError, match="hephaestus-install-pi-plugins"):
            agent_runtime.resolve_agent("pi", cwd=tmp_path)

    preflight.assert_called_once_with(tmp_path, pi_dir=None)


def test_resolve_pi_is_na_without_a_host_isolation_adapter(tmp_path: Path) -> None:
    """Provider selection cannot expose Pi without an OS-isolation broker."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    with (
        patch(
            "hephaestus.agents.runtime.preflight_pi_environment",
            return_value=PiPreflightResult.ready_result(),
        ),
        patch("hephaestus.agents.runtime.is_agent_authenticated", return_value=True),
        patch("hephaestus.agents.runtime._PI_ISOLATION_ADAPTER", None),
    ):
        with pytest.raises(agent_runtime.PiIsolationUnavailableError, match="Pi automation is N/A"):
            agent_runtime.resolve_agent("pi", cwd=tmp_path)


def test_pi_models_configured_honors_explicit_pi_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Private Pi model discovery follows the operator-selected Pi root."""
    pi_dir = tmp_path / "pi-agent"
    pi_dir.mkdir()
    (pi_dir / "models.json").write_text(
        json.dumps({"models": [{"id": "private-alias"}]}), encoding="utf-8"
    )
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "poison"))

    assert agent_runtime._pi_models_configured(pi_dir) is True


def test_direct_pi_helpers_preflight_effective_cwd_before_subprocess(tmp_path: Path) -> None:
    """Every provider-neutral direct Pi path binds preflight to its worktree."""
    from hephaestus.agents.pi_plugins import PiPreflightResult

    failure = PiPreflightResult(False, "package_inventory_mismatch", "install packages")
    with patch(
        "hephaestus.agents.runtime.preflight_pi_environment", return_value=failure
    ) as preflight:
        with pytest.raises(RuntimeError, match="package_inventory_mismatch"):
            agent_runtime.run_agent_text(
                "pi",
                "prompt",
                cwd=tmp_path,
                timeout=30,
                model="explicit/model",
                pi_dir=tmp_path / "pi-agent",
                execution_request=ExecutionRequest(
                    AgentRole.PR_REVIEWER,
                    AgentOperation.PR_REVIEW,
                    SessionLifecycle.ONE_SHOT,
                ),
            )
    preflight.assert_called_once_with(tmp_path, pi_dir=tmp_path / "pi-agent")


def test_resolve_agent_explicit_rejects_uninstalled_pi() -> None:
    """An explicit Pi selection reports the actionable preflight boundary first."""
    with patch("hephaestus.agents.runtime.shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="Pi automation preflight is unavailable"):
            agent_runtime.resolve_agent("pi")


def test_resolve_agent_explicit_rejects_unconfigured_pi(tmp_path: Path) -> None:
    """An installed Pi CLI does not bypass the package/scope preflight gate."""
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/pi"),
        patch("hephaestus.agents.runtime.Path.home", return_value=tmp_path),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(
                ["pi", "--version"], 0, stdout="pi 1.0.0", stderr=""
            ),
        ),
    ):
        with pytest.raises(RuntimeError, match="Pi automation preflight is unavailable"):
            agent_runtime.resolve_agent("pi")


def test_resolve_agent_explicit_codex_overrides_claude() -> None:
    """An explicit --agent value wins over auto-detection when authenticated."""
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/codex"),
        patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["codex", "login", "status"], 0, stdout="Logged in", stderr=""
            ),
        ),
    ):
        assert agent_runtime.resolve_agent("codex") == "codex"


@pytest.mark.parametrize("reference", ["unknown:high", "terra-lite:high", "gpt-6-astra:max"])
@pytest.mark.parametrize("agent", ["codex", "claude"])
def test_resolve_agent_accepts_arbitrary_models_and_checks_authentication(
    reference: str,
    agent: str,
) -> None:
    """A literal model name does not bypass the tool authentication check."""
    with (
        patch("hephaestus.agents.runtime.shutil.which", return_value=f"/bin/{agent}"),
        patch(
            "hephaestus.agents.runtime.is_agent_authenticated", return_value=True
        ) as authenticated,
    ):
        assert agent_runtime.resolve_agent(agent, model_references=(reference,)) == agent
    authenticated.assert_called_once_with(agent, auth_status_timeout=None, pi_dir=None)


def test_resolve_agent_explicit_rejects_uninstalled_agent() -> None:
    """An explicit --agent for a CLI not on PATH should fail immediately."""
    with patch("hephaestus.agents.runtime.shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="not installed on PATH"):
            agent_runtime.resolve_agent("codex")


def test_resolve_agent_explicit_rejects_unauthenticated_agent() -> None:
    """An explicit --agent for an installed but unauthenticated CLI should fail."""
    with patch("hephaestus.agents.runtime.shutil.which", return_value="/bin/codex"):
        with patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["codex", "login", "status"], 1, stdout="", stderr="Not logged in"
            ),
        ):
            with pytest.raises(RuntimeError, match="not authenticated"):
                agent_runtime.resolve_agent("codex")


def test_resolve_agent_errors_when_no_provider_exists() -> None:
    """Auto-detection should fail clearly when no supported provider is installed."""
    with patch("hephaestus.agents.runtime.shutil.which", return_value=None):
        with pytest.raises(RuntimeError, match="No supported agent backend"):
            agent_runtime.resolve_agent(None)


def test_resolve_agent_errors_when_no_provider_is_authenticated() -> None:
    """Installed providers must prove authentication before auto-selection."""
    with patch("hephaestus.agents.runtime.shutil.which") as mock_which:
        mock_which.side_effect = lambda name, path=None: (
            f"/bin/{name}" if name in {"claude", "codex"} else None
        )

        with patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["auth", "status"], 1, stdout="", stderr="Not logged in"
            ),
        ):
            with pytest.raises(RuntimeError, match="none are authenticated"):
                agent_runtime.resolve_agent(None)


def _install_literal_tilde_opencode(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Install an opencode binary behind a literal, unexpanded tilde PATH entry."""
    home = tmp_path / "home"
    bindir = home / ".opencode" / "bin"
    bindir.mkdir(parents=True)
    sysbin = tmp_path / "sysbin"
    sysbin.mkdir()
    binary = bindir / "opencode"
    binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    binary.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", os.pathsep.join([str(sysbin), "~/.opencode/bin"]))


def test_resolve_agent_auto_detects_opencode2_behind_literal_tilde_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Auto-detection sees the OpenCode 2 CLI behind an unexpanded tilde PATH entry."""
    _install_literal_tilde_opencode(monkeypatch, tmp_path)

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        returncode = 0 if cmd == ["opencode", "--version"] else 1
        return subprocess.CompletedProcess(cmd, returncode, stdout="", stderr="")

    with patch("hephaestus.agents.runtime.run_subprocess", side_effect=fake_run):
        assert agent_runtime.resolve_agent(None) == "opencode2"


def test_resolve_agent_accepts_explicit_opencode2_behind_literal_tilde_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An explicit selection passes the installed gate behind a literal tilde PATH entry."""
    _install_literal_tilde_opencode(monkeypatch, tmp_path)
    with patch(
        "hephaestus.agents.runtime.run_subprocess",
        return_value=subprocess.CompletedProcess(
            ["opencode", "--version"], 0, stdout="", stderr=""
        ),
    ):
        assert agent_runtime.resolve_agent("opencode2") == "opencode2"


def test_resolve_agent_auto_detect_failure_guides_the_opencode2_probe() -> None:
    """The auto-detect failure names the OpenCode 2 authentication probe."""
    with patch("hephaestus.agents.runtime.shutil.which") as mock_which:
        mock_which.side_effect = lambda name, path=None: (
            f"/bin/{name}" if name in {"claude", "codex", "opencode"} else None
        )

        with patch(
            "hephaestus.agents.runtime.run_subprocess",
            return_value=subprocess.CompletedProcess(
                ["auth", "status"], 1, stdout="", stderr="Not logged in"
            ),
        ):
            with pytest.raises(RuntimeError, match=r"opencode --version"):
                agent_runtime.resolve_agent(None)


def test_add_agent_argument_defaults_to_auto_detect() -> None:
    """The parser should not hardcode Claude before runtime resolution."""
    import argparse

    parser = argparse.ArgumentParser()
    agent_runtime.add_agent_argument(parser)

    assert parser.parse_args([]).agent is None
    assert parser.parse_args(["--agent", "codex"]).agent == "codex"
    assert parser.parse_args(["--agent", "pi"]).agent == "pi"


def test_add_agent_argument_parses_explicit_codex_isolation_inputs(tmp_path: Path) -> None:
    """The parser admits one named adapter and one detached lock identity."""
    import argparse

    parser = argparse.ArgumentParser()
    agent_runtime.add_agent_argument(parser)
    lock = tmp_path / "deployment-lock.json"
    values = parser.parse_args(
        [
            "--codex-isolation-adapter",
            "production",
            "--codex-isolation-deployment-lock",
            str(lock.absolute()),
            "--codex-isolation-deployment-lock-sha256",
            "a" * 64,
        ]
    )

    assert values.codex_isolation_adapter == "production"
    assert values.codex_isolation_deployment_lock == lock.absolute()
    assert values.codex_isolation_deployment_lock_sha256 == "a" * 64


@pytest.mark.parametrize(
    "arguments",
    [
        ["--codex-isolation-adapter", "module:factory"],
        ["--codex-isolation-deployment-lock", "relative.json"],
        ["--codex-isolation-deployment-lock-sha256", "A" * 64],
        ["--codex-isolation-deployment-lock-sha256", "a" * 63],
    ],
)
def test_add_agent_argument_rejects_invalid_codex_isolation_inputs(
    arguments: list[str],
) -> None:
    """The command boundary rejects ambiguous adapter and lock values."""
    import argparse

    parser = argparse.ArgumentParser()
    agent_runtime.add_agent_argument(parser)

    with pytest.raises(SystemExit):
        parser.parse_args(arguments)


@pytest.mark.parametrize("cleanup_failed", [False, True])
@pytest.mark.parametrize("work_started", [False, True])
def test_isolated_effort_rejection_is_reported_only_after_cleanup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, work_started: bool, cleanup_failed: bool
) -> None:
    """Only a pre-work rejection can leave a clean isolated request for retry."""
    request = _codex_implementation_request(tmp_path)
    request.command = (*request.command, "-c", 'model_reasoning_effort="max"')
    auth_source = tmp_path / "auth-source.json"
    auth_source.write_text('{"access_token":"test-secret"}')
    auth_source.chmod(0o600)
    rejection = json.dumps(
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "code": "invalid_enum_value",
                "param": "reasoning.effort",
            },
        }
    )
    output = rejection
    if work_started:
        output = '{"type":"item.started","item":{"type":"command_execution"}}\n' + output
    adapter = _CodexImplementationAdapter(SimpleNamespace(output=output, exit_status=1))
    _patch_codex_profile_source(monkeypatch, request)
    monkeypatch.setattr(agent_runtime, "validate_result_evidence", lambda *_: None)
    if cleanup_failed:
        real_remove = agent_runtime._remove_codex_authentication

        def fail_after_remove(path: Path, bridge: Any) -> None:
            real_remove(path, bridge)
            raise CodexIsolationError("codex_adapter_result_invalid")

        monkeypatch.setattr(agent_runtime, "_remove_codex_authentication", fail_after_remove)
    expected = (
        CodexIsolationError
        if work_started or cleanup_failed
        else agent_runtime._CodexReasoningEffortRejectedError
    )
    with pytest.raises(expected):
        _run_codex_implementation_session(
            adapter=cast(CodexIsolationAdapterV1, adapter), request=request, auth_source=auth_source
        )
    assert len(adapter.auth_paths) == 1
    assert not adapter.auth_paths[0].exists()
    assert not Path(request.private_profile_path).exists()
    if not cleanup_failed:
        assert not agent_runtime._codex_active_receipt_path(
            Path(request.private_profile_path)
        ).exists()


@pytest.mark.parametrize("resume", [False, True])
def test_primary_review_uses_network_read_only_profile(tmp_path: Path, resume: bool) -> None:
    """The exact primary-review operation keeps read-only files and enables collection."""
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
    )
    with patch.object(
        agent_runtime,
        "_run_codex_command",
        return_value=agent_runtime.AgentRunResult(stdout="", stderr=""),
    ) as run:
        kwargs: dict[str, Any] = {
            "cwd": tmp_path,
            "timeout": 10,
            "sandbox": "read-only",
            "execution_request": request,
        }
        if resume:
            agent_runtime.resume_agent_session("codex", "session", "review", **kwargs)
        else:
            agent_runtime.run_agent_session("codex", "review", **kwargs)
    argv = run.call_args.args[0]
    assert "--sandbox" not in argv
    assert 'sandbox_mode="read-only"' not in argv
    assert "--strict-config" in argv
    settings = [argv[i + 1] for i, part in enumerate(argv) if part == "-c"]
    selected = next(part for part in settings if part.startswith("default_permissions="))
    name = json.loads(selected.split("=", 1)[1])
    assert name.startswith("hephaestus-review-")
    assert f'permissions.{name}={{extends=":read-only",network={{enabled=true}}}}' in settings
    assert 'approval_policy="never"' in settings


@pytest.mark.parametrize("resume", [False, True])
def test_other_review_operations_do_not_inherit_network_profile(
    tmp_path: Path, resume: bool
) -> None:
    """A previous primary session cannot grant network to another operation."""
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.REVIEW_VALIDATE, SessionLifecycle.ONE_SHOT
    )
    with patch.object(
        agent_runtime,
        "_run_codex_command",
        return_value=agent_runtime.AgentRunResult(stdout="", stderr=""),
    ) as run:
        kwargs: dict[str, Any] = {
            "cwd": tmp_path,
            "timeout": 10,
            "sandbox": "read-only",
            "execution_request": request,
        }
        if resume:
            agent_runtime.resume_agent_session("codex", "former-primary", "validate", **kwargs)
        else:
            agent_runtime.run_agent_session("codex", "validate", **kwargs)
    argv = run.call_args.args[0]
    assert not any("hephaestus-review" in part for part in argv)
    assert (
        ('sandbox_mode="read-only"' in argv)
        if resume
        else (argv[argv.index("--sandbox") + 1] == "read-only")
    )


def test_primary_review_effort_retry_keeps_exact_profile(tmp_path: Path) -> None:
    """The one effort retry keeps the same permissions."""
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
    )
    with patch.object(
        agent_runtime,
        "_run_codex_command",
        side_effect=[
            agent_runtime._CodexReasoningEffortRejectedError("unsupported effort"),
            agent_runtime.AgentRunResult(stdout="", stderr=""),
        ],
    ) as run:
        agent_runtime.run_agent_session(
            "codex",
            "review",
            cwd=tmp_path,
            timeout=10,
            sandbox="read-only",
            model="gpt-6-astra:low",
            execution_request=request,
        )
    assert run.call_count == 2
    for call in run.call_args_list:
        assert any(
            part.startswith('default_permissions="hephaestus-review-') for part in call.args[0]
        )
        assert "--sandbox" not in call.args[0]


def test_primary_review_invalid_profile_does_not_retry(tmp_path: Path) -> None:
    """A configuration rejection cannot downgrade the primary review."""
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
    )
    with patch.object(
        agent_runtime,
        "_run_codex_command",
        side_effect=subprocess.CalledProcessError(
            1, ["codex"], stderr="unknown permissions profile"
        ),
    ) as run:
        with pytest.raises(subprocess.CalledProcessError):
            agent_runtime.run_agent_session(
                "codex",
                "review",
                cwd=tmp_path,
                timeout=10,
                sandbox="read-only",
                model="gpt-6-astra:low",
                execution_request=request,
            )
    assert run.call_count == 1


@pytest.mark.parametrize(
    ("role", "sandbox", "approval"),
    [
        (AgentRole.IMPLEMENTER, "read-only", "never"),
        (AgentRole.PR_REVIEWER, "workspace-write", "never"),
        (AgentRole.PR_REVIEWER, "read-only", "on-request"),
    ],
)
def test_primary_profile_requires_all_typed_scope_facts(
    tmp_path: Path, role: AgentRole, sandbox: str, approval: str
) -> None:
    """A partial primary-review match does not add network authority."""
    argv = agent_runtime._codex_base_cmd(
        cwd=tmp_path,
        sandbox=sandbox,
        approval=approval,
        execution_request=ExecutionRequest(
            role, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
        ),
    )
    assert not any("hephaestus-review" in part for part in argv)


def test_primary_review_uses_a_new_profile_name_for_each_attempt(tmp_path: Path) -> None:
    """Each fresh or resumed attempt avoids reusing an ambient profile name."""
    request = ExecutionRequest(
        AgentRole.PR_REVIEWER, AgentOperation.PR_REVIEW, SessionLifecycle.ONE_SHOT
    )
    names = []
    for session in (None, "existing-session", "existing-session"):
        argv = agent_runtime._codex_base_cmd(
            cwd=tmp_path, sandbox="read-only", execution_request=request, resume_id=session
        )
        selected = next(part for part in argv if part.startswith("default_permissions="))
        name = json.loads(selected.split("=", 1)[1])
        assert name.startswith("hephaestus-review-")
        assert len(name.removeprefix("hephaestus-review-")) == 32
        names.append(name)
    assert len(set(names)) == 3


@pytest.mark.parametrize("name", ["agent_stage_execution_request", "_PI_AGENT_STAGE_REQUESTS"])
def test_retired_direct_stage_policy_selector_is_unavailable(name: str) -> None:
    """Generic direct stages have no alternate runtime dispatch path."""
    with pytest.raises(AttributeError):
        getattr(agent_runtime, name)


class TestArchiveAndPruneOpencodeSession:
    """Export an OpenCode transcript once, then remove the session."""

    @staticmethod
    def _completed(stdout: str = '{"info": {"id": "ses_1"}, "messages": []}') -> Any:
        return subprocess.CompletedProcess(["opencode"], 0, stdout=stdout, stderr="")

    def test_export_is_written_and_the_session_is_deleted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A preserved transcript is followed by a delete of the same session."""
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return self._completed()

        monkeypatch.setattr(subprocess, "run", fake_run)

        result = agent_runtime.archive_and_prune_opencode_session("ses_1")

        destination = tmp_path / ".agent_brain" / "transcripts" / "ses_1.json"
        assert result == destination
        assert json.loads(destination.read_text())["info"]["id"] == "ses_1"
        assert calls == [
            ["opencode", "session", "export", "ses_1"],
            ["opencode", "session", "delete", "ses_1"],
        ]

    def test_a_failed_export_keeps_the_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Losing a transcript must never delete the only copy."""
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

        monkeypatch.setattr(subprocess, "run", fake_run)
        messages: list[str] = []

        result = agent_runtime.archive_and_prune_opencode_session("ses_1", log=messages.append)

        assert result is None
        assert calls == [
            ["opencode", "session", "export", "ses_1"],
            ["opencode", "export", "ses_1"],
        ]
        assert messages == ["opencode_archive_export_failed:exit1"]

    def test_a_v1_export_fallback_still_archives_and_deletes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """V1-only hosts answer the second export command (#3470 / F-001)."""
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
        calls: list[list[str]] = []

        def fake_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            calls.append(argv)
            if argv == ["opencode", "session", "export", "ses_1"]:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")
            return self._completed()

        monkeypatch.setattr(subprocess, "run", fake_run)

        result = agent_runtime.archive_and_prune_opencode_session("ses_1")

        destination = tmp_path / ".agent_brain" / "transcripts" / "ses_1.json"
        assert result == destination
        assert json.loads(destination.read_text())["info"]["id"] == "ses_1"
        assert calls == [
            ["opencode", "session", "export", "ses_1"],
            ["opencode", "export", "ses_1"],
            ["opencode", "session", "delete", "ses_1"],
        ]

    @pytest.mark.parametrize("session_id", ["", "ses/../etc", "ses 1", "x" * 300, "ses;rm"])
    def test_unusable_session_ids_are_refused_without_a_subprocess(
        self, session_id: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An identity that could reach a shell never becomes a subprocess argument."""

        def forbidden(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("no subprocess may run")

        monkeypatch.setattr(subprocess, "run", forbidden)

        assert agent_runtime.archive_and_prune_opencode_session(session_id) is None

    def test_export_noise_before_the_json_object_is_tolerated(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The CLI announces the export on stdout before the payload."""
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
        payload = 'Exporting session: ses_1\n{"info": {"id": "ses_1"}}'
        monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: self._completed(payload))

        result = agent_runtime.archive_and_prune_opencode_session("ses_1")

        assert result is not None
        assert json.loads(result.read_text())["info"]["id"] == "ses_1"

    def test_a_malformed_export_keeps_the_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Output without a usable session object is not treated as a transcript."""
        monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
        monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: self._completed("not json"))
        messages: list[str] = []

        assert (
            agent_runtime.archive_and_prune_opencode_session("ses_1", log=messages.append) is None
        )
        assert messages == ["opencode_archive_export_malformed"]


def test_opencode2_workspace_write_selects_the_build_agent() -> None:
    """A write turn names the build agent so a plan session can switch back.

    OpenCode V2 binds a session to the agent chosen at creation. A session
    started with `--agent plan` keeps that agent on resume, so a later write
    turn would run in Plan mode and refuse paths outside the plan directory.
    Naming the build agent on every write command restores the per-turn sandbox
    contract the backend documents.
    """
    for kwargs in ({}, {"session_id": "ses_abc"}):
        command = agent_runtime._opencode2_base_cmd(sandbox="workspace-write", **kwargs)
        assert command[command.index("--agent") + 1] == "build"


def test_opencode2_resume_after_a_read_only_session_requests_a_write_agent() -> None:
    """Resuming a plan-created session must not inherit Plan mode."""
    read_only = agent_runtime._opencode2_base_cmd(session_id="ses_abc", sandbox="read-only")
    assert read_only[read_only.index("--agent") + 1] == "plan"

    write = agent_runtime._opencode2_base_cmd(session_id="ses_abc", sandbox="workspace-write")
    assert write[write.index("--agent") + 1] == "build"
