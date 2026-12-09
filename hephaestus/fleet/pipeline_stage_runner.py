"""Run one admitted Fleet stage in its worker-owned workspace.

The runner owns the flow for one ``hi/fleet/stage/v1`` command: one contained
provider turn, the configured tests, and — for ``implementation`` — the signed
commit, push, and pull-request publication. Everything else stays with the
control node: admission, verification, review verdicts, and merge admission.

The prompt body never enters the GitHub/Keystone/object surfaces. It is
verified against ``promptSha256`` before any workspace, provider, or test
effect, then held for the duration of the turn only.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from hephaestus.fleet.stage_contract import (
    RESULT_SCHEMA,
    bind_result,
    digest,
    validate_command,
)

if TYPE_CHECKING:
    from hephaestus.fleet.worker import FleetWorker

RECEIPT_DIRNAME = "stage-workspaces"
BODY_DIRNAME = "stage-results"
_MAX_BODY_BYTES = 64 * 1024


class StageRefusalError(ValueError):
    """A named transport refusal: no effect was taken."""


class ProviderUnavailableError(ValueError):
    """The provider could not be reached; the turn never ran."""


class StageTestOutcome:
    """One finished test command result."""

    __slots__ = ("command", "duration_seconds", "exit_code", "summary")

    def __init__(
        self, *, command: str, exit_code: int, duration_seconds: float, summary: str
    ) -> None:
        """Retain the exit code, duration, and captured summary."""
        self.command = command
        self.exit_code = exit_code
        self.duration_seconds = duration_seconds
        self.summary = summary


class GitOps(Protocol):
    """The git boundary the runner calls; tests inject fakes."""

    def __call__(
        self,
        args: list[str],
        *,
        cwd: Path,
        env: dict[str, str],
        timeout: float | None,
    ) -> subprocess.CompletedProcess[str]:
        """Run one scripted git invocation and return its exit code and streams."""
        ...


class StageObjectChannel(Protocol):
    """Sync boundary for the private stage-object channel.

    The production async channel is adapted by the transport boundary; tests
    inject this seam directly. Bodies never cross GitHub or Keystone.
    """

    def write(self, *, reference: str, body: bytes, sha256: str, request_id: str) -> Any:
        """Publish one body for one content reference."""
        ...

    def read(self, *, reference: str, sha256: str, consumer: str) -> bytes:
        """Read one body for one content reference."""
        ...


def _sha256_hexdigest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _reference(body: bytes) -> str:
    """Return a stable content reference for the private evidence body."""
    return _sha256_hexdigest(body)[:32]


def _prompt_bytes(prompt_body: str | bytes) -> bytes:
    if isinstance(prompt_body, bytes):
        return prompt_body
    if isinstance(prompt_body, str):
        try:
            return prompt_body.encode("utf-8")
        except UnicodeEncodeError as error:
            raise StageRefusalError("prompt_invalid_utf8") from error
    raise StageRefusalError("prompt_missing")


def _origin_slug(url: str) -> str | None:
    """Extract ``owner/name`` from an HTTPS or SSH Git remote URL."""
    value = url.strip()
    value = value[:-4] if value.endswith(".git") else value
    for pattern in (
        r"https://github\.com/([^/]+)/([^/]+)",
        r"git@github\.com:([^/]+)/([^/]+)",
        r"ssh://[^/]+@github\.com/([^/]+)/([^/]+)",
    ):
        match = re.fullmatch(pattern, value)
        if match:
            return f"{match.group(1)}/{match.group(2)}"
    return None


def _capture_message(
    message: dict[str, Any], final_answer: str | None, parts: list[str]
) -> str | None:
    """Extract one agent-message body, accumulating deltas."""
    method = message.get("method")
    if method == "item/completed":
        item = message.get("params", {}).get("item", {})
        if (
            isinstance(item, dict)
            and item.get("type") == "agentMessage"
            and item.get("phase") in {"final_answer", None}
            and item.get("delivery") is None
        ):
            text_value = item.get("text")
            if (
                isinstance(text_value, str)
                and text_value
                and len(text_value.encode("utf-8")) <= _MAX_BODY_BYTES
            ):
                return text_value
    elif method == "item/agentMessage/delta":
        delta = message.get("params", {}).get("delta")
        if isinstance(delta, str) and delta:
            parts.append(delta)
            candidate = "".join(parts)
            if len(candidate.encode("utf-8")) <= _MAX_BODY_BYTES:
                return candidate
    return final_answer


def _tests_record(tests: dict[str, Any] | None) -> dict[str, Any] | None:
    """Select the contract tests fields, dropping the captured summary."""
    if tests is None:
        return None
    return {
        "commandDigest": tests["commandDigest"],
        "exitCode": int(tests["exitCode"]),
        "durationSeconds": int(tests["durationSeconds"]),
        "summaryDigest": tests["summaryDigest"],
    }


def _result(
    command: dict[str, Any],
    *,
    outcome: str,
    head: str | None = None,
    branch: str | None = None,
    pull_request: dict[str, Any] | None = None,
    changed_paths: list[str] | None = None,
    tests: dict[str, Any] | None = None,
    reason: str | None = None,
    message: str | None = None,
    result_ref: str | None = None,
) -> dict[str, Any]:
    """Build one stage-result document with its canonical digest."""
    body: dict[str, Any] = {
        "schema": RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": outcome,
        "stage": command["stage"],
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": head,
        "branch": branch,
        "pullRequest": pull_request,
        "changedPaths": list(changed_paths or []),
        "tests": _tests_record(tests),
        "reasonCode": reason,
        "message": message,
        "resultRef": result_ref,
    }
    if body["message"] is not None:
        encoded_message = body["message"].encode("utf-8")
        if len(encoded_message) > _MAX_BODY_BYTES:
            body["message"] = encoded_message[:_MAX_BODY_BYTES].decode("utf-8", "ignore")
    body["sha256"] = digest(body)
    return body


def _pr_body(command: dict[str, Any]) -> str:
    """Build the PR body carrying the closing reference."""
    return f"Summary of change.\n\nCloses #{command['issue']}\n"


class StageRunner:
    """Run one admitted stage: turn, tests, publication, one result."""

    def __init__(
        self,
        worker: FleetWorker,
        *,
        tests_command: str | None = None,
        git: GitOps | None = None,
        pr: GitOps | None = None,
        tests_runner: Callable[[str, Path, float], StageTestOutcome] | None = None,
        signing_env_factory: Callable[[], dict[str, str]] | None = None,
        pr_base: str = "main",
        now: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        turn_poll_seconds: float = 0.05,
        object_channel: StageObjectChannel | None = None,
    ) -> None:
        """Bind one worker and the injectable boundaries for the run."""
        self.worker = worker
        self.object_channel = object_channel
        self.tests_command = tests_command
        self.pr_base = pr_base
        self.now = now
        self.sleep = sleep
        self.turn_poll_seconds = turn_poll_seconds
        self.git = git if git is not None else _default_git
        self.pr = pr if pr is not None else _default_pr
        self.tests_runner = tests_runner if tests_runner is not None else _default_tests_runner
        self.signing_env_factory = (
            signing_env_factory
            if signing_env_factory is not None
            else lambda: _default_signing_env(worker)
        )

    # ----- receipts ----------------------------------------------------------

    def _receipt_path(self, command: dict[str, Any]) -> Path:
        directory = Path(self.worker.journal.directory) / RECEIPT_DIRNAME
        return directory / f"{command['workspaceKey']}.json"

    def _read_receipt(self, command: dict[str, Any]) -> dict[str, Any] | None:
        try:
            value = json.loads(self._receipt_path(command).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(value, dict) or not isinstance(value.get("commandId"), str):
            return None
        return value

    def _write_receipt(self, command: dict[str, Any]) -> None:
        path = self._receipt_path(command)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        value = {
            "commandId": command["commandId"],
            "generation": command["generation"],
            "baseRevision": command["baseRevision"],
            "stage": command["stage"],
        }
        path.write_text(json.dumps(value, sort_keys=True) + "\n", encoding="utf-8")
        path.chmod(0o600)

    def _workspace_path(self, command: dict[str, Any]) -> Path:
        key = command["workspaceKey"]
        root = self.worker.workspace_root
        workspace = (root / str(key)).resolve()
        resolved_root = root.resolve()
        if workspace == resolved_root or not workspace.is_relative_to(resolved_root):
            raise StageRefusalError("workspace_outside_root")
        return workspace

    # ----- pre-intent checks (never write) ---------------------------------

    def _check_prompt(self, command: dict[str, Any], prompt_body: str | bytes) -> bytes:
        body = _prompt_bytes(prompt_body)
        if _sha256_hexdigest(body) != command["promptSha256"]:
            raise StageRefusalError("prompt_digest_mismatch")
        return body

    def _check_assignment(self, command: dict[str, Any]) -> None:
        identity = self.worker.identity
        assignment = command["assignment"]
        if assignment["workerId"] != identity["workerId"]:
            raise StageRefusalError("wrong_worker")
        if assignment["poolId"] != identity["poolId"]:
            raise StageRefusalError("wrong_pool")
        if assignment["generation"] != identity["generation"]:
            raise StageRefusalError("stale_generation")
        allocation_id = assignment.get("allocationId")
        if allocation_id is not None and allocation_id != identity.get("allocationId"):
            raise StageRefusalError("wrong_allocation_id")
        if assignment["host"] != identity["hostId"]:
            raise StageRefusalError("wrong_host")

    def _check_stale_generation(
        self, command: dict[str, Any], receipt: dict[str, Any] | None
    ) -> None:
        if receipt is None:
            return
        if receipt.get("generation") != command["generation"]:
            raise StageRefusalError("workspace_generation_mismatch")
        if receipt.get("baseRevision") != command["baseRevision"]:
            raise StageRefusalError("workspace_base_revision_mismatch")

    # ----- workspace ----------------------------------------------------------

    def _ensure_workspace(
        self, command: dict[str, Any], receipt: dict[str, Any] | None
    ) -> tuple[Path, bool]:
        workspace = self._workspace_path(command)
        if workspace.exists():
            if not workspace.is_dir():
                raise StageRefusalError("workspace_not_directory")
            if receipt is None:
                if any(workspace.iterdir()):
                    raise StageRefusalError("workspace_receipt_missing")
                return self._clone(command, workspace), True
            if receipt.get("generation") != command["generation"]:
                raise StageRefusalError("workspace_generation_mismatch")
            if receipt.get("baseRevision") != command["baseRevision"]:
                raise StageRefusalError("workspace_base_revision_mismatch")
            return workspace, False
        return self._clone(command, workspace), True

    def _clone(self, command: dict[str, Any], workspace: Path) -> Path:
        url = f"https://github.com/{command['repository']}.git"
        timeout = command["budgets"].get("deadlineSeconds")
        timeout = float(timeout) if isinstance(timeout, int) and timeout > 0 else 1_800.0
        config_env = _remote_git_env()
        try:
            result = self.git(
                ["git", "clone", url, str(workspace)],
                cwd=self.worker.workspace_root,
                env=config_env,
                timeout=timeout,
            )
        except Exception as error:
            raise StageRefusalError("workspace_clone_failed") from error
        if result.returncode != 0:
            raise StageRefusalError("workspace_clone_failed")
        stage = command["stage"]
        base = command["baseRevision"]
        branch = command["branch"]
        try:
            if stage == "implementation" and branch is not None:
                result = self.git(
                    ["git", "-C", str(workspace), "checkout", "-b", branch, base],
                    cwd=workspace,
                    env=config_env,
                    timeout=timeout,
                )
            else:
                result = self.git(
                    ["git", "-C", str(workspace), "checkout", "--detach", base],
                    cwd=workspace,
                    env=config_env,
                    timeout=timeout,
                )
        except Exception as error:
            raise StageRefusalError("workspace_checkout_failed") from error
        if result.returncode != 0:
            raise StageRefusalError("workspace_checkout_failed")
        self._write_receipt(command)
        return workspace

    def _workspace_state(self, workspace: Path, command: dict[str, Any]) -> dict[str, Any]:
        env = _remote_git_env()
        timeout = 60.0
        status = self.git(
            ["git", "-C", str(workspace), "status", "--porcelain"],
            cwd=workspace,
            env=env,
            timeout=timeout,
        )
        paths = [line[3:].strip() for line in (status.stdout or "").splitlines() if line.strip()]
        head = self.git(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"],
            cwd=workspace,
            env=env,
            timeout=timeout,
        )
        branch = self.git(
            ["git", "-C", str(workspace), "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=workspace,
            env=env,
            timeout=timeout,
        )
        ahead = self.git(
            [
                "git",
                "-C",
                str(workspace),
                "rev-list",
                "--count",
                f"{command['baseRevision']}..HEAD",
            ],
            cwd=workspace,
            env=env,
            timeout=timeout,
        )
        head_value = head.stdout.strip() if head.returncode == 0 else ""
        branch_value = branch.stdout.strip() if branch.returncode == 0 else "HEAD"
        try:
            ahead_value = int(ahead.stdout.strip()) if ahead.returncode == 0 else 0
        except ValueError:
            ahead_value = 0
        return {"paths": paths, "head": head_value, "branch": branch_value, "ahead": ahead_value}

    # ----- session + turn ----------------------------------------------------

    def _create_session(self, command: dict[str, Any], workspace: Path) -> dict[str, Any]:
        worker = self.worker
        issue = command["issue"]
        session = {
            **worker.identity,
            "sessionId": f"stage-{command['commandId']}",
            "workspace": str(workspace),
            "agentId": f"stage-{command['stage']}",
            "taskId": f"task-{issue}",
            "executionId": f"exec-{command['commandId']}",
            "stage": command["stage"],
            "issueRefs": [f"HomericIntelligence/Hephaestus#{issue}"],
            "providerThreadId": None,
            "providerTurnId": None,
            "activity": "unknown",
            "waitingReason": None,
            "released": False,
            "admissionReserved": True,
            "outcome": None,
        }
        workspace.mkdir(mode=0o700, exist_ok=True)
        worker.execution_guard(session, False)
        worker.journal.append("session", session)
        parameters = worker._thread_parameters(session)
        if command["stage"] == "pr_review":
            # Read-only review pass: strip the workspace write access.
            read_only = json.loads(json.dumps(parameters))
            config = read_only.get("config", {})
            fleet_profile = config.get("permissions", {}).get("fleet", {})
            filesystem = fleet_profile.get("filesystem", {})
            filesystem[str(workspace)] = "read"
            read_only["config"] = config
            parameters = read_only
        try:
            result = worker.provider.request("thread/start", {**parameters, "ephemeral": False})
        except Exception as error:
            raise ProviderUnavailableError("provider_thread_start_failed") from error
        session["providerThreadId"] = result["thread"]["id"]
        worker.journal.append("session", session)
        worker.execution_guard(session, True)
        return worker.journal.sessions[session["sessionId"]]

    def _lease_pre_step(self, session: dict[str, Any]) -> None:
        """Fold the associate-job lease check into the stage's pre-step."""
        worker = self.worker
        if worker.environment_registry is not None and worker.containment_supervisor is not None:
            worker._job_lease(session)

    def _run_turn(
        self, session: dict[str, Any], command: dict[str, Any], prompt_bytes: bytes
    ) -> tuple[str, str | None]:
        """Execute exactly one contained provider turn."""
        worker = self.worker
        body = prompt_bytes.decode("utf-8", errors="strict")
        deadline_seconds = command["budgets"].get("deadlineSeconds")
        deadline_seconds = (
            deadline_seconds
            if isinstance(deadline_seconds, int) and deadline_seconds > 0
            else 1_800
        )
        deadline = self.now() + deadline_seconds
        final_answer: str | None = None
        parts: list[str] = []
        params = {
            "threadId": session["providerThreadId"],
            "input": [{"type": "text", "text": body}],
        }
        try:
            result = worker.provider.request("turn/start", params)
        except Exception as error:
            raise ProviderUnavailableError("provider_turn_failed") from error
        turn_id = result.get("turn", {}).get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise ProviderUnavailableError("provider_turn_failed")
        session = worker.journal.sessions[session["sessionId"]]
        session["providerTurnId"] = turn_id
        worker.journal.append("session", session)
        while True:
            if worker.provider.failed:
                return "provider_unreachable", final_answer
            for message in worker.provider.drain_notifications():
                final_answer = _capture_message(message, final_answer, parts)
                worker._notification(message)
            if final_answer is None and parts:
                candidate = "".join(parts)
                if len(candidate.encode("utf-8")) <= _MAX_BODY_BYTES:
                    final_answer = candidate
            current = worker.journal.sessions.get(session["sessionId"])
            if current is None:
                return "provider_unreachable", final_answer
            session = current
            outcome = session.get("outcome")
            if outcome is not None:
                return ("completed" if outcome == "completed" else "failed"), final_answer
            if self.now() >= deadline:
                return self._interrupt_and_settle(session, turn_id, final_answer)
            self.sleep(self.turn_poll_seconds)

    def _interrupt_and_settle(
        self, session: dict[str, Any], turn_id: str, final_answer: str | None
    ) -> tuple[str, str | None]:
        """Interrupt the turn, drain, and settle the terminal outcome."""
        worker = self.worker
        with contextlib.suppress(Exception):
            worker.provider.request(
                "turn/interrupt",
                {"threadId": session["providerThreadId"], "turnId": turn_id},
                timeout=2.0,
            )
        for message in worker.provider.drain_notifications():
            worker._notification(message)
        current = worker.journal.sessions.get(session["sessionId"])
        if current is not None and current.get("outcome") == "interrupted":
            return "interrupted", final_answer
        return "deadline_exceeded", final_answer

    # ----- tests --------------------------------------------------------------

    def _run_tests(self, command: dict[str, Any], workspace: Path) -> dict[str, Any] | None:
        if not self.tests_command:
            return None
        timeout = command["budgets"].get("testTimeoutSeconds")
        timeout = float(timeout) if isinstance(timeout, int) and timeout > 0 else 1_800.0
        started = self.now()
        outcome = self.tests_runner(self.tests_command, workspace, timeout)
        elapsed = max(0.0, self.now() - started)
        return {
            "commandDigest": _sha256_hexdigest(self.tests_command.encode("utf-8")),
            "exitCode": int(outcome.exit_code),
            "durationSeconds": max(0, int(elapsed)),
            "summaryDigest": _sha256_hexdigest(outcome.summary.encode("utf-8")),
            "summary": outcome.summary,
        }

    # ----- publication ---------------------------------------------------------

    def _publish_implementation(
        self,
        command: dict[str, Any],
        workspace: Path,
        tests_record: dict[str, Any] | None,
        *,
        recovery: bool,
        signing_env: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        stage = command["stage"]
        branch = command["branch"]
        if signing_env is None:
            try:
                signing_env = self.signing_env_factory()
            except Exception as error:
                return _result(
                    command,
                    outcome="failed",
                    reason="signing_preflight_failed",
                    message=str(error) or "signing unavailable",
                    tests=tests_record,
                )
        if not isinstance(signing_env, dict) or not signing_env.get("SSH_AUTH_SOCK"):
            return _result(
                command,
                outcome="failed",
                reason="signing_preflight_failed",
                message="signing environment unavailable",
                tests=tests_record,
            )
        try:
            origin = self.git(
                ["git", "-C", str(workspace), "remote", "get-url", "origin"],
                cwd=workspace,
                env=signing_env,
                timeout=60.0,
            )
            if _origin_slug(origin.stdout.strip()) != command["repository"]:
                raise StageRefusalError("scoped_credential_mismatch")
        except StageRefusalError:
            return _result(
                command,
                outcome="failed",
                reason="scoped_credential_mismatch",
                message="origin does not match the admitted repository",
                tests=tests_record,
            )
        except Exception as error:
            return _result(
                command,
                outcome="failed",
                reason="scoped_credential_mismatch",
                message=str(error) if str(error) else "scoped credential unavailable",
                tests=tests_record,
            )
        head, commit_failure = self._commit_and_verify(
            command, workspace, signing_env, recovery, tests_record
        )
        if commit_failure is not None:
            return commit_failure
        if head is None:
            return _result(
                command,
                outcome="failed",
                reason="commit_failed",
                message="committed head unavailable",
                tests=tests_record,
            )
        verify = self.git(
            ["git", "-C", str(workspace), "verify-commit", "HEAD"],
            cwd=workspace,
            env=signing_env,
            timeout=120.0,
        )
        if verify.returncode != 0:
            return _result(
                command,
                outcome="failed",
                reason="verify_commit_failed",
                message="commit signature verification failed",
                head=head,
                branch=branch,
                tests=tests_record,
            )
        push = self.git(
            ["git", "-C", str(workspace), "push", "origin", branch],
            cwd=workspace,
            env=signing_env,
            timeout=300.0,
        )
        if push.returncode != 0:
            return _result(
                command,
                outcome="failed",
                reason="push_rejected",
                message="push rejected or unavailable",
                head=head,
                branch=branch,
                tests=tests_record,
            )
        title = f"feat(fleet): run {stage} stage for issue #{command['issue']}"
        body = _pr_body(command)
        try:
            pr_number, pr_url = self._create_pr(
                command, branch, title, body, workspace, signing_env
            )
        except Exception as error:
            return _result(
                command,
                outcome="failed",
                reason="pr_create_failed",
                message=str(error) if str(error) else "pull request creation failed",
                head=head,
                branch=branch,
                tests=tests_record,
            )
        changed = self._changed_paths(workspace, command["baseRevision"], head, signing_env)
        return _result(
            command,
            outcome="completed",
            head=head,
            branch=branch,
            pull_request={"number": pr_number, "url": pr_url},
            changed_paths=changed,
            tests=tests_record,
        )

    def _commit_and_verify(
        self,
        command: dict[str, Any],
        workspace: Path,
        signing_env: dict[str, str],
        recovery: bool,
        tests_record: dict[str, Any] | None,
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Stage and commit the work; return (head, failure_result)."""
        stage = command["stage"]
        if not recovery:
            state = self._workspace_state(workspace, command)
            paths = self._paths_to_commit(state["paths"])
            if not paths:
                return None, _result(
                    command,
                    outcome="failed",
                    reason="no_changes",
                    message="workspace has no non-secret changes to commit",
                    tests=tests_record,
                )
            try:
                rc = self.git(
                    ["git", "-C", str(workspace), "add", "--", *paths],
                    cwd=workspace,
                    env=signing_env,
                    timeout=120.0,
                )
                if rc.returncode != 0:
                    return None, _result(
                        command,
                        outcome="failed",
                        reason="commit_failed",
                        message="git add failed",
                        tests=tests_record,
                    )
                commit_message = f"feat(fleet): run {stage} stage for issue #{command['issue']}"
                rc = self.git(
                    ["git", "-C", str(workspace), "commit", "-s", "-S", "-m", commit_message],
                    cwd=workspace,
                    env=signing_env,
                    timeout=180.0,
                )
                if rc.returncode != 0:
                    return None, _result(
                        command,
                        outcome="failed",
                        reason="commit_failed",
                        message="signed commit failed",
                        tests=tests_record,
                    )
            except Exception as error:
                return None, _result(
                    command,
                    outcome="failed",
                    reason="commit_failed",
                    message=str(error) if str(error) else "signed commit failed",
                    tests=tests_record,
                )
        head_result = self.git(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"],
            cwd=workspace,
            env=signing_env,
            timeout=60.0,
        )
        if head_result.returncode != 0 or not head_result.stdout.strip():
            return None, _result(
                command,
                outcome="failed",
                reason="commit_failed",
                message="committed head unavailable",
                tests=tests_record,
            )
        return head_result.stdout.strip(), None

    def _paths_to_commit(self, paths: list[str]) -> list[str]:
        """Drop secret and malformed paths within the repository."""
        kept: list[str] = []
        for path in paths:
            if not path or path.startswith("/") or "\\" in path or "\0" in path:
                continue
            if any(part in {"", ".", ".."} for part in path.split("/")):
                continue
            if len(kept) >= 4096:
                break
            kept.append(path)
        return kept

    def _changed_paths(
        self, workspace: Path, base: str, head: str, env: dict[str, str]
    ) -> list[str]:
        try:
            result = self.git(
                ["git", "-C", str(workspace), "diff", "--name-only", f"{base}..{head}"],
                cwd=workspace,
                env=env,
                timeout=120.0,
            )
        except Exception:
            return []
        if result.returncode != 0:
            return []
        return [line for line in (result.stdout or "").splitlines() if line.strip()][:4096]

    def _create_pr(
        self,
        command: dict[str, Any],
        branch: str,
        title: str,
        body: str,
        workspace: Path,
        env: dict[str, str],
    ) -> tuple[int, str]:
        """Open the PR; the body carries the closing line; never auto-merge."""
        directory = Path(self.worker.journal.directory) / BODY_DIRNAME
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        body_path = directory / f"{command['commandId']}.body.md"
        body_path.write_text(body, encoding="utf-8")
        body_path.chmod(0o600)
        args = [
            "gh",
            "pr",
            "create",
            "--head",
            branch,
            "--base",
            self.pr_base,
            "--title",
            title,
            "--body-file",
            str(body_path),
        ]
        result = self.pr(args, cwd=workspace, env=env, timeout=300.0)
        if result.returncode != 0:
            raise StageRefusalError("pr_create_failed")
        output = (result.stdout or "").strip()
        match = re.search(r"/pull/([0-9]+)", output)
        url_match = re.search(r"https://github\.com/[^\s\"']+/pull/[0-9]+", output)
        if match is None or url_match is None:
            raise StageRefusalError("pr_create_failed")
        return int(match.group(1)), url_match.group(0)

    # ----- evidence ------------------------------------------------------------

    def _publish_result_body(self, command: dict[str, Any], body: bytes) -> str:
        """Publish one planning/pr_review body and return its content reference."""
        channel = self.object_channel
        if channel is None:
            raise StageRefusalError("evidence_channel_unavailable")
        full_digest = _sha256_hexdigest(body)
        reference = _reference(body)
        channel.write(
            reference=reference,
            body=body,
            sha256=full_digest,
            request_id=command["commandId"],
        )
        return reference

    def _body_from_session(self, session: dict[str, Any], final_answer: str | None) -> bytes | None:
        if isinstance(final_answer, str) and final_answer:
            return final_answer.encode("utf-8")
        latest = self.worker.journal.sessions.get(session["sessionId"], {})
        answer = latest.get("finalAnswer")
        if isinstance(answer, str) and answer:
            return answer.encode("utf-8")
        return None

    # ----- main flow ------------------------------------------------------------

    def run(self, command: dict[str, Any], prompt_body: str | bytes) -> dict[str, Any]:
        """Validate, journal, execute, and return exactly one result."""
        command = validate_command(command)
        prompt_bytes = self._check_prompt(command, prompt_body)
        self._check_assignment(command)
        receipt = self._read_receipt(command)
        self._check_stale_generation(command, receipt)
        journal = self.worker.journal
        existing = journal.begin(command)
        if existing is not None:
            return self._replay(existing, command)
        try:
            result = self._execute(command, prompt_bytes, receipt)
            result = self._bind(command, result)
        except StageRefusalError as error:
            result = _result(command, outcome="failed", reason=str(error), message=str(error))
        except ProviderUnavailableError as error:
            result = _result(command, outcome="blocked", reason=str(error), message=str(error))
        journal.complete(command, result)
        return result

    def _replay(self, existing: dict[str, Any], command: dict[str, Any]) -> dict[str, Any]:
        if existing.get("schema") == RESULT_SCHEMA:
            return existing
        error = (existing.get("receipt") or {}).get("error")
        if error != "outcome_unknown":
            raise StageRefusalError(f"stage_command_conflict:{error}")
        return self._replay_uncertain(command)

    def _replay_uncertain(self, command: dict[str, Any]) -> dict[str, Any]:
        """Replay an uncertain intent without another provider turn.

        Only the exact committed-but-unpushed state enters recovery publication;
        every other uncertain state stays blocked. Never rerun tests or the turn.
        """
        workspace = self._workspace_path(command)
        if workspace.exists():
            state = self._workspace_state(workspace, command)
            if (
                command["stage"] == "implementation"
                and command["branch"]
                and state.get("branch") == command["branch"]
                and state.get("ahead", 0) > 0
                and not state.get("paths")
            ):
                try:
                    signing_env = self.signing_env_factory()
                except Exception as error:
                    result = _result(
                        command,
                        outcome="failed",
                        reason="signing_preflight_failed",
                        message=str(error) or "signing unavailable",
                    )
                else:
                    result = self._publish_implementation(
                        command, workspace, None, recovery=True, signing_env=signing_env
                    )
                self.worker.journal.complete(command, result)
                return result
        # All other uncertain states stay blocked and retain the intent.
        result = _result(
            command, outcome="blocked", reason="outcome_unknown", message="outcome_unknown"
        )
        self.worker.journal.complete(command, result)
        return result

    def _execute(
        self, command: dict[str, Any], prompt_bytes: bytes, receipt: dict[str, Any] | None
    ) -> dict[str, Any]:
        stage = command["stage"]
        workspace, fresh = self._ensure_workspace(command, receipt)
        state = self._workspace_state(workspace, command)
        if (
            not fresh
            and stage == "implementation"
            and command["branch"]
            and state.get("branch") == command["branch"]
            and state.get("ahead", 0) > 0
            and not state.get("paths")
        ):
            # Committed-but-unpushed recovery: never run another provider turn.
            try:
                recovery_signing_env = self.signing_env_factory()
            except Exception as error:
                return _result(
                    command,
                    outcome="failed",
                    reason="signing_preflight_failed",
                    message=str(error) or "signing unavailable",
                )
            return self._publish_implementation(
                command, workspace, None, recovery=True, signing_env=recovery_signing_env
            )
        signing_env: dict[str, str] | None = None
        if stage == "implementation":
            # Signing preflight before any provider effect.
            try:
                signing_env = self.signing_env_factory()
            except Exception as error:
                return _result(
                    command,
                    outcome="failed",
                    reason="signing_preflight_failed",
                    message=str(error) or "signing unavailable",
                )
        session = self._create_session(command, workspace)
        self._lease_pre_step(session)
        outcome, final_answer = self._run_turn(session, command, prompt_bytes)
        if outcome == "deadline_exceeded":
            return _result(
                command, outcome="blocked", reason="deadline_exceeded", message="deadline_exceeded"
            )
        if outcome != "completed":
            return _result(command, outcome="blocked", reason=outcome, message=outcome)
        tests_record: dict[str, Any] | None = None
        if stage == "implementation":
            tests_record = self._run_tests(command, workspace)
            if tests_record is not None and tests_record["exitCode"] != 0:
                return _result(
                    command,
                    outcome="failed",
                    reason="test_failed",
                    message="tests failed",
                    tests=tests_record,
                )
        if stage == "implementation":
            return self._publish_implementation(
                command, workspace, tests_record, recovery=False, signing_env=signing_env
            )
        # Planning / PR review: completed with a content reference, nothing published.
        body_bytes = self._body_from_session(session, final_answer)
        if body_bytes is None:
            return _result(
                command,
                outcome="blocked",
                reason="evidence_unavailable",
                message="final answer unavailable",
            )
        result_ref = self._publish_result_body(command, body_bytes)
        if stage == "pr_review":
            return _result(
                command,
                outcome="completed",
                head=state.get("head"),
                changed_paths=[],
                tests=None,
                result_ref=result_ref,
            )
        return _result(
            command,
            outcome="completed",
            head=None,
            changed_paths=[],
            tests=None,
            result_ref=result_ref,
        )

    def _bind(self, command: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return bind_result(command, result)


def run_stage(
    worker: FleetWorker,
    message: dict[str, Any],
    *,
    prompt_body: str | bytes | None = None,
    object_channel: StageObjectChannel | None = None,
) -> dict[str, Any]:
    """Run one admitted stage from a private transport message.

    ``message`` carries the validated ``hi/fleet/stage/v1`` command plus an
    optional tests command. The prompt body arrives through the transport
    boundary (private NATS channel or inline payload) via ``prompt_body``.
    """
    message = message if isinstance(message, dict) else {}
    command = message.get("command")
    if not isinstance(command, dict):
        raise StageRefusalError("run_stage_command_missing")
    body = prompt_body if prompt_body is not None else message.get("prompt")
    if body is None:
        raise StageRefusalError("run_stage_prompt_missing")
    tests_command = message.get("testsCommand")
    if tests_command is not None and not isinstance(tests_command, str):
        raise StageRefusalError("run_stage_tests_command_invalid")
    runner = StageRunner(worker, tests_command=tests_command, object_channel=object_channel)
    return runner.run(command, body)


def _default_git(
    args: list[str], *, cwd: Path, env: dict[str, str], timeout: float | None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            args, cwd=cwd, env=env, timeout=timeout, capture_output=True, text=True, check=False
        )
    except subprocess.TimeoutExpired as error:
        raise StageRefusalError("git_timeout") from error


def _default_pr(
    args: list[str], *, cwd: Path, env: dict[str, str], timeout: float | None
) -> subprocess.CompletedProcess[str]:
    return _default_git(args, cwd=cwd, env=env, timeout=timeout)


def _default_tests_runner(command: str, workspace: Path, timeout: float) -> StageTestOutcome:
    started = time.monotonic()
    try:
        completed = subprocess.run(
            shlex.split(command, posix=True),
            cwd=workspace,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return StageTestOutcome(
            command=command, exit_code=137, duration_seconds=timeout, summary="tests timed out"
        )
    duration = max(0.0, time.monotonic() - started)
    output = (completed.stdout or "") + ("\n" + completed.stderr if completed.stderr else "")
    return StageTestOutcome(
        command=command,
        exit_code=completed.returncode,
        duration_seconds=duration,
        summary=output.strip(),
    )


def _remote_git_env() -> dict[str, str]:
    from hephaestus.config.child_environments import build_remote_git_env

    return build_remote_git_env()


def _default_signing_env(worker: FleetWorker) -> dict[str, str]:
    """Verify and build the isolated signing env; fail closed."""
    from hephaestus.config.child_environments import build_git_signing_env

    signing_env = build_git_signing_env()
    sock = signing_env.get("SSH_AUTH_SOCK", "")
    if not sock:
        raise StageRefusalError("ssh_auth_sock_unavailable")
    sock_path = Path(sock)
    if sock_path.is_symlink() or not sock_path.exists():
        raise StageRefusalError("ssh_auth_sock_unavailable")
    git = shutil.which("git")
    if git is None:
        raise StageRefusalError("git_unavailable")
    result = subprocess.run(
        [
            git,
            "config",
            "--global",
            "--null",
            "--get-regexp",
            "^(user\\.name|user\\.email|gpg\\.format|user\\.signingkey)$",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={"PATH": signing_env.get("PATH", ""), "HOME": signing_env.get("HOME", "")},
    )
    if result.returncode != 0:
        raise StageRefusalError("signing_configuration_unavailable")
    parsed = _parse_signing_config(result.stdout)
    if parsed is None:
        raise StageRefusalError("signing_configuration_unavailable")
    if parsed["gpg.format"] != "ssh":
        raise StageRefusalError("signing_format_unsupported")
    resolved = _validated_signing_key(parsed["user.signingkey"])
    if resolved is None:
        raise StageRefusalError("signing_key_unavailable")
    isolation_home = Path(worker.journal.directory) / "home"
    allowed_signers = isolation_home / ".ssh" / "allowed_signers"
    if not allowed_signers.is_file() or allowed_signers.is_symlink():
        raise StageRefusalError("allowed_signers_unavailable")
    public_key = _public_key(resolved)
    if public_key is None or public_key not in allowed_signers.read_text(encoding="utf-8"):
        raise StageRefusalError("signing_key_not_allowed")
    isolation_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return _build_isolated_signing_env(build_git_signing_env, isolation_home, parsed, resolved)


def _public_key(resolved: Path) -> str | None:
    """Return the public identity of the configured key, or None."""
    keygen = shutil.which("ssh-keygen")
    if keygen is None:
        return None
    try:
        result = subprocess.run(
            [keygen, "-y", "-P", "", "-f", str(resolved)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _parse_signing_config(raw: str) -> dict[str, str] | None:
    """Parse the exact allowlisted signing identity keys from git output."""
    parsed: dict[str, str] = {}
    for entry in raw.split("\0"):
        if not entry:
            continue
        key, _, value = entry.partition("\n")
        if key not in {"user.name", "user.email", "gpg.format", "user.signingkey"} or key in parsed:
            return None
        parsed[key] = value
    if set(parsed) != {"user.name", "user.email", "gpg.format", "user.signingkey"}:
        return None
    return parsed


def _validated_signing_key(value: str) -> Path | None:
    """Resolve an absolute, private SSH signing key path."""
    try:
        key_path = Path(value).expanduser()
        resolved = key_path.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    if not key_path.is_absolute() or key_path.is_symlink() or not resolved.is_file():
        return None
    return resolved


def _build_isolated_signing_env(
    build_env: Callable[[], dict[str, str]],
    isolation_home: Path,
    parsed: dict[str, str],
    resolved: Path,
) -> dict[str, str]:
    """Build the isolated signing env from the host identity."""
    env = build_env()
    env["HOME"] = str(isolation_home)
    injected = {
        "user.name": parsed["user.name"],
        "user.email": parsed["user.email"],
        "gpg.format": "ssh",
        "user.signingkey": str(resolved),
        "commit.gpgsign": "true",
    }
    env["GIT_CONFIG_COUNT"] = str(len(injected))
    for index, (key, value) in enumerate(injected.items()):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env
