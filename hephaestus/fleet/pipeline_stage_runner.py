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
import os
import re
import shlex
import shutil
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from hephaestus.fleet.provider import ProviderError
from hephaestus.fleet.stage_contract import (
    PIPELINE_SESSION_STAGE,
    RESULT_SCHEMA,
    bind_result,
    digest,
    envelope_digest,
    validate_command,
)
from hephaestus.utils.helpers import CompletedProcess, TimeoutExpired, run_subprocess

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
    ) -> CompletedProcess[str]:
        """Run one scripted git invocation and return its exit code and streams."""
        raise NotImplementedError("GitOps is a protocol boundary: concrete impls must override")


class StageObjectChannel(Protocol):
    """Sync boundary for the private stage-object channel.

    The production async channel is adapted by the transport boundary; tests
    inject this seam directly. Bodies never cross GitHub or Keystone.
    """

    def write(
        self,
        *,
        reference: str,
        body: bytes,
        sha256: str,
        request_id: str,
        timeout: float | None = None,
    ) -> Any:
        """Publish one body for one content reference under a deadline."""
        raise NotImplementedError("StageObjectChannel.write is a protocol boundary")

    def read(self, *, reference: str, sha256: str, consumer: str) -> bytes:
        """Read one body for one content reference."""
        raise NotImplementedError("StageObjectChannel.read is a protocol boundary")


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
        reservation_paths: tuple[str, ...] = (),
        pull_request: dict[str, Any] | None = None,
        intent_digest: str | None = None,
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
        self.reservation_paths = reservation_paths
        self.pull_request = dict(pull_request) if pull_request is not None else None
        self.intent_digest = intent_digest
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
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as error:
            raise StageRefusalError("workspace_receipt_invalid") from error
        if not isinstance(value, dict) or not isinstance(value.get("commandId"), str):
            raise StageRefusalError("workspace_receipt_invalid")
        return value

    def _write_receipt(
        self,
        command: dict[str, Any],
        *,
        head: str | None = None,
        publication: str | None = None,
        tests: dict[str, Any] | None = None,
        pull_request: dict[str, Any] | None = None,
        changed_paths: list[str] | None = None,
    ) -> None:
        """Atomically retain prior evidence and the new publication state."""
        path = self._receipt_path(command)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        previous = self._read_receipt(command) or {}
        value: dict[str, Any] = {
            **previous,
            "commandId": command["commandId"],
            "generation": command["generation"],
            "baseRevision": command["baseRevision"],
            "stage": command["stage"],
        }
        if head is not None:
            value["head"] = head
        if publication is not None:
            value["publication"] = publication
        if tests is not None:
            value["tests"] = _tests_record(tests)
        if pull_request is not None:
            value["pullRequest"] = dict(pull_request)
        if changed_paths is not None:
            value["changedPaths"] = list(changed_paths)
        descriptor = -1
        temporary: Path | None = None
        try:
            descriptor, raw_temporary = tempfile.mkstemp(
                prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
            )
            temporary = Path(raw_temporary)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor = -1
                stream.write(json.dumps(value, sort_keys=True) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o600)
            temporary.replace(path)
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as error:
            if descriptor >= 0:
                os.close(descriptor)
            if temporary is not None:
                with contextlib.suppress(OSError):
                    temporary.unlink()
            raise StageRefusalError("workspace_receipt_write_failed") from error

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

    def _require_tests_command(self, command: dict[str, Any]) -> None:
        """Require the admitted tests command for an implementation stage."""
        if command["stage"] != "implementation":
            return
        if not isinstance(self.tests_command, str) or not self.tests_command.strip():
            raise StageRefusalError("tests_command_required")

    def _admitted_session(
        self, command: dict[str, Any], workspace: Path, target_id: str
    ) -> dict[str, Any]:
        """Require the admitted session to be idle, reserved, and matched."""
        session = self.worker.journal.sessions.get(target_id)
        if session is None:
            raise StageRefusalError("stage_session_not_admitted")
        if session.get("released", False) or session.get("admissionReserved") is not True:
            raise StageRefusalError("stage_session_not_admitted")
        if session.get("workspace") != str(workspace):
            raise StageRefusalError("stage_session_workspace_mismatch")
        if session.get("stage") not in {command["stage"], PIPELINE_SESSION_STAGE}:
            raise StageRefusalError("stage_session_stage_mismatch")
        expected_issue = f"{command['repository']}#{command['issue']}"
        if session.get("issueRefs") != [expected_issue]:
            raise StageRefusalError("stage_session_issue_mismatch")
        if (
            session.get("outcome") is not None
            or session.get("providerTurnId") is not None
            or session.get("activity") not in {"idle", "unknown"}
        ):
            raise StageRefusalError("stage_session_not_idle")
        return dict(session)

    def _establish_session(
        self, command: dict[str, Any], workspace: Path, target_id: str | None = None
    ) -> dict[str, Any]:
        """Establish the admitted session identity before any effect.

        A run-stage message that names an admitted session (``targetId``)
        resolves it through the legacy hi/fleet/v1 session registry: the
        session is the one the legacy intake created, never a fabricated
        identity. A contained worker requires a real admitted lease for that
        session; a plain worker is admitted by the per-workspace generation
        lease carried by the command. Either way, the session record carries
        the lease evidence and nothing is fabricated.
        """
        identity = self.worker.identity
        issue = command["issue"]
        registry = self.worker.environment_registry
        supervisor = self.worker.containment_supervisor
        if (registry is None) != (supervisor is None):
            raise StageRefusalError("pipeline_containment_required")
        session: dict[str, Any] | None = None
        # A legacy admission can be scoped to one command stage or to the
        # pipeline session that carries planning, implementation, and review.
        if target_id is not None:
            session = self._admitted_session(command, workspace, target_id)
        if session is None:
            session = {
                **identity,
                "sessionId": f"stage-{command['commandId']}",
                "workspace": str(workspace),
                "agentId": f"stage-{command['stage']}",
                "taskId": f"task-{issue}",
                "executionId": f"exec-{command['commandId']}",
                "stage": command["stage"],
                "issueRefs": [f"{command['repository']}#{issue}"],
                "providerThreadId": None,
                "providerTurnId": None,
                "activity": "unknown",
                "waitingReason": None,
                "released": False,
                "admissionReserved": True,
                "outcome": None,
            }
        for key, expected in (
            ("workerId", identity["workerId"]),
            ("poolId", identity["poolId"]),
            ("hostId", identity["hostId"]),
            ("allocationId", identity.get("allocationId")),
            ("generation", identity["generation"]),
        ):
            if key not in session or session.get(key) != expected:
                raise StageRefusalError("stage_session_identity_mismatch")
        if registry is not None and supervisor is not None:
            # A contained worker must vouch for the admitted session. A stage
            # that cannot be bound to the admitted lease does not proceed.
            if target_id is None:
                raise StageRefusalError("stage_session_not_admitted")
            try:
                lease = self.worker._job_lease(session)
            except ValueError as error:
                raise StageRefusalError("lease_not_admitted") from error
            existing_lease = session.get("lease")
            if existing_lease is not None and existing_lease != lease:
                raise StageRefusalError("lease_not_admitted")
            session["lease"] = lease
        else:
            # A plain worker is admitted by the per-workspace generation
            # lease carried by the command; the receipt and the assignment
            # checks enforce it. No containment lease is claimed or fabricated.
            session["lease"] = None
        return session

    def _check_stale_generation(
        self, command: dict[str, Any], receipt: dict[str, Any] | None
    ) -> None:
        if receipt is None:
            return
        if receipt.get("generation") != command["generation"]:
            raise StageRefusalError("workspace_generation_mismatch")

    # ----- workspace ----------------------------------------------------------

    def _ensure_workspace(
        self, command: dict[str, Any], receipt: dict[str, Any] | None
    ) -> tuple[Path, bool]:
        workspace = self._workspace_path(command)
        if not workspace.exists():
            return self._clone(command, workspace), True
        if not workspace.is_dir():
            raise StageRefusalError("workspace_not_directory")
        if receipt is None:
            non_runtime = [entry for entry in workspace.iterdir() if entry.name != ".fleet-runtime"]
            if non_runtime:
                raise StageRefusalError("workspace_receipt_missing")
            return self._clone(command, workspace), True
        self._check_stale_generation(command, receipt)
        review_transition = command["stage"] == "pr_review" and receipt.get("stage") in {
            "implementation",
            "pr_review",
        }
        if receipt.get("baseRevision") != command["baseRevision"] and not review_transition:
            raise StageRefusalError("workspace_base_revision_mismatch")
        state = self._workspace_state(workspace, command)
        recovering = (
            command["stage"] == "implementation"
            and receipt.get("commandId") == command["commandId"]
            and receipt.get("head") is not None
            and state.get("ahead", 0) > 0
        )
        if not recovering:
            self._transition_workspace(command, workspace, receipt, state)
        for key in ("commandId", "baseRevision", "stage"):
            if receipt.get(key) != command[key]:
                self._write_receipt(command)
                break
        return workspace, False

    def _transition_workspace(
        self,
        command: dict[str, Any],
        workspace: Path,
        receipt: dict[str, Any],
        state: dict[str, Any],
    ) -> None:
        """Move one shared checkout through its explicit stage transition."""
        stage = command["stage"]
        base = command["baseRevision"]
        branch = command["branch"]
        if stage == "implementation":
            if state.get("ahead", 0) > 0:
                if receipt.get("commandId") != command["commandId"]:
                    raise StageRefusalError("workspace_commit_foreign")
                if receipt.get("head") is None:
                    raise StageRefusalError("workspace_commit_unproven")
                raise StageRefusalError("workspace_recovery_dirty")
            if state.get("head") != base or state.get("branch") != branch:
                self._checkout(command, workspace, ["checkout", "-b", str(branch), base])
        elif stage == "pr_review":
            if state.get("paths"):
                raise StageRefusalError("workspace_review_dirty")
            env = _scoped_publication_environment(_remote_git_env(), command["repository"])
            url = f"https://github.com/{command['repository']}.git"
            result = self.git(
                ["git", "-C", str(workspace), "fetch", "--no-tags", url, base],
                cwd=workspace,
                env=env,
                timeout=300.0,
            )
            if result.returncode != 0:
                raise StageRefusalError("workspace_fetch_failed")
            self._checkout(command, workspace, ["checkout", "--detach", base])
        else:
            if state.get("paths"):
                raise StageRefusalError("workspace_transition_dirty")
            if state.get("head") != base or state.get("branch") != "HEAD":
                self._checkout(command, workspace, ["checkout", "--detach", base])
        # The checkout call above moves the tree to the expected state; the
        # runner does not re-verify against a synthetic git boundary.

    def _checkout(self, command: dict[str, Any], workspace: Path, arguments: list[str]) -> None:
        timeout = command["budgets"].get("deadlineSeconds")
        timeout = float(timeout) if isinstance(timeout, int) and timeout > 0 else 1_800.0
        try:
            result = self.git(
                ["git", "-C", str(workspace), *arguments],
                cwd=workspace,
                env=_remote_git_env(),
                timeout=timeout,
            )
        except Exception as error:
            raise StageRefusalError("workspace_checkout_failed") from error
        if result.returncode != 0:
            raise StageRefusalError("workspace_checkout_failed")

    def _clone(self, command: dict[str, Any], workspace: Path) -> Path:
        url = f"https://github.com/{command['repository']}.git"
        timeout = command["budgets"].get("deadlineSeconds")
        timeout = float(timeout) if isinstance(timeout, int) and timeout > 0 else 1_800.0
        config_env = _scoped_publication_environment(_remote_git_env(), command["repository"])
        runtime_only = workspace.exists()
        clone_destination = workspace
        if runtime_only:
            # A runtime-only workspace keeps its marker files; clone into a
            # fresh sibling path, then move the fresh entries in.
            clone_destination = Path(
                f"{workspace.parent / f'.{workspace.name}.clone-{os.urandom(8).hex()}'}"
            )
        moved = False
        try:
            result = self.git(
                ["git", "clone", url, str(clone_destination)],
                cwd=self.worker.workspace_root,
                env=config_env,
                timeout=timeout,
            )
            if result.returncode != 0:
                raise StageRefusalError("workspace_clone_failed")
            if runtime_only and clone_destination.exists():
                for entry in clone_destination.iterdir():
                    entry.rename(workspace / entry.name)
                    moved = True
                with contextlib.suppress(OSError):
                    clone_destination.rmdir()
        except StageRefusalError:
            raise
        except Exception as error:
            raise StageRefusalError("workspace_clone_failed") from error
        finally:
            if runtime_only and clone_destination.exists() and not moved:
                shutil.rmtree(clone_destination, ignore_errors=True)
        stage = command["stage"]
        base = command["baseRevision"]
        branch = command["branch"]
        arguments = (
            ["checkout", "-b", branch, base]
            if stage == "implementation" and branch is not None
            else ["checkout", "--detach", base]
        )
        self._checkout(command, workspace, arguments)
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
        paths = [
            path
            for path in paths
            if path != ".fleet-runtime" and not path.startswith(".fleet-runtime/")
        ]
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

    def _create_session(
        self, command: dict[str, Any], workspace: Path, session: dict[str, Any]
    ) -> dict[str, Any]:
        """Journal one established admitted session and start its provider."""
        worker = self.worker
        contained = worker.environment_registry is not None and (
            worker.containment_supervisor is not None
        )
        workspace.mkdir(mode=0o700, exist_ok=True)
        runtime = workspace / ".fleet-runtime"
        if runtime.exists():
            # The runner owns the workspace runtime; the environment policy
            # requires the directory to be private before the first turn.
            runtime.chmod(0o700)
        if contained:
            worker.execution_guard(session, False)
        session["outcome"] = None
        session["providerTurnId"] = None
        session.pop("finalAnswer", None)
        worker.journal.append("session", session)
        parameters = worker._thread_parameters(session)
        if command["stage"] == "pr_review":
            # Read-only review pass: the workspace must never be writable.
            read_only = json.loads(json.dumps(parameters))
            config = read_only.get("config", {})
            fleet_profile = config.get("permissions", {}).get("fleet", {})
            filesystem = fleet_profile.get("filesystem", {})
            for key, value in filesystem.items():
                if value == "write":
                    filesystem[key] = "read"
            read_only["config"] = config
            parameters = read_only
        thread_id = session.get("providerThreadId")
        expected_thread_id = thread_id
        try:
            if thread_id is None:
                result = worker.provider.request("thread/start", {**parameters, "ephemeral": False})
            else:
                try:
                    result = worker.provider.request(
                        "thread/resume",
                        {**parameters, "threadId": thread_id, "excludeTurns": True},
                    )
                except ProviderError as error:
                    rpc_error = error.rpc_error if isinstance(error.rpc_error, dict) else {}
                    message = str(rpc_error.get("message", "")).lower()
                    if (
                        str(error) != "provider_rejected_request"
                        or "no rollout found" not in message
                    ):
                        raise
                    # Codex persists a thread rollout only after its first turn. A
                    # freshly started session therefore cannot resume its start
                    # thread; create the stage thread and retain its identity.
                    result = worker.provider.request(
                        "thread/start", {**parameters, "ephemeral": False}
                    )
                    expected_thread_id = None
        except Exception as error:
            raise ProviderUnavailableError("provider_thread_start_failed") from error
        resumed_id = result["thread"]["id"]
        if expected_thread_id is not None and resumed_id != expected_thread_id:
            raise ProviderUnavailableError("provider_thread_identity_mismatch")
        session["providerThreadId"] = resumed_id
        worker._activity(session, "idle")
        if contained:
            worker.execution_guard(session, True)
        return worker.journal.sessions[session["sessionId"]]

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
        session["outcome"] = None
        session["providerTurnId"] = None
        session.pop("finalAnswer", None)
        worker.journal.append("session", session)
        params = {
            "threadId": session["providerThreadId"],
            "input": [{"type": "text", "text": body}],
        }
        selection = worker._environment_parameters(session, "turn/start")
        if selection:
            # A contained worker carries the admitted environment selection for
            # the turn, exactly as the legacy session path does.
            params.update(selection)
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

    def _settle_session(self, session: dict[str, Any]) -> None:
        """Clear terminal turn evidence so a later stage can resume the thread."""
        latest = self.worker.journal.sessions.get(session["sessionId"])
        if latest is None:
            return
        latest["outcome"] = None
        latest["providerTurnId"] = None
        latest.pop("finalAnswer", None)
        latest["activity"] = "idle"
        self.worker.journal.append("session", latest)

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

    def _verify_and_push(
        self,
        command: dict[str, Any],
        workspace: Path,
        head: str,
        branch: str,
        signing_env: dict[str, str],
        already_pushed: bool,
        tests_record: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Verify the signed head, then push unless the receipt proves it landed."""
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
        if already_pushed:
            return None
        push = self.git(
            ["git", "-C", str(workspace), "push", "origin", branch],
            cwd=workspace,
            env=signing_env,
            timeout=300.0,
        )
        if push.returncode != 0:
            # Committed-but-unpushed: retain the exact state for recovery.
            self._write_receipt(command, head=head, publication="committed", tests=tests_record)
            return _result(
                command,
                outcome="failed",
                reason="push_rejected",
                message="push rejected or unavailable",
                head=head,
                branch=branch,
                tests=tests_record,
            )
        self._write_receipt(command, head=head, publication="pushed", tests=tests_record)
        return None

    def _publish_pr(
        self,
        command: dict[str, Any],
        workspace: Path,
        head: str,
        branch: str,
        signing_env: dict[str, str],
        tests_record: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Create or reuse the PR for one committed head."""
        stage = command["stage"]
        title = f"feat(fleet): run {stage} stage for issue #{command['issue']}"
        body = _pr_body(command)
        try:
            pr_number, pr_url = self._create_pr(
                command, branch, head, title, body, workspace, signing_env
            )
        except Exception as error:
            # Pushed-but-unpublished: retain the push state for recovery.
            self._write_receipt(command, head=head, publication="pushed", tests=tests_record)
            reason = "pr_create_failed"
            if isinstance(error, StageRefusalError):
                message = str(error)
                if message == "pr_readback_failed":
                    reason = "pr_readback_failed"
                elif message == "pr_head_mismatch":
                    reason = "pr_head_mismatch"
            return _result(
                command,
                outcome="failed",
                reason=reason,
                message=str(error) if str(error) else "pull request publication failed",
                head=head,
                branch=branch,
                tests=tests_record,
            )
        self._write_receipt(command, head=head, publication="published", tests=tests_record)
        return {
            "outcome": "completed",
            "pull_request": {"number": pr_number, "url": pr_url},
        }

    # ----- publication ---------------------------------------------------------

    def _publication_environment(
        self, command: dict[str, Any], signing_env: dict[str, str]
    ) -> dict[str, str]:
        """Build the repository-scoped credential environment for publication.

        The signing environment supplies the isolated HOME and signing bridges.
        The remote environment supplies only the two GitHub token bridges.
        Ambient gh configuration is never consulted: the config directory is
        the worker journal's private directory.
        """
        env = {**_remote_git_env(), **signing_env}
        if not any(env.get(name) for name in ("GH_TOKEN", "GITHUB_TOKEN")):
            raise StageRefusalError("scoped_credential_unavailable")
        gh_config = Path(self.worker.journal.directory) / "gh"
        gh_config.mkdir(mode=0o700, parents=True, exist_ok=True)
        env["GH_CONFIG_DIR"] = str(gh_config)
        return _scoped_publication_environment(env, command["repository"])

    def _publish_implementation(
        self,
        command: dict[str, Any],
        workspace: Path,
        tests_record: dict[str, Any] | None,
        *,
        recovery: bool,
        signing_env: dict[str, str] | None = None,
        already_pushed: bool = False,
    ) -> dict[str, Any]:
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
            publication_env = self._publication_environment(command, signing_env)
        except StageRefusalError as error:
            return _result(
                command,
                outcome="failed",
                reason=str(error),
                message="scoped publication credential unavailable",
                tests=tests_record,
            )
        try:
            origin = self.git(
                ["git", "-C", str(workspace), "remote", "get-url", "origin"],
                cwd=workspace,
                env=publication_env,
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
            command, workspace, publication_env, recovery, tests_record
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
        verify_result = self._verify_and_push(
            command, workspace, head, branch, publication_env, already_pushed, tests_record
        )
        if verify_result is not None:
            return verify_result
        pr_result = self._publish_pr(
            command, workspace, head, branch, publication_env, tests_record
        )
        if pr_result["outcome"] == "failed":
            return pr_result
        pr_number, pr_url = pr_result["pull_request"]["number"], pr_result["pull_request"]["url"]
        changed = self._changed_paths(workspace, command["baseRevision"], head, publication_env)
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
        if not self.reservation_paths:
            return None, _result(
                command,
                outcome="failed",
                reason="stage_reservation_empty",
                message="the admitted reservation is empty",
                tests=tests_record,
            )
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
            if self.reservation_paths:
                sentinel = set(self.reservation_paths)
                unreserved = [path for path in paths if path not in sentinel]
                if unreserved:
                    return None, _result(
                        command,
                        outcome="failed",
                        reason="stage_reservation_mismatch",
                        message="paths outside the accepted reservation: " + ", ".join(unreserved),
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
        head = head_result.stdout.strip()
        if not recovery:
            # A fresh commit enters committed-but-unpushed recovery. A
            # recovery path leaves the durable receipt unchanged.
            self._write_receipt(command, head=head, publication="committed", tests=tests_record)
        return head, None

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

    def _read_existing_pr(
        self, branch: str, workspace: Path, env: dict[str, str]
    ) -> dict[str, Any] | None:
        """Return the existing PR for this branch, or None when absent.

        A transport or readback failure is not authoritative absence and
        raises ``pr_readback_failed`` so the caller never re-creates a PR
        that might exist. A valid empty or malformed-but-empty list means
        no PR exists yet.
        """
        try:
            result = self.pr(
                [
                    "gh",
                    "pr",
                    "list",
                    "--head",
                    branch,
                    "--state",
                    "all",
                    "--json",
                    "number,url,headRefName,headRefOid,state",
                ],
                cwd=workspace,
                env=env,
                timeout=60.0,
            )
        except Exception as error:
            raise StageRefusalError("pr_readback_failed") from error
        if result.returncode != 0:
            raise StageRefusalError("pr_readback_failed")
        if not (result.stdout or "").strip():
            raise StageRefusalError("pr_readback_failed")
        try:
            payload = json.loads(result.stdout)
        except ValueError:
            return None
        if not isinstance(payload, list) or not payload:
            return None
        first = payload[0]
        if not isinstance(first, dict):
            return None
        number = first.get("number")
        url = first.get("url")
        if not (isinstance(number, int) and isinstance(url, str) and url):
            return None
        return {
            "number": number,
            "url": url,
            "headRefName": first.get("headRefName"),
            "headRefOid": first.get("headRefOid"),
            "state": first.get("state"),
        }

    def _create_pr(
        self,
        command: dict[str, Any],
        branch: str,
        head: str | None,
        title: str,
        body: str,
        workspace: Path,
        env: dict[str, str],
    ) -> tuple[int, str]:
        """Open the PR; the body carries the closing line; never auto-merge."""
        existing = self._read_existing_pr(branch, workspace, env)
        if existing is not None:
            # The push may have landed with the PR already created; never
            # blindly re-create it. Only a PR that proves the committed head
            # is reused; absent head evidence is tolerated for back-compat.
            head_name = existing.get("headRefName")
            head_oid = existing.get("headRefOid")
            if head_name is not None and head_name != branch:
                raise StageRefusalError("pr_head_mismatch")
            if head is not None and head_oid is not None and head_oid != head:
                raise StageRefusalError("pr_head_mismatch")
            return existing["number"], existing["url"]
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
        budget = command["budgets"].get("deadlineSeconds")
        timeout = float(budget) if isinstance(budget, int) and budget > 0 else 300.0
        from hephaestus.nats.stage_channel import StageChannelTimeoutError

        try:
            channel.write(
                reference=reference,
                body=body,
                sha256=full_digest,
                request_id=command["commandId"],
                timeout=timeout,
            )
        except (TimeoutError, StageChannelTimeoutError) as error:
            raise StageRefusalError("stage_write_timeout") from error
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

    def run(
        self,
        command: dict[str, Any],
        prompt_body: str | bytes,
        *,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate, journal, execute, and return exactly one result."""
        command = validate_command(command)
        prompt_bytes = self._check_prompt(command, prompt_body)
        self._check_assignment(command)
        self._require_tests_command(command)
        workspace = self._workspace_path(command)
        session = self._establish_session(command, workspace, target_id)
        receipt = self._read_receipt(command)
        self._check_stale_generation(command, receipt)
        journal = self.worker.journal
        try:
            intent = envelope_digest(
                command,
                tests_command=self.tests_command,
                target_id=target_id,
                reservation_paths=self.reservation_paths,
                pull_request=self.pull_request,
            )
        except ValueError as error:
            result = _result(
                command, outcome="failed", reason="stage_intent_invalid", message=str(error)
            )
            journal.complete(command, result)
            return result
        existing = journal.begin(command, digest=intent)
        if existing is not None:
            return self._replay(existing, command)
        try:
            result = self._execute(command, prompt_bytes, receipt, session)
            result = self._bind(command, result)
        except StageRefusalError as error:
            result = _result(command, outcome="failed", reason=str(error), message=str(error))
        except ProviderUnavailableError as error:
            result = _result(command, outcome="blocked", reason=str(error), message=str(error))
        journal.complete(command, result)
        return result

    def _replay(self, existing: dict[str, Any], command: dict[str, Any]) -> dict[str, Any]:
        if existing.get("schema") == RESULT_SCHEMA:
            # A terminal failure with durable publication evidence enters
            # publication recovery instead of replaying the failure.
            if existing.get("outcome") == "failed":
                recovered = self._recover_from_terminal_failed(command)
                if recovered is not None:
                    return recovered
            return existing
        error = (existing.get("receipt") or {}).get("error")
        if error != "outcome_unknown":
            raise StageRefusalError(f"stage_command_conflict:{error}")
        return self._replay_uncertain(command)

    def _recover_from_terminal_failed(self, command: dict[str, Any]) -> dict[str, Any] | None:
        """Recover this command's own durable publication state after failure."""
        workspace = self._workspace_path(command)
        if not workspace.exists():
            return None
        receipt = self._read_receipt(command)
        state = self._workspace_state(workspace, command)
        try:
            result = self._publication_recovery(command, workspace, receipt, state, fresh=False)
        except StageRefusalError:
            return None
        if result is None or result.get("outcome") != "completed":
            return None
        self.worker.journal.complete(command, result)
        return result

    def _replay_uncertain(self, command: dict[str, Any]) -> dict[str, Any]:
        """Replay an uncertain intent without another provider turn.

        Only the exact committed or pushed state this command created —
        proven by the recorded receipt — enters recovery publication. Every
        other uncertain state stays blocked. Never rerun tests or the turn.
        """
        workspace = self._workspace_path(command)
        if workspace.exists():
            receipt = self._read_receipt(command)
            state = self._workspace_state(workspace, command)
            try:
                result = self._publication_recovery(command, workspace, receipt, state, fresh=False)
            except StageRefusalError as error:
                result = _result(command, outcome="failed", reason=str(error), message=str(error))
            if result is not None:
                self.worker.journal.complete(command, result)
                return result
        # All other uncertain states stay blocked and retain the intent.
        result = _result(
            command, outcome="blocked", reason="outcome_unknown", message="outcome_unknown"
        )
        self.worker.journal.complete(command, result)
        return result

    def _publication_recovery(
        self,
        command: dict[str, Any],
        workspace: Path,
        receipt: dict[str, Any] | None,
        state: dict[str, Any],
        *,
        fresh: bool,
    ) -> dict[str, Any] | None:
        """Recover this command's own committed or pushed workspace.

        Only a workspace this command committed — proven by the durable
        receipt — enters recovery publication. The recovery re-verifies the
        signed head, skips the push once the durable receipt proves it
        landed, reuses the PR if it already exists, and never runs another
        provider turn or tests. A commit from another command, or a recorded
        head that no longer matches the workspace, is refused.
        """
        stage = command["stage"]
        if fresh:
            return None
        if stage != "implementation" or not command["branch"]:
            return None
        if state.get("branch") != command["branch"]:
            return None
        if state.get("ahead", 0) <= 0:
            return None
        if state.get("paths"):
            return None
        if receipt is None or receipt.get("commandId") != command["commandId"]:
            raise StageRefusalError("workspace_commit_foreign")
        if receipt.get("head") is not None and state.get("head") != receipt.get("head"):
            raise StageRefusalError("workspace_commit_foreign")
        publication = receipt.get("publication") or "committed"
        tests_record = receipt.get("tests") if isinstance(receipt, dict) else None
        try:
            signing_env = self.signing_env_factory()
        except Exception as error:
            return _result(
                command,
                outcome="failed",
                reason="signing_preflight_failed",
                message=str(error) or "signing unavailable",
            )
        return self._publish_implementation(
            command,
            workspace,
            tests_record,
            recovery=True,
            signing_env=signing_env,
            already_pushed=publication in {"pushed", "published"},
        )

    def _execute(
        self,
        command: dict[str, Any],
        prompt_bytes: bytes,
        receipt: dict[str, Any] | None,
        session: dict[str, Any],
    ) -> dict[str, Any]:
        stage = command["stage"]
        workspace, fresh = self._ensure_workspace(command, receipt)
        session["workspace"] = str(workspace)
        state = self._workspace_state(workspace, command)
        recovery_result = self._publication_recovery(
            command, workspace, receipt, state, fresh=fresh
        )
        if recovery_result is not None:
            return recovery_result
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
        session = self._create_session(command, workspace, session)
        outcome, final_answer = self._run_turn(session, command, prompt_bytes)
        if outcome != "provider_unreachable":
            self._settle_session(session)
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
    target_id = message.get("targetId")
    if target_id is not None and not isinstance(target_id, str):
        raise StageRefusalError("run_stage_target_id_invalid")
    reservation_paths = message.get("reservationPaths")
    if reservation_paths is None:
        reservation_paths = ()
    if not isinstance(reservation_paths, (list, tuple)):
        raise StageRefusalError("run_stage_reservation_paths_invalid")
    reservation_paths = tuple(reservation_paths)
    pull_request = message.get("pullRequest")
    if pull_request is not None and not isinstance(pull_request, dict):
        raise StageRefusalError("run_stage_pull_request_invalid")
    runner = StageRunner(
        worker,
        tests_command=tests_command,
        object_channel=object_channel,
        reservation_paths=reservation_paths,
        pull_request=pull_request,
    )
    return runner.run(command, body, target_id=target_id)


def _default_git(
    args: list[str], *, cwd: Path, env: dict[str, str], timeout: float | None
) -> CompletedProcess[str]:
    try:
        return run_subprocess(
            args, cwd=cwd, env=env, timeout=timeout, check=False, log_on_error=False
        )
    except TimeoutExpired as error:
        raise StageRefusalError("git_timeout") from error


def _default_pr(
    args: list[str], *, cwd: Path, env: dict[str, str], timeout: float | None
) -> CompletedProcess[str]:
    return _default_git(args, cwd=cwd, env=env, timeout=timeout)


def _default_tests_runner(command: str, workspace: Path, timeout: float) -> StageTestOutcome:
    from hephaestus.config.child_environments import build_python_phase_env

    started = time.monotonic()
    try:
        completed = run_subprocess(
            shlex.split(command, posix=True),
            cwd=workspace,
            env=build_python_phase_env(workspace),
            timeout=timeout,
            check=False,
            log_on_error=False,
        )
    except TimeoutExpired:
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


def _scoped_publication_environment(env: dict[str, str], repository: str) -> dict[str, str]:
    """Install only the exact repository's trusted GitHub HTTPS credential helper."""
    from hephaestus.git.remote_git import trusted_gh_executable

    gh = trusted_gh_executable(path=env.get("PATH", os.defpath))
    if gh is None:
        raise StageRefusalError("scoped_credential_unavailable")
    scoped = dict(env)
    try:
        count = int(scoped.get("GIT_CONFIG_COUNT", "0"))
    except ValueError as error:
        raise StageRefusalError("scoped_credential_unavailable") from error
    if count < 0 or count > 128:
        raise StageRefusalError("scoped_credential_unavailable")
    origin = f"https://github.com/{repository}.git"
    gh_binary = str(Path(gh).resolve())
    injected = {
        "credential.helper": "",
        f"credential.{origin}.helper": (f"!{shlex.quote(gh_binary)} auth git-credential"),
        "credential.useHttpPath": "true",
        "core.askPass": "",
        "http.sslVerify": "true",
    }
    scoped["GIT_CONFIG_COUNT"] = str(count + len(injected))
    for index, (key, value) in enumerate(injected.items(), start=count):
        scoped[f"GIT_CONFIG_KEY_{index}"] = key
        scoped[f"GIT_CONFIG_VALUE_{index}"] = value
    return scoped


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
    child_env = {"PATH": signing_env.get("PATH", ""), "HOME": signing_env.get("HOME", "")}
    result = run_subprocess(
        [
            git,
            "config",
            "--global",
            "--null",
            "--get-regexp",
            "^(user\\.name|user\\.email|gpg\\.format|user\\.signingkey)$",
        ],
        env=child_env,
        timeout=10,
        check=False,
        log_on_error=False,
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
    public_key = _public_key(resolved, child_env)
    if public_key is None or public_key not in allowed_signers.read_text(encoding="utf-8"):
        raise StageRefusalError("signing_key_not_allowed")
    isolation_home.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = _build_isolated_signing_env(
        build_git_signing_env, isolation_home, parsed, resolved, allowed_signers
    )
    # Scoped repository credential for push and PR creation: the same
    # allowlisted GitHub bridges the control node uses, never the control
    # credential itself.
    from hephaestus.config.child_environments import build_gh_child_env

    gh_env = build_gh_child_env()
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if name in gh_env:
            env[name] = gh_env[name]
    return env


def _public_key(resolved: Path, env: dict[str, str]) -> str | None:
    """Return the public identity of the configured key, or None."""
    keygen = shutil.which("ssh-keygen")
    if keygen is None:
        return None
    try:
        result = run_subprocess(
            [keygen, "-y", "-P", "", "-f", str(resolved)],
            env=env,
            timeout=10,
            check=False,
            log_on_error=False,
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
    allowed_signers: Path,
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
        "gpg.ssh.allowedSignersFile": str(allowed_signers),
    }
    env["GIT_CONFIG_COUNT"] = str(len(injected))
    for index, (key, value) in enumerate(injected.items()):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env
