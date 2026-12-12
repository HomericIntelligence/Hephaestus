"""Durable journal for one sequential PR-review panel round.

The journal holds the controller state so a restart can resume a completed
participant slot or a pending publication. It also holds the pending
publication request, so a publication retry never runs the reviewers again.

A missing, malformed, incompatible, or expired record starts a fresh panel. It
never means approval.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hephaestus.automation.pipeline.github_jobs import (
    FrozenJson,
    ReconcilePrReviewRequest,
)
from hephaestus.automation.review_audit import ReviewAudit
from hephaestus.automation.review_panel import ReviewPanel, ReviewPanelError
from hephaestus.io.utils import safe_write

JOURNAL_SCHEMA_VERSION = 1
MAX_JOURNAL_BYTES = 2_000_000
MAX_PENDING_SUMMARY_CHARS = 65_000
MAX_PENDING_DIFF_CHARS = 2_000_000

_STATE_FIELDS = frozenset(
    {
        "schema_version",
        "round_id",
        "pr_number",
        "scope",
        "head_object_id",
        "source_digest",
        "panel",
        "deadline_epoch_seconds",
        "pending_publication",
    }
)
_PENDING_FIELDS = frozenset(
    {
        "pr_number",
        "issue_number",
        "findings",
        "review_diff",
        "resolved_thread_ids",
        "feedback",
        "summary",
        "deadline_s",
        "audit",
    }
)
_AUDIT_FIELDS = frozenset(
    {"grade", "summary", "body", "raw_feedback", "valid", "verdict", "findings"}
)


class ReviewPanelJournalError(ValueError):
    """One review-panel journal document is invalid."""


@dataclass(frozen=True)
class ReviewPanelJournalRecord:
    """Hold one durable panel round and its pending publication."""

    round_id: str
    pr_number: int
    scope: str
    head_object_id: str
    source_digest: str
    panel: dict[str, object]
    deadline_epoch_seconds: int
    pending_publication: dict[str, object] | None = None
    schema_version: int = JOURNAL_SCHEMA_VERSION

    def to_dict(self) -> dict[str, object]:
        """Return one JSON-compatible record mapping."""
        return {
            "schema_version": self.schema_version,
            "round_id": self.round_id,
            "pr_number": self.pr_number,
            "scope": self.scope,
            "head_object_id": self.head_object_id,
            "source_digest": self.source_digest,
            "panel": self.panel,
            "deadline_epoch_seconds": self.deadline_epoch_seconds,
            "pending_publication": self.pending_publication,
        }

    @classmethod
    def from_dict(cls, payload: object) -> ReviewPanelJournalRecord:
        """Decode one record with exact field and version checks."""
        data = _mapping(payload, "The review-panel journal is not a mapping.")
        if set(data) != _STATE_FIELDS:
            raise ReviewPanelJournalError("The review-panel journal fields do not match.")
        version = _integer(data["schema_version"], "The journal schema version is invalid.")
        if version != JOURNAL_SCHEMA_VERSION:
            raise ReviewPanelJournalError("The journal schema version is unsupported.")
        pending = data["pending_publication"]
        if pending is not None and not isinstance(pending, dict):
            raise ReviewPanelJournalError("The pending publication is not a mapping.")
        return cls(
            round_id=_text(data["round_id"], "The journal round ID is invalid."),
            pr_number=_positive(data["pr_number"], "The journal PR number is invalid."),
            scope=_text(data["scope"], "The journal scope is invalid."),
            head_object_id=_text(data["head_object_id"], "The journal head object is invalid."),
            source_digest=_text(data["source_digest"], "The journal source digest is invalid."),
            panel=dict(_mapping(data["panel"], "The journal panel state is invalid.")),
            deadline_epoch_seconds=_integer(
                data["deadline_epoch_seconds"], "The journal deadline is invalid."
            ),
            pending_publication=None if pending is None else dict(pending),
            schema_version=version,
        )


def journal_root(state_root: Path) -> Path:
    """Return the panel-journal directory below the repository state root."""
    return Path(state_root) / "review-panels"


def journal_path(state_root: Path, round_id: str) -> Path:
    """Return the journal path for one round."""
    if not isinstance(round_id, str) or not round_id or "/" in round_id or "\\" in round_id:
        raise ReviewPanelJournalError("The review-panel round ID is not a safe file name.")
    return journal_root(state_root) / f"{round_id}.json"


def save_journal(record: ReviewPanelJournalRecord, state_root: Path) -> None:
    """Write one journal record atomically."""
    payload = record.to_dict()
    serialized = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(serialized.encode("utf-8")) > MAX_JOURNAL_BYTES:
        raise ReviewPanelJournalError("The review-panel journal is too large.")
    safe_write(journal_path(state_root, record.round_id), serialized, backup=False)


def load_journal(state_root: Path, round_id: str) -> ReviewPanelJournalRecord | None:
    """Read one journal record, or return ``None`` when it cannot be used."""
    path = journal_path(state_root, round_id)
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if len(raw.encode("utf-8")) > MAX_JOURNAL_BYTES:
        return None
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    try:
        return ReviewPanelJournalRecord.from_dict(payload)
    except (ReviewPanelJournalError, TypeError, ValueError):
        return None


def delete_journal(state_root: Path, round_id: str) -> None:
    """Remove one journal record. A missing file is not an error."""
    try:
        journal_path(state_root, round_id).unlink()
    except FileNotFoundError:
        return
    except (OSError, ReviewPanelJournalError):
        return


def is_expired(record: ReviewPanelJournalRecord, now_epoch_seconds: int) -> bool:
    """Return whether the recorded wall-clock deadline has expired."""
    return record.deadline_epoch_seconds <= now_epoch_seconds


def restore_panel(record: ReviewPanelJournalRecord) -> ReviewPanel | None:
    """Restore the recorded controller state, or return ``None`` when invalid."""
    try:
        return ReviewPanel.from_dict(record.panel)
    except (ReviewPanelError, TypeError, ValueError):
        return None


def encode_pending_publication(
    request: ReconcilePrReviewRequest, audit: ReviewAudit
) -> dict[str, object]:
    """Encode one pending publication request and its audit."""
    findings = request.findings.thaw()
    feedback = request.feedback.thaw()
    return {
        "pr_number": request.pr_number,
        "issue_number": request.issue_number,
        "findings": findings if isinstance(findings, list) else [],
        "review_diff": request.review_diff[:MAX_PENDING_DIFF_CHARS],
        "resolved_thread_ids": list(request.resolved_thread_ids),
        "feedback": feedback if isinstance(feedback, dict) else {},
        "summary": request.summary[:MAX_PENDING_SUMMARY_CHARS],
        "deadline_s": max(
            0.001,
            float(request.deadline_s) - _monotonic(),
        ),
        "audit": {
            "grade": audit.grade,
            "summary": audit.summary,
            "body": audit.body,
            "raw_feedback": audit.raw_feedback,
            "valid": audit.valid,
            "verdict": audit.verdict,
            "findings": [dict(finding) for finding in audit.findings],
        },
    }


def decode_pending_publication(
    payload: object,
    *,
    base_deadline_s: float,
    now_monotonic: float | None = None,
) -> tuple[ReconcilePrReviewRequest, ReviewAudit]:
    """Decode one pending publication and reanchor its deadline.

    Args:
        payload: The encoded pending publication.
        base_deadline_s: The absolute monotonic deadline for the new attempt.
        now_monotonic: Optional current monotonic clock for a deterministic read.

    Returns:
        The request and the audit.

    Raises:
        ReviewPanelJournalError: When the document is unusable.

    """
    data = _mapping(payload, "The pending publication is not a mapping.")
    if set(data) != _PENDING_FIELDS:
        raise ReviewPanelJournalError("The pending publication fields do not match.")
    remaining = _finite_positive(data["deadline_s"], "The pending publication deadline is invalid.")
    now = _monotonic() if now_monotonic is None else float(now_monotonic)
    deadline_s = min(float(base_deadline_s), now + remaining)
    if not math.isfinite(deadline_s) or deadline_s <= 0:
        raise ReviewPanelJournalError("The pending publication deadline is invalid.")
    audit_data = _mapping(data["audit"], "The pending publication audit is invalid.")
    if set(audit_data) != _AUDIT_FIELDS:
        raise ReviewPanelJournalError("The pending publication audit fields do not match.")
    findings = data["findings"]
    feedback = data["feedback"]
    if not isinstance(findings, list) or not isinstance(feedback, dict):
        raise ReviewPanelJournalError("The pending publication payload is invalid.")
    resolved = data["resolved_thread_ids"]
    if not isinstance(resolved, list):
        raise ReviewPanelJournalError("The pending publication thread list is invalid.")
    audit_findings = audit_data["findings"]
    if not isinstance(audit_findings, list):
        raise ReviewPanelJournalError("The pending publication audit findings are invalid.")
    valid = audit_data["valid"]
    if type(valid) is not bool:
        raise ReviewPanelJournalError("The pending publication audit validity is invalid.")
    request = ReconcilePrReviewRequest(
        pr_number=_positive(data["pr_number"], "The pending publication PR number is invalid."),
        findings=FrozenJson.snapshot(findings),
        review_diff=_text(data["review_diff"], "The pending publication diff is invalid."),
        deadline_s=deadline_s,
        resolved_thread_ids=tuple(
            _text(item, "A pending publication thread ID is invalid.") for item in resolved
        ),
        feedback=FrozenJson.snapshot(feedback),
        issue_number=(
            None
            if data["issue_number"] is None
            else _positive(data["issue_number"], "The pending publication issue number is invalid.")
        ),
        summary=_text(data["summary"], "The pending publication summary is invalid."),
    )
    audit = ReviewAudit(
        grade=_optional_text(audit_data["grade"], "The pending audit grade is invalid."),
        summary=_text(audit_data["summary"], "The pending audit summary is invalid."),
        findings=tuple(dict(item) for item in audit_findings if isinstance(item, dict)),
        raw_feedback=_text(audit_data["raw_feedback"], "The pending audit feedback is invalid."),
        valid=valid,
        verdict=_optional_text(audit_data["verdict"], "The pending audit verdict is invalid."),
        body=_text(audit_data["body"], "The pending audit body is invalid."),
    )
    return request, audit


def wall_clock_seconds() -> int:
    """Return the wall-clock epoch for the panel recovery deadline."""
    return int(time.time())


def _monotonic() -> float:
    """Return the monotonic clock used for deadline reanchoring."""
    return time.monotonic()


def _mapping(value: object, message: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReviewPanelJournalError(message)
    return dict(value)


def _text(value: object, message: str) -> str:
    if not isinstance(value, str):
        raise ReviewPanelJournalError(message)
    return value


def _optional_text(value: object, message: str) -> str | None:
    if value is None:
        return None
    return _text(value, message)


def _integer(value: object, message: str) -> int:
    if type(value) is not int:
        raise ReviewPanelJournalError(message)
    return value


def _positive(value: object, message: str) -> int:
    number = _integer(value, message)
    if number < 1:
        raise ReviewPanelJournalError(message)
    return number


def _finite_positive(value: object, message: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ReviewPanelJournalError(message)
    if not math.isfinite(float(value)) or float(value) <= 0:
        raise ReviewPanelJournalError(message)
    return float(value)


__all__ = [
    "JOURNAL_SCHEMA_VERSION",
    "MAX_JOURNAL_BYTES",
    "ReviewPanelJournalError",
    "ReviewPanelJournalRecord",
    "decode_pending_publication",
    "delete_journal",
    "encode_pending_publication",
    "is_expired",
    "journal_path",
    "journal_root",
    "load_journal",
    "restore_panel",
    "save_journal",
    "wall_clock_seconds",
]
