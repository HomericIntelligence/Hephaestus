"""Adapt backend-neutral artifacts to the existing plan-journal contract."""

from __future__ import annotations

import hashlib
from typing import Protocol

from hephaestus.automation.artifact_store import ArtifactKind, ArtifactStore, StoredArtifact
from hephaestus.automation.comment_identity import validate_planning_body_for_write
from hephaestus.automation.protocol import PLAN_CANONICAL_MARKER, PLAN_REVIEW_CANONICAL_MARKER
from hephaestus.automation.review_journal import (
    IssueComment,
    PlanDiscoveryResult,
    discover_plan_from_comments,
)


class _IssueAuthority(Protocol):
    """Read the issue fields that remain under GitHub authority."""

    def gh_issue_json(self, issue_number: int) -> dict[str, object]:
        """Return the current issue body and labels."""
        ...


def _comment_id(artifact: StoredArtifact) -> int:
    """Return a stable positive local ID for journal provenance records."""
    digest = hashlib.sha256(artifact.ref.artifact_id.encode()).hexdigest()
    return int(digest[:15], 16) or 1


def _comment(artifact: StoredArtifact) -> IssueComment:
    return IssueComment(
        body=artifact.body,
        author_login="hephaestus-artifact-store",
        created_at=artifact.ref.created_at,
        updated_at=artifact.ref.updated_at,
        viewer_did_author=artifact.ref.owned,
        database_id=_comment_id(artifact),
        url=artifact.ref.url or "",
    )


class ArtifactJournal:
    """Keep plan content in an artifact store and issue authority in GitHub."""

    def __init__(self, store: ArtifactStore, github: _IssueAuthority) -> None:
        """Initialize the backend with its dependencies."""
        self.store = store
        self.github = github

    def issue_comments(self, issue_number: int) -> list[IssueComment]:
        """Return immutable history, then the current plan and current review."""
        artifacts = [
            *self.store.read_all(issue_number, ArtifactKind.HISTORY),
            *self.store.read_all(issue_number, ArtifactKind.PLAN),
            *self.store.read_all(issue_number, ArtifactKind.PLAN_REVIEW),
        ]
        return [_comment(artifact) for artifact in artifacts]

    def gh_issue_json(self, issue_number: int) -> dict[str, object]:
        """Read the issue body and labels from GitHub, which remains authoritative."""
        return self.github.gh_issue_json(issue_number)

    def upsert_plan_comment(self, issue_number: int, body: str) -> None:
        """Replace the current plan after validating its canonical identity."""
        self.upsert_issue_comment(issue_number, PLAN_CANONICAL_MARKER, body)

    def upsert_issue_comment(
        self,
        issue_number: int,
        marker: str,
        body: str,
        *,
        legacy_marker: str | None = None,
    ) -> None:
        """Replace a current plan artifact or one marker-keyed history record."""
        del legacy_marker
        validate_planning_body_for_write(marker, body)
        if marker == PLAN_CANONICAL_MARKER:
            self.store.write_current(issue_number, ArtifactKind.PLAN, body)
            return
        if marker == PLAN_REVIEW_CANONICAL_MARKER:
            self.store.write_current(issue_number, ArtifactKind.PLAN_REVIEW, body)
            return
        self.store.write_history(issue_number, marker, body)

    def append_issue_comment(self, issue_number: int, marker: str, body: str) -> None:
        """Append immutable history without permitting a current-planning marker."""
        validate_planning_body_for_write(marker, body)
        self.store.append(issue_number, body, marker=marker)

    def write_history(self, issue_number: int, marker: str, body: str) -> None:
        """Expose keyed history replacement to non-journal artifact consumers."""
        self.store.write_history(issue_number, marker, body)

    def discover_plan(self, issue_number: int) -> PlanDiscoveryResult:
        """Discover the current plan through the existing marker parser."""
        return discover_plan_from_comments(self.issue_comments(issue_number))
