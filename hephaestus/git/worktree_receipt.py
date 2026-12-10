"""Closed failure metadata for implementation writer receipts."""

import re
from dataclasses import dataclass
from enum import StrEnum


class WorktreeReceiptDisposition(StrEnum):
    """Retry policy for a writer-receipt validation failure."""

    OPERATIONAL = "operational"
    DETERMINISTIC = "deterministic"


@dataclass(frozen=True, slots=True)
class WorktreeReceiptDiagnostic:
    """Safe field-level evidence for a deterministic receipt failure."""

    field: str
    expected: str
    actual: str


_FIELD = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\Z")
_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
_BRANCH_FORBIDDEN = frozenset(" ~^:?*[\\")
_ACTUAL_TOKENS = frozenset(
    {"invalid", "mismatch", "missing", "non_regular", "symlink", "exceeds_limit"}
)
_BRANCH_VALUE_FIELDS = frozenset({"writer.branch", "writer.head", "adoption.head"})
_EXPECTED_BY_FIELD = {
    "writer.branch": frozenset({"match", "valid", "branch_ref"}),
    "writer.head": frozenset({"match", "expected_new_head"}),
    "writer.receipt": frozenset({"valid"}),
    "writer.transition": frozenset({"valid"}),
    "writer.handoff": frozenset({"present"}),
    "adoption.head": frozenset({"match"}),
    "evidence.parent_type": frozenset({"directory"}),
    "evidence.parent_path": frozenset({"canonical"}),
    "evidence.file_type": frozenset({"regular_file"}),
    "evidence.size": frozenset({"within_limit"}),
    "receipt": frozenset({"present"}),
    "receipt.schema": frozenset({"closed_schema"}),
    "receipt.schema_version": frozenset({"integer"}),
    "receipt.content": frozenset({"utf8_json_object", "valid_record"}),
    "receipt.repository": frozenset({"string"}),
    "receipt.repository_identity": frozenset({"string"}),
    "receipt.ownership_key": frozenset({"string"}),
    "receipt.item_number": frozenset({"integer"}),
    "receipt.lane": frozenset({"source_lane"}),
    "receipt.path": frozenset({"path"}),
    "receipt.revision": frozenset({"string"}),
    "receipt.generation": frozenset({"positive_integer"}),
    "receipt.detached": frozenset({"boolean"}),
    "receipt.branch": frozenset({"optional_branch"}),
    "receipt.obligations": frozenset({"string_sequence"}),
    "receipt.dirty_claim": frozenset({"valid_record"}),
    "receipt.file_type": frozenset({"regular_file"}),
    "receipt.size": frozenset({"within_limit"}),
    "transition.schema": frozenset({"closed_schema"}),
    "transition.lane": frozenset({"implementation"}),
    "transition.transition": frozenset({"direct_or_adopted"}),
    "transition.phase": frozenset({"known_phase"}),
    "transition.journal": frozenset({"present"}),
    "transition.journal_digest": frozenset({"sha256", "content_digest", "match"}),
    "transition.target_ref_revision": frozenset({"commit_sha", "matches_transition"}),
    "transition.content": frozenset({"valid_record", "utf8_json_object"}),
    "transition.predecessor": frozenset({"valid_receipt"}),
    "transition.successor": frozenset({"valid_receipt"}),
    "transition.file_type": frozenset({"regular_file"}),
    "transition.repository": frozenset({"match"}),
    "transition.repository_identity": frozenset({"match"}),
    "transition.ownership_key": frozenset({"match"}),
    "transition.item_number": frozenset({"match"}),
    "transition.predecessor_path": frozenset({"match"}),
    "transition.successor_path": frozenset({"match"}),
    "transition.predecessor_item": frozenset({"match"}),
    "transition.successor_item": frozenset({"match"}),
    "transition.predecessor_lane": frozenset({"implementation"}),
    "transition.successor_lane": frozenset({"implementation"}),
    "transition.predecessor_repository": frozenset({"match"}),
    "transition.successor_repository": frozenset({"match"}),
    "transition.predecessor_repository_identity": frozenset({"match"}),
    "transition.successor_repository_identity": frozenset({"match"}),
    "transition.predecessor_ownership_key": frozenset({"match"}),
    "transition.successor_ownership_key": frozenset({"match"}),
    "transition.predecessor_generation": frozenset({"positive_integer"}),
    "transition.successor_generation": frozenset({"successor"}),
    "transition.obligations": frozenset({"match"}),
    "transition.successor_detached": frozenset({"false"}),
    "transition.successor_branch": frozenset({"present"}),
    "transition.predecessor_branch": frozenset({"matches_detached"}),
    "transition.predecessor_revision": frozenset({"commit_sha"}),
    "transition.successor_revision": frozenset({"commit_sha"}),
}


