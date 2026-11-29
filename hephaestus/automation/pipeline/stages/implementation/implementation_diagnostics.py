"""Bounded diagnostics for Git and publication failures.

This module holds the seven post-class helpers of the implementation stage.
Keep each signature and redaction limit unchanged. Tests and durable records
use these values.
"""

from __future__ import annotations

import re
from dataclasses import replace

from ...diagnostics import redact_diagnostic_text
from ...direct_scope_keys import is_full_commit_sha
from ...host_capabilities import HostCapabilityReceipt
from ...stage_base import JobResult, WorkItem


def _rebase_failure_diagnostic(result: JobResult) -> dict[str, object] | None:
    """Extract bounded rebase-recovery evidence from a host Git result."""
    value = result.value
    if not isinstance(value, dict):
        return None
    if value.get("failure_kind") not in {"signing", "continuation"}:
        return None
    if value.get("phase") not in {"stage_conflicts", "validate_index", "rebase_continue"}:
        return None
    returncode = value.get("returncode")
    if returncode is not None and (isinstance(returncode, bool) or not isinstance(returncode, int)):
        return None
    exception_class = value.get("exception_class")
    if exception_class is not None and (
        not isinstance(exception_class, str)
        or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", exception_class) is None
    ):
        return None
    diagnostic: dict[str, object] = {
        "failure_kind": value["failure_kind"],
        "phase": value["phase"],
        "receipt_error": redact_diagnostic_text(str(value.get("receipt_error") or ""))[:500],
        "stdout_tail": redact_diagnostic_text(result.stdout_tail)[-4000:],
        "stderr_tail": redact_diagnostic_text(result.stderr_tail)[-4000:],
    }
    if returncode is not None:
        diagnostic["returncode"] = returncode
    if exception_class is not None:
        diagnostic["exception_class"] = exception_class
    return diagnostic


def _publication_remote_changed(result: JobResult) -> bool:
    """Return whether exact publication proved that the remote head changed."""
    value = result.value
    return isinstance(value, dict) and value.get("failure_kind") in {
        "publish_lease_drift",
        "publish_remote_head_changed",
    }


def _publication_failure_diagnostic(result: JobResult) -> dict[str, object] | None:
    """Extract one allowlisted publication failure from a worker result."""
    value = result.value
    if not isinstance(value, dict):
        return None
    raw = value.get("publication_failure_diagnostic")
    if isinstance(raw, dict):
        required = {"failure_kind", "phase", "head_sha", "exception_class", "remote_state"}
        if not required.issubset(raw) or set(raw) - (required | {"returncode"}):
            return None
        failure_kind = raw.get("failure_kind")
        phase = raw.get("phase")
        head_sha = raw.get("head_sha")
        remote_state = raw.get("remote_state")
        exception_class = raw.get("exception_class")
        returncode = raw.get("returncode")
        if (
            failure_kind != "publication"
            or phase not in {"push", "remote_probe"}
            or not is_full_commit_sha(head_sha)
            or remote_state not in {"unchanged", "changed", "unverified"}
            or not isinstance(exception_class, str)
            or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", exception_class) is None
            or (
                returncode is not None
                and (isinstance(returncode, bool) or not isinstance(returncode, int))
            )
        ):
            return None
    else:
        state = value.get("publication_state")
        states = {
            "remote_absent": ("push", "absent"),
            "remote_unchanged": ("push", "unchanged"),
            "remote_changed": ("push", "changed"),
            "probe_failed": ("remote_probe", "unverified"),
        }
        if state not in states or not is_full_commit_sha(value.get("head_sha")):
            return None
        phase, remote_state = states[state]
        failure_kind = "publication"
        head_sha = value["head_sha"]
        process_failure = result.process_failure
        if process_failure is None:
            exception_class = None
            returncode = None
        else:
            exception_class = process_failure.exception_class
            returncode = process_failure.returncode
            if (
                not isinstance(exception_class, str)
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,99}", exception_class) is None
                or (
                    returncode is not None
                    and (isinstance(returncode, bool) or not isinstance(returncode, int))
                )
            ):
                return None
    diagnostic: dict[str, object] = {
        "failure_kind": failure_kind,
        "phase": phase,
        "head_sha": head_sha,
    }
    if returncode is not None:
        diagnostic["returncode"] = returncode
    if exception_class is not None:
        diagnostic["exception_class"] = exception_class
    diagnostic["remote_state"] = remote_state
    if result.stdout_tail:
        diagnostic["stdout_tail"] = redact_diagnostic_text(result.stdout_tail)[-4000:]
    if result.stderr_tail:
        diagnostic["stderr_tail"] = redact_diagnostic_text(result.stderr_tail)[-4000:]
    return diagnostic


