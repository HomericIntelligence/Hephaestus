"""Pure content-based review coverage decisions for pull requests.

This module compares a captured pull-request snapshot with the content that an
earlier canonical review covered. It performs no Git, GitHub, filesystem,
clock, or model operation. The caller supplies a complete snapshot and the
prior coverage record.

Coverage is private routing and recovery state. It is not an attestation, a
review proof, or a merge proof. An uncertain result is always ``full`` because
uncertain coverage must cause more review, never approval.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Final

from .review_contracts import (
    ReviewChangeSet,
    ReviewCoverageDecision,
    ReviewCoverageRecord,
    ReviewCoverageSnapshot,
    ReviewFileChange,
)

FULL: Final[str] = "full"
UNCHANGED: Final[str] = "unchanged"
DELTA: Final[str] = "delta"
BASE_INTERACTION: Final[str] = "base_interaction"

#: File statuses whose content change is a classifiable text change.
_TEXT_STATUSES: Final[frozenset[str]] = frozenset({"added", "modified", "deleted", "renamed"})

#: Dependency, lock, build, security, and configuration metadata names. A base
#: change to one of these files can affect every path that uses it.
_METADATA_NAMES: Final[frozenset[str]] = frozenset(
    {
        ".dockerignore",
        ".editorconfig",
        ".gitattributes",
        ".gitmodules",
        ".pre-commit-config.yaml",
        ".python-version",
        "Cargo.lock",
        "Cargo.toml",
        "Dockerfile",
        "Makefile",
        "Pipfile",
        "Pipfile.lock",
        "build.gradle",
        "build.gradle.kts",
        "compose.yaml",
        "compose.yml",
        "docker-compose.yaml",
        "docker-compose.yml",
        "go.mod",
        "go.sum",
        "justfile",
        "package-lock.json",
        "package.json",
        "pnpm-lock.yaml",
        "poetry.lock",
        "pyproject.toml",
        "requirements.txt",
        "setup.cfg",
        "setup.py",
        "tox.ini",
        "uv.lock",
        "yarn.lock",
    }
)

#: Directory prefixes whose files are dependency, build, or security metadata.
_METADATA_PREFIXES: Final[tuple[str, ...]] = (
    ".github/workflows/",
    "requirements/",
    "security/",
)


def _canonical_bytes(value: object) -> bytes:
    """Return one stable JSON encoding for digest input."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def _sha256(value: object) -> str:
    """Return the SHA-256 hex digest of a canonical JSON value."""
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _change_payload(change: ReviewFileChange) -> dict[str, object]:
    """Return the content identity of one file change."""
    return {
        "path": change.path,
        "status": change.status,
        "old_mode": change.old_mode,
        "new_mode": change.new_mode,
        "old_object_id": change.old_object_id,
        "new_object_id": change.new_object_id,
        "previous_path": change.previous_path,
        "binary": change.binary,
        "submodule": change.submodule,
    }


def content_digest_for(head_tree_object_id: str, changes: ReviewChangeSet) -> str:
    """Return the covered content digest from its two content inputs."""
    return _sha256(
        {
            "head_tree_object_id": head_tree_object_id,
            "changes": [_change_payload(change) for change in changes.changes],
            "patch_digest": changes.patch_digest,
        }
    )


def content_digest(snapshot: ReviewCoverageSnapshot) -> str:
    """Return the covered content digest of one snapshot.

    The digest covers the head tree and the canonical effective change set. It
    does not cover commit ancestry, so a rebase with equal content has an equal
    digest.
    """
    return content_digest_for(snapshot.head_tree_object_id, snapshot.changes)


def base_interaction_digest(
    *, base_object_id: str | None, base_changed_paths: tuple[str, ...]
) -> str:
    """Return the base-interaction digest for one base snapshot.

    The digest covers the base object and the ordered paths the base changed
    relative to the merge base. It is separate from the PR content digest so a
    metadata-only base move can reuse review work.
    """
    return _sha256(
        {
            "base_object_id": base_object_id,
            "base_changed_paths": list(base_changed_paths),
        }
    )


def _is_metadata_path(path: str) -> bool:
    """Return whether one path is dependency, build, or security metadata."""
    name = path.rsplit("/", 1)[-1]
    if name in _METADATA_NAMES:
        return True
    return any(path.startswith(prefix) for prefix in _METADATA_PREFIXES)


def relevant_base_interaction(snapshot: ReviewCoverageSnapshot) -> bool:
    """Return whether the base changed content that this PR can use.

    A base change is relevant when it changes a path the PR also changes. It is
    also relevant when it changes dependency, lock, build, security, or
    configuration metadata that the PR can use. Root metadata applies
    repository-wide. Nested metadata applies to its subtree.
    """
    pr_paths = {
        path
        for change in snapshot.changes.changes
        for path in (change.path, change.previous_path)
        if path is not None
    }
    base_paths = set(snapshot.base_changed_paths)
    if pr_paths & base_paths:
        return True
    pr_roots = {path.split("/", 1)[0] for path in pr_paths if "/" in path}
    for path in base_paths:
        if not _is_metadata_path(path):
            continue
        if "/" not in path:
            # Root metadata applies repository-wide.
            return True
        if path.split("/", 1)[0] in pr_roots:
            return True
    return False


def _unique_rename_mapping(changes: ReviewChangeSet) -> bool:
    """Return whether every rename and copy has one reliable mapping.

    A reliable rename has a previous path and paired object IDs, and no other
    current change names the same previous path or destination. A copy has no
    reliable one-to-one mapping.
    """
    previous_paths: list[str] = []
    for change in changes.changes:
        if change.status == "copied":
            return False
        if change.status == "renamed":
            if change.previous_path is None:
                return False
            previous_paths.append(change.previous_path)
    return len(previous_paths) == len(set(previous_paths))


