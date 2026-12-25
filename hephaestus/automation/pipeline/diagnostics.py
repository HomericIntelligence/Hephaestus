"""Centralized sanitization for durable pipeline diagnostics.

Raw stdout/stderr tails can contain source text, issue-controlled content,
URLs, or credentials, and a size bound is not a secrecy boundary.  Every
durable sink — the JSONL event log, item payload state, and review receipts —
routes its diagnostic text through :func:`redact_diagnostic_text` before
persistence.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from hephaestus.diagnostics import (
    redact_git_diagnostic,
    redact_private_key_blocks,
    redact_truncated_diagnostic_prefix,
)
from hephaestus.git.source_worktree import SourceWorkspaceRecoveryKind

__all__ = [
    "_JOB_RESULT_ERROR_MAX",
    "_JOB_RESULT_TAIL",
    "bounded_pipeline_diagnostic",
    "bounded_source_workspace_log_detail",
    "bounded_source_workspace_recovery",
    "rebase_conflict_event_fields",
    "redact_bounded_diagnostic_tails",
    "redact_diagnostic_text",
]

_JOB_RESULT_TAIL = 4000  # chars of stdout/stderr retained in a JobResult
_JOB_RESULT_ERROR_MAX = 500  # chars of error detail retained in a JobResult

_REDACTION = "<redacted>"
_REBASE_CONFLICT_OUTCOMES = frozenset(
    {"no_edit", "residual_markers", "out_of_scope_edit", "resolved_content"}
)


def _diagnostic_text(value: object) -> str:
    """Return diagnostic data as decoded text for pipeline redaction."""
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, memoryview):
        return value.tobytes().decode("utf-8", errors="replace")
    return str(value)


# Whole-value token patterns: the entire match is replaced.
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # GitHub tokens (ghp_/gho_/ghu_/ghs_/ghr_ + 36 base62 chars)
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[0-9A-Za-z]{36,}\b"),
    # AWS access keys
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # OpenAI-style sk- tokens
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),
    # Stripe-style secret keys
    re.compile(r"\bsk_(?:live|test)_[0-9A-Za-z]{16,}\b"),
)


def _redact_prefix_pattern(prefix_group: str) -> Callable[[re.Match[str]], str]:
    """Return the replacement callable for one prefix-preserving pattern."""

    def _replace(match: re.Match[str]) -> str:
        suffix = match.group("suffix") if "suffix" in match.groupdict() else ""
        return f"{match.group(prefix_group)}{_REDACTION}{suffix}"

    return _replace


# Prefix-preserving patterns: the captured prefix stays, the value is masked.
_PREFIX_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    # Authorization headers (Bearer / Basic / token)
    (
        re.compile(
            r"(?P<prefix>(?:authorization\s*[:=]\s*)(?:bearer|basic|token)\s+)"
            r"(?P<value>[^\s,;]+)",
            flags=re.IGNORECASE,
        ),
        "prefix",
        "value",
    ),
    # key=value / key:value credential assignments
    (
        re.compile(
            r"(?P<prefix>\b(?:token|api[_-]?key|apikey|access[_-]?token|"
            r"client[_-]?secret|password|passwd|secret)\b\s*[:=]\s*[\"']?)"
            r"(?P<value>[^\s,;}\"'\\\n]+)",
            flags=re.IGNORECASE,
        ),
        "prefix",
        "value",
    ),
    # user:password@ URL authorities (keep scheme+user and the trailing @)
    (
        re.compile(r"(?P<prefix>://[^/\s:@]+:)(?P<value>[^@\s/]+)(?P<suffix>@)"),
        "prefix",
        "value",
    ),
)


def redact_diagnostic_text(text: str) -> str:
    """Return *text* with secret-like content masked for durable persistence.

    Non-secret text is returned unchanged; values that look like credentials
    are replaced with ``<redacted>``.  The function is intentionally
    conservative: over-redaction is preferable to leaking a token into an
    append-only event log.
    """
    redacted = redact_private_key_blocks(text)
    for pattern in _TOKEN_PATTERNS:
        redacted = pattern.sub(_REDACTION, redacted)
    for pattern, prefix_group, _value_group in _PREFIX_PATTERNS:
        redacted = pattern.sub(_redact_prefix_pattern(prefix_group), redacted)
    return redacted


def bounded_pipeline_diagnostic(
    value: object, *, limit: int, prefix_truncated: bool = False
) -> str:
    """Return fully redacted pipeline diagnostic text within one size limit."""
    if limit <= 0:
        raise ValueError("Pipeline diagnostic limit must be positive")
    redacted = redact_diagnostic_text(_diagnostic_text(value))
    redacted = redact_git_diagnostic(redacted)
    if prefix_truncated:
        redacted = redact_truncated_diagnostic_prefix(redacted)
    return redacted[-limit:]


def redact_bounded_diagnostic_tails(
    stdout_tail: str, stderr_tail: str, *, limit: int
) -> dict[str, str]:
    """Return non-empty diagnostic tails redacted and bounded for persistence."""
    return {
        key: bounded_pipeline_diagnostic(tail, limit=limit)
        for key, tail in (("stdout_tail", stdout_tail), ("stderr_tail", stderr_tail))
        if tail
    }


def bounded_source_workspace_log_detail(value: object) -> str | None:
    """Return safe log detail only when redaction and size bounds keep it unchanged."""
    if not isinstance(value, str):
        return None
    detail = value.strip()
    if not detail:
        return None
    if bounded_pipeline_diagnostic(detail, limit=_JOB_RESULT_ERROR_MAX) != detail:
        return None
    return detail


def bounded_source_workspace_recovery(value: object) -> dict[str, object] | None:
    """Return safe, bounded fields for a source-workspace recovery event."""
    keys = {"kind", "item_number", "path", "receipt_path", "manual_action"}
    if not isinstance(value, dict) or set(value) != keys:
        return None
    kind = value.get("kind")
    item_number = value.get("item_number")
    path = value.get("path")
    receipt_path = value.get("receipt_path")
    manual_action = value.get("manual_action")
    if (
        not isinstance(kind, str)
        or kind not in {recovery_kind.value for recovery_kind in SourceWorkspaceRecoveryKind}
        or isinstance(item_number, bool)
        or not isinstance(item_number, int)
        or not isinstance(path, str)
        or not path
        or not isinstance(receipt_path, str)
        or not isinstance(manual_action, str)
        or not manual_action
    ):
        return None
    return {
        "kind": kind,
        "item_number": item_number,
        "path": redact_diagnostic_text(path)[:500],
        "receipt_path": redact_diagnostic_text(receipt_path)[:500],
        "manual_action": redact_diagnostic_text(manual_action)[:2000],
    }


def rebase_conflict_event_fields(value: object, error: str | None) -> dict[str, str]:
    """Return bounded event fields for a validated conflict classification."""
    if not isinstance(value, dict):
        return {}
    classification = value.get("conflict_resolution")
    if classification not in _REBASE_CONFLICT_OUTCOMES:
        return {}
    fields = {"rebase_conflict_resolution": str(classification)}
    if error:
        fields["rebase_conflict_diagnostic"] = redact_diagnostic_text(error)[:500]
    summary = value.get("agent_summary")
    if isinstance(summary, str) and summary:
        fields["rebase_conflict_agent_summary"] = redact_diagnostic_text(summary)[:500]
    return fields
