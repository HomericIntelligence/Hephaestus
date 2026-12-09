"""Run one admitted Fleet stage in its worker-owned workspace."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from subprocess import CalledProcessError
from typing import TYPE_CHECKING, Any

from hephaestus.config.child_environments import build_git_signing_env, read_approved_parent_env
from hephaestus.fleet.provider import ProviderError
from hephaestus.fleet.session_output import MAX_OUTPUT_BYTES
from hephaestus.fleet.stage_contract import (
    MAX_PATHS,
    RESULT_SCHEMA,
    bind_result,
    digest,
    validate_command,
)
from hephaestus.git.commit_paths import parse_porcelain_status
from hephaestus.git.gh.client import _gh_call
from hephaestus.git.git_utils import commit_if_changes, publish_branch_if_absent
from hephaestus.utils.git import run_git
from hephaestus.utils.helpers import (
    SubprocessError,
    SubprocessOutputLimitExceeded,
    TimeoutExpired,
    run_subprocess,
)

if TYPE_CHECKING:
    from hephaestus.fleet.worker import FleetWorker

_WORKSPACE_SCHEMA = "hi/fleet/stage/workspace/v1"
_PRIVATE_FIELDS = frozenset({"operation", "promptBody", "testCommand"})
_PULL_REQUEST_URL = re.compile(r"https://github\.com/[^/]+/[^/]+/pull/([1-9][0-9]{0,9})")


class _StageError(Exception):
    """Translate one deterministic stage failure into its public reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _validate_stage(
    worker: FleetWorker, message: dict[str, Any], prompt_body: str | None
) -> tuple[dict[str, Any], str, list[str]]:
    """Separate the closed command from its private execution attachment."""
    if message.get("operation", "run-stage") != "run-stage":
        raise ValueError("unsupported_operation")
    if prompt_body is not None and "promptBody" in message and prompt_body != message["promptBody"]:
        raise ValueError("prompt_body_conflict")
    resolved = prompt_body if prompt_body is not None else message.get("promptBody")
    if not isinstance(resolved, str) or not 1 <= len(resolved.encode()) <= 512 * 1024:
        raise ValueError("invalid_prompt_body")
    test_command = message.get("testCommand")
    if (
        not isinstance(test_command, list)
        or not 1 <= len(test_command) <= 64
        or any(
            not isinstance(part, str) or not part or len(part.encode()) > 64 * 1024
            for part in test_command
        )
    ):
        raise ValueError("invalid_test_command")
    command = validate_command(
        {key: value for key, value in message.items() if key not in _PRIVATE_FIELDS}
    )
    assignment = command["assignment"]
    if (
        command["generation"] != worker.generation
        or assignment["workerId"] != worker.identity["workerId"]
        or assignment["poolId"] != worker.identity["poolId"]
        or assignment["host"] != worker.identity["hostId"]
        or assignment["allocationId"] != worker.identity["allocationId"]
    ):
        raise ValueError("stale_generation")
    return command, resolved, list(test_command)


def _stage_session(worker: FleetWorker, command: dict[str, Any]) -> dict[str, Any]:
    """Find the admitted session identity before consulting a retained result."""
    workspace = worker.workspace_root / command["workspaceKey"]
    issue_ref = f"{command['repository']}#{command['issue']}"
    assignment = command["assignment"]
    matches = [
        session
        for session in worker.journal.sessions.values()
        if session.get("generation") == command["generation"]
        and session.get("workerId") == assignment["workerId"]
        and session.get("poolId") == assignment["poolId"]
        and session.get("hostId") == assignment["host"]
        and session.get("allocationId") == assignment["allocationId"]
        and session.get("stage") == command["stage"]
        and issue_ref in session.get("issueRefs", [])
        and Path(session.get("workspace", "")) == workspace
        and isinstance(session.get("providerThreadId"), str)
    ]
    if len(matches) != 1:
        raise _StageError("stage_session_not_ready")
    return matches[0]


def _require_claimed_session(worker: FleetWorker, session: dict[str, Any]) -> None:
    """Require live admission only for a new execution, never for result replay."""
    if (
        worker.journal.draining
        or session.get("released", False)
        or session.get("admissionReserved") is not True
        or session.get("activity") != "idle"
        or session.get("outcome") is not None
    ):
        raise _StageError("stage_session_not_ready")


def _journal_command(
    worker: FleetWorker,
    command: dict[str, Any],
    session: dict[str, Any] | None,
    test_command: list[str],
) -> dict[str, Any]:
    """Bind durable idempotency without retaining prompt or test text."""
    return {
        **command,
        "workerId": worker.identity["workerId"],
        "targetKind": "sessions",
        "targetId": None if session is None else session["sessionId"],
        "operation": "run-stage",
        "testCommandSha256": digest(test_command),
    }


