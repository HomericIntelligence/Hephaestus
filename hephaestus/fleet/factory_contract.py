"""Validate Agamemnon factory dispatch messages and role outcomes.

The factory dispatch subject carries ``hi/agamemnon/factory-dispatch/v1``
payloads from Agamemnon to one role pool. The worker supervisor accepts only
bounded, exact-shape payloads and maps each role to its artifact and verdict
kind. The module has no transport or process side effects.
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

DISPATCH_SCHEMA = "hi/agamemnon/factory-dispatch/v1"
SUBJECT_PREFIX = "hi.myrmidon.pipeline"
WORK_ROLES = frozenset({"research", "plan", "implementation", "drive-green"})
ROLE_ARTIFACT_KINDS: dict[str, str] = {
    "research": "research-digest",
    "plan": "plan-digest",
    "implementation": "pr-head",
    "drive-green": "pr-head",
}
ROLE_VERDICTS: dict[str, frozenset[str]] = {
    "research": frozenset({"research-go", "research-no-go"}),
    "plan": frozenset({"plan-go", "plan-no-go"}),
    "implementation": frozenset({"implementation-go", "implementation-no-go"}),
    "drive-green": frozenset({"implementation-no-go"}),
}
_DISPATCH_FIELDS = frozenset(
    {
        "schema",
        "taskId",
        "repository",
        "issue",
        "state",
        "generation",
        "attempt",
        "role",
        "rework",
        "artifact",
        "artifacts",
        "approvals",
        "lastVerdict",
        "outboxId",
    }
)
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,255}")
_REPOSITORY = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")
_STATE = re.compile(r"state:[a-z0-9-]{1,64}")
_SUBJECT = re.compile(
    r"hi\.myrmidon\.pipeline\.(research|plan|implementation|drive-green)\.task\.([A-Za-z0-9][A-Za-z0-9_-]{0,255})"
)
_ARTIFACT = re.compile(r"[^\s]{1,512}")
_MAX_JSON_BYTES = 65_536


@dataclass(frozen=True)
class MergeRiskDecision:
    """Deterministic autonomous-merge classification for one pull request.

    Attributes:
        autonomous: Whether autonomous merge is allowed.
        reasons: Stable low-cardinality reasons that deny autonomous merge.

    """

    autonomous: bool
    reasons: tuple[str, ...]


_PROTECTED_PREFIXES = (
    "docs/adr/",
    ".github/workflows/",
    "configs/nats/",
    "configs/nomad/",
)
_PROTECTED_FILES = frozenset({".gitmodules"})
_SECRET_EXTENSIONS = (
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".truststore",
)
_SECRET_NAMES = (
    "credentials.*",
    "secrets.*",
    "*secret*.*",
    ".env",
    ".env.*",
    "*.env",
)


@dataclass(frozen=True)
class FactoryDispatch:
    """One validated factory dispatch payload.

    Attributes:
        task_id: Durable Agamemnon factory task identifier.
        repository: Canonical ``owner/repository`` work repository.
        issue: Positive GitHub issue number.
        state: Current authoritative ``state:*`` label in the payload.
        generation: Admitted task generation for lease fencing.
        attempt: Role attempt counter shown to the worker.
        role: Role pool that received the dispatch.
        rework: Whether this dispatch is a rework round.
        artifact: Current artifact digest or PR head, if any.
        artifacts: Known artifact fields from the task projection.
        approvals: Current research, plan, and implementation approvals.
        last_verdict: Last recorded verdict object, or ``None``.
        outbox_id: Durable outbox record identifier.

    """

    task_id: str
    repository: str
    issue: int
    state: str
    generation: int
    attempt: int
    role: str
    rework: bool
    artifact: str
    artifacts: dict[str, str]
    approvals: dict[str, bool]
    last_verdict: dict[str, object] | None
    outbox_id: str


def _object(value: object, message: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise ValueError(message)
    return value


def _positive_int(value: object, message: str) -> int:
    if type(value) is not int or value < 1 or value > 2**63 - 1:
        raise ValueError(message)
    return value


def _identifier(value: object, message: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ValueError(message)
    return value


def _string_map(value: object, message: str) -> dict[str, str]:
    raw = _object(value, message)
    result: dict[str, str] = {}
    if len(raw) > 32:
        raise ValueError(message)
    for key, item in raw.items():
        if not isinstance(key, str) or len(key) > 128 or not isinstance(item, str):
            raise ValueError(message)
        if len(item.encode("utf-8")) > 1024:
            raise ValueError(message)
        result[key] = item
    return result


def _approval_map(value: object) -> dict[str, bool]:
    raw = _object(value, "factory dispatch approvals are invalid")
    result: dict[str, bool] = {}
    if len(raw) > 16:
        raise ValueError("factory dispatch approvals are invalid")
    for key, item in raw.items():
        if not isinstance(key, str) or type(item) is not bool:
            raise ValueError("factory dispatch approvals are invalid")
        result[key] = item
    return result


def _verdict(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    raw = _object(value, "factory dispatch lastVerdict is invalid")
    try:
        encoded = json.dumps(
            raw, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError) as error:
        raise ValueError("factory dispatch lastVerdict is invalid") from error
    if len(encoded.encode("utf-8")) > _MAX_JSON_BYTES:
        raise ValueError("factory dispatch lastVerdict is invalid")
    return raw


def parse_dispatch(
    value: object,
    *,
    expected_role: str | None = None,
    expected_task_id: str | None = None,
) -> FactoryDispatch:
    """Validate one factory dispatch payload.

    Args:
        value: Decoded JSON payload object.
        expected_role: Optional role that must match the payload role.
        expected_task_id: Optional task identifier that must match the payload.

    Returns:
        The validated :class:`FactoryDispatch`.

    Raises:
        ValueError: If the payload is malformed, oversized, or mismatched.

    """
    raw = _object(value, "factory dispatch is not an object")
    if set(raw) != _DISPATCH_FIELDS:
        raise ValueError("factory dispatch has missing or unknown fields")
    if raw["schema"] != DISPATCH_SCHEMA:
        raise ValueError("unsupported factory dispatch schema")
    task_id = _identifier(raw["taskId"], "factory dispatch taskId is invalid")
    if expected_task_id is not None and task_id != expected_task_id:
        raise ValueError("factory dispatch taskId does not match subject")
    repository = raw["repository"]
    if (
        not isinstance(repository, str)
        or _REPOSITORY.fullmatch(repository) is None
        or ".." in repository
    ):
        raise ValueError("factory dispatch repository is invalid")
    issue = _positive_int(raw["issue"], "factory dispatch issue is invalid")
    state = raw["state"]
    if not isinstance(state, str) or _STATE.fullmatch(state) is None:
        raise ValueError("factory dispatch state is invalid")
    generation = _positive_int(raw["generation"], "factory dispatch generation is invalid")
    attempt = _positive_int(raw["attempt"], "factory dispatch attempt is invalid")
    role = raw["role"]
    if not isinstance(role, str) or role not in WORK_ROLES:
        raise ValueError("factory dispatch role is invalid")
    if expected_role is not None and role != expected_role:
        raise ValueError("factory dispatch role does not match worker role")
    if type(raw["rework"]) is not bool:
        raise ValueError("factory dispatch rework is invalid")
    artifact = raw["artifact"]
    if not isinstance(artifact, str) or (artifact and _ARTIFACT.fullmatch(artifact) is None):
        raise ValueError("factory dispatch artifact is invalid")
    return FactoryDispatch(
        task_id=task_id,
        repository=repository,
        issue=issue,
        state=state,
        generation=generation,
        attempt=attempt,
        role=role,
        rework=bool(raw["rework"]),
        artifact=artifact,
        artifacts=_string_map(raw["artifacts"], "factory dispatch artifacts are invalid"),
        approvals=_approval_map(raw["approvals"]),
        last_verdict=_verdict(raw["lastVerdict"]),
        outbox_id=_identifier(raw["outboxId"], "factory dispatch outboxId is invalid"),
    )


def dispatch_subject(role: str, task_id: str) -> str:
    """Return the role-addressed dispatch subject for one task.

    Args:
        role: One of :data:`WORK_ROLES`.
        task_id: Validated task identifier.

    Returns:
        The NATS subject ``hi.myrmidon.pipeline.<role>.task.<taskId>``.

    Raises:
        ValueError: If the role or task identifier is invalid.

    """
    if role not in WORK_ROLES:
        raise ValueError("invalid factory role")
    _identifier(task_id, "invalid factory task identifier")
    return f"{SUBJECT_PREFIX}.{role}.task.{task_id}"


def parse_dispatch_subject(subject: str) -> tuple[str, str]:
    """Parse a role-addressed factory dispatch subject.

    Args:
        subject: NATS message subject.

    Returns:
        A ``(role, task_id)`` tuple.

    Raises:
        ValueError: If the subject is not a factory dispatch subject.

    """
    match = _SUBJECT.fullmatch(subject)
    if match is None:
        raise ValueError("not a factory dispatch subject")
    return match.group(1), match.group(2)


def validate_artifact(role: str, artifact_kind: str, artifact: str) -> None:
    """Require the artifact kind and value admitted for one role.

    Args:
        role: Worker role that produced the artifact.
        artifact_kind: Artifact kind reported by the stage result.
        artifact: Non-empty digest or head value.

    Raises:
        ValueError: If the kind does not match the role or the value is invalid.

    """
    if role not in ROLE_ARTIFACT_KINDS:
        raise ValueError("invalid factory role")
    if artifact_kind != ROLE_ARTIFACT_KINDS[role]:
        raise ValueError("factory artifact kind does not match role")
    if _ARTIFACT.fullmatch(artifact) is None:
        raise ValueError("factory artifact is invalid")


def validate_verdict(role: str, verdict: str) -> None:
    """Require a verdict kind admitted for one role.

    Args:
        role: Worker role that produced the verdict.
        verdict: Verdict kind reported by the review result.

    Raises:
        ValueError: If the role cannot record that verdict.

    """
    allowed = ROLE_VERDICTS.get(role)
    if allowed is None or verdict not in allowed:
        raise ValueError("factory verdict does not match role")


def _normalized_path(path: str) -> str | None:
    if not path or path.startswith("/"):
        return None
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return path


def _is_secret_path(path: str) -> bool:
    lowered = path.lower()
    name = lowered.rsplit("/", 1)[-1]
    if any(part in {"secrets", ".secrets"} for part in lowered.split("/")):
        return True
    if lowered.endswith(_SECRET_EXTENSIONS):
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _SECRET_NAMES)


def _path_denies_autonomous(
    path: str,
    protected_paths: Sequence[str],
    submodule_prefixes: Sequence[str],
) -> str | None:
    if path in _PROTECTED_FILES:
        return "protected_path"
    if path.startswith(_PROTECTED_PREFIXES):
        return "protected_path"
    if any(path == prefix or path.startswith(prefix + "/") for prefix in submodule_prefixes):
        return "submodule_change"
    if any(
        path == prefix or path.startswith(prefix.rstrip("/") + "/")
        for prefix in protected_paths
        if prefix
    ):
        return "protected_path"
    if _is_secret_path(path):
        return "secret_path"
    return None


def classify_merge_risk(
    paths: Sequence[str],
    *,
    model_escalated: bool = False,
    protected_paths: Sequence[str] = (),
    submodule_prefixes: Sequence[str] = (),
) -> MergeRiskDecision:
    """Classify changed paths under the deterministic low-risk merge policy.

    Args:
        paths: Repository-relative changed paths from the pull request.
        model_escalated: Whether a model escalated this change as high risk.
        protected_paths: Repository-defined paths that deny autonomous merge.
        submodule_prefixes: Submodule directories whose changes deny merge.

    Returns:
        The decision and the stable reason codes.

    """
    reasons: set[str] = set()
    if model_escalated:
        reasons.add("model_escalated")
    if not paths:
        reasons.add("no_changed_paths")
    if len(paths) > 4096:
        reasons.add("file_limit")
    for raw_path in paths:
        path = _normalized_path(raw_path)
        if path is None:
            reasons.add("invalid_path")
            continue
        reason = _path_denies_autonomous(path, protected_paths, submodule_prefixes)
        if reason is not None:
            reasons.add(reason)
    ordered = tuple(sorted(reasons))
    return MergeRiskDecision(autonomous=not ordered, reasons=ordered)


def json_object(value: dict[str, Any]) -> dict[str, object]:
    """Return a bounded JSON object for optional worker findings.

    Args:
        value: Mapping to encode and bound.

    Returns:
        The validated mapping with a plain object type.

    Raises:
        ValueError: If the value is not JSON encodable or exceeds the bound.

    """
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
    except (TypeError, ValueError) as error:
        raise ValueError("factory findings are invalid") from error
    if len(encoded.encode("utf-8")) > _MAX_JSON_BYTES:
        raise ValueError("factory findings are invalid")
    return dict(value)
