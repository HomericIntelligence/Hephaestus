"""Keep commit-message session discovery inside the queued Git deadline."""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from hephaestus.agents import claude_invoke, invocation_config
from hephaestus.automation.pipeline import worker_pool
from hephaestus.git import git_utils, runtime as git_runtime


def _git_result(command: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Supply the checkout identity and registered worktree at the Git boundary."""
    if "rev-parse" in command:
        return subprocess.CompletedProcess(command, 0, f"{cwd / '.git'}\n", "")
    assert "worktree" in command
    return subprocess.CompletedProcess(command, 0, f"worktree {cwd}\0", "")


@pytest.mark.parametrize("failure_at", [1, 2], ids=["checkout", "worktree-list"])
@pytest.mark.parametrize("failure", ["timeout", "subsecond", "interrupted"])
def test_commit_message_discovery_stops_before_provider_after_deadline_or_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_at: int,
    failure: str,
) -> None:
    """Expired or cancelled Git work must not start a commit-message provider."""
    clock = [100.0]
    shutdown = threading.Event()
    calls: list[list[str]] = []
    provider = Mock(return_value=subprocess.CompletedProcess(["claude"], 0, "message", ""))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def git_read(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(command)
        if len(calls) == failure_at:
            if failure == "interrupted":
                shutdown.set()
            else:
                clock[0] = 109.5 if failure == "subsecond" else 111.0
        return _git_result(command, tmp_path)

    expected_error = InterruptedError if failure == "interrupted" else subprocess.TimeoutExpired
    with (
        patch.object(git_runtime, "time", SimpleNamespace(monotonic=lambda: clock[0])),
        git_runtime.operation_deadline(110.0, shutdown=shutdown),
        patch.object(git_utils, "get_repo_slug", return_value="repo"),
        patch.object(
            invocation_config,
            "subprocess",
            SimpleNamespace(run=git_read, SubprocessError=subprocess.SubprocessError),
        ),
        patch.object(claude_invoke, "_run_tracked", provider),
        pytest.raises(expected_error),
    ):
        worker_pool._invoke_claude_commit_message(
            7, "Write the commit message.", tmp_path, "claude", 10, "test-model", None
        )

    provider.assert_not_called()
    assert len(calls) == failure_at


def test_commit_message_discovery_uses_the_remaining_git_operation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commit-message Git reads and the provider use the current Git budget."""
    clock = [100.0]
    git_timeouts: list[int] = []
    provider = Mock(return_value=subprocess.CompletedProcess(["claude"], 0, "message", ""))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def git_read(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        git_timeouts.append(kwargs["timeout"])
        clock[0] += 0.5
        return _git_result(command, tmp_path)

    with (
        patch.object(git_runtime, "time", SimpleNamespace(monotonic=lambda: clock[0])),
        git_runtime.operation_deadline(103.0, shutdown=threading.Event()),
        patch.object(git_utils, "get_repo_slug", return_value="repo"),
        patch.object(
            invocation_config,
            "subprocess",
            SimpleNamespace(run=git_read, SubprocessError=subprocess.SubprocessError),
        ),
        patch.object(claude_invoke, "_run_tracked", provider),
    ):
        message = worker_pool._invoke_claude_commit_message(
            7, "Write the commit message.", tmp_path, "claude", 10, "test-model", None
        )

    assert message == "message"
    assert git_timeouts == [3, 2]
    assert provider.call_args.kwargs["timeout"] == 2


def test_codex_commit_message_supported_host_uses_deterministic_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A supported host never starts native Codex for commit-message text."""
    from hephaestus.git import commit_runtime

    monkeypatch.setattr(
        "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        commit_runtime,
        "_staged_change_context",
        lambda *args, **kwargs: ("tracked.txt", "one change"),
    )
    monkeypatch.setattr(commit_runtime, "_agentic_commit_email", lambda: "test@example.invalid")
    provider = Mock(return_value=subprocess.CompletedProcess(["codex"], 0, "{}", ""))

    with patch("hephaestus.automation.pipeline.worker_pool_diagnostics.run_agent_text", provider):
        message = commit_runtime._generate_commit_message(
            commit_runtime.CommitIssueMetadata(7, "Keep commit metadata closed", "Reviewed body"),
            tmp_path,
            "codex",
            git_message_timeout=10,
            git_timeout=10,
            agent_model=None,
            pi_dir=None,
            git_env=None,
            claude_message_agent=worker_pool._invoke_claude_commit_message,
        )

    provider.assert_not_called()
    assert message.startswith("feat: Implement #7\n\nKeep commit metadata closed\n")
    assert "Co-Authored-By: Codex <test@example.invalid>" in message


def test_codex_commit_message_unsupported_host_uses_native_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unsupported host keeps the native Codex commit-message provider."""
    monkeypatch.setattr(
        "hephaestus.agents.codex_adapter_admission.host_requires_codex_isolation",
        lambda *_args, **_kwargs: False,
    )
    provider = Mock(return_value=subprocess.CompletedProcess(["codex"], 0, "message", ""))

    with patch("hephaestus.automation.pipeline.worker_pool_diagnostics.run_agent_text", provider):
        message = worker_pool._invoke_claude_commit_message(
            7, "Write the commit message.", tmp_path, "codex", 10, "sol:medium", None
        )

    assert message == "message"
    provider.assert_called_once()
    assert provider.call_args.args == ("codex", "Write the commit message.")
    assert provider.call_args.kwargs["model"] == "sol:medium"
    assert provider.call_args.kwargs["execution_request"].operation.value == "git_message"
