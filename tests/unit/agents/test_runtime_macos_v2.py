"""Behavior tests for the admitted macOS V2 Codex session runner."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hephaestus.agents import runtime as agent_runtime
from hephaestus.agents.codex_isolation import (
    CodexIsolationError,
    canonical_sha256,
)
from hephaestus.agents.execution_policy import (
    AgentOperation,
    AgentRole,
    ExecutionRequest,
    SessionLifecycle,
)
from tests.unit.agents.test_codex_isolation_v2 import (
    _prepared_v2,
    _request_v2,
    _result_v2,
)

_TOOLS = ("Bash", "Edit", "Glob", "Grep", "Read", "Write")


def _session(lifecycle: str = "start_new", session_id: str | None = None) -> str:
    return json.dumps(
        {
            "allowed_tools": list(_TOOLS),
            "lifecycle": lifecycle,
            "operation": "implement",
            "session_id": session_id,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _request(tmp_path: Path, *, lifecycle: str = "start_new", session_id: str | None = None) -> Any:
    base = _request_v2(tmp_path)
    session = _session(lifecycle, session_id)
    command = (
        "codex",
        "exec",
        "-c",
        'hephaestus_automation.operation="implement"',
        "-c",
        'hephaestus_automation.allowed_tools=["Bash","Edit","Glob","Grep","Read","Write"]',
        "--json",
        "-",
    )
    identity = (
        "HomericIntelligence/Hephaestus",
        3062,
        "implementer",
        base.worktree_identity,
        base.model,
        session,
    )
    return replace(
        base,
        command=command,
        command_digest=canonical_sha256(command),
        session=session,
        session_identity_digest=canonical_sha256(identity),
        monotonic_deadline=time.monotonic() + 60,
    )


def _prepared(request: Any) -> Any:
    return replace(_prepared_v2(request), preparation_deadline=request.monotonic_deadline)


def _execution(lifecycle: SessionLifecycle = SessionLifecycle.START_NEW) -> ExecutionRequest:
    return ExecutionRequest(AgentRole.IMPLEMENTER, AgentOperation.IMPLEMENT, lifecycle)


class FakeAdapter:
    """Record the prepare, invoke, and destroy lifecycle calls."""

    def __init__(
        self,
        prepared: Any,
        result: Any,
        *,
        invoke_error: Exception | None = None,
    ) -> None:
        self.prepared = prepared
        self.result = result
        self.invoke_error = invoke_error
        self.prepared_requests: list[Any] = []
        self.auth_paths: list[str] = []
        self.destroyed: list[Any] = []

    def prepare(self, request: Any) -> Any:
        self.prepared_requests.append(request)
        return self.prepared

    def invoke(self, prepared: Any, auth_path: str) -> Any:
        assert prepared is self.prepared
        self.auth_paths.append(auth_path)
        if self.invoke_error is not None:
            raise self.invoke_error
        return self.result

    def destroy(self, prepared: Any) -> None:
        self.destroyed.append(prepared)


def _output(output: str = "done") -> str:
    return json.dumps({"type": "thread.started", "thread_id": "session-3062"}) + "\n" + output


def _auth(tmp_path: Path) -> Path:
    auth = tmp_path / "auth.json"
    auth.write_text('{"tokens":{"access_token":"secret-token-1234"}}', encoding="utf-8")
    auth.chmod(0o600)
    return auth


def test_macos_v2_session_runs_prepare_invoke_destroy_and_parses_session(
    tmp_path: Path,
) -> None:
    """A successful session validates result evidence and destroys one guest."""
    request = _request(tmp_path)
    prepared = _prepared(request)
    result = replace(_result_v2(request, prepared), output=_output())
    adapter = FakeAdapter(prepared, result)
    auth = _auth(tmp_path)

    run = agent_runtime._run_admitted_macos_codex_session(
        adapter=adapter,
        request=request,
        execution_request=_execution(),
        auth_source=auth,
    )

    assert run.stdout == result.output
    assert run.session_id == "session-3062"
    assert adapter.prepared_requests == [request]
    assert adapter.auth_paths == [str(auth)]
    assert adapter.destroyed == [prepared]


def test_macos_v2_session_rejects_credential_leakage_and_still_destroys(tmp_path: Path) -> None:
    """Output containing authentication material fails and still cleans up."""
    request = _request(tmp_path)
    prepared = _prepared(request)
    result = replace(_result_v2(request, prepared), output=_output("secret-token-1234"))
    adapter = FakeAdapter(prepared, result)
    auth = _auth(tmp_path)

    with pytest.raises(CodexIsolationError, match="codex_adapter_result_invalid"):
        agent_runtime._run_admitted_macos_codex_session(
            adapter=adapter,
            request=request,
            execution_request=_execution(),
            auth_source=auth,
        )

    assert adapter.destroyed == [prepared]


def test_macos_v2_session_cleans_up_after_invoke_error(tmp_path: Path) -> None:
    """An invoke failure propagates and still destroys the prepared guest."""
    request = _request(tmp_path)
    prepared = _prepared(request)
    result = replace(_result_v2(request, prepared), output=_output())
    adapter = FakeAdapter(
        prepared,
        result,
        invoke_error=CodexIsolationError("codex_adapter_launch_failed"),
    )

    with pytest.raises(CodexIsolationError, match="codex_adapter_launch_failed"):
        agent_runtime._run_admitted_macos_codex_session(
            adapter=adapter,
            request=request,
            execution_request=_execution(),
            auth_source=_auth(tmp_path),
        )

    assert adapter.destroyed == [prepared]


def test_macos_v2_session_rejects_missing_authentication_before_prepare(tmp_path: Path) -> None:
    """Missing authentication fails before any adapter lifecycle call."""
    request = _request(tmp_path)
    prepared = _prepared(request)
    adapter = FakeAdapter(prepared, _result_v2(request, prepared))

    with pytest.raises(CodexIsolationError, match="codex_adapter_initialization_failed"):
        agent_runtime._run_admitted_macos_codex_session(
            adapter=adapter,
            request=request,
            execution_request=_execution(),
            auth_source=tmp_path / "absent-auth.json",
        )

    assert adapter.prepared_requests == []
    assert adapter.destroyed == []
