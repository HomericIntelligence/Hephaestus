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
_TOKEN = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\Z")
_FULL_SHA = re.compile(r"[0-9a-fA-F]{40}\Z")
_BRANCH_FORBIDDEN = frozenset(" ~^:?*[\\")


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
    return all(component and not component.endswith(".lock") for component in value.split("/"))


def _is_safe_value(value: object) -> bool:
    """Accept closed tokens, full commit SHAs, and validated branch names."""
    if not isinstance(value, str) or not value or len(value) > 255:
        return False
    return bool(_TOKEN.fullmatch(value) or _FULL_SHA.fullmatch(value) or _is_safe_branch(value))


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
    if len(diagnostic.field) > 128 or not all(
        _is_safe_value(value) for value in (diagnostic.expected, diagnostic.actual)
    ):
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
