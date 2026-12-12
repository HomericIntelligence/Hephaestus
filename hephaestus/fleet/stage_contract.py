"""Check the closed stage command and stage result without granting execution."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, cast

Json = dict[str, Any]
MAX_INTEGER = 2**63 - 1
MAX_MESSAGE_BYTES = 64 * 1024
MAX_PATHS = 4096
MAX_PATH_BYTES = 4096
STAGE_SCHEMA = "hi/fleet/stage/v1"
RESULT_SCHEMA = "hi/fleet/stage-result/v1"
STAGES = frozenset({"planning", "implementation", "pr_review"})
PIPELINE_SESSION_STAGE = "pipeline"
OUTCOMES = frozenset({"completed", "blocked", "failed"})
_ASSIGNMENT = "workerId poolId host allocationId generation"
_BUDGETS = "deadlineSeconds testTimeoutSeconds maxTurns"
_STAGE_FIELDS = (
    "schema commandId idempotencyKey generation repository issue stage planSha256 "
    "baseRevision branch workspaceKey promptRef promptSha256 budgets assignment"
)
_RESULT_FIELDS = (
    "schema commandId generation outcome stage workspaceKey baseRevision headRevision "
    "branch pullRequest changedPaths tests reasonCode message resultRef sha256"
)
_PULL_REQUEST = "number url"
_TESTS = "commandDigest exitCode durationSeconds summaryDigest"
_REFERENCE = re.compile(r"[a-f0-9]{32}")
_DIGEST = re.compile(r"[a-f0-9]{64}")
_REVISION = re.compile(r"[a-f0-9]{40}")
_WORKSPACE_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,127}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_REPOSITORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
# Git accepts these refname rules; the contract keeps one narrow shared form.
_BRANCH = re.compile(r"(?![-.])[A-Za-z0-9_.\-/]{1,200}(?<![-./])")
_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/pull/[1-9][0-9]{0,9}")


def encoded(value: Any) -> bytes:
    """Match the worker's compact sorted UTF-8 JSON, without a newline."""
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()


def digest(value: Any) -> str:
    """Hash actual canonical stage bytes."""
    return hashlib.sha256(encoded(value)).hexdigest()


def envelope_digest(
    command: Json,
    *,
    tests_command: str | None,
    target_id: str | None,
    reservation_paths: Any = (),
    pull_request: Any = None,
) -> str:
    """Bind the closed stage command and its admitted transport envelope.

    The legacy command schema stays unchanged. The sibling fields cover every
    execution input that the command itself does not carry.
    """
    validate_command(command)
    if tests_command is not None and (
        not isinstance(tests_command, str) or not tests_command.strip()
    ):
        raise ValueError("invalid stage tests command")
    if target_id is not None:
        identifier(target_id)
    if not isinstance(reservation_paths, (list, tuple)):
        raise ValueError("invalid stage reservation paths")
    reservations = sorted({_repository_path(path) for path in reservation_paths})
    pull_request_intent: Json | None = None
    if pull_request is not None:
        pull_request_intent = dict(fields(pull_request, "number headRefName headRefOid"))
        integer(pull_request_intent["number"], minimum=1, maximum=10**9)
        _branch(pull_request_intent["headRefName"])
        revision(pull_request_intent["headRefOid"])
    return digest(
        {
            "command": command,
            "testsCommand": tests_command,
            "targetId": target_id,
            "reservationPaths": reservations,
            "pullRequest": pull_request_intent,
        }
    )


def fields(value: Any, names: str) -> Json:
    """Require exactly the declared object fields."""
    if not isinstance(value, dict) or set(value) != set(names.split()):
        raise ValueError("stage object has missing or unknown fields")
    return value


def identifier(value: Any) -> str:
    """Accept bounded opaque stage identifiers, never paths."""
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError("invalid stage identifier")
    return value


def integer(value: Any, *, minimum: int = 1, maximum: int = MAX_INTEGER) -> int:
    """Reject boolean, fractional, and out-of-range counters."""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError("invalid stage integer")
    return value


def sha(value: Any) -> str:
    """Require a lowercase full SHA-256 digest."""
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise ValueError("invalid stage digest")
    return value


def reference(value: Any) -> str:
    """Require a private object reference, which is never a path or URL."""
    if not isinstance(value, str) or _REFERENCE.fullmatch(value) is None:
        raise ValueError("invalid stage reference")
    return value