def _envelope(
    journal_command: dict[str, Any],
    command: dict[str, Any],
    outcome: str,
    *,
    head_revision: str | None = None,
    pull_request: dict[str, Any] | None = None,
    changed_paths: list[str] | None = None,
    tests: dict[str, Any] | None = None,
    reason_code: str | None = None,
    message: str | None = None,
    result_ref: str | None = None,
) -> dict[str, Any]:
    """Compose and validate the stage record inside the common worker receipt."""
    body = {
        "schema": RESULT_SCHEMA,
        "commandId": command["commandId"],
        "generation": command["generation"],
        "outcome": outcome,
        "stage": command["stage"],
        "workspaceKey": command["workspaceKey"],
        "baseRevision": command["baseRevision"],
        "headRevision": head_revision,
        "branch": command["branch"],
        "pullRequest": pull_request,
        "changedPaths": changed_paths or [],
        "tests": tests,
        "reasonCode": reason_code,
        "message": message,
        "resultRef": result_ref,
    }
    record = bind_result(command, {**body, "sha256": digest(body)})
    from hephaestus.fleet.journal import result_for

    return result_for(journal_command, outcome, **record)


def _status(workspace: Path) -> list[str]:
    """Return the bounded repository-relative dirty path classification."""
    try:
        output = run_git(
            ["git", "-C", str(workspace), "status", "--porcelain", "-z"],
            timeout=None,
        ).stdout
        return [path for _status, path in parse_porcelain_status(output)]
    except (OSError, RuntimeError, SubprocessError) as error:
        raise _StageError("workspace_unavailable") from error


def _head(workspace: Path) -> str:
    try:
        return run_git(
            ["git", "-C", str(workspace), "rev-parse", "HEAD"],
            timeout=None,
        ).stdout.strip()
    except (OSError, SubprocessError) as error:
        raise _StageError("workspace_unavailable") from error


def _write_registration(path: Path, value: dict[str, Any]) -> None:
    """Atomically retain stage ownership outside both the worktree and journal."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except Exception:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def _is_empty_runtime_placeholder(workspace: Path) -> bool:
    """Recognize only the empty runtime directories made by an admitted session."""
    expected = {
        workspace / ".fleet-runtime",
        workspace / ".fleet-runtime" / "home",
        workspace / ".fleet-runtime" / "tmp",
        workspace / ".fleet-runtime" / "xdg",
        workspace / ".fleet-runtime" / "xdg" / "cache",
        workspace / ".fleet-runtime" / "xdg" / "config",
        workspace / ".fleet-runtime" / "xdg" / "data",
    }
    paths = set(workspace.rglob("*"))
    return paths == expected and all(path.is_dir() and not path.is_symlink() for path in paths)


def _add_worktree(worker: FleetWorker, workspace: Path, base_revision: str) -> None:
    """Create a worktree while preserving an admitted session's empty runtime tree."""
    arguments = [
        "git",
        "-C",
        str(worker.workspace_root),
        "worktree",
        "add",
        "--detach",
        str(workspace),
        base_revision,
    ]
    if not workspace.exists():
        run_git(arguments, timeout=None)
        return
    runtime = workspace / ".fleet-runtime"
    with tempfile.TemporaryDirectory(
        prefix=".stage-runtime-", dir=worker.workspace_root
    ) as temporary:
        preserved = Path(temporary) / "runtime"
        runtime.rename(preserved)
        try:
            run_git(arguments, timeout=None)
        finally:
            preserved.rename(runtime)


def _prepare_workspace(worker: FleetWorker, command: dict[str, Any]) -> tuple[list[str], str]:
    """Create or reattach one generation-owned worktree without resetting edits."""
    workspace = worker.workspace_root / command["workspaceKey"]
    registration = worker.workspace_root / ".stage-receipts" / f"{command['workspaceKey']}.json"
    expected = {
        "schema": _WORKSPACE_SCHEMA,
        "workspaceKey": command["workspaceKey"],
        "generation": command["generation"],
        "baseRevision": command["baseRevision"],
    }
    try:
        if workspace.exists() and registration.is_file():
            try:
                retained = json.loads(registration.read_text())
            except (OSError, UnicodeError, json.JSONDecodeError) as error:
                raise _StageError("workspace_unregistered") from error
            if retained.get("generation") != command["generation"]:
                raise _StageError("workspace_generation_mismatch")
            if retained != expected:
                raise _StageError("workspace_base_mismatch")
            paths = _status(workspace)
            if not paths and _head(workspace) != command["baseRevision"]:
                raise _StageError("clean_reattach_base_mismatch")
        else:
            if workspace.exists() and not _is_empty_runtime_placeholder(workspace):
                raise _StageError("workspace_unregistered")
            _add_worktree(worker, workspace, command["baseRevision"])
            _write_registration(registration, expected)
            paths = _status(workspace)
    except _StageError:
        raise
    except (OSError, SubprocessError) as error:
        raise _StageError("workspace_unavailable") from error
    if len(paths) > MAX_PATHS:
        raise _StageError("workspace_change_limit")
    classification = "clean" if not paths else "dirty: " + ", ".join(paths[:128])
    return paths, classification


