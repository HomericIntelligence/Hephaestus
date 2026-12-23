"""Regression coverage for worker stage transition and publication repair."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import hephaestus.fleet.pipeline_stage_runner as stage_module
from hephaestus.fleet.provider import ProviderError
from hephaestus.fleet.worker import FleetWorker
from tests.unit.fleet.test_stage_runner_pipeline import (
    _BASE,
    _BRANCH,
    _HEAD,
    _PROMPT,
    _WORKSPACE_KEY,
    CountingProvider,
    FakeGitOps,
    FakePR,
    FakeStageChannel,
    _completed_process,
    _digest,
    command,
    fake_signing_env_factory,
    inject_final_answer,
    make_runner,
    make_tests_runner,
    make_worker,
    write_receipt,
)

pytestmark = pytest.mark.precommit

_REAL_STAGE_RUNNER = stage_module.StageRunner


@pytest.fixture
def worker(tmp_path: Path) -> Any:
    """Provide one isolated worker with the deterministic provider."""
    instance = make_worker(tmp_path)
    yield instance
    instance.close()


class TransitionGit(FakeGitOps):
    """Model branch, head, cleanliness, and commit transitions."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("porcelain", "")
        super().__init__(**kwargs)
        self.current_head = _BASE
        self.current_branch = "HEAD"
        self.current_ahead = 0

    def _read_scripts(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        if "checkout" in args:
            if "-b" in args:
                self.current_branch = args[args.index("-b") + 1]
            else:
                self.current_branch = "HEAD"
            self.current_head = args[-1]
            self.current_ahead = 0
            return _completed_process(0, "")
        if "fetch" in args:
            return _completed_process(0, "")
        if "rev-parse" in args and "--abbrev-ref" in args:
            return _completed_process(0, self.current_branch)
        if "rev-parse" in args and "HEAD" in args:
            return _completed_process(0, self.current_head)
        if "rev-list" in args and "--count" in args:
            return _completed_process(0, str(self.current_ahead))
        return super()._read_scripts(args)

    def _write_scripts(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
        response = super()._write_scripts(args)
        if response is not None and "commit" in args and response.returncode == 0:
            self.current_head = self.head
            self.current_ahead = 1
            self.porcelain = ""
        return response


def _admitted_session(worker: FleetWorker, **overrides: Any) -> dict[str, Any]:
    workspace = worker.workspace_root / _WORKSPACE_KEY
    workspace.mkdir(parents=True, exist_ok=True)
    session: dict[str, Any] = {
        **worker.identity,
        "sessionId": "stage-admitted",
        "workspace": str(workspace),
        "agentId": "stage-pipeline",
        "taskId": "task-3853",
        "executionId": "execution-1",
        "stage": "pipeline",
        "issueRefs": ["owner/name#3853"],
        "providerThreadId": None,
        "providerTurnId": None,
        "activity": "idle",
        "waitingReason": None,
        "released": False,
        "admissionReserved": True,
        "outcome": None,
    }
    session.update(overrides)
    worker.journal.append("session", session)
    return session


@pytest.mark.parametrize(
    ("field", "first", "changed"),
    [
        ("testsCommand", "pytest first", "pytest changed"),
        ("reservationPaths", ["src/change.py"], ["other.py"]),
        (
            "pullRequest",
            {"number": 9, "headRefName": _BRANCH, "headRefOid": _HEAD},
            {"number": 10, "headRefName": _BRANCH, "headRefOid": _HEAD},
        ),
    ],
    ids=["tests-command", "reservation", "pull-request"],
)
def test_worker_rejects_changed_envelope_for_same_command_id(
    worker: FleetWorker,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    first: Any,
    changed: Any,
) -> None:
    """One command ID cannot replay with different sibling intent."""
    git = TransitionGit(porcelain="?? src/change.py")
    pr = FakePR()

    def runner_factory(worker_arg: FleetWorker, **kwargs: Any) -> stage_module.StageRunner:
        kwargs.setdefault("git", git)
        kwargs.setdefault("pr", pr)
        kwargs.setdefault("tests_runner", make_tests_runner())
        kwargs.setdefault("signing_env_factory", fake_signing_env_factory)
        return _REAL_STAGE_RUNNER(worker_arg, **kwargs)

    monkeypatch.setattr(stage_module, "StageRunner", runner_factory)
    message = {
        "command": command(),
        "prompt": _PROMPT,
        "testsCommand": "pytest initial",
        "reservationPaths": ["src/change.py"],
        "pullRequest": {"number": 9, "headRefName": _BRANCH, "headRefOid": _HEAD},
        field: first,
    }
    initial = stage_module.run_stage(worker, message)
    assert initial["outcome"] == "completed"
    provider = CountingProvider(worker.provider)
    worker.provider = provider  # type: ignore[assignment]

    with pytest.raises(stage_module.StageRefusalError, match="stage_command_conflict"):
        stage_module.run_stage(worker, {**message, field: changed})
    assert provider.turn_starts == []


def test_worker_rejects_unreserved_path_before_any_publication_write(
    worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker enforces the reservation before add, commit, or push."""
    git = TransitionGit(porcelain="?? forbidden.py")
    pr = FakePR()

    def runner_factory(worker_arg: FleetWorker, **kwargs: Any) -> stage_module.StageRunner:
        kwargs.setdefault("git", git)
        kwargs.setdefault("pr", pr)
        kwargs.setdefault("tests_runner", make_tests_runner())
        kwargs.setdefault("signing_env_factory", fake_signing_env_factory)
        return _REAL_STAGE_RUNNER(worker_arg, **kwargs)

    monkeypatch.setattr(stage_module, "StageRunner", runner_factory)
    result = stage_module.run_stage(
        worker,
        {
            "command": command(),
            "prompt": _PROMPT,
            "testsCommand": "pytest tests/unit/fleet",
            "reservationPaths": ["allowed.py"],
        },
    )

    assert result["outcome"] == "failed"
    assert result["reasonCode"] == "stage_reservation_mismatch"
    publication_writes = [
        call for call in git.calls if " add " in call or " commit " in call or " push " in call
    ]
    assert publication_writes == []
    assert pr.calls == []


def test_publication_uses_the_scoped_credential_environment(
    worker: FleetWorker, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Push, verify, and PR creation receive the scoped credential, never logs."""
    token = "scoped-" + "publication-token"
    git = TransitionGit(porcelain="?? src/change.py")
    pr = FakePR()

    def scoped(env: dict[str, str], repository: str) -> dict[str, str]:
        scoped_env = dict(env)
        scoped_env["SCOPED_REPOSITORY"] = repository
        scoped_env["GIT_CONFIG_COUNT"] = "77"
        return scoped_env

    def signing_env() -> dict[str, str]:
        value = fake_signing_env_factory()
        value["GH_TOKEN"] = token
        return value

    monkeypatch.setattr(stage_module, "_scoped_publication_environment", scoped)

    def runner_factory(worker_arg: FleetWorker, **kwargs: Any) -> stage_module.StageRunner:
        kwargs.setdefault("git", git)
        kwargs.setdefault("pr", pr)
        kwargs.setdefault("tests_runner", make_tests_runner())
        kwargs.setdefault("signing_env_factory", signing_env)
        return _REAL_STAGE_RUNNER(worker_arg, **kwargs)

    monkeypatch.setattr(stage_module, "StageRunner", runner_factory)
    result = stage_module.run_stage(
        worker,
        {
            "command": command(),
            "prompt": _PROMPT,
            "testsCommand": "pytest tests/unit/fleet",
            "reservationPaths": ["src/change.py"],
        },
    )

    assert result["outcome"] == "completed"
    remote_calls = [
        (call, env)
        for call, env in zip(git.calls, git.envs, strict=True)
        if " verify-commit " in call or " push " in call
    ]
    assert {call.split()[3] for call, _env in remote_calls} == {"verify-commit", "push"}
    for _call, env in remote_calls:
        assert env["SCOPED_REPOSITORY"] == "owner/name"
        assert env["GIT_CONFIG_COUNT"] == "77"
        assert env["GH_CONFIG_DIR"]
    assert pr.envs
    assert all(env["SCOPED_REPOSITORY"] == "owner/name" for env in pr.envs)
    assert token not in caplog.text


def test_worker_rejects_empty_reservation_before_any_publication_write(
    worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An admitted empty reservation fails closed before add, commit, or push."""
    git = TransitionGit(porcelain="?? src/change.py")
    pr = FakePR()

    def runner_factory(worker_arg: FleetWorker, **kwargs: Any) -> stage_module.StageRunner:
        kwargs.setdefault("git", git)
        kwargs.setdefault("pr", pr)
        kwargs.setdefault("tests_runner", make_tests_runner())
        kwargs.setdefault("signing_env_factory", fake_signing_env_factory)
        return _REAL_STAGE_RUNNER(worker_arg, **kwargs)

    monkeypatch.setattr(stage_module, "StageRunner", runner_factory)
    result = stage_module.run_stage(
        worker,
        {
            "command": command(),
            "prompt": _PROMPT,
            "testsCommand": "pytest tests/unit/fleet",
            "reservationPaths": [],
        },
    )

    assert result["outcome"] == "failed"
    assert result["reasonCode"] == "stage_reservation_empty"
    publication_writes = [
        call for call in git.calls if " add " in call or " commit " in call or " push " in call
    ]
    assert publication_writes == []
    assert pr.calls == []


def test_partial_containment_configuration_fails_closed(worker: FleetWorker) -> None:
    """One containment component is not an explicit plain-mode admission."""
    worker.environment_registry = object()  # type: ignore[assignment]
    runner = make_runner(worker, TransitionGit(), FakePR())

    with pytest.raises(stage_module.StageRefusalError, match="pipeline_containment_required"):
        runner.run(command(), _PROMPT)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"outcome": "completed"}, "stage_session_not_idle"),
        ({"activity": "model_working"}, "stage_session_not_idle"),
        ({"admissionReserved": False}, "stage_session_not_admitted"),
        ({"issueRefs": ["owner/name#999"]}, "stage_session_issue_mismatch"),
    ],
    ids=["terminal-outcome", "active-thread", "unreserved", "wrong-issue"],
)
def test_admitted_session_requires_idle_matching_reservation(
    worker: FleetWorker, overrides: dict[str, Any], reason: str
) -> None:
    """A previous outcome, active turn, wrong issue, or lost reservation is rejected."""
    admitted = _admitted_session(worker, **overrides)
    runner = make_runner(worker, TransitionGit(), FakePR())

    with pytest.raises(stage_module.StageRefusalError, match=reason):
        runner.run(command(), _PROMPT, target_id=admitted["sessionId"])


def test_stage_bootstraps_thread_when_start_thread_has_no_rollout(
    worker: FleetWorker,
) -> None:
    """A fresh start thread without a rollout falls back to a stage thread."""
    admitted = _admitted_session(worker)
    started = worker.provider.request("thread/start", {"cwd": admitted["workspace"]})
    start_thread_id = started["thread"]["id"]
    admitted["providerThreadId"] = start_thread_id
    worker.journal.append("session", admitted)

    class RejectResume(CountingProvider):
        def __init__(self, provider: Any) -> None:
            super().__init__(provider)
            self.resume_attempts = 0

        def request(self, method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
            if method == "thread/resume":
                self.resume_attempts += 1
                raise ProviderError(
                    "provider_rejected_request",
                    rpc_error={
                        "code": -32600,
                        "message": f"no rollout found for thread id {start_thread_id}",
                    },
                )
            return super().request(method, params, **kwargs)

    provider = RejectResume(worker.provider)
    worker.provider = provider  # type: ignore[assignment]
    plan_prompt = "Plan the issue"
    worker.provider.request(
        "fixture/message",
        {
            "message": {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-2",
                    "turnId": "turn-1",
                    "item": {
                        "id": "item-final",
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "delivery": None,
                        "text": "Plan body",
                    },
                },
            }
        },
    )
    runner = make_runner(
        worker, TransitionGit(), FakePR(), tests_command=None, object_channel=FakeStageChannel()
    )
    result = runner.run(
        command(
            commandId="command-plan",
            idempotencyKey="intent-plan",
            stage="planning",
            branch=None,
            promptSha256=_digest(plan_prompt.encode()),
        ),
        plan_prompt,
        target_id=admitted["sessionId"],
    )
    assert result["outcome"] == "completed"
    assert provider.resume_attempts == 1
    session = worker.journal.sessions[admitted["sessionId"]]
    assert session["providerThreadId"] == "thread-2"
    assert provider.turn_starts[0]["threadId"] == "thread-2"


def test_pipeline_transitions_share_workspace_and_resume_idle_thread(
    worker: FleetWorker,
) -> None:
    """Planning, implementation, and review use explicit Git and session transitions."""
    admitted = _admitted_session(worker)
    git = TransitionGit()
    provider = CountingProvider(worker.provider)
    worker.provider = provider  # type: ignore[assignment]
    starts: list[str] = []
    original_request = provider.request

    def record_request(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method in {"thread/start", "thread/resume"}:
            starts.append(method)
        return original_request(method, params, **kwargs)

    provider.request = record_request  # type: ignore[method-assign]
    runner = make_runner(worker, git, FakePR(), tests_command=None)
    plan_prompt = "Plan the implementation"
    inject_final_answer(worker, "Plan body")
    plan = runner.run(
        command(
            commandId="command-plan",
            idempotencyKey="intent-plan",
            stage="planning",
            branch=None,
            promptSha256=_digest(plan_prompt.encode()),
        ),
        plan_prompt,
        target_id=admitted["sessionId"],
    )
    assert plan["outcome"] == "completed"

    implementation_runner = make_runner(worker, git, FakePR())
    git.porcelain = "?? src/change.py"
    implementation = implementation_runner.run(
        command(commandId="command-impl", idempotencyKey="intent-impl"),
        _PROMPT,
        target_id=admitted["sessionId"],
    )
    assert implementation["outcome"] == "completed"

    review_runner = make_runner(worker, git, FakePR(), tests_command=None)
    review_prompt = "Review the exact head"
    worker.provider.request(
        "fixture/message",
        {
            "message": {
                "method": "item/completed",
                "params": {
                    "threadId": "thread-1",
                    "turnId": "turn-3",
                    "item": {
                        "id": "review-final",
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "delivery": None,
                        "text": "Findings body",
                    },
                },
            }
        },
    )
    review = review_runner.run(
        command(
            commandId="command-review",
            idempotencyKey="intent-review",
            stage="pr_review",
            branch=_BRANCH,
            baseRevision=_HEAD,
            promptSha256=_digest(review_prompt.encode()),
        ),
        review_prompt,
        target_id=admitted["sessionId"],
    )

    assert review["outcome"] == "completed"
    assert review["headRevision"] == _HEAD
    assert starts == ["thread/start", "thread/resume", "thread/resume"]
    assert len(provider.turn_starts) == 3
    joined = "\n".join(git.calls)
    assert f"checkout -b {_BRANCH} {_BASE}" in joined
    assert f"fetch --no-tags https://github.com/owner/name.git {_HEAD}" in joined
    assert f"checkout --detach {_HEAD}" in joined
    session = worker.journal.sessions[admitted["sessionId"]]
    assert session["activity"] == "idle"
    assert session["outcome"] is None
    assert session["providerTurnId"] is None


def test_runtime_only_workspace_survives_clone(worker: FleetWorker) -> None:
    """Cloning into a runtime-only workspace preserves its private runtime state."""

    class RealisticCloneGit(TransitionGit):
        def _read_scripts(self, args: list[str]) -> subprocess.CompletedProcess[str] | None:
            if args[:2] == ["git", "clone"]:
                destination = Path(args[-1])
                if destination.exists() and any(destination.iterdir()):
                    return _completed_process(128, "", "destination is not empty")
                destination.mkdir(parents=True)
                (destination / ".git").mkdir()
                (destination / "README.md").write_text("base", encoding="utf-8")
                return _completed_process(0, "")
            return super()._read_scripts(args)

    workspace = worker.workspace_root / _WORKSPACE_KEY
    runtime = workspace / ".fleet-runtime"
    runtime.mkdir(parents=True)
    marker = runtime / "lease.json"
    marker.write_text("keep me", encoding="utf-8")
    git = RealisticCloneGit(porcelain="?? src/change.py")

    result = make_runner(worker, git, FakePR()).run(command(), _PROMPT)

    assert result["outcome"] == "completed"
    assert marker.read_text(encoding="utf-8") == "keep me"


def test_terminal_push_failure_recovers_without_new_turn_or_tests(
    worker: FleetWorker,
) -> None:
    """A durable committed terminal failure enters publication recovery on replay."""
    git = TransitionGit(porcelain="?? src/change.py", push_ok=False)
    pr = FakePR()
    tests_calls: list[str] = []

    def tests_runner(command: str, workspace: Path, timeout: float) -> Any:
        tests_calls.append(command)
        return make_tests_runner()(command, workspace, timeout)

    provider = CountingProvider(worker.provider)
    worker.provider = provider  # type: ignore[assignment]
    first = make_runner(worker, git, pr, tests_runner=tests_runner).run(command(), _PROMPT)
    assert first["reasonCode"] == "push_rejected"
    assert git.current_ahead == 1

    git.push_ok = True
    second = make_runner(worker, git, pr, tests_runner=tests_runner).run(command(), _PROMPT)

    assert second["outcome"] == "completed"
    assert len(provider.turn_starts) == 1
    assert len(tests_calls) == 1
    assert second["tests"] == first["tests"]


def test_clean_ahead_tree_without_receipt_head_fails_closed(worker: FleetWorker) -> None:
    """A clean ahead tree alone never proves this command committed the head."""
    command_value = command()
    workspace = worker.workspace_root / _WORKSPACE_KEY
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("unknown", encoding="utf-8")
    write_receipt(worker, _WORKSPACE_KEY, command_id=command_value["commandId"])
    git = TransitionGit()
    git.current_head = _HEAD
    git.current_branch = _BRANCH
    git.current_ahead = 1
    provider = CountingProvider(worker.provider)
    worker.provider = provider  # type: ignore[assignment]

    result = make_runner(worker, git, FakePR()).run(command_value, _PROMPT)

    assert result["outcome"] == "failed"
    assert result["reasonCode"] == "workspace_commit_unproven"
    assert provider.turn_starts == []
    assert not any(" push " in call for call in git.calls)


def test_receipt_read_error_is_not_missing_receipt(worker: FleetWorker) -> None:
    """Corrupt durable evidence fails closed instead of authorizing a fresh clone."""
    path = write_receipt(worker, _WORKSPACE_KEY)
    path.write_text("not-json", encoding="utf-8")
    runner = make_runner(worker, TransitionGit(), FakePR())

    with pytest.raises(stage_module.StageRefusalError, match="workspace_receipt_invalid"):
        runner._read_receipt(command())


def test_receipt_write_failure_retains_previous_evidence(
    worker: FleetWorker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Atomic replacement leaves the prior durable receipt intact on failure."""
    path = write_receipt(worker, _WORKSPACE_KEY, head=_HEAD, publication="pushed")
    previous = path.read_bytes()
    runner = make_runner(worker, TransitionGit(), FakePR())

    def fail_replace(self: Path, target: Path) -> Path:
        raise OSError("injected replace failure")

    monkeypatch.setattr(Path, "replace", fail_replace)
    with pytest.raises(stage_module.StageRefusalError, match="workspace_receipt_write_failed"):
        runner._write_receipt(command(), head="e" * 40, publication="published")
    assert path.read_bytes() == previous


def test_recovery_preserves_durable_test_evidence(worker: FleetWorker) -> None:
    """Recovered publication retains the tests that preceded the commit."""
    command_value = command()
    workspace = worker.workspace_root / _WORKSPACE_KEY
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("committed", encoding="utf-8")
    tests = {
        "commandDigest": _digest(b"pytest focused"),
        "exitCode": 0,
        "durationSeconds": 42,
        "summaryDigest": _digest(b"passed"),
    }
    path = write_receipt(
        worker,
        _WORKSPACE_KEY,
        command_id=command_value["commandId"],
        head=_HEAD,
        publication="pushed",
    )
    receipt = json.loads(path.read_text(encoding="utf-8"))
    receipt["tests"] = tests
    path.write_text(json.dumps(receipt), encoding="utf-8")
    git = TransitionGit()
    git.current_head = _HEAD
    git.current_branch = _BRANCH
    git.current_ahead = 1
    provider = CountingProvider(worker.provider)
    worker.provider = provider  # type: ignore[assignment]

    result = make_runner(worker, git, FakePR(), tests_runner=make_tests_runner()).run(
        command_value, _PROMPT
    )

    assert result["outcome"] == "completed"
    assert result["tests"] == tests
    assert provider.turn_starts == []


def test_pr_readback_error_never_becomes_another_create(worker: FleetWorker) -> None:
    """A failed PR readback is not authoritative absence."""

    class ReadbackFailurePR(FakePR):
        def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append(list(args))
            if "list" in args:
                return _completed_process(1, "", "readback unavailable")
            return _completed_process(0, f"{self.url}\n")

    git = TransitionGit(porcelain="?? src/change.py")
    pr = ReadbackFailurePR()
    result = make_runner(worker, git, pr).run(command(), _PROMPT)

    assert result["outcome"] == "failed"
    assert result["reasonCode"] == "pr_readback_failed"
    assert not any("create" in call for call in pr.calls)


def test_existing_pr_with_foreign_head_is_refused(worker: FleetWorker) -> None:
    """Recovery cannot adopt a same-branch PR that names another head."""

    class ForeignHeadPR(FakePR):
        def __call__(self, args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            self.calls.append(list(args))
            if "list" in args:
                payload = [
                    {
                        "number": 9,
                        "url": "https://github.com/owner/name/pull/9",
                        "headRefName": _BRANCH,
                        "headRefOid": "e" * 40,
                    }
                ]
                return _completed_process(0, json.dumps(payload))
            return _completed_process(0, f"{self.url}\n")

    git = TransitionGit(porcelain="?? src/change.py")
    pr = ForeignHeadPR()
    result = make_runner(worker, git, pr).run(command(), _PROMPT)

    assert result["outcome"] == "failed"
    assert result["reasonCode"] == "pr_head_mismatch"
    assert not any("create" in call for call in pr.calls)


def test_scoped_git_credential_helper_uses_gh_for_exact_repository(tmp_path: Path) -> None:
    """A real git credential fill reaches controlled gh, never a global helper."""
    configure = getattr(stage_module, "_scoped_publication_environment", None)
    assert callable(configure), "repository-scoped publication credentials are missing"
    git = shutil.which("git")
    assert git is not None, "the test host must provide git"
    gh_dir = tmp_path / "bin"
    gh_dir.mkdir()
    gh = gh_dir / "gh"
    log = tmp_path / "gh-call.json"
    gh.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "payload = sys.stdin.read()\n"
        "with open(os.environ['FAKE_GH_LOG'], 'w', encoding='utf-8') as stream:\n"
        "    json.dump({'argv': sys.argv[1:], 'input': payload}, stream)\n"
        "if sys.argv[1:] == ['auth', 'git-credential', 'get']:\n"
        "    print('username=scoped-user')\n"
        "    print('password=controlled-test-credential')\n",
        encoding="utf-8",
    )
    gh.chmod(0o700)
    env = {
        "PATH": f"{gh_dir}{os.pathsep}{os.defpath}",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GH_TOKEN": "not-used-by-controlled-double",
        "FAKE_GH_LOG": str(log),
    }

    configured = configure(env, "owner/name")
    completed = subprocess.run(
        [git, "credential", "fill"],
        cwd=tmp_path,
        env=configured,
        input="protocol=https\nhost=github.com\npath=owner/name.git\n\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )

    assert completed.returncode == 0, completed.stderr
    assert "username=scoped-user" in completed.stdout
    call = json.loads(log.read_text(encoding="utf-8"))
    assert call["argv"] == ["auth", "git-credential", "get"]
    assert "path=owner/name.git" in call["input"]