def revision(value: Any) -> str:
    """Require a lowercase full Git object identifier."""
    if not isinstance(value, str) or _REVISION.fullmatch(value) is None:
        raise ValueError("invalid stage revision")
    return value


def text(value: Any, *, maximum: int = 1024, multiline: bool = False) -> str:
    """Validate bounded text without using it as a path.

    Multiline text permits only the line-ending and tab characters; every other
    control character and DEL stays rejected.
    """
    allowed = {"\n", "\t", "\r"} if multiline else set()
    if (
        not isinstance(value, str)
        or not 1 <= len(value.encode()) <= maximum
        or any(
            (ord(character) < 32 and character not in allowed) or ord(character) == 127
            for character in value
        )
    ):
        raise ValueError("invalid stage text")
    return value


def _repository(value: Any) -> str:
    if not isinstance(value, str) or _REPOSITORY.fullmatch(value) is None:
        raise ValueError("invalid stage repository")
    return value


def _workspace_key(value: Any) -> str:
    if not isinstance(value, str) or _WORKSPACE_KEY.fullmatch(value) is None:
        raise ValueError("invalid stage workspace key")
    return value


def _branch(value: Any) -> str:
    if (
        not isinstance(value, str)
        or _BRANCH.fullmatch(value) is None
        or value == "HEAD"
        or value.startswith("/")
        or ".." in value
        or "@{" in value
        or "\\" in value
        or any(
            not component or component.startswith(".") or component.endswith(".lock")
            for component in value.split("/")
        )
    ):
        raise ValueError("invalid stage branch")
    return value


def _stage(value: Any) -> str:
    if not isinstance(value, str) or value not in STAGES:
        raise ValueError("invalid stage name")
    return value


def _nullable(check: Any, value: Any) -> Any:
    """Allow an explicit null or require the field through its own check."""
    return None if value is None else check(value)


def decode_object(data: bytes) -> Json:
    """Reject duplicate keys, nonfinite values, excessive depth, and invalid UTF-8."""

    def pairs(items: list[tuple[str, Any]]) -> Json:
        result: Json = {}
        for key, value in items:
            if key in result:
                raise ValueError("stage JSON has a duplicate key")
            result[key] = value
        return result

    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=pairs)
        pending = [(value, 0)]
        while pending:
            item, depth = pending.pop()
            if depth > 16:
                raise ValueError("stage JSON is too deep")
            if isinstance(item, dict):
                pending.extend((child, depth + 1) for child in item.values())
            elif isinstance(item, list):
                pending.extend((child, depth + 1) for child in item)
        encoded(value)
    except (UnicodeError, RecursionError, OverflowError) as error:
        raise ValueError("stage JSON is invalid") from error
    if not isinstance(value, dict):
        raise ValueError("stage JSON is not an object")
    return value


def validate_command(value: Any) -> Json:
    """Validate one control-to-worker command and return its canonical copy."""
    command = fields(value, _STAGE_FIELDS)
    if command["schema"] != STAGE_SCHEMA:
        raise ValueError("unsupported stage command schema")
    identifier(command["commandId"])
    identifier(command["idempotencyKey"])
    integer(command["generation"])
    _repository(command["repository"])
    integer(command["issue"])
    _stage(command["stage"])
    _nullable(sha, command["planSha256"])
    revision(command["baseRevision"])
    _nullable(_branch, command["branch"])
    _workspace_key(command["workspaceKey"])
    reference(command["promptRef"])
    sha(command["promptSha256"])
    _validate_budgets(command["budgets"])
    assignment = fields(command["assignment"], _ASSIGNMENT)
    identifier(assignment["workerId"])
    identifier(assignment["poolId"])
    text(assignment["host"])
    _nullable(identifier, assignment["allocationId"])
    if assignment["generation"] != command["generation"]:
        raise ValueError("stage assignment generation differs from the command")
    if command["stage"] == "implementation" and command["branch"] is None:
        raise ValueError("stage implementation requires a branch")
    # Every field is bounded, so the largest command stays near 3 KiB (~2.8 KiB).
    return cast(Json, json.loads(encoded(command)))