def _remaining(deadline: float) -> int:
    """Return a positive bounded subprocess timeout or report provider uncertainty."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ProviderError("stage deadline expired")
    return max(1, int(remaining))


def _run_turn(
    worker: FleetWorker,
    session: dict[str, Any],
    command: dict[str, Any],
    prompt: str,
    deadline: float,
) -> None:
    """Run exactly one provider turn through the admitted worker path."""
    worker._job_lease(session)
    worker._input(
        {
            "commandId": command["commandId"],
            "targetId": session["sessionId"],
            "payload": {"text": prompt},
        },
        session,
    )
    session_id = session["sessionId"]
    while True:
        current = worker.journal.sessions[session_id]
        outcome = current.get("outcome")
        if outcome is not None:
            break
        _remaining(deadline)
        worker.poll()
        time.sleep(0.01)
    if outcome != "completed":
        raise ProviderError("provider turn did not complete")


def _output_digest(*values: Any) -> str:
    digest_value = hashlib.sha256()
    for value in values:
        if value is None:
            continue
        digest_value.update(value if isinstance(value, bytes) else str(value).encode())
    return digest_value.hexdigest()


def _run_tests(
    command: dict[str, Any], test_command: list[str], workspace: Path, deadline: float
) -> tuple[dict[str, Any], str | None]:
    """Run the configured argv with the stage's independent test timeout."""
    started = time.monotonic()
    timeout = min(command["budgets"]["testTimeoutSeconds"], _remaining(deadline))
    record = {
        "commandDigest": digest(test_command),
        "exitCode": 0,
        "durationSeconds": 0,
        "summaryDigest": digest(""),
    }
    try:
        completed = run_subprocess(
            test_command,
            env=read_approved_parent_env(),
            cwd=workspace,
            check=False,
            timeout=timeout,
            max_output_bytes=MAX_OUTPUT_BYTES,
        )
    except TimeoutExpired as error:
        record.update(
            exitCode=124,
            durationSeconds=min(86_400, int(time.monotonic() - started)),
            summaryDigest=_output_digest(error.stdout, error.stderr),
        )
        return record, "test_timeout"
    except SubprocessOutputLimitExceeded as error:
        record.update(
            exitCode=1,
            durationSeconds=min(86_400, int(time.monotonic() - started)),
            summaryDigest=_output_digest(error.stdout, error.stderr),
        )
        return record, "test_output_limit"
    except OSError:
        record.update(
            exitCode=127,
            durationSeconds=min(86_400, int(time.monotonic() - started)),
            summaryDigest=digest("test_command_unavailable"),
        )
        return record, "test_failed"
    record.update(
        exitCode=completed.returncode,
        durationSeconds=min(86_400, int(time.monotonic() - started)),
        summaryDigest=_output_digest(completed.stdout, completed.stderr),
    )
    return record, None if completed.returncode == 0 else "test_failed"


def _changed_paths(workspace: Path, base_revision: str) -> list[str]:
    """Include committed and retained uncommitted paths relative to the admitted base."""
    try:
        output = run_git(
            ["git", "-C", str(workspace), "diff", "--name-only", "-z", base_revision, "--"],
            timeout=None,
        ).stdout
        committed = {path for path in output.split("\0") if path}
        paths = committed | set(_status(workspace))
    except (OSError, RuntimeError, SubprocessError) as error:
        raise _StageError("workspace_unavailable") from error
    if len(paths) > MAX_PATHS:
        raise _StageError("workspace_change_limit")
    return sorted(paths)


def _pull_request(command: dict[str, Any], deadline: float) -> dict[str, Any]:
    """Create the implementation PR without asking gh to push or fork."""
    body = f"Worker-owned stage implementation.\n\nCloses #{command['issue']}\n"
    completed = _gh_call(
        [
            "pr",
            "create",
            "--repo",
            command["repository"],
            "--head",
            command["branch"],
            "--title",
            f"feat(fleet): implement issue #{command['issue']}",
            "--body",
            body,
        ],
        check=True,
        deadline_s=deadline,
    )
    match = _PULL_REQUEST_URL.fullmatch(completed.stdout.strip())
    if match is None:
        raise _StageError("pr_creation_rejected")
    return {"number": int(match.group(1)), "url": match.group(0)}