def _rebase_runner_failure_diagnostic(result: JobResult) -> dict[str, object]:
    """Keep validated cleanup evidence for a recoverable rebase runner failure."""
    value = result.value if isinstance(result.value, dict) else {}
    diagnostic: dict[str, object] = {
        "failure_kind": value.get("failure_kind"),
        "cause": redact_diagnostic_text(result.error or "")[:500],
        "stdout_tail": redact_diagnostic_text(result.stdout_tail)[-4000:],
        "stderr_tail": redact_diagnostic_text(result.stderr_tail)[-4000:],
        "labels_unchanged": True,
    }
    receipt = value.get("capability_receipt")
    if type(receipt) is not HostCapabilityReceipt:
        return diagnostic
    try:
        replace(receipt)
    except (AttributeError, TypeError, ValueError):
        return diagnostic
    diagnostic.update(
        {
            "failed_step": receipt.failed_step,
            "cleanup_state": receipt.cleanup_state,
            "retained_root": redact_diagnostic_text(receipt.retained_root),
            "receipt_id": receipt.receipt_id,
            "purpose": receipt.purpose,
            "source_head_sha": receipt.target.source_head_sha,
            "persistence_error": redact_diagnostic_text(receipt.persistence_error),
            "persistence_exception_type": redact_diagnostic_text(
                receipt.persistence_exception_type
            ),
            "operating_system_error": redact_diagnostic_text(receipt.operating_system_error),
            "exception_type": receipt.exception_type,
            "return_code": receipt.return_code,
        }
    )
    return diagnostic


def _git_failure_summary(diagnostic: dict[str, object]) -> str:
    """Return one deterministic, redacted Git failure summary."""
    ordered = (
        ("failure_kind", diagnostic.get("failure_kind")),
        ("cause", diagnostic.get("cause")),
        ("phase", diagnostic.get("phase")),
        ("remote_state", diagnostic.get("remote_state")),
        ("returncode", diagnostic.get("returncode")),
        ("exception_class", diagnostic.get("exception_class")),
        ("failed_step", diagnostic.get("failed_step")),
        ("retained_root", diagnostic.get("retained_root")),
        ("stderr", diagnostic.get("stderr_tail")),
        ("stdout", diagnostic.get("stdout_tail")),
    )
    summary = "; ".join(f"{key}={value}" for key, value in ordered if value not in {None, ""})
    return redact_diagnostic_text(summary)[:500]


def _store_publication_failure_diagnostic(item: WorkItem, result: JobResult) -> str:
    """Store one validated publication diagnostic and return its summary."""
    diagnostic = _publication_failure_diagnostic(result)
    if diagnostic is not None:
        item.payload["publication_failure_diagnostic"] = diagnostic
        summary = _git_failure_summary(diagnostic)
    else:
        item.payload.pop("publication_failure_diagnostic", None)
        summary = _git_failure_fallback(result)
    item.payload["git_failure_summary"] = summary
    return summary


def _git_failure_fallback(result: JobResult) -> str:
    """Return a bounded fallback when a worker did not supply a valid receipt."""
    return redact_diagnostic_text(result.error or "Git operation failed")[:500]