def _validate_budgets(value: Any) -> None:
    budgets = fields(value, _BUDGETS)
    integer(budgets["deadlineSeconds"], maximum=86_400)
    integer(budgets["testTimeoutSeconds"], maximum=86_400)
    integer(budgets["maxTurns"], maximum=1024)


def validate_result(value: Any) -> Json:
    """Validate one worker-to-control result against its own commitment."""
    result = fields(value, _RESULT_FIELDS)
    if result["schema"] != RESULT_SCHEMA:
        raise ValueError("unsupported stage result schema")
    sha(result["sha256"])
    body = {name: result[name] for name in _RESULT_FIELDS.split() if name != "sha256"}
    if digest(body) != result["sha256"]:
        raise ValueError("stage result digest does not match its fields")
    identifier(result["commandId"])
    integer(result["generation"])
    outcome = result["outcome"]
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise ValueError("invalid stage outcome")
    _stage(result["stage"])
    _workspace_key(result["workspaceKey"])
    revision(result["baseRevision"])
    _nullable(revision, result["headRevision"])
    _nullable(_branch, result["branch"])
    _validate_pull_request(result["pullRequest"])
    _validate_paths(result["changedPaths"])
    _validate_tests(result["tests"])
    _nullable(identifier, result["reasonCode"])
    _nullable(lambda item: text(item, maximum=MAX_MESSAGE_BYTES, multiline=True), result["message"])
    _nullable(reference, result["resultRef"])
    if (
        outcome == "completed"
        and result["stage"] == "implementation"
        and (
            result["headRevision"] is None
            or result["branch"] is None
            or result["pullRequest"] is None
        )
    ):
        raise ValueError("stage completed result requires a revision, branch, and pull request")
    if (
        outcome == "completed"
        and result["stage"] in {"planning", "pr_review"}
        and result["resultRef"] is None
    ):
        raise ValueError(
            "stage completed planning or pr_review result requires a private result reference"
        )
    if outcome == "failed" and result["reasonCode"] is None:
        raise ValueError("stage failed result requires a reason code")
    return cast(Json, json.loads(encoded(result)))


def _validate_pull_request(value: Any) -> None:
    if value is None:
        return
    pull_request = fields(value, _PULL_REQUEST)
    integer(pull_request["number"], minimum=1, maximum=10**9)
    if (
        not isinstance(pull_request["url"], str)
        or _URL.fullmatch(pull_request["url"]) is None
        or not pull_request["url"].endswith(f"/pull/{pull_request['number']}")
    ):
        raise ValueError("invalid stage pull request")


def _validate_paths(value: Any) -> None:
    if not isinstance(value, list) or len(value) > MAX_PATHS:
        raise ValueError("invalid stage changed paths")
    for path in value:
        _repository_path(path)


def _repository_path(value: Any) -> str:
    """Require a relative repository path, never an absolute one or a traversal."""
    if (
        not isinstance(value, str)
        or not 1 <= len(value.encode()) <= MAX_PATH_BYTES
        or value.startswith("/")
        or "\\" in value
        or "\0" in value
        or any(part in {"", ".", ".."} for part in value.split("/"))
    ):
        raise ValueError("invalid stage changed path")
    return value


def _validate_tests(value: Any) -> None:
    if value is None:
        return
    tests = fields(value, _TESTS)
    sha(tests["commandDigest"])
    integer(tests["exitCode"], minimum=0, maximum=255)
    integer(tests["durationSeconds"], minimum=0, maximum=86_400)
    sha(tests["summaryDigest"])


def bind_result(command: Json, value: Any) -> Json:
    """Require the result to agree with the admitted command."""
    result = validate_result(value)
    if result["commandId"] != command["commandId"]:
        raise ValueError("stage result command differs from the command")
    if result["generation"] != command["generation"]:
        raise ValueError("stage result generation differs from the command")
    if result["stage"] != command["stage"]:
        raise ValueError("stage result stage differs from the command")
    if result["workspaceKey"] != command["workspaceKey"]:
        raise ValueError("stage result workspace differs from the command")
    if result["baseRevision"] != command["baseRevision"]:
        raise ValueError("stage result base revision differs from the command")
    if (
        result["outcome"] == "completed"
        and result["stage"] == "implementation"
        and result["branch"] != command["branch"]
    ):
        raise ValueError("stage result branch differs from the command")
    return result