def _publish_implementation(
    command: dict[str, Any], workspace: Path, deadline: float
) -> tuple[str, dict[str, Any]]:
    """Commit pending work, publish the admitted branch once, then create its PR."""
    pending = _status(workspace)
    try:
        committed = commit_if_changes(
            command["issue"],
            workspace,
            return_commit_sha=True,
            issue_title=f"Issue #{command['issue']}",
            issue_body=f"Closes #{command['issue']}",
            disable_hooks=False,
            claude_message_agent=None,
            signing_env_factory=build_git_signing_env,
            timeout=_remaining(deadline),
        )
    except (RuntimeError, CalledProcessError) as error:
        raise _StageError("commit_failed") from error
    if pending and committed is False:
        raise _StageError("commit_failed")
    head_revision = committed if isinstance(committed, str) else _head(workspace)
    try:
        publish_branch_if_absent(
            command["branch"], head_revision, workspace, timeout=_remaining(deadline)
        )
    except (OSError, TimeoutExpired):
        raise
    except (RuntimeError, SubprocessError) as error:
        raise _StageError("push_rejected") from error
    try:
        pull_request = _pull_request(command, deadline)
    except (OSError, TimeoutExpired):
        raise
    except (RuntimeError, SubprocessError) as error:
        raise _StageError("pr_creation_rejected") from error
    return head_revision, pull_request


def run_stage(
    worker: FleetWorker, message: dict[str, Any], *, prompt_body: str | None = None
) -> dict[str, Any]:
    """Run one admitted stage with private input, durable idempotency, and one receipt."""
    command, resolved_prompt, test_command = _validate_stage(worker, message, prompt_body)
    session: dict[str, Any] | None = None
    journal_command = _journal_command(worker, command, None, test_command)
    if hashlib.sha256(resolved_prompt.encode()).hexdigest() != command["promptSha256"]:
        return _envelope(
            journal_command,
            command,
            "failed",
            reason_code="prompt_digest_mismatch",
            message="Resolved prompt digest does not match the admitted command.",
        )
    try:
        session = _stage_session(worker, command)
    except _StageError as error:
        return _envelope(journal_command, command, "failed", reason_code=error.reason)
    journal_command = _journal_command(worker, command, session, test_command)
    existing = worker.journal.begin(journal_command)
    if existing is not None:
        return existing

    workspace = worker.workspace_root / command["workspaceKey"]
    deadline = time.monotonic() + command["budgets"]["deadlineSeconds"]
    changed_paths: list[str] = []
    classification: str | None = None
    tests: dict[str, Any] | None = None
    try:
        _require_claimed_session(worker, session)
        changed_paths, classification = _prepare_workspace(worker, command)
        try:
            _run_turn(worker, session, command, resolved_prompt, deadline)
        except ValueError:
            return _envelope(
                journal_command,
                command,
                "blocked",
                changed_paths=changed_paths,
                reason_code="provider_unreachable",
                message=classification,
            )
        tests, test_failure = _run_tests(command, test_command, workspace, deadline)
        if test_failure is not None:
            result = _envelope(
                journal_command,
                command,
                "failed",
                changed_paths=_changed_paths(workspace, command["baseRevision"]),
                tests=tests,
                reason_code=test_failure,
                message=classification,
            )
            worker.journal.complete(journal_command, result)
            return result
        if command["stage"] != "implementation":
            result = _envelope(
                journal_command,
                command,
                "blocked",
                head_revision=_head(workspace),
                changed_paths=_changed_paths(workspace, command["baseRevision"]),
                tests=tests,
                reason_code="plan_recorded"
                if command["stage"] == "planning"
                else "review_recorded",
                message=classification,
                result_ref=command["promptRef"],
            )
            worker.journal.complete(journal_command, result)
            return result
        head_revision, pull_request = _publish_implementation(command, workspace, deadline)
        result = _envelope(
            journal_command,
            command,
            "completed",
            head_revision=head_revision,
            pull_request=pull_request,
            changed_paths=_changed_paths(workspace, command["baseRevision"]),
            tests=tests,
            message=classification,
        )
        worker.journal.complete(journal_command, result)
        return result
    except _StageError as error:
        result = _envelope(
            journal_command,
            command,
            "failed",
            changed_paths=changed_paths,
            tests=tests,
            reason_code=error.reason,
            message=classification,
        )
        worker.journal.complete(journal_command, result)
        return result
    except (OSError, ProviderError, TimeoutExpired):
        # A provider, containment, deadline, or transport failure can have an
        # unknown side effect. Keep
        # the intent without a terminal receipt so replay cannot repeat the turn.
        return _envelope(
            journal_command,
            command,
            "blocked",
            changed_paths=changed_paths,
            tests=tests,
            reason_code="provider_unreachable",
            message=classification,
        )
