"""GitHub issue-comment adapters for backend-neutral artifact storage."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from hephaestus.automation.artifact_store import (
    ArtifactKind,
    ArtifactRef,
    FindingDecision,
    FindingHandle,
    ReviewFinding,
    ReviewReply,
    StoredArtifact,
    StoredFinding,
    StoredReview,
)
from hephaestus.automation.comment_identity import CommentAliasConflictError
from hephaestus.automation.protocol import PLAN_REVIEW_CANONICAL_MARKER
from hephaestus.automation.review_journal import (
    HISTORY_RE,
    CommentJournalReadError,
    IssueComment,
    PlanDiscoveryResult,
    PlanDiscoveryStatus,
    has_exact_leading_marker,
    is_plan_comment,
    is_plan_review_comment,
    journal_snapshot,
)


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _history_identity(body: str) -> str:
    first_line = body.partition("\n")[0].rstrip("\r")
    return first_line if first_line.startswith("<!--") and first_line.endswith("-->") else body


class _IssueArtifactGitHub(Protocol):
    def discover_plan(self, issue_number: int) -> PlanDiscoveryResult:
        """Discover the current plan for one issue."""

    def issue_comments(self, issue_number: int) -> list[IssueComment]:
        """Read every issue comment, oldest first."""

    def upsert_plan_comment(self, issue_number: int, body: str) -> None:
        """Replace the current plan comment."""

    def upsert_issue_comment(self, issue_number: int, marker: str, body: str) -> None:
        """Replace the marker-keyed issue comment."""

    def append_issue_comment(self, issue_number: int, marker: str, body: str) -> None:
        """Append the immutable marker-keyed issue comment."""


class GitHubIssueArtifactStore:
    """Read current plan artifacts through the existing issue journal."""

    backend = "github-issue-comment"

    def __init__(self, github: _IssueArtifactGitHub) -> None:
        """Bind the store to one existing PipelineGitHub-like object."""
        self.github = github

    @staticmethod
    def _ref(
        issue_number: int,
        kind: ArtifactKind,
        body: str,
        *,
        url: str = "",
        owned: bool = True,
        created_at: str = "",
        updated_at: str = "",
    ) -> ArtifactRef:
        digest = _digest(body)
        suffix = f":{_digest(_history_identity(body))}" if kind is ArtifactKind.HISTORY else ""
        return ArtifactRef(
            GitHubIssueArtifactStore.backend,
            f"issue:{issue_number}:{kind.value}{suffix}",
            digest,
            url=url or None,
            owned=owned,
            created_at=created_at,
            updated_at=updated_at,
        )

    @classmethod
    def _from_comment(
        cls, issue_number: int, kind: ArtifactKind, comment: IssueComment
    ) -> StoredArtifact:
        return StoredArtifact(
            kind,
            comment.body,
            cls._ref(
                issue_number,
                kind,
                comment.body,
                url=comment.url,
                owned=comment.viewer_did_author,
                created_at=comment.created_at,
                updated_at=comment.updated_at,
            ),
        )

    @classmethod
    def _synthetic(cls, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        """Describe a native dry-run write without adding GitHub authority."""
        return StoredArtifact(kind, body, cls._ref(issue_number, kind, body))

    def read_current(self, issue_number: int, kind: ArtifactKind) -> StoredArtifact | None:
        """Return the current plan or owned plan review, if one exists."""
        if kind is ArtifactKind.HISTORY:
            return None
        if kind is ArtifactKind.PLAN:
            discovery = self.github.discover_plan(issue_number)
            if discovery.status is PlanDiscoveryStatus.ABSENT:
                return None
            if discovery.status is PlanDiscoveryStatus.READ_ERROR:
                raise CommentJournalReadError(discovery.error or "plan read failed")
            if discovery.status is PlanDiscoveryStatus.IDENTITY_CONFLICT:
                raise CommentAliasConflictError(discovery.error or "plan identity conflict")
            body = discovery.plan_text
        else:
            body = None
        comments = self.github.issue_comments(issue_number)
        if kind is ArtifactKind.PLAN_REVIEW:
            body = journal_snapshot(comments).current_review_body or None
        if body is None:
            return None
        for comment in reversed(comments):
            if comment.body == body:
                return self._from_comment(issue_number, kind, comment)
        raise CommentJournalReadError(f"current {kind.value} comment changed during the read")

    @staticmethod
    def _kind(comment: IssueComment) -> ArtifactKind:
        if HISTORY_RE.match(comment.body) is not None:
            return ArtifactKind.HISTORY
        if is_plan_review_comment(comment.body):
            return ArtifactKind.PLAN_REVIEW
        if is_plan_comment(comment.body):
            return ArtifactKind.PLAN
        return ArtifactKind.HISTORY

    def read_all(
        self, issue_number: int, kind: ArtifactKind | None = None
    ) -> tuple[StoredArtifact, ...]:
        """Project the chronological issue journal into stored artifacts."""
        return tuple(
            self._from_comment(issue_number, self._kind(comment), comment)
            for comment in self.github.issue_comments(issue_number)
            if kind is None or self._kind(comment) is kind
        )

    def write_current(self, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        """Replace one current plan document through its native upsert."""
        if kind is ArtifactKind.HISTORY:
            raise ValueError("history is append-only and has no current document")
        if kind is ArtifactKind.PLAN:
            self.github.upsert_plan_comment(issue_number, body)
        else:
            self.github.upsert_issue_comment(issue_number, PLAN_REVIEW_CANONICAL_MARKER, body)
        return self.read_current(issue_number, kind) or self._synthetic(issue_number, kind, body)

    def _read_back(self, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        for comment in reversed(self.github.issue_comments(issue_number)):
            if comment.body == body:
                return self._from_comment(issue_number, kind, comment)
        return self._synthetic(issue_number, kind, body)

    def append(
        self,
        issue_number: int,
        body: str,
        kind: ArtifactKind = ArtifactKind.HISTORY,
        *,
        marker: str | None = None,
    ) -> StoredArtifact:
        """Append one immutable comment and leave replay checks to GitHub."""
        if marker is None:
            first_line = body.partition("\n")[0]
            if first_line.startswith("<!--") and first_line.endswith("-->"):
                marker = first_line
            else:
                marker = (
                    f"<!-- HomericIntelligence:artifact-history:{kind.value}:{_digest(body)} -->"
                )
                body = f"{marker}\n{body}"
        if not has_exact_leading_marker(body, marker):
            raise ValueError(f"immutable comment body must start with marker {marker!r}")
        self.github.append_issue_comment(issue_number, marker, body)
        return self._read_back(issue_number, kind, body)

    def write_history(self, issue_number: int, marker: str, body: str) -> StoredArtifact:
        """Replace one marker-keyed history or decomposition record."""
        self.github.upsert_issue_comment(issue_number, marker, body)
        return self._read_back(issue_number, ArtifactKind.HISTORY, body)


class _ReviewGitHub(Protocol):
    def post_review(
        self,
        pr_number: int,
        inline: list[dict[str, Any]],
        body_only: list[dict[str, Any]],
        summary: str = "",
    ) -> None:
        """Post one review with inline and body-only findings."""

    def list_unresolved_review_threads(self, pr_number: int) -> list[dict[str, Any]]:
        """Read every still-open review thread for one pull request."""

    def apply_review_thread_decisions(
        self,
        pr_number: int,
        *,
        resolved_thread_ids: tuple[str, ...],
        feedback: dict[str, str],
    ) -> None:
        """Apply native resolution and reviewer feedback decisions."""


_THREAD_REPLY_MUTATION = (
    "mutation($id:ID!,$body:String!){addPullRequestReviewThreadReply("
    "input:{pullRequestReviewThreadId:$id,body:$body}){comment{id}}}"
)


def _native_thread_id(thread: Mapping[str, object]) -> str | None:
    value = thread.get("id") or thread.get("thread_id")
    return value if isinstance(value, str) and value else None


class GitHubIssueReviewStore:
    """Adapt native PR reviews without losing their raw receipt snapshots.

    The native apply method accepts resolved IDs and reviewer feedback only.
    Remediation responses therefore use its existing ``_graphql_call`` seam to
    post the same ``[Response]`` thread reply as the implementation workflow.
    """

    backend = "github-review-thread"

    def __init__(self, github: _ReviewGitHub) -> None:
        """Bind the store to the native review publication and read methods."""
        self.github = github

    @staticmethod
    def _payload(finding: ReviewFinding | Mapping[str, object]) -> dict[str, object]:
        return finding.to_payload() if isinstance(finding, ReviewFinding) else dict(finding)

    @classmethod
    def _stored_body_only(cls, finding: ReviewFinding | Mapping[str, object]) -> StoredFinding:
        parsed = (
            finding
            if isinstance(finding, ReviewFinding)
            else ReviewFinding.from_payload(finding, placeable=False)
        )
        finding_id = parsed.finding_id
        return StoredFinding(
            parsed,
            FindingHandle(finding_id, finding_id.value, cls.backend),
        )

    @staticmethod
    def _reply(comment: Mapping[str, Any]) -> ReviewReply:
        raw_body = comment.get("body")
        raw_author = comment.get("author")
        return ReviewReply(
            body=raw_body if isinstance(raw_body, str) else "",
            author=raw_author if isinstance(raw_author, str) and raw_author else "automation",
        )

    @staticmethod
    def _stored_thread(
        thread: dict[str, Any],
    ) -> tuple[StoredFinding, dict[str, object], bool]:
        raw_comments = thread.get("comments")
        comments = (
            [comment for comment in raw_comments if isinstance(comment, Mapping)]
            if isinstance(raw_comments, list)
            else []
        )
        first = comments[0] if comments else {}
        body = thread.get("body")
        if not isinstance(body, str) or not body:
            body = first.get("body") if isinstance(first.get("body"), str) else ""
        payload = dict(thread)
        payload["body"] = body
        finding = ReviewFinding.from_payload(payload, placeable=True)
        finding_id = finding.finding_id
        thread_ref = _native_thread_id(thread) or finding_id.value
        replies = tuple(GitHubIssueReviewStore._reply(comment) for comment in comments[1:])
        resolved = thread.get("isResolved") is True
        stored = StoredFinding(
            finding,
            FindingHandle(finding_id, thread_ref, GitHubIssueReviewStore.backend),
            replies,
        )
        raw = {**thread, "finding_id": finding_id.value}
        return stored, raw, resolved

    def read_open(self, pr_number: int) -> StoredReview:
        """Read open native threads and apply native-or-marker resolution."""
        findings: list[StoredFinding] = []
        raw_threads: list[dict[str, object]] = []
        for thread in self.github.list_unresolved_review_threads(pr_number):
            stored, raw, resolved = self._stored_thread(thread)
            if resolved:
                continue
            findings.append(stored)
            raw_threads.append(raw)
        return StoredReview(findings=tuple(findings), raw_threads=tuple(raw_threads))

    def publish(
        self,
        pr_number: int,
        findings: Sequence[ReviewFinding | Mapping[str, object]],
        body_only: Sequence[ReviewFinding | Mapping[str, object]],
        *,
        summary: str = "",
    ) -> StoredReview:
        """Post pre-placed payloads unchanged, including duplicate findings."""
        inline_payloads = [self._payload(finding) for finding in findings]
        body_payloads = [self._payload(finding) for finding in body_only]
        self.github.post_review(pr_number, inline_payloads, body_payloads, summary)
        current = self.read_open(pr_number)
        return StoredReview(
            findings=current.findings,
            body_only=tuple(self._stored_body_only(finding) for finding in body_only),
            raw_threads=current.raw_threads,
        )

    def _native_destinations(
        self,
        current: StoredReview,
        decisions: Sequence[FindingDecision],
    ) -> list[tuple[str, FindingDecision]]:
        """Fan every decision out to every matching native thread.

        Duplicate findings share a stable identity. A decision for that stable
        identity applies to every open thread that carries it.
        """
        native_ids = {
            thread_id
            for thread in current.unresolved_threads
            if (thread_id := _native_thread_id(thread)) is not None
        }
        stable_to_natives: dict[str, list[str]] = {}
        for stored, raw in zip(current.findings, current.unresolved_threads, strict=True):
            native_id = _native_thread_id(raw)
            if native_id is None:
                continue
            stable_id = stored.handle.finding_id.value
            stable_to_natives.setdefault(stable_id, []).append(native_id)
        destinations: list[tuple[str, FindingDecision]] = []
        for decision in decisions:
            if decision.thread_id in native_ids:
                destinations.append((decision.thread_id, decision))
                continue
            natives = stable_to_natives.get(decision.thread_id)
            if not natives:
                raise ValueError(f"unknown stable finding ID: {decision.thread_id}")
            for native_id in natives:
                destinations.append((native_id, decision))
        return destinations

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        """Reply, resolve, and give feedback only after all IDs validate."""
        current = self.read_open(pr_number)
        destinations = self._native_destinations(current, decisions)
        replies = [
            (native_id, decision.response.strip())
            for native_id, decision in destinations
            if decision.response.strip()
        ]
        skip = getattr(self.github, "_skip", None)
        if replies and callable(skip) and skip(f"post remediation replies on PR #{pr_number}"):
            replies = []
        reply_mutation = getattr(self.github, "_graphql_call", None)
        if replies:
            if not callable(reply_mutation):
                raise RuntimeError("response replies require the GitHub _graphql_call method")
            for native_id, response in replies:
                body = response if response.startswith("[Response] ") else f"[Response] {response}"
                reply_mutation(
                    _THREAD_REPLY_MUTATION,
                    id=native_id,
                    body=body,
                )
        resolved = tuple(native_id for native_id, decision in destinations if decision.resolved)
        feedback = {
            native_id: decision.feedback.strip()
            for native_id, decision in destinations
            if not decision.resolved and decision.feedback.strip()
        }
        self.github.apply_review_thread_decisions(
            pr_number,
            resolved_thread_ids=resolved,
            feedback=feedback,
        )
        return self.read_open(pr_number)


# Pipeline wiring uses the shorter native-backend name.
GitHubReviewStore = GitHubIssueReviewStore
