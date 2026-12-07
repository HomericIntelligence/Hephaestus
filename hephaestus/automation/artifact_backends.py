"""Construct the selected artifact backend without moving GitHub authority."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hephaestus.automation.artifact_journal import ArtifactJournal
from hephaestus.automation.artifact_store import (
    ArtifactKind,
    ArtifactRef,
    ArtifactStore,
    CompositeReviewStore,
    FindingDecision,
    ReviewFinding,
    ReviewStore,
    StoredArtifact,
    StoredReview,
)
from hephaestus.automation.artifact_store_discussion import (
    DiscussionArtifactStore,
    DiscussionReviewStore,
    GraphQLVariables,
)
from hephaestus.automation.artifact_store_github import GitHubReviewStore


class DryRunArtifactStore:
    """Read the selected store while suppressing every durable write."""

    def __init__(self, store: ArtifactStore) -> None:
        """Initialize the backend with its dependencies."""
        self.store = store

    def read_current(self, issue_number: int, kind: ArtifactKind) -> StoredArtifact | None:
        """Read the current artifact of the requested kind."""
        return self.store.read_current(issue_number, kind)

    def read_all(
        self, issue_number: int, kind: ArtifactKind | None = None
    ) -> tuple[StoredArtifact, ...]:
        """Read stored artifacts in durable journal order."""
        return self.store.read_all(issue_number, kind)

    @staticmethod
    def _preview(issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        digest = hashlib.sha256(body.encode()).hexdigest()
        return StoredArtifact(
            kind,
            body,
            ArtifactRef("dry-run", f"issues/{issue_number}/{kind.value}/{digest}", digest),
        )

    def write_current(self, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        """Replace the current artifact with an atomic write."""
        return self._preview(issue_number, kind, body)

    def append(
        self,
        issue_number: int,
        body: str,
        kind: ArtifactKind = ArtifactKind.HISTORY,
        *,
        marker: str | None = None,
    ) -> StoredArtifact:
        """Append one immutable Markdown history note."""
        del marker
        return self._preview(issue_number, kind, body)

    def write_history(self, issue_number: int, marker: str, body: str) -> StoredArtifact:
        """Replace one marker-keyed Markdown history note."""
        del marker
        return self._preview(issue_number, ArtifactKind.HISTORY, body)


class DryRunReviewStore:
    """Suppress review mutations while retaining live backend reads."""

    def __init__(self, store: ReviewStore) -> None:
        """Initialize the backend with its dependencies."""
        self.store = store

    def publish(
        self,
        pr_number: int,
        findings: Sequence[ReviewFinding],
        body_only: Sequence[ReviewFinding],
        *,
        summary: str = "",
    ) -> StoredReview:
        """Publish findings and return the unresolved review state."""
        del findings, body_only, summary
        return self.store.read_open(pr_number)

    def read_open(self, pr_number: int) -> StoredReview:
        """Read unresolved findings from the selected backend."""
        return self.store.read_open(pr_number)

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        """Apply host-mediated replies and resolution decisions."""
        del decisions
        return self.store.read_open(pr_number)


def _graphql_transport(github: Any) -> Any:
    """Adapt the repository-scoped bounded GitHub CLI transport."""

    def call(query: str, variables: GraphQLVariables) -> Mapping[str, object]:
        argv = ["api", "graphql", "-f", f"query={query}"]
        for key, value in variables.items():
            if value is None:
                continue
            flag = "-F" if isinstance(value, int) else "-f"
            argv.extend([flag, f"{key}={value}"])
        result = github._deadline_gh_call(
            argv,
            _graphql_internal=True,
            timeout=github._gh_timeout,
        )
        payload = json.loads(result.stdout)
        if not isinstance(payload, dict):
            raise RuntimeError("GitHub GraphQL returned a non-object response")
        return payload

    return call


def build_backend_stores(
    *,
    github: Any,
    org: str,
    repo: str,
    backend: str,
    state_root: Path,
    discussion_category: str = "",
    dry_run: bool = False,
) -> tuple[ArtifactJournal | None, ReviewStore | None]:
    """Return overrides for one backend, or ``(None, None)`` for native GitHub."""
    if backend == "github-issue-comment":
        return None, None
    artifact: ArtifactStore
    review: ReviewStore
    if backend == "filesystem":
        from hephaestus.automation.artifact_store import (
            FilesystemArtifactStore,
            FilesystemReviewStore,
        )

        root = state_root / "artifacts"
        artifact = FilesystemArtifactStore(root)
        review = FilesystemReviewStore(root)
    elif backend == "github-discussion":
        if not discussion_category.strip():
            raise ValueError("GitHub Discussions require a discussion category")
        transport = _graphql_transport(github)
        artifact = DiscussionArtifactStore(org, repo, discussion_category, transport)
        review = DiscussionReviewStore(org, repo, discussion_category, transport)
    else:
        raise ValueError(f"unknown artifact backend: {backend}")
    if dry_run:
        artifact = DryRunArtifactStore(artifact)
        review = DryRunReviewStore(review)
    native_review = GitHubReviewStore(github)
    return ArtifactJournal(artifact, github), CompositeReviewStore(review, native_review)
