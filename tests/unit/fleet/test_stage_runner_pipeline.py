"""Exercise one admitted stage through the worker-owned execution boundary."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hephaestus.fleet.pipeline_stage_runner import (
    StageRefusalError,
    StageRunner,
    StageTestOutcome,
)
from hephaestus.fleet.stage_contract import (
    RESULT_SCHEMA,
    STAGE_SCHEMA,
    bind_result,
    digest,
    envelope_digest,
)
from hephaestus.fleet.worker import FleetWorker

pytestmark = pytest.mark.precommit
FIXTURE = Path(__file__).parents[2] / "fixtures" / "fleet_provider.py"
_PROMPT = "Deploy the stage runner"
_BASE = "a" * 40
_HEAD = "c" * 40
_WORKSPACE_KEY = "workspace-3853"
_BRANCH = "3853-stage-runner"


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _completed_process(
    returncode: int, stdout: str, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def command(**overrides: Any) -> dict[str, Any]:
    """Build one valid control-to-worker stage command."""
    value: dict[str, Any] = {
        "schema": STAGE_SCHEMA,
        "commandId": "command-0001",
        "idempotencyKey": "intent-1",
        "generation": 1,
        "repository": "owner/name",
        "issue": 3853,
        "stage": "implementation",
        "planSha256": None,
        "baseRevision": _BASE,
        "branch": _BRANCH,
        "workspaceKey": _WORKSPACE_KEY,
        "promptRef": "b" * 32,
        "promptSha256": _digest(_PROMPT.encode()),
        "budgets": {"deadlineSeconds": 300, "testTimeoutSeconds": 120, "maxTurns": 40},
        "assignment": {
            "workerId": "worker-a",
            "poolId": "local",
            "host": "laptop",
            "allocationId": None,
            "generation": 1,
        },
    }
    value.update(overrides)
    return value


class FakeGitOps:
    """Scriptable git boundary injected into the stage runner."""

    def __init__(
        self,
        *,
        porcelain: str = "?? src/change.py",
        head: str = _HEAD,
        branch: str = _BRANCH,
        ahead: int = 0,
        url: str = "git@github.com:owner/name.git",
        diff_paths: list[str] | None = None,
        clone_ok: bool = True,
        commit_ok: bool = True,
        verify_ok: bool = True,
        push_ok: bool = True,
        add_ok: bool = True,
    ) -> None:
        self.calls: list[str] = []
        self.envs: list[dict[str, str]] = []
        self.porcelain = porcelain
        self.head = head
        self.branch = branch
        self.ahead = ahead
        self.url = url
        self.diff_paths = diff_paths if diff_paths is not None else ["src/change.py"]
        self.clone_ok = clone_ok
        self.commit_ok = commit_ok
        self.verify_ok = verify_ok
        self.push_ok = push_ok
        self.add_ok = add_ok

    def __call__(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        """Record the call and return a scripted response."""
        joined = " ".join(str(value) for value in args)
        self.calls.append(joined)
        self.envs.append(dict(env))
        return self._respond(args)

    def _respond(self, args: list[str]) -> subprocess.CompletedProcess[str]:
        """Answer the scripted git invocation."""
        responses = self._script(args)
        if responses is None:
            raise AssertionError(f"unhandled git call: {args}")
        return responses

    def _script(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        reading = self._read_scripts(args)
        if reading is not None:
            return reading
        return self._write_scripts(args)

    def _read_scripts(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if args[:2] == ["git", "clone"]:
            return _completed_process(0 if self.clone_ok else 1, "")
        if "checkout" in args:
            return _completed_process(0, "")
        if "status" in args and "--porcelain" in args:
            return _completed_process(0, self.porcelain)
        if "rev-parse" in args and "--abbrev-ref" in args:
            return _completed_process(0, self.branch)
        if "rev-parse" in args and "HEAD" in args:
            return _completed_process(0, self.head)
        if "rev-list" in args and "--count" in args:
            return _completed_process(0, str(self.ahead))
        if "remote" in args and "get-url" in args:
            return _completed_process(0, self.url)
        if "diff" in args:
            return _completed_process(0, "\n".join(self.diff_paths))
        return None

    def _write_scripts(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if "add" in args and "--" in args:
            return _completed_process(0 if self.add_ok else 1, "")
        if "commit" in args:
            return _completed_process(
                0 if self.commit_ok else 1, "[3853-stage-runner abc1234] subject"
            )
        if "verify-commit" in args:
            return _completed_process(0 if self.verify_ok else 1, "")
        if "push" in args:
            return _completed_process(0 if self.push_ok else 1, "")
        return None


def make_tests_runner(
    exit_code: int = 0, duration: float = 42.0, summary: str = "tests passed"
) -> Any:
    """Build a fake test runner returning a fixed outcome."""

    def runner(command: str, workspace: Path, timeout: float) -> StageTestOutcome:
        return StageTestOutcome(
            command=command, exit_code=exit_code, duration_seconds=duration, summary=summary
        )

    return runner


class CountingProvider:
    """Count turn/start calls so tests can assert one contained turn."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider
        self.turn_starts: list[dict[str, Any]] = []

    def request(self, method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        """Forward to the provider and count one turn/start."""
        if method == "turn/start":
            self.turn_starts.append(params)
        return self._provider.request(method, params, **kwargs)

    @property
    def failed(self) -> bool:
        return self._provider.failed

    def __getattr__(self, name: str) -> Any:
        """Forward attribute access to the provider."""
        return getattr(self._provider, name)


class FakeStageChannel:
    """Synthetic sync stage-object channel recording every write."""

    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []

    def write(
        self,
        *,
        reference: str,
        body: bytes,
        sha256: str,
        request_id: str,
        timeout: float | None = None,
    ) -> Any:
        self.writes.append(
            {"reference": reference, "body": body, "sha256": sha256, "request_id": request_id}
        )
        return SimpleNamespace(duplicate=False)

    def read(self, *, reference: str, sha256: str, consumer: str) -> bytes:
        raise NotImplementedError("tests never read through the runner")


class FakePR:
    """Returns a pull-request receipt; records gh arguments."""

    def __init__(
        self,
        *,
        number: int = 2023,
        url: str = "https://github.com/owner/name/pull/2023",
        fail: bool = False,
    ) -> None:
        self.number = number
        self.url = url
        self.fail = fail
        self.calls: list[list[str]] = []
        self.envs: list[dict[str, str]] = []

    def __call__(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        """Record and answer the pull-request creation call."""
        self.calls.append(list(args))
        self.envs.append(dict(env))
        if self.fail:
            return _completed_process(1, "", "gh pr create failed")
        return _completed_process(0, f"{self.url}\n")


def fake_signing_env_factory() -> dict[str, str]:
    """Return a complete, stable signing environment."""
    return {
        "SSH_AUTH_SOCK": "/tmp/fake-ssh-auth.sock",
        "GIT_CONFIG_COUNT": "1",
        "HOME": "/tmp/fake-home",
        "PATH": os.environ.get("PATH", os.defpath),
        "GH_TOKEN": "scoped-test-token",
    }


def make_runner(worker: FleetWorker, git: FakeGitOps, pr: FakePR, **kwargs: Any) -> StageRunner:
    """Build a runner with scripted git/gh/tests boundaries."""
    kwargs.setdefault("tests_command", "pytest tests/unit/fleet/test_stage_runner.py")
    kwargs.setdefault("git", git)
    kwargs.setdefault("pr", pr)
    kwargs.setdefault("tests_runner", make_tests_runner())
    kwargs.setdefault("signing_env_factory", fake_signing_env_factory)
    kwargs.setdefault("pr_base", "main")
    kwargs.setdefault("reservation_paths", ("src/change.py",))
    kwargs.setdefault("object_channel", FakeStageChannel())
    return StageRunner(worker, **kwargs)


def make_worker(tmp_path: Path) -> FleetWorker:
    """Create a hermetic worker with a synthetic provider and private state."""
    root = tmp_path / "workspaces"
    root.mkdir()
    codex_home = tmp_path / "codex"
    codex_home.mkdir(mode=0o700)
    instance = FleetWorker(
        state_dir=tmp_path / "state",
        workspace_root=root,
        codex_home=codex_home,
        worker_id="worker-a",
        pool_id="local",
        host_id="laptop",
        generation=1,
        capacity=1,
        provider_command=[sys.executable, "-u", str(FIXTURE)],
    )
    instance.storage_guard = lambda: None
    instance.execution_guard = lambda _session, _active: None
    instance.start()
    return instance


@pytest.fixture
def worker(tmp_path: Path) -> Any:
    """Provide one hermetic worker and close it cleanly."""
    instance = make_worker(tmp_path)
    yield instance
    instance.close()


def write_receipt(worker: FleetWorker, workspace_key: str, **kwargs: Any) -> Path:
    """Pre-write a workspace generation receipt."""
    directory = Path(worker.journal.directory) / "stage-workspaces"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{workspace_key}.json"
    value = {
        "commandId": kwargs.get("command_id", "command-prior"),
        "generation": kwargs.get("generation", 1),
        "baseRevision": kwargs.get("base_revision", _BASE),
        "stage": kwargs.get("stage", "implementation"),
    }
    if kwargs.get("head") is not None:
        value["head"] = kwargs["head"]
    if kwargs.get("publication") is not None:
        value["publication"] = kwargs["publication"]
    path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


def inject_final_answer(worker: FleetWorker, text: str) -> None:
    """Deliver a final-answer agent message into the next turn."""
    worker.provider.request(
        "fixture/message",
        {
            "message": {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-1",
                    "item": {
                        "id": "item-final",
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "delivery": None,
                        "text": text,
                    },
                },
            }
        },
    )


def _channel_writes(runner: StageRunner) -> list[dict[str, Any]]:
    channel = runner.object_channel
    assert isinstance(channel, FakeStageChannel)
    return channel.writes


class TestFreshWorkspace:
    """Fresh workspaces clone at the base revision and publish."""

    def test_fresh_workspace_runs_turn_tests_and_publishes(self, worker: FleetWorker) -> None:
        git = FakeGitOps(head="d" * 40, diff_paths=["hephaestus/fleet/stage_runner.py"])
        pr = FakePR(number=2023, url="https://github.com/owner/name/pull/2023")
        runner = make_runner(worker, git, pr)
        result = runner.run(command(), _PROMPT)

        assert result["schema"] == RESULT_SCHEMA
        assert result["outcome"] == "completed"
        assert result["stage"] == "implementation"
        assert result["headRevision"] == "d" * 40
        assert result["branch"] == _BRANCH
        assert result["pullRequest"] == {
            "number": 2023,
            "url": "https://github.com/owner/name/pull/2023",
        }
        assert result["changedPaths"] == ["hephaestus/fleet/stage_runner.py"]
        assert result["tests"]["exitCode"] == 0
        assert result["baseRevision"] == _BASE
        assert result["workspaceKey"] == _WORKSPACE_KEY
        assert len(worker.journal.sessions) == 1
        joined = "\n".join(git.calls)
        assert "git clone" in joined
        assert "checkout -b 3853-stage-runner" in joined
        receipt_path = Path(worker.journal.directory) / "stage-workspaces" / "workspace-3853.json"
        assert receipt_path.exists()

    def test_configured_test_command_does_not_invoke_a_shell(
        self, worker: FleetWorker, tmp_path: Path
    ) -> None:
        """Shell operators in a configured command cannot create side effects."""
        marker = tmp_path / "shell-command-created-this-file"
        runner = make_runner(
            worker,
            FakeGitOps(),
            FakePR(),
            tests_command=f"{sys.executable} -c 'print(\"tests passed\")' ; touch {marker}",
            tests_runner=None,
        )

        result = runner.run(command(), _PROMPT)

        assert result["outcome"] == "completed"
        assert not marker.exists()

    def test_run_stage_module_function_runs_the_full_flow(
        self, worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The private CLI shape reaches the full flow through the module function."""
        from hephaestus.fleet.pipeline_stage_runner import run_stage as module_run_stage

        git = FakeGitOps()
        pr = FakePR()
        channel = FakeStageChannel()
        worker.provider = CountingProvider(worker.provider)  # type: ignore[assignment]

        def runner_factory(worker_arg: FleetWorker, **kwargs: Any) -> StageRunner:
            kwargs.setdefault("git", git)
            kwargs.setdefault("pr", pr)
            kwargs.setdefault("object_channel", channel)
            kwargs.setdefault("tests_runner", make_tests_runner())
            kwargs.setdefault("signing_env_factory", fake_signing_env_factory)
            return StageRunner(worker_arg, **kwargs)

        monkeypatch.setattr("hephaestus.fleet.pipeline_stage_runner.StageRunner", runner_factory)
        result = module_run_stage(
            worker,
            {
                "command": command(),
                "prompt": _PROMPT,
                "testsCommand": "pytest tests/unit/fleet",
                "reservationPaths": ["src/change.py"],
            },
            object_channel=channel,
        )
        assert result["outcome"] == "completed"
        assert len(channel.writes) == 0  # implementation writes no evidence body

    def test_runs_no_republish_on_replay(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        first = runner.run(command(), _PROMPT)
        calls_after_first = git.calls[:]
        pr_calls_after_first = pr.calls[:]
        second = runner.run(command(), _PROMPT)
        assert second == first
        assert git.calls == calls_after_first
        assert pr.calls == pr_calls_after_first


class TestReattach:
    """Reattaching workspaces reuse the tree and refuse stale generations."""

    def test_reattach_same_generation_reuses_workspace(self, worker: FleetWorker) -> None:
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("existing work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY)
        git = FakeGitOps(porcelain="?? src/new.py", branch=_BRANCH, ahead=0)
        pr = FakePR()
        runner = make_runner(worker, git, pr, reservation_paths=("src/new.py",))
        result = runner.run(command(), _PROMPT)
        joined = "\n".join(git.calls)
        assert "git clone" not in joined
        assert result["outcome"] == "completed"
        assert result["branch"] == _BRANCH

    def test_reattach_with_different_generation_refused(self, worker: FleetWorker) -> None:
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("existing work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY, generation=2)
        records_before = len(worker.journal.records)
        session_count_before = len(worker.journal.sessions)
        runner = make_runner(worker, FakeGitOps(), FakePR())
        with pytest.raises(StageRefusalError, match="workspace_generation_mismatch"):
            runner.run(command(), _PROMPT)
        assert len(worker.journal.records) == records_before
        assert len(worker.journal.sessions) == session_count_before


class TestDirtyTree:
    """Dirty work is kept, classified, and never reset."""

    def test_dirty_tree_is_preserved_without_reset(self, worker: FleetWorker) -> None:
        git = FakeGitOps(
            porcelain=" M existing.py\n?? new.py",
            diff_paths=["existing.py", "new.py"],
        )
        pr = FakePR()
        runner = make_runner(worker, git, pr, reservation_paths=("existing.py", "new.py"))
        result = runner.run(command(), _PROMPT)
        joined = "\n".join(git.calls)
        assert "reset" not in joined
        assert "checkout -f" not in joined
        assert result["outcome"] == "completed"
        assert result["changedPaths"] == ["existing.py", "new.py"]


class TestPromptDigest:
    """The prompt must match promptSha256 before any effect."""

    def test_digest_mismatch_fails_before_provider(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        runner = make_runner(worker, git, FakePR())
        sessions_before = len(worker.journal.sessions)
        records_before = len(worker.journal.records)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        with pytest.raises(StageRefusalError, match="prompt_digest_mismatch"):
            runner.run(command(), "WRONG-PROMPT")
        assert provider.turn_starts == []
        assert len(worker.journal.records) == records_before
        assert len(worker.journal.sessions) == sessions_before


class TestIdempotencyOnReplay:
    """A repeated commandId returns the recorded result, never a second turn."""

    def test_repeated_command_returns_recorded_result(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        first = runner.run(command(), _PROMPT)
        assert len(provider.turn_starts) == 1
        second = runner.run(command(), _PROMPT)
        assert second == first
        assert len(provider.turn_starts) == 1


class TestOneProviderTurn:
    """Exactly one contained turn per stage."""

    def test_turn_start_is_called_exactly_once_per_run(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        runner.run(command(), _PROMPT)
        assert len(provider.turn_starts) == 1


class TestPublicationFailures:
    """Publication failures map to failed results with reason codes."""

    def test_test_failure_maps_to_failed_result(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(
            worker, git, pr, tests_runner=make_tests_runner(exit_code=1, summary="1 failure")
        )
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "test_failed"
        joined = "\n".join(git.calls)
        assert "verify-commit" not in joined
        assert "push" not in joined

    def test_push_rejection_maps_to_failed_result(self, worker: FleetWorker) -> None:
        git = FakeGitOps(push_ok=False)
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "push_rejected"
        assert result["headRevision"] == _HEAD
        assert pr.calls == []

    def test_pr_failure_maps_to_failed_result(self, worker: FleetWorker) -> None:
        git = FakeGitOps()

        class FailingCreatePR(FakePR):
            def __call__(
                self,
                args,
                *,
                cwd,
                env,
                timeout,
            ) -> Any:
                self.calls.append(list(args))
                if "list" in args:
                    return _completed_process(0, "[]")
                return _completed_process(1, "", "gh pr create failed")

        pr = FailingCreatePR()
        runner = make_runner(worker, git, pr)
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "pr_create_failed"

    def test_no_changes_maps_to_failed_result(self, worker: FleetWorker) -> None:
        git = FakeGitOps(porcelain="")
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "no_changes"


class TestSigningPreflight:
    """Signing must precede the provider turn and must not arm auto-merge."""

    def test_signing_failure_fails_before_provider_turn(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        runner = make_runner(
            worker,
            git,
            FakePR(),
            signing_env_factory=lambda: (_ for _ in ()).throw(
                StageRefusalError("signing_key_unavailable")
            ),
        )
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "signing_preflight_failed"
        assert provider.turn_starts == []

    def test_pr_creation_never_arms_auto_merge(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        runner.run(command(), _PROMPT)
        for call in pr.calls:
            assert "--auto" not in call
            assert "--label" not in call


class TestRecovery:
    """Committed-but-unpushed recovery publishes without a new provider turn."""

    def test_committed_but_unpushed_recovery_skips_turn(self, worker: FleetWorker) -> None:
        command_value = command()
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("prior work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY, command_id=command_value["commandId"], head="d" * 40)
        git = FakeGitOps(
            porcelain="",
            head="d" * 40,
            branch=_BRANCH,
            ahead=1,
            diff_paths=["src/change.py"],
        )
        pr = FakePR(number=2024, url="https://github.com/owner/name/pull/2024")
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        result = runner.run(command(), _PROMPT)
        assert provider.turn_starts == []
        assert result["outcome"] == "completed"
        assert result["headRevision"] == "d" * 40
        assert result["pullRequest"]["number"] == 2024
        joined = "\n".join(git.calls)
        assert "git clone" not in joined
        assert "verify-commit" in joined


class TestUncertainIntentRecovery:
    """A stranded intent recovers committed-but-unpushed work with zero turns."""

    def test_uncertain_intent_recovers_committed_state(self, worker: FleetWorker) -> None:
        command_value = command()
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("prior work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY, command_id=command_value["commandId"], head="d" * 40)
        git = FakeGitOps(
            porcelain="", head="d" * 40, branch=_BRANCH, ahead=1, diff_paths=["src/change.py"]
        )
        pr = FakePR(number=2024, url="https://github.com/owner/name/pull/2024")
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        # Seed the stranded intent — the crash happens after the durable intent is written.
        assert (
            worker.journal.begin(
                command_value,
                digest=envelope_digest(
                    command_value,
                    tests_command="pytest tests/unit/fleet/test_stage_runner.py",
                    target_id=None,
                    reservation_paths=("src/change.py",),
                ),
            )
            is None
        )

        result = runner.run(command_value, _PROMPT)

        assert result["outcome"] == "completed"
        assert result["stage"] == "implementation"
        assert result["headRevision"] == "d" * 40
        assert result["branch"] == _BRANCH
        assert result["pullRequest"]["number"] == 2024
        assert provider.turn_starts == []
        joined = "\n".join(git.calls)
        assert "verify-commit" in joined
        assert "push" in joined
        recorded = worker.journal.commands[command_value["idempotencyKey"]]["result"]
        assert recorded == result
        # one readback probe plus one create; never a second create
        assert sum(1 for call in pr.calls if "create" in call) == 1
        # a replay of the same command cannot publish again
        calls_before_replay = pr.calls[:]
        replay = runner.run(command_value, _PROMPT)
        assert replay == result
        assert pr.calls == calls_before_replay

    def test_uncertain_intent_without_committed_state_stays_blocked(
        self, worker: FleetWorker
    ) -> None:
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("prior work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY)
        git = FakeGitOps(porcelain="?? src/new.py", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        command_value = command()
        assert (
            worker.journal.begin(
                command_value,
                digest=envelope_digest(
                    command_value,
                    tests_command="pytest tests/unit/fleet/test_stage_runner.py",
                    target_id=None,
                    reservation_paths=("src/change.py",),
                ),
            )
            is None
        )

        result = runner.run(command_value, _PROMPT)

        assert result["outcome"] == "blocked"
        assert result["reasonCode"] == "outcome_unknown"
        assert provider.turn_starts == []
        assert pr.calls == []
        recorded = worker.journal.commands[command_value["idempotencyKey"]]["result"]
        assert recorded == result

    def test_failed_terminal_result_is_not_replayed_as_a_new_attempt(
        self, worker: FleetWorker
    ) -> None:
        git = FakeGitOps(push_ok=False)
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]

        first = runner.run(command(), _PROMPT)
        assert first["outcome"] == "failed"
        assert first["reasonCode"] == "push_rejected"
        assert len(provider.turn_starts) == 1

        second = runner.run(command(), _PROMPT)
        assert second == first
        assert len(provider.turn_starts) == 1
        # A failed terminal replay re-attempts publication recovery and may
        # append readback/verify calls without re-running the turn.
        assert pr.calls == []


class TestPlanningAndReview:
    """Planning and review complete with content references, nothing published."""

    def test_planning_result_round_trips_through_local_spool(
        self, worker: FleetWorker, tmp_path: Path
    ) -> None:
        from hephaestus.fleet.object_channel import LocalStageObjectChannel

        spool = tmp_path / "spool"
        spool.mkdir(mode=0o700)
        spool.chmod(0o700)
        channel = LocalStageObjectChannel(spool)
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(
            worker,
            git,
            pr,
            tests_command=None,
            object_channel=channel,
        )
        planning_prompt = "Plan the implementation"
        body_text = "Plan body for local spool"
        inject_final_answer(worker, body_text)
        planning_command = command(
            stage="planning",
            branch=None,
            promptSha256=_digest(planning_prompt.encode()),
        )
        result = runner.run(planning_command, planning_prompt)

        binding = bind_result(planning_command, result)
        body = body_text.encode()
        body_digest = _digest(body)
        assert result["outcome"] == "completed"
        assert result["resultRef"] == body_digest[:32]
        assert result["sha256"] == digest(
            {key: value for key, value in result.items() if key != "sha256"}
        )
        assert result["sha256"] != body_digest
        assert binding["resultRef"] == result["resultRef"]
        assert (
            channel.read(
                reference=result["resultRef"],
                sha256=body_digest,
                consumer="control-reader",
            )
            == body
        )

    def test_planning_returns_completed_result_ref(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(
            worker,
            git,
            pr,
            tests_command=None,
        )
        planning_prompt = "Plan the implementation"
        inject_final_answer(worker, "Plan body")
        result = runner.run(
            command(stage="planning", branch=None, promptSha256=_digest(planning_prompt.encode())),
            planning_prompt,
        )
        # a replay of the same command never re-publishes the body
        replay = runner.run(
            command(stage="planning", branch=None, promptSha256=_digest(planning_prompt.encode())),
            planning_prompt,
        )
        assert replay == result
        writes = _channel_writes(runner)
        assert len(writes) == 1
        assert writes[0]["reference"] == _digest(b"Plan body")[:32]
        assert writes[0]["sha256"] == _digest(b"Plan body")
        assert writes[0]["request_id"] == "command-0001"
        assert writes[0]["body"] == b"Plan body"
        assert result["resultRef"] == writes[0]["reference"]
        assert result["outcome"] == "completed"
        assert result["stage"] == "planning"
        assert result["resultRef"] is not None
        assert result["headRevision"] is None
        assert result["branch"] is None
        assert result["pullRequest"] is None
        assert result["changedPaths"] == []
        assert result["tests"] is None
        joined = "\n".join(git.calls)
        assert "commit" not in joined
        assert "push" not in joined
        assert pr.calls == []
        assert result["schema"] == RESULT_SCHEMA
        assert result["sha256"] == digest(
            {key: value for key, value in result.items() if key != "sha256"}
        )
        binding = bind_result(
            command(
                stage="planning",
                branch=None,
                promptSha256=_digest(planning_prompt.encode()),
            ),
            result,
        )
        assert binding["resultRef"] == result["resultRef"]

    def test_pr_review_detached_read_only_no_publication(self, worker: FleetWorker) -> None:
        git = FakeGitOps(head="d" * 40, branch="HEAD")
        pr = FakePR()
        runner = make_runner(worker, git, pr, tests_command=None)
        review_prompt = "Review the pull request head"
        inject_final_answer(worker, "Findings body")
        result = runner.run(
            command(stage="pr_review", branch=None, promptSha256=_digest(review_prompt.encode())),
            review_prompt,
        )
        writes = _channel_writes(runner)
        assert len(writes) == 1
        assert writes[0]["reference"] == _digest(b"Findings body")[:32]
        assert writes[0]["sha256"] == _digest(b"Findings body")
        assert writes[0]["request_id"] == "command-0001"
        assert writes[0]["body"] == b"Findings body"
        assert result["resultRef"] == writes[0]["reference"]
        assert result["outcome"] == "completed"
        assert result["stage"] == "pr_review"
        assert result["resultRef"] is not None
        assert result["headRevision"] == "d" * 40
        assert result["pullRequest"] is None
        assert result["tests"] is None
        joined = "\n".join(git.calls)
        assert "commit" not in joined
        assert "push" not in joined
        assert pr.calls == []
        thread_start_body = worker.provider.request(
            "fixture/last-request", {"method": "thread/start"}
        )
        assert thread_start_body is not None
        read_only_filesystem = (
            thread_start_body.get("config", {})
            .get("permissions", {})
            .get("fleet", {})
            .get("filesystem", {})
        )
        workspace_key_path = str(worker.workspace_root / "workspace-3853")
        assert read_only_filesystem.get(workspace_key_path) == "read"
        binding = bind_result(
            command(
                stage="pr_review",
                branch=None,
                promptSha256=_digest(review_prompt.encode()),
            ),
            result,
        )
        assert binding["resultRef"] == result["resultRef"]


class TestResultPublicationWithoutChannel:
    """A missing stage-object channel refuses the publication path."""

    def test_planning_without_channel_fails_without_publication(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr, tests_command=None, object_channel=None)
        planning_prompt = "Plan the implementation"
        inject_final_answer(worker, "Plan body")
        result = runner.run(
            command(stage="planning", branch=None, promptSha256=_digest(planning_prompt.encode())),
            planning_prompt,
        )
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "evidence_channel_unavailable"
        assert result["resultRef"] is None


class TestJournalIntent:
    """The journal records the intent before any workspace or provider effect."""

    def test_intent_is_recorded_before_effects(self, worker: FleetWorker) -> None:
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        record_count = len(worker.journal.records)
        result = runner.run(command(), _PROMPT)
        assert len(worker.journal.records) >= record_count + 2
        assert result["outcome"] == "completed"


def test_run_stage_module_function_requires_command() -> None:
    """A run-stage message without a command is refused at the boundary."""
    from typing import Any, cast

    from hephaestus.fleet.pipeline_stage_runner import run_stage as module_run_stage

    with pytest.raises(StageRefusalError, match="run_stage_command_missing"):
        module_run_stage(cast(Any, object()), {})


class TestAdmittedAdmission:
    """Pre-effect admission: the command's identity and lease are established first."""

    def test_implementation_requires_tests_command(self, worker: FleetWorker) -> None:
        """An implementation is never complete without the configured tests."""
        git = FakeGitOps()
        runner = make_runner(worker, git, FakePR(), tests_command=None)
        sessions_before = len(worker.journal.sessions)
        records_before = len(worker.journal.records)
        with pytest.raises(StageRefusalError, match="tests_command_required"):
            runner.run(command(), _PROMPT)
        assert git.calls == []
        assert len(worker.journal.sessions) == sessions_before
        assert len(worker.journal.records) == records_before

    def test_session_records_admitted_identity(self, worker: FleetWorker) -> None:
        """The session is derived from the admitted command, never fabricated."""
        git = FakeGitOps()
        pr = FakePR()
        runner = make_runner(worker, git, pr, tests_command=None)
        planning_prompt = "Plan the implementation"
        inject_final_answer(worker, "Plan body")
        result = runner.run(
            command(stage="planning", branch=None, promptSha256=_digest(planning_prompt.encode())),
            planning_prompt,
        )
        assert result["outcome"] == "completed"
        session = next(iter(worker.journal.sessions.values()))
        assert session["workerId"] == "worker-a"
        assert session["poolId"] == "local"
        assert session["hostId"] == "laptop"
        assert session["generation"] == 1
        assert session["sessionId"] == "stage-command-0001"
        assert session["executionId"] == "exec-command-0001"
        assert session["stage"] == "planning"
        assert session["lease"] is None  # plain worker: no containment lease fabricated

    def test_contained_worker_without_admitted_session_refuses_before_effects(
        self, worker: FleetWorker
    ) -> None:
        """A contained worker never fabricates a stage session."""
        git = FakeGitOps()

        worker.environment_registry = object()  # type: ignore[assignment]
        worker.containment_supervisor = object()  # type: ignore[assignment]

        runner = make_runner(worker, git, FakePR())
        sessions_before = len(worker.journal.sessions)
        with pytest.raises(StageRefusalError, match="stage_session_not_admitted"):
            runner.run(command(), _PROMPT)
        assert git.calls == []
        assert len(worker.journal.sessions) == sessions_before

    def test_contained_worker_with_unbound_lease_refuses_before_effects(
        self, worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An admitted session that cannot bind a lease fails closed."""
        git = FakeGitOps()

        worker.environment_registry = object()  # type: ignore[assignment]
        worker.containment_supervisor = object()  # type: ignore[assignment]
        workspace = worker.workspace_root / _WORKSPACE_KEY
        workspace.mkdir(parents=True)

        def reject_lease(_session: dict[str, Any]) -> dict[str, Any]:
            raise ValueError("pipeline_containment_required")

        monkeypatch.setattr(worker, "_job_lease", reject_lease)

        admitted = {
            "workerId": "worker-a",
            "poolId": "local",
            "hostId": "laptop",
            "allocationId": None,
            "generation": 1,
            "sessionId": "stage-admitted",
            "workspace": str(workspace),
            "agentId": "agent-1",
            "taskId": "task-3853",
            "executionId": "execution-1",
            "stage": "implementation",
            "issueRefs": ["owner/name#3853"],
            "providerThreadId": None,
            "providerTurnId": None,
            "activity": "unknown",
            "waitingReason": None,
            "released": False,
            "admissionReserved": True,
            "outcome": None,
        }
        worker.journal.append("session", admitted)

        runner = make_runner(worker, git, FakePR())
        sessions_before = len(worker.journal.sessions)
        with pytest.raises(StageRefusalError, match="lease_not_admitted"):
            runner.run(command(), _PROMPT, target_id="stage-admitted")
        assert git.calls == []
        assert len(worker.journal.sessions) == sessions_before

    @pytest.mark.parametrize("stage", ["planning", "implementation", "pr_review"])
    def test_pipeline_admitted_session_binds_every_stage(
        self,
        worker: FleetWorker,
        monkeypatch: pytest.MonkeyPatch,
        stage: str,
    ) -> None:
        """One real pipeline-scoped lease admits every stage on that worker."""
        worker.environment_registry = object()  # type: ignore[assignment]
        worker.containment_supervisor = object()  # type: ignore[assignment]
        workspace = worker.workspace_root / _WORKSPACE_KEY
        workspace.mkdir(parents=True)
        lease = {"leaseId": "1" * 32, "bindingDigest": "a" * 64}
        monkeypatch.setattr(worker, "_job_lease", lambda _session: lease)
        admitted = {
            "workerId": "worker-a",
            "poolId": "local",
            "hostId": "laptop",
            "allocationId": None,
            "generation": 1,
            "sessionId": "stage-admitted",
            "workspace": str(workspace),
            "agentId": "stage-pipeline",
            "taskId": "task-3853",
            "executionId": "execution-1",
            "stage": "pipeline",
            "issueRefs": ["owner/name#3853"],
            "providerThreadId": None,
            "providerTurnId": None,
            "activity": "unknown",
            "waitingReason": None,
            "released": False,
            "admissionReserved": True,
            "outcome": None,
        }
        worker.journal.append("session", admitted)
        runner = make_runner(worker, FakeGitOps(), FakePR())

        bound = runner._establish_session(command(stage=stage), workspace, "stage-admitted")

        assert bound["sessionId"] == "stage-admitted"
        assert bound["stage"] == "pipeline"
        assert bound["lease"] == lease


class TestPublicationEvidence:
    """The receipt records committed head and publication state for recovery."""

    def test_receipt_records_committed_head_and_publication_state(
        self, worker: FleetWorker
    ) -> None:
        git = FakeGitOps(head="d" * 40, diff_paths=["src/change.py"])
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "completed"
        receipt_dir = Path(worker.journal.directory) / "stage-workspaces"
        receipt_path = receipt_dir / f"{_WORKSPACE_KEY}.json"
        receipt = json.loads(receipt_path.read_text())
        assert receipt["commandId"] == "command-0001"
        assert receipt["head"] == "d" * 40
        assert receipt["publication"] == "published"

    def test_recovery_with_foreign_commit_is_refused(self, worker: FleetWorker) -> None:
        """Committed work owned by another command is never published."""
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("foreign work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY, command_id="command-prior", head="d" * 40)
        git = FakeGitOps(porcelain="", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "workspace_commit_foreign"
        assert provider.turn_starts == []
        assert pr.calls == []

    def test_recovery_with_head_mismatch_is_refused(self, worker: FleetWorker) -> None:
        """A receipt-recorded head that no longer matches is not published."""
        command_value = command()
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir()
        (ws_dir / "README.md").write_text("committed work", encoding="utf-8")
        write_receipt(worker, _WORKSPACE_KEY, command_id=command_value["commandId"], head="e" * 40)
        git = FakeGitOps(porcelain="", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = FakePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]
        result = runner.run(command_value, _PROMPT)
        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "workspace_commit_foreign"
        assert provider.turn_starts == []
        assert pr.calls == []

    def test_pr_create_reuses_existing_pr(self, worker: FleetWorker) -> None:
        """A push that already created a PR never re-creates it."""

        class ExistingPR(FakePR):
            def __call__(self, args, *, cwd, env, timeout) -> Any:
                self.calls.append(list(args))
                if "list" in args:
                    return _completed_process(
                        0,
                        '[{"number": 9, "url": "https://github.com/owner/name/pull/9"}]',
                    )
                raise AssertionError("an existing PR is not re-created")

        git = FakeGitOps(head="d" * 40, diff_paths=["src/change.py"])
        pr = ExistingPR()
        runner = make_runner(worker, git, pr)
        result = runner.run(command(), _PROMPT)
        assert result["outcome"] == "completed"
        assert result["pullRequest"] == {
            "number": 9,
            "url": "https://github.com/owner/name/pull/9",
        }


class TestExactHeadReview:
    """The PR review checks out the exact reviewed head, detached and read-only."""

    def test_pr_review_checks_out_exact_head_detached(self, worker: FleetWorker) -> None:
        git = FakeGitOps(head="d" * 40, branch="HEAD")
        pr = FakePR()
        runner = make_runner(worker, git, pr, tests_command=None)
        review_prompt = "Review the pull request head"
        inject_final_answer(worker, "Findings body")
        result = runner.run(
            command(stage="pr_review", branch=None, promptSha256=_digest(review_prompt.encode())),
            review_prompt,
        )
        assert result["outcome"] == "completed"
        assert result["headRevision"] == "d" * 40
        joined = "\n".join(git.calls)
        assert "checkout --detach" in joined
        assert "a" * 40 in joined  # the exact reviewed head
        assert "checkout -b" not in joined

    def test_pr_review_filesystem_is_read_only(self, worker: FleetWorker) -> None:
        git = FakeGitOps(head="d" * 40, branch="HEAD")
        pr = FakePR()
        runner = make_runner(worker, git, pr, tests_command=None)
        review_prompt = "Review the pull request head"
        inject_final_answer(worker, "Findings body")
        result = runner.run(
            command(stage="pr_review", branch=None, promptSha256=_digest(review_prompt.encode())),
            review_prompt,
        )
        assert result["outcome"] == "completed"
        thread_start_body = worker.provider.request(
            "fixture/last-request", {"method": "thread/start"}
        )
        config = thread_start_body.get("config", {})
        fleet_profile = config.get("permissions", {}).get("fleet", {})
        filesystem = fleet_profile.get("filesystem", {})
        assert filesystem
        for key, value in filesystem.items():
            assert value != "write", f"workspace key {key!r} must not be writable"
        workspace_key_path = str(worker.workspace_root / "workspace-3853")
        assert filesystem.get(workspace_key_path) == "read"


class TestPushedRecovery:
    """Crash-after-push/before-PR: the pushed state is recovered in place."""

    def _seed_pushed_state(
        self, worker: FleetWorker, command_value: dict[str, Any], head: str
    ) -> Path:
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir(parents=True)
        (ws_dir / "README.md").write_text("committed work", encoding="utf-8")
        write_receipt(
            worker,
            _WORKSPACE_KEY,
            command_id=command_value["commandId"],
            head=head,
            publication="pushed",
        )
        assert (
            worker.journal.begin(
                command_value,
                digest=envelope_digest(
                    command_value,
                    tests_command="pytest tests/unit/fleet/test_stage_runner.py",
                    target_id=None,
                    reservation_paths=("src/change.py",),
                ),
            )
            is None
        )
        return ws_dir

    def test_pushed_receipt_replay_reuses_existing_pr(self, worker: FleetWorker) -> None:
        """A pushed head with an existing PR is reused, never re-created."""

        class ReusePR(FakePR):
            def __call__(self, args, *, cwd, env, timeout) -> Any:
                self.calls.append(list(args))
                if "list" in args:
                    return _completed_process(
                        0, '[{"number": 9, "url": "https://github.com/owner/name/pull/9"}]'
                    )
                raise AssertionError("an existing PR is never re-created")

        command_value = command()
        self._seed_pushed_state(worker, command_value, "d" * 40)
        git = FakeGitOps(porcelain="", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = ReusePR()
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]

        result = runner.run(command_value, _PROMPT)

        assert result["outcome"] == "completed"
        assert result["headRevision"] == "d" * 40
        assert result["branch"] == _BRANCH
        assert result["pullRequest"] == {
            "number": 9,
            "url": "https://github.com/owner/name/pull/9",
        }
        assert provider.turn_starts == []
        joined = "\n".join(git.calls)
        assert "push origin" not in joined
        assert "commit -s" not in joined
        assert "verify-commit" in joined
        receipt_path = (
            Path(worker.journal.directory) / "stage-workspaces" / f"{_WORKSPACE_KEY}.json"
        )
        receipt = json.loads(receipt_path.read_text())
        assert receipt["head"] == "d" * 40
        assert receipt["publication"] == "published"

    def test_pushed_receipt_replay_creates_pr_when_absent(self, worker: FleetWorker) -> None:
        """A pushed head without a PR is committed or closed idempotently."""
        command_value = command()
        self._seed_pushed_state(worker, command_value, "d" * 40)
        git = FakeGitOps(porcelain="", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = FakePR(number=2024, url="https://github.com/owner/name/pull/2024")
        runner = make_runner(worker, git, pr)
        provider = CountingProvider(worker.provider)
        worker.provider = provider  # type: ignore[assignment]

        result = runner.run(command_value, _PROMPT)

        assert result["outcome"] == "completed"
        assert result["headRevision"] == "d" * 40
        assert result["pullRequest"] == {
            "number": 2024,
            "url": "https://github.com/owner/name/pull/2024",
        }
        assert provider.turn_starts == []
        joined = "\n".join(git.calls)
        assert "push origin" not in joined
        assert "verify-commit" in joined
        assert sum(1 for call in pr.calls if "create" in call) == 1

    def test_pushed_receipt_replay_refuses_head_mismatch(self, worker: FleetWorker) -> None:
        """A recorded head that no longer matches stays refused."""
        command_value = command()
        self._seed_pushed_state(worker, command_value, "e" * 40)
        git = FakeGitOps(porcelain="", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = FakePR()
        runner = make_runner(worker, git, pr)

        result = runner.run(command_value, _PROMPT)

        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "workspace_commit_foreign"
        assert pr.calls == []

    def test_pushed_receipt_replay_refuses_foreign_commit(self, worker: FleetWorker) -> None:
        """A workspace owned by another command is never published."""
        command_value = command()
        ws_dir = worker.workspace_root / _WORKSPACE_KEY
        ws_dir.mkdir(parents=True)
        (ws_dir / "README.md").write_text("foreign work", encoding="utf-8")
        write_receipt(
            worker,
            _WORKSPACE_KEY,
            command_id="command-prior",
            head="d" * 40,
            publication="pushed",
        )
        assert (
            worker.journal.begin(
                command_value,
                digest=envelope_digest(
                    command_value,
                    tests_command="pytest tests/unit/fleet/test_stage_runner.py",
                    target_id=None,
                    reservation_paths=("src/change.py",),
                ),
            )
            is None
        )
        git = FakeGitOps(porcelain="", head="d" * 40, branch=_BRANCH, ahead=1)
        pr = FakePR()
        runner = make_runner(worker, git, pr)

        result = runner.run(command_value, _PROMPT)

        assert result["outcome"] == "failed"
        assert result["reasonCode"] == "workspace_commit_foreign"
        assert pr.calls == []