def _is_safe_branch(value: str) -> bool:
    """Return whether a value is a bounded, non-path Git branch name."""
    if not value or len(value) > 255 or value in {"@", "HEAD"}:
        return False
    if value.startswith(("-", "/", ".")) or value.endswith(("/", ".", ".lock")):
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    if any(char in _BRANCH_FORBIDDEN for char in value):
        return False
    if ".." in value or "//" in value or "@{" in value:
        return False
    return all(
        component and not component.startswith(".") and not component.endswith(".lock")
        for component in value.split("/")
    )


def _is_safe_branch_or_sha(value: str) -> bool:
    """Accept a full commit SHA or a Git-valid branch name."""
    return bool(_FULL_SHA.fullmatch(value) or _is_safe_branch(value))


def normalize_worktree_receipt_metadata(
    disposition: WorktreeReceiptDisposition,
    diagnostic: WorktreeReceiptDiagnostic | None,
) -> tuple[WorktreeReceiptDisposition, WorktreeReceiptDiagnostic | None]:
    """Retain metadata only for a complete, safe deterministic failure."""
    if disposition is not WorktreeReceiptDisposition.DETERMINISTIC or diagnostic is None:
        return WorktreeReceiptDisposition.OPERATIONAL, None
    if not isinstance(diagnostic, WorktreeReceiptDiagnostic):
        return WorktreeReceiptDisposition.OPERATIONAL, None
    if not isinstance(diagnostic.field, str) or not _FIELD.fullmatch(diagnostic.field):
        return WorktreeReceiptDisposition.OPERATIONAL, None
    if len(diagnostic.field) > 128:
        return WorktreeReceiptDisposition.OPERATIONAL, None
    expected_values = _EXPECTED_BY_FIELD.get(diagnostic.field)
    if expected_values is None:
        return WorktreeReceiptDisposition.OPERATIONAL, None
    expected, actual = diagnostic.expected, diagnostic.actual
    if not isinstance(expected, str) or not isinstance(actual, str):
        return WorktreeReceiptDisposition.OPERATIONAL, None
    if not expected or not actual or len(expected) > 255 or len(actual) > 255:
        return WorktreeReceiptDisposition.OPERATIONAL, None
    branch_value = diagnostic.field in _BRANCH_VALUE_FIELDS
    if expected not in expected_values and not (branch_value and _is_safe_branch_or_sha(expected)):
        return WorktreeReceiptDisposition.OPERATIONAL, None
    if actual not in _ACTUAL_TOKENS and not (branch_value and _is_safe_branch_or_sha(actual)):
        return WorktreeReceiptDisposition.OPERATIONAL, None
    return disposition, diagnostic


class WorktreeCreationReceiptError(RuntimeError):
    """Report writer-receipt failure with safe optional routing metadata."""

    def __init__(
        self,
        message: str,
        *,
        recovery: dict[str, object] | None = None,
        disposition: WorktreeReceiptDisposition = WorktreeReceiptDisposition.OPERATIONAL,
        diagnostic: WorktreeReceiptDiagnostic | None = None,
    ) -> None:
        """Initialize the compatible message, recovery, and validated metadata."""
        super().__init__(message)
        self.recovery = recovery
        self.disposition, self.diagnostic = normalize_worktree_receipt_metadata(
            disposition, diagnostic
        )
