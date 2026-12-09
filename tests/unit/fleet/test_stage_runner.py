"""Exercise one admitted stage through the worker-owned execution boundary."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import hephaestus.fleet.stage_runner as stage_runner
import hephaestus.fleet.worker_cli as worker_cli
import hephaestus.git.commit_runtime as commit_runtime
from hephaestus.config.child_environments import build_git_child_env, build_git_signing_env
from hephaestus.fleet.journal import WorkerJournal
from hephaestus.fleet.provider import ProviderError
from hephaestus.fleet.stage_contract import bind_result
from hephaestus.fleet.worker import FleetWorker
from hephaestus.git.commit_paths import parse_porcelain_status
from hephaestus.git.git_utils import commit_if_changes
from scripts.check_conventional_commit import validate_subject

pytestmark = pytest.mark.precommit
PROMPT = "Implement the admitted stage without publishing this private prompt."
TEST_COMMAND = [
    sys.executable,
    "-c",
    "from pathlib import Path; Path('stage-output.txt').write_text('passed')",
]


def _git(cwd: Path, *arguments: str) -> str:
    completed = subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgSign=false",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(cwd),
            *arguments,
        ],
        cwd=cwd,
        env=build_git_child_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return completed.stdout.strip()


def _command(*, command_id: str = "stage-1", stage: str = "implementation") -> dict[str, Any]:
    return {
        "schema": "hi/fleet/stage/v1",
        "commandId": command_id,
        "idempotencyKey": f"key-{command_id}",
        "generation": 7,
        "repository": "HomericIntelligence/Hephaestus",
        "issue": 3853,
        "stage": stage,
        "planSha256": None,
        "baseRevision": "a" * 40,
        "branch": "3853-stage" if stage == "implementation" else None,
        "workspaceKey": "issue-3853",
        "promptRef": "b" * 32,
        "promptSha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
        "budgets": {"deadlineSeconds": 30, "testTimeoutSeconds": 5, "maxTurns": 1},
        "assignment": {
            "workerId": "worker-a",
            "poolId": "local",
            "host": "laptop",
            "allocationId": "allocation-a",
            "generation": 7,
        },
    }


def _message(command: dict[str, Any], *, test_command: list[str] | None = None) -> dict[str, Any]:
    return {
        **command,
        "operation": "run-stage",
        "promptBody": PROMPT,
        "testCommand": TEST_COMMAND if test_command is None else test_command,
    }


class FakeWorker:
    """Control provider and containment seams while using the real private journal."""

    def __init__(self, root: Path, state: Path, base: str) -> None:
        self.workspace_root = root / "workspaces"
        self.workspace_root.mkdir()
        self.identity = {
            "workerId": "worker-a",
            "poolId": "local",
            "hostId": "laptop",
            "allocationId": "allocation-a",
            "generation": 7,
        }
        self.generation = 7
        self.journal = WorkerJournal(state)
        self.workspace = self.workspace_root / "issue-3853"
        self.journal.append(
            "session",
            {
                "sessionId": "session-1",
                "workerId": "worker-a",
                "poolId": "local",
                "hostId": "laptop",
                "allocationId": "allocation-a",
                "generation": 7,
                "workspace": str(self.workspace),
                "stage": "implementation",
                "issueRefs": ["HomericIntelligence/Hephaestus#3853"],
                "providerThreadId": "thread-1",
                "providerTurnId": None,
                "activity": "idle",
                "released": False,
                "admissionReserved": True,
                "outcome": None,
            },
        )
        self.base = base
        self.turns = 0
        self.leases = 0
        self.prompts: list[str] = []
        self.provider_error = False

    def _job_lease(self, session: dict[str, Any]) -> dict[str, str]:
        assert session["sessionId"] == "session-1"
        self.leases += 1
        return {"leaseId": "lease-1", "bindingDigest": "digest"}

    def _input(self, command: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
        self.turns += 1
        prompt = command["payload"]["text"]
        self.prompts.append(prompt)
        if self.provider_error:
            raise ProviderError("fixture provider unavailable")
        session["providerTurnId"] = f"turn-{self.turns}"
        session["outcome"] = "completed"
        return {"status": "completed"}

    def poll(self) -> None:
        return None

    def close(self) -> None:
        self.journal.close()


@pytest.fixture
def harness(tmp_path: Path):
    """Provide a real Git source and journal with controlled external seams."""
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.name", "Stage Test")
    _git(source, "config", "user.email", "stage@example.invalid")
    (source / "README.md").write_text("stage fixture\n")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "test: create base revision")
    base = _git(source, "rev-parse", "HEAD")
    worker = FakeWorker(source, tmp_path / "state", base)
    yield worker, None
    worker.close()


def _base_command(worker: FakeWorker, **updates: Any) -> dict[str, Any]:
    command = _command(**updates)
    command["baseRevision"] = worker.base
    return command


def _publish(monkeypatch: pytest.MonkeyPatch, worker: FakeWorker) -> dict[str, Any]:
    calls: dict[str, Any] = {"commits": [], "pushes": [], "pulls": []}

    def commit(issue: int, worktree: Path, **kwargs: Any) -> str:
        calls["commits"].append((issue, worktree, kwargs))
        return _git(worktree, "rev-parse", "HEAD")

    def publish(
        branch: str, source_sha: str, worktree: Path, *, timeout: int | None = None
    ) -> None:
        calls["pushes"].append((branch, source_sha, worktree, timeout))

    def pull(arguments: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls["pulls"].append((arguments, kwargs))
        return subprocess.CompletedProcess(
            arguments,
            0,
            stdout="https://github.com/HomericIntelligence/Hephaestus/pull/3853\n",
            stderr="",
        )

    monkeypatch.setattr(stage_runner, "commit_if_changes", commit)
    monkeypatch.setattr(stage_runner, "publish_branch_if_absent", publish)
    monkeypatch.setattr(stage_runner, "_gh_call", pull)
    return calls


def _receipt(result: dict[str, Any]) -> dict[str, Any]:
    return result["receipt"]


def test_fresh_workspace_runs_tests_publishes_and_replays(monkeypatch, harness) -> None:
    """Create the admitted revision, keep private text private, and retain one result."""
    worker, _ = harness
    calls = _publish(monkeypatch, worker)
    command = _base_command(worker)
    result = worker_result = stage_runner.run_stage(worker, _message(command))

    assert worker_result["status"] == "completed"
    record = bind_result(command, _receipt(result))
    assert record["outcome"] == "completed"
    assert record["headRevision"] == worker.base
    assert record["pullRequest"]["number"] == 3853
    assert record["tests"]["exitCode"] == 0
    assert "stage-output.txt" in record["changedPaths"]
    assert worker.workspace.is_dir()
    assert _git(worker.workspace, "rev-parse", "HEAD") == worker.base
    sidecar = worker.workspace_root / ".stage-receipts" / "issue-3853.json"
    assert json.loads(sidecar.read_text()) == {
        "schema": "hi/fleet/stage/workspace/v1",
        "workspaceKey": "issue-3853",
        "generation": 7,
        "baseRevision": worker.base,
    }
    assert worker.turns == 1
    assert worker.leases == 1
    assert worker.prompts == [PROMPT]
    assert calls["commits"][0][2]["disable_hooks"] is False
    assert calls["commits"][0][2]["claude_message_agent"] is None
    assert calls["pushes"][0][:2] == ("3853-stage", worker.base)
    assert isinstance(calls["pushes"][0][3], int)
    assert 0 < calls["pushes"][0][3] <= command["budgets"]["deadlineSeconds"]
    signing_env_factory = calls["commits"][0][2]["signing_env_factory"]
    assert signing_env_factory is build_git_signing_env
    signing_env = signing_env_factory()
    assert signing_env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert signing_env["GIT_CONFIG_NOSYSTEM"] == "1"
    pull_request = calls["pulls"][0][0]
    title = pull_request[pull_request.index("--title") + 1]
    assert title == "feat(fleet): implement issue #3853"
    assert validate_subject(title, allow_machinery=False) is None
    body = pull_request[-1]
    assert "\nCloses #3853\n" in f"\n{body}\n"
    assert PROMPT.encode() not in (worker.journal.directory / "receipts.jsonl").read_bytes()
    assert (
        TEST_COMMAND[-1].encode() not in (worker.journal.directory / "receipts.jsonl").read_bytes()
    )

    assert stage_runner.run_stage(worker, _message(command)) == result
    assert worker.turns == 1
    assert worker.leases == 1


def _registered_workspace(worker: FakeWorker) -> None:
    _git(worker.workspace_root, "worktree", "add", "--detach", str(worker.workspace), worker.base)
    receipts = worker.workspace_root / ".stage-receipts"
    receipts.mkdir()
    (receipts / "issue-3853.json").write_text(
        json.dumps(
            {
                "schema": "hi/fleet/stage/workspace/v1",
                "workspaceKey": "issue-3853",
                "generation": 7,
                "baseRevision": worker.base,
            }
        )
    )


def test_real_worker_runs_one_fixture_provider_turn(monkeypatch, tmp_path) -> None:
    """Exercise the admitted worker turn path with the deterministic provider subprocess."""
    source = tmp_path / "source"
    source.mkdir()
    _git(source, "init", "-b", "main")
    _git(source, "config", "user.name", "Stage Test")
    _git(source, "config", "user.email", "stage@example.invalid")
    (source / "README.md").write_text("stage fixture\n")
    _git(source, "add", "README.md")
    _git(source, "commit", "-m", "test: create base revision")
    base = _git(source, "rev-parse", "HEAD")
    root = source / "workspaces"
    root.mkdir()
    workspace = root / "issue-3853"
    workspace.mkdir()
    codex_home = tmp_path / "codex"
    codex_home.mkdir(mode=0o700)
    fixture = Path(__file__).parents[2] / "fixtures" / "fleet_provider.py"
    worker = FleetWorker(
        state_dir=tmp_path / "worker-state",
        workspace_root=root,
        codex_home=codex_home,
        worker_id="worker-a",
        pool_id="local",
        host_id="laptop",
        allocation_id="allocation-a",
        generation=7,
        capacity=1,
        provider_command=[sys.executable, "-u", str(fixture)],
    )
    worker.storage_guard = lambda: None
    worker.execution_guard = lambda _session, _active: None
    monkeypatch.setattr(
        worker, "_job_lease", lambda _session: {"leaseId": "lease-1", "bindingDigest": "digest"}
    )
    calls = _publish(monkeypatch, cast(FakeWorker, worker))
    try:
        worker.start()
        started = worker.handle(
            {
                "schema": "hi/fleet/v1",
                "commandId": "start-stage-session",
                "idempotencyKey": "start-stage-session",
                "generation": 7,
                "targetKind": "sessions",
                "targetId": "session-1",
                "operation": "start",
                "workerId": "worker-a",
                "payload": {
                    "workspace": "issue-3853",
                    "permissions": "fleet",
                    "agentId": "agent-1",
                    "taskId": "task-1",
                    "executionId": "execution-1",
                    "stage": "implementation",
                    "issueRefs": ["HomericIntelligence/Hephaestus#3853"],
                },
            }
        )
        assert started["status"] == "completed"

        command = _command()
        command["baseRevision"] = base
        result = stage_runner.run_stage(worker, _message(command))

        assert result["status"] == "completed", json.dumps(result)
        assert calls["pushes"][0][:2] == ("3853-stage", base)
        assert worker.journal.sessions["session-1"]["outcome"] == "completed"
        assert stage_runner.run_stage(worker, _message(command)) == result
    finally:
        worker.close()


def test_same_generation_dirty_workspace_is_preserved(monkeypatch, harness) -> None:
    """Reattach to the owned generation and classify edits without resetting them."""
    worker, _ = harness
    _registered_workspace(worker)
    (worker.workspace / "keep.txt").write_text("author work\n")
    _publish(monkeypatch, worker)

    result = stage_runner.run_stage(worker, _message(_base_command(worker)))

    assert _receipt(result)["outcome"] == "completed"
    assert "dirty: keep.txt" in _receipt(result)["message"]
    assert "keep.txt" in _receipt(result)["changedPaths"]
    assert (worker.workspace / "keep.txt").read_text() == "author work\n"


@pytest.mark.parametrize(
    ("registration", "reason"),
    [("missing", "workspace_unregistered"), ("generation", "workspace_generation_mismatch")],
)
def test_invalid_workspace_registration_prevents_a_provider_turn(
    monkeypatch, harness, registration: str, reason: str
) -> None:
    """An absent or different-generation sidecar fails closed without a write."""
    worker, _ = harness
    _registered_workspace(worker)
    sidecar = worker.workspace_root / ".stage-receipts" / "issue-3853.json"
    if registration == "missing":
        sidecar.unlink()
    else:
        value = json.loads(sidecar.read_text())
        value["generation"] = 8
        sidecar.write_text(json.dumps(value))
    before = sorted(path.name for path in worker.workspace.iterdir())
    _publish(monkeypatch, worker)

    result = stage_runner.run_stage(worker, _message(_base_command(worker)))

    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == reason
    assert worker.turns == 0
    assert sorted(path.name for path in worker.workspace.iterdir()) == before


def test_clean_reattach_requires_the_admitted_base(monkeypatch, harness) -> None:
    """Do not silently replace a clean workspace that advanced to another revision."""
    worker, _ = harness
    _registered_workspace(worker)
    (worker.workspace / "advanced.txt").write_text("advanced\n")
    _git(worker.workspace, "add", "advanced.txt")
    _git(worker.workspace, "commit", "-m", "test: advance workspace")
    _publish(monkeypatch, worker)

    result = stage_runner.run_stage(worker, _message(_base_command(worker)))

    assert _receipt(result)["reasonCode"] == "clean_reattach_base_mismatch"
    assert worker.turns == 0


def test_prompt_digest_mismatch_has_no_side_effects(harness) -> None:
    """Reject a resolved body that does not match its private reference digest."""
    worker, _ = harness
    command = _base_command(worker)
    message = _message(command)
    message["promptBody"] = "different private text"

    result = stage_runner.run_stage(worker, message)

    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == "prompt_digest_mismatch"
    assert worker.turns == 0
    assert not worker.workspace.exists()
    assert worker.journal.commands == {}


@pytest.mark.parametrize(
    ("test_command", "reason", "exit_code"),
    [
        ([sys.executable, "-c", "raise SystemExit(7)"], "test_failed", 7),
        ([sys.executable, "-c", "import time; time.sleep(2)"], "test_timeout", 124),
    ],
)
def test_test_failures_are_terminal_results(harness, test_command, reason, exit_code) -> None:
    """A configured test owns its failure and timeout outcome without publication."""
    worker, _ = harness
    command = _base_command(worker)
    command["budgets"]["testTimeoutSeconds"] = 1

    result = stage_runner.run_stage(worker, _message(command, test_command=test_command))

    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == reason
    assert _receipt(result)["tests"]["exitCode"] == exit_code
    assert worker.journal.commands[command["idempotencyKey"]]["result"] == result


def test_test_output_limit_is_a_terminal_result(monkeypatch, harness) -> None:
    """Bound captured test output and retain a deterministic failure receipt."""
    worker, _ = harness
    calls = _publish(monkeypatch, worker)
    command = _base_command(worker)
    test_command = [sys.executable, "-c", "print('x' * 65537)"]

    result = stage_runner.run_stage(worker, _message(command, test_command=test_command))

    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == "test_output_limit"
    assert _receipt(result)["tests"]["exitCode"] == 1
    assert worker.journal.commands[command["idempotencyKey"]]["result"] == result
    assert calls == {"commits": [], "pushes": [], "pulls": []}


def test_post_turn_change_limit_is_a_terminal_result(monkeypatch, harness) -> None:
    """Reject an oversized post-turn path set before result-schema validation."""
    worker, _ = harness
    command = _base_command(worker)
    original_status = stage_runner._status
    status_calls = 0

    def status(workspace: Path) -> list[str]:
        nonlocal status_calls
        status_calls += 1
        if status_calls == 1:
            return original_status(workspace)
        return [f"path-{index}.py" for index in range(4097)]

    monkeypatch.setattr(stage_runner, "_status", status)

    result = stage_runner.run_stage(
        worker,
        _message(command, test_command=[sys.executable, "-c", "raise SystemExit(7)"]),
    )

    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == "workspace_change_limit"
    assert worker.journal.commands[command["idempotencyKey"]]["result"] == result


def test_post_turn_malformed_status_is_a_terminal_result(monkeypatch, harness) -> None:
    """Translate malformed porcelain output into a durable terminal failure."""
    worker, _ = harness
    command = _base_command(worker)
    original_parse = parse_porcelain_status
    parse_calls = 0

    def parse(output: str) -> Any:
        nonlocal parse_calls
        parse_calls += 1
        if parse_calls == 1:
            return original_parse(output)
        raise RuntimeError("malformed porcelain status")

    monkeypatch.setattr(stage_runner, "parse_porcelain_status", parse)

    result = stage_runner.run_stage(
        worker,
        _message(command, test_command=[sys.executable, "-c", "raise SystemExit(7)"]),
    )

    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == "workspace_unavailable"
    assert worker.journal.commands[command["idempotencyKey"]]["result"] == result


def test_commit_signing_failure_is_terminal_and_replays(
    monkeypatch, harness, tmp_path: Path
) -> None:
    """Retain a real Git signing failure as one deterministic stage receipt."""
    worker, _ = harness
    command = _base_command(worker)
    real_commit = commit_if_changes
    calls = _publish(monkeypatch, worker)
    monkeypatch.setattr(stage_runner, "commit_if_changes", real_commit)

    def unavailable_message_agent(**kwargs: Any) -> str:
        raise RuntimeError("fixture message agent unavailable")

    monkeypatch.setattr(commit_runtime, "_invoke_git_message_agent", unavailable_message_agent)
    source = worker.workspace_root.parent
    _git(source, "config", "gpg.format", "ssh")
    _git(source, "config", "user.signingkey", str(tmp_path / "missing-ed25519"))

    result = stage_runner.run_stage(worker, _message(command))

    assert result["status"] == "failed"
    assert _receipt(result)["outcome"] == "failed"
    assert _receipt(result)["reasonCode"] == "commit_failed"
    assert worker.journal.commands[command["idempotencyKey"]]["result"] == result
    assert _git(worker.workspace, "rev-parse", "HEAD") == worker.base
    assert calls["pushes"] == []
    assert calls["pulls"] == []

    assert stage_runner.run_stage(worker, _message(command)) == result
    assert worker.turns == 1
    assert calls["pushes"] == []
    assert calls["pulls"] == []


def test_commit_timeout_retains_intent_without_repeating_publication(monkeypatch, harness) -> None:
    """Keep an uncertain commit outcome distinct from a deterministic rejection."""
    worker, _ = harness
    calls = _publish(monkeypatch, worker)

    def timeout(issue: int, worktree: Path, **kwargs: Any) -> str:
        calls["commits"].append((issue, worktree, kwargs))
        raise subprocess.TimeoutExpired(["git", "commit", "-S"], 1)

    monkeypatch.setattr(stage_runner, "commit_if_changes", timeout)
    command = _base_command(worker)

    blocked = stage_runner.run_stage(worker, _message(command))

    assert blocked["status"] == "blocked"
    assert "result" not in worker.journal.commands[command["idempotencyKey"]]
    assert stage_runner.run_stage(worker, _message(command))["receipt"] == {
        "error": "outcome_unknown"
    }
    assert len(calls["commits"]) == 1
    assert calls["pushes"] == []
    assert calls["pulls"] == []


def test_push_rejection_is_failed_without_a_second_push(monkeypatch, harness) -> None:
    """Classify a rejected publication and retain the deterministic result."""
    worker, _ = harness
    calls = _publish(monkeypatch, worker)

    def reject(branch: str, source_sha: str, worktree: Path, *, timeout: int | None = None) -> None:
        calls["pushes"].append((branch, source_sha, worktree, timeout))
        raise subprocess.CalledProcessError(1, ["git", "push"], stderr="rejected")

    monkeypatch.setattr(stage_runner, "publish_branch_if_absent", reject)
    command = _base_command(worker)

    result = stage_runner.run_stage(worker, _message(command))

    assert _receipt(result)["reasonCode"] == "push_rejected"
    assert len(calls["pushes"]) == 1
    assert calls["pulls"] == []
    assert stage_runner.run_stage(worker, _message(command)) == result
    assert len(calls["pushes"]) == 1


def test_pr_rejection_does_not_retry_the_successful_push(monkeypatch, harness) -> None:
    """Keep the pushed revision and report only the PR creation rejection."""
    worker, _ = harness
    calls = _publish(monkeypatch, worker)

    def reject(arguments: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls["pulls"].append((arguments, kwargs))
        raise subprocess.CalledProcessError(1, arguments, stderr="rejected")

    monkeypatch.setattr(stage_runner, "_gh_call", reject)

    result = stage_runner.run_stage(worker, _message(_base_command(worker)))

    assert _receipt(result)["reasonCode"] == "pr_creation_rejected"
    assert len(calls["pushes"]) == 1
    assert len(calls["pulls"]) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("activity", "model_working"),
        ("released", True),
        ("admissionReserved", False),
        ("outcome", "completed"),
        ("allocationId", "other-allocation"),
    ],
)
def test_new_execution_requires_a_claimed_idle_session(harness, field, value) -> None:
    """Reject stale or busy admission without starting another provider turn."""
    worker, _ = harness
    worker.journal.sessions["session-1"][field] = value

    result = stage_runner.run_stage(worker, _message(_base_command(worker)))

    assert _receipt(result)["reasonCode"] == "stage_session_not_ready"
    assert worker.turns == 0
    assert not worker.workspace.exists()


def test_push_timeout_retains_intent_without_repeating_publication(monkeypatch, harness) -> None:
    """An uncertain push outcome remains blocked instead of forcing a second push."""
    worker, _ = harness
    calls = _publish(monkeypatch, worker)

    def timeout(
        branch: str, source_sha: str, worktree: Path, *, timeout: int | None = None
    ) -> None:
        calls["pushes"].append((branch, source_sha, worktree, timeout))
        raise subprocess.TimeoutExpired(["git", "push"], 1)

    monkeypatch.setattr(stage_runner, "publish_branch_if_absent", timeout)
    command = _base_command(worker)

    blocked = stage_runner.run_stage(worker, _message(command))

    assert blocked["status"] == "blocked"
    assert "result" not in worker.journal.commands[command["idempotencyKey"]]
    assert stage_runner.run_stage(worker, _message(command))["receipt"] == {
        "error": "outcome_unknown"
    }
    assert len(calls["pushes"]) == 1


def test_provider_uncertainty_retains_intent_and_replay_does_not_start_a_turn(harness) -> None:
    """An interrupted provider outcome stays blocked until operator reconciliation."""
    worker, _ = harness
    worker.provider_error = True
    command = _base_command(worker)

    blocked = stage_runner.run_stage(worker, _message(command))

    assert blocked["status"] == "blocked"
    assert _receipt(blocked)["reasonCode"] == "provider_unreachable"
    assert "result" not in worker.journal.commands[command["idempotencyKey"]]
    replay = stage_runner.run_stage(worker, _message(command))
    assert replay["status"] == "failed"
    assert replay["receipt"] == {"error": "outcome_unknown"}
    assert worker.turns == 1


def test_nonimplementation_records_a_result_without_publication(monkeypatch, harness) -> None:
    """The landed result contract keeps planning and review publish-free."""
    worker, _ = harness
    session = worker.journal.sessions["session-1"]
    session["stage"] = "planning"
    worker.journal.append("session", session)
    calls = _publish(monkeypatch, worker)
    command = _base_command(worker, stage="planning")

    result = stage_runner.run_stage(worker, _message(command))

    assert _receipt(result)["outcome"] == "blocked"
    assert _receipt(result)["reasonCode"] == "plan_recorded"
    assert _receipt(result)["resultRef"] == command["promptRef"]
    assert calls == {"commits": [], "pushes": [], "pulls": []}


def test_state_layout_matches_existing_writer(monkeypatch, harness) -> None:
    """Reuse the existing journal kinds and keep workspace receipts in their own directory."""
    worker, _ = harness
    _publish(monkeypatch, worker)
    existing = {record["kind"] for record in worker.journal.records}

    stage_runner.run_stage(worker, _message(_base_command(worker)))

    kinds = {record["kind"] for record in worker.journal.records}
    assert kinds - existing <= {"intent", "receipt"}
    assert kinds <= {
        "intent",
        "receipt",
        "session",
        "job",
        "event",
        "runtime",
        "generation",
        "drain",
        "provider",
    }
    assert not (worker.journal.directory / ".stage-receipts").exists()
    assert not (worker.workspace / ".stage-receipts").exists()
    assert (worker.workspace_root / ".stage-receipts" / "issue-3853.json").is_file()


def test_run_stage_cli_dispatch_keeps_the_private_message_together() -> None:
    """The CLI passes the resolved body in the same JSON message, never in argv."""

    class Worker:
        message = None

        def run_stage(self, message: dict[str, Any]) -> dict[str, Any]:
            self.message = message
            return {"status": "completed"}

    worker = Worker()
    message = {"operation": "run-stage", "promptBody": PROMPT, "testCommand": TEST_COMMAND}
    assert worker_cli._dispatch(cast(FleetWorker, worker), message) == {"status": "completed"}
    assert worker.message is message


def test_run_stage_cli_uses_the_stage_deadline(monkeypatch) -> None:
    """The private one-shot attachment allows the admitted turn and test budget."""
    message = {"operation": "run-stage", "budgets": {"deadlineSeconds": 30}}
    monkeypatch.setattr(
        sys,
        "stdin",
        SimpleNamespace(buffer=io.BytesIO(json.dumps(message).encode())),
    )
    captured: dict[str, Any] = {}

    def exchange(state_dir: Path, request: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        captured.update(state_dir=state_dir, request=request, timeout=timeout)
        return {"status": "completed"}

    monkeypatch.setattr(worker_cli, "exchange", exchange)
    args = Namespace(operation="run-stage", state_dir=Path("state"))

    assert worker_cli._attach(args) == 0
    assert captured == {"state_dir": Path("state"), "request": message, "timeout": 35}


def test_run_stage_is_a_worker_operation() -> None:
    """The private attachment can dispatch one admitted stage to the worker."""
    assert callable(getattr(FleetWorker, "run_stage", None))