def _change_requires_full(change: ReviewFileChange) -> bool:
    """Return whether one changed file cannot be mapped to a safe delta."""
    if change.binary or change.submodule:
        return True
    if change.status in {"type_changed", "unknown", "copied"}:
        return True
    return change.status not in _TEXT_STATUSES


def _entry_key(change: ReviewFileChange) -> tuple[str, str | None]:
    """Return the stable identity of one covered file entry."""
    return (change.path, change.previous_path)


class _CoveredIndex:
    """Index covered entries by destination and previous path."""

    def __init__(self, changes: ReviewChangeSet) -> None:
        self.by_path = {change.path: change for change in changes.changes}
        self.by_previous = {
            change.previous_path: change
            for change in changes.changes
            if change.previous_path is not None
        }


def _delta_is_classifiable(current: ReviewCoverageSnapshot, record: ReviewCoverageRecord) -> bool:
    """Return whether every changed entry is a classifiable text change."""
    if not _unique_rename_mapping(current.changes):
        return False
    covered = _CoveredIndex(record.changes)
    for change in current.changes.changes:
        previous = covered.by_path.get(change.path)
        if previous is not None and _change_payload(previous) == _change_payload(change):
            # The entry is unchanged since the covered snapshot. Reuse is
            # allowed even for a binary or submodule entry.
            continue
        if _change_requires_full(change):
            return False
        if change.status == "renamed":
            # The old path must map to exactly one covered entry.
            if change.previous_path not in covered.by_path:
                return False
            if change.previous_path in {
                other.previous_path for other in current.changes.changes if other is not change
            }:
                return False
    return True


def thread_snapshot_digest(threads: Sequence[Mapping[str, object]]) -> str:
    """Return one stable identity for the live open-thread snapshot.

    The identity covers each thread's stable keys. It does not carry thread
    body text.
    """
    payload = sorted(
        (
            {
                "id": str(
                    thread.get("finding_id") or thread.get("thread_id") or thread.get("id") or ""
                ),
                "path": str(thread.get("path") or ""),
                "line": thread.get("line"),
                "resolved": bool(thread.get("isResolved", thread.get("resolved", False))),
            }
            for thread in threads
            if isinstance(thread, Mapping)
        ),
        key=lambda item: (item["id"], item["path"], str(item["line"])),
    )
    return _sha256(payload)


def record_from_snapshot(
    snapshot: ReviewCoverageSnapshot,
    *,
    decision: str,
    reason: str,
    backend: str,
    canonical_publication_id: str,
    canonical_round_id: str,
    canonical_source_digest: str,
    open_finding_ids: Sequence[str],
    created_at: str,
    updated_at: str,
) -> ReviewCoverageRecord:
    """Build one coverage record from a snapshot and its completed review."""
    covered_paths = tuple(sorted({change.path for change in snapshot.changes.changes}))
    return ReviewCoverageRecord(
        repository=snapshot.repository,
        pr_number=snapshot.pr_number,
        content_digest=content_digest(snapshot),
        base_interaction_digest=snapshot.base_interaction_digest,
        base_object_id=snapshot.base_object_id,
        head_tree_object_id=snapshot.head_tree_object_id,
        changes=snapshot.changes,
        covered_paths=covered_paths,
        decision=decision,
        reason=reason,
        backend=backend,
        canonical_publication_id=canonical_publication_id,
        canonical_round_id=canonical_round_id,
        canonical_source_digest=canonical_source_digest,
        open_finding_ids=tuple(sorted(set(open_finding_ids))),
        created_at=created_at,
        updated_at=updated_at,
    )


def classify_coverage(
    current: ReviewCoverageSnapshot,
    record: ReviewCoverageRecord | None,
    *,
    canonical_readable: bool,
    backend: str,
) -> ReviewCoverageDecision:
    """Return one coverage decision for the current snapshot.

    The rules apply in order. Every fail-closed branch returns ``full`` and a
    reason that names the missing or uncertain evidence.

    Args:
        current: The complete current pull-request snapshot.
        record: The stored coverage record, or None when none is usable.
        canonical_readable: Whether the canonical review is still readable.
        backend: The selected canonical review backend.

    Returns:
        A coverage decision with its reason and covered content digest.

    """
    covered_digest = content_digest(current)

    def decide(decision: str, reason: str) -> ReviewCoverageDecision:
        return ReviewCoverageDecision(
            decision=decision,
            reason=reason,
            covered_content_digest=covered_digest,
        )

    if record is None:
        return decide(FULL, "no compatible coverage record")
    if record.repository != current.repository or record.pr_number != current.pr_number:
        return decide(FULL, "coverage record belongs to a different pull request")
    if record.backend != backend:
        return decide(FULL, "coverage record belongs to a different review backend")
    if not canonical_readable:
        return decide(FULL, "the canonical review is not readable")
    if not current.complete:
        return decide(FULL, "the current snapshot evidence is incomplete")

    current_digest = content_digest(current)
    if current_digest == record.content_digest:
        if current.base_interaction_digest == record.base_interaction_digest:
            return decide(UNCHANGED, "the current content and base interaction are covered")
        if relevant_base_interaction(current):
            return decide(
                BASE_INTERACTION,
                "the base changed content that the pull request uses",
            )
        return decide(
            UNCHANGED,
            "the base moved without changing content that the pull request uses",
        )

    if not _delta_is_classifiable(current, record):
        return decide(FULL, "the changed content cannot be mapped to a safe delta")
    return decide(DELTA, "the head changed in a classifiable text-only way")
