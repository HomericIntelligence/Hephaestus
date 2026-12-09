"""GitHub Discussions storage for plan artifacts and review findings."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Protocol

from hephaestus.automation.artifact_store import (
    ArtifactKind,
    ArtifactRef,
    FindingDecision,
    FindingHandle,
    Location,
    ReviewFinding,
    ReviewReply,
    StoredArtifact,
    StoredFinding,
    StoredReview,
    collapse_findings,
    exact_resolution_record,
    resolution_marker,
)
from hephaestus.automation.markdown_markers import has_exact_top_level_marker
from hephaestus.automation.review_journal import has_exact_leading_marker

GraphQLValue = int | str | None
GraphQLVariables = Mapping[str, GraphQLValue]
GraphQLResponse = Mapping[str, object]

_BACKEND = "github-discussion"
_MAX_BODY_CHARS = 65_536
_MAX_MARKER_CHARS = 1_024
_MAX_PAGES = 100

_ISSUE_MARKER_PREFIX = "<!-- HomericIntelligence:discussion:issue:"
_REVIEW_MARKER_PREFIX = "<!-- HomericIntelligence:discussion:pr:"
_PLAN_MARKER = "<!-- HomericIntelligence:artifact:plan -->"
_PLAN_REVIEW_MARKER = "<!-- HomericIntelligence:artifact:plan-review -->"
_HISTORY_MARKER = "<!-- HomericIntelligence:artifact:history -->"
_HISTORY_KEY_PREFIX = "<!-- HomericIntelligence:artifact-history:"
_FINDING_PREFIX = "<!-- HomericIntelligence:finding:"
_REVIEW_ROUND_MARKER = "<!-- HomericIntelligence:review-round -->"

_REPOSITORY_QUERY = """
query DiscussionStoreRepository($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    id
    discussionCategories(first: 100) {
      nodes { id name }
    }
  }
}
"""

_LIST_QUERY = """
query DiscussionStoreList(
  $owner: String!, $name: String!, $categoryId: ID!, $after: String
) {
  repository(owner: $owner, name: $name) {
    discussions(first: 50, after: $after, categoryId: $categoryId) {
      nodes { id body url viewerDidAuthor }
      pageInfo { hasNextPage endCursor }
    }
  }
}
"""

_COMMENTS_QUERY = """
query DiscussionStoreComments($id: ID!, $after: String) {
  node(id: $id) {
    ... on Discussion {
      id
      body
      url
      viewerDidAuthor
      comments(first: 50, after: $after) {
        nodes {
          id
          body
          url
          viewerDidAuthor
          createdAt
          updatedAt
          author { login }
          replies(first: 50) {
            nodes { id body url viewerDidAuthor author { login } }
            pageInfo { hasNextPage endCursor }
          }
        }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""

_CREATE_MUTATION = """
mutation DiscussionStoreCreate(
  $repositoryId: ID!, $categoryId: ID!, $title: String!, $body: String!
) {
  createDiscussion(
    input: {
      repositoryId: $repositoryId
      categoryId: $categoryId
      title: $title
      body: $body
    }
  ) {
    discussion { id body url viewerDidAuthor }
  }
}
"""

_ADD_COMMENT_MUTATION = """
mutation DiscussionStoreAddComment(
  $discussionId: ID!, $body: String!, $replyToId: ID
) {
  addDiscussionComment(
    input: {discussionId: $discussionId, body: $body, replyToId: $replyToId}
  ) {
    comment { id body url viewerDidAuthor createdAt updatedAt author { login } }
  }
}
"""

_UPDATE_COMMENT_MUTATION = """
mutation DiscussionStoreUpdateComment($commentId: ID!, $body: String!) {
  updateDiscussionComment(input: {commentId: $commentId, body: $body}) {
    comment { id body url viewerDidAuthor createdAt updatedAt author { login } }
  }
}
"""


class GraphQLTransport(Protocol):
    """Execute one parameterized GraphQL operation."""

    def __call__(self, query: str, variables: GraphQLVariables) -> GraphQLResponse:
        """Return the GraphQL envelope for one query and its variables."""


@dataclass(frozen=True)
class _Reply:
    body: str
    author: str
    owned: bool


@dataclass(frozen=True)
class _Comment:
    id: str
    body: str
    url: str | None
    owned: bool
    created_at: str = ""
    updated_at: str = ""
    replies: tuple[_Reply, ...] = ()


@dataclass(frozen=True)
class _Discussion:
    id: str
    body: str
    url: str | None
    owned: bool
    comments: tuple[_Comment, ...] = ()


@dataclass(frozen=True)
class _StoredRecord:
    bucket: str
    stored: StoredFinding
    resolved: bool


def _mapping(value: object, context: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise RuntimeError(f"GitHub GraphQL returned an invalid {context}")
    return value


def _required_string(value: object, context: str) -> str:
    if not isinstance(value, str) or not value:
        raise RuntimeError(f"GitHub GraphQL returned an invalid {context}")
    return value


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _nodes(connection: Mapping[str, object]) -> tuple[Mapping[str, object], ...]:
    raw_nodes = connection.get("nodes")
    if not isinstance(raw_nodes, list):
        raise RuntimeError("GitHub GraphQL returned an invalid connection")
    return tuple(_mapping(node, "connection node") for node in raw_nodes)


def _next_cursor(connection: Mapping[str, object]) -> str | None:
    page_info = _mapping(connection.get("pageInfo"), "page information")
    has_next = page_info.get("hasNextPage")
    if not isinstance(has_next, bool):
        raise RuntimeError("GitHub GraphQL returned invalid page information")
    if not has_next:
        return None
    return _required_string(page_info.get("endCursor"), "page cursor")


def _owned(node: Mapping[str, object]) -> bool:
    return node.get("viewerDidAuthor") is True


def _reply(node: Mapping[str, object]) -> _Reply:
    author = node.get("author")
    login = ""
    if isinstance(author, Mapping):
        login = _optional_string(author.get("login")) or ""
    return _Reply(
        body=_required_string(node.get("body"), "comment body"),
        author=login or "automation",
        owned=_owned(node),
    )


def _comment(node: Mapping[str, object]) -> _Comment:
    replies: tuple[_Reply, ...] = ()
    raw_replies = node.get("replies")
    if raw_replies is not None:
        connection = _mapping(raw_replies, "reply connection")
        if _next_cursor(connection) is not None:
            raise RuntimeError("discussion replies exceed the bounded read limit")
        replies = tuple(_reply(reply) for reply in _nodes(connection))
    return _Comment(
        id=_required_string(node.get("id"), "comment ID"),
        body=_required_string(node.get("body"), "comment body"),
        url=_optional_string(node.get("url")),
        owned=_owned(node),
        created_at=_optional_string(node.get("createdAt")) or "",
        updated_at=_optional_string(node.get("updatedAt")) or "",
        replies=replies,
    )


def _discussion(node: Mapping[str, object]) -> _Discussion:
    return _Discussion(
        id=_required_string(node.get("id"), "discussion ID"),
        body=_required_string(node.get("body"), "discussion body"),
        url=_optional_string(node.get("url")),
        owned=_owned(node),
    )


def _bounded_body(body: str) -> str:
    if len(body) > _MAX_BODY_CHARS:
        raise ValueError("discussion payload is too large")
    return body


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _positive_number(value: int, label: str) -> int:
    if isinstance(value, bool) or value <= 0:
        raise ValueError(f"{label} must be a positive integer")
    return value


def _first_line(body: str) -> str:
    return body.partition("\n")[0].rstrip("\r")


def _history_key(marker: str, body: str) -> str:
    if len(marker) > _MAX_MARKER_CHARS or not has_exact_leading_marker(body, marker):
        raise ValueError(f"artifact body must start with leading marker {marker!r}")
    return f"{_HISTORY_KEY_PREFIX}{_digest(marker)} -->"


def _is_history_key(key: str) -> bool:
    return key == _HISTORY_MARKER or (key.startswith(_HISTORY_KEY_PREFIX) and key.endswith(" -->"))


class _DiscussionStore:
    """Share the narrow GraphQL transport and discussion discovery."""

    backend = _BACKEND

    def __init__(self, org: str, repo: str, category: str, graphql: GraphQLTransport) -> None:
        self.org = org.strip()
        self.repo = repo.strip()
        self.category = category.strip()
        if not self.org or not self.repo:
            raise ValueError("org and repo are required")
        if not self.category:
            raise ValueError("a discussion category is required")
        self._graphql = graphql

    def _request(self, query: str, variables: GraphQLVariables) -> Mapping[str, object]:
        response = self._graphql(query, variables)
        if not isinstance(response, Mapping):
            raise RuntimeError("GitHub GraphQL returned an invalid response")
        if response.get("errors"):
            raise RuntimeError("GitHub GraphQL discussion operation failed")
        return _mapping(response.get("data"), "response data")

    def _repository(self) -> tuple[str, str]:
        data = self._request(_REPOSITORY_QUERY, {"owner": self.org, "name": self.repo})
        repository = _mapping(data.get("repository"), "repository")
        repository_id = _required_string(repository.get("id"), "repository ID")
        categories = _mapping(repository.get("discussionCategories"), "discussion categories")
        matches = [
            _required_string(node.get("id"), "category ID")
            for node in _nodes(categories)
            if node.get("name") == self.category
        ]
        if len(matches) != 1:
            raise RuntimeError("configured discussion category is not available")
        return repository_id, matches[0]

    def _find_summary(self, identity: str, category_id: str) -> _Discussion | None:
        matches: list[_Discussion] = []
        after: str | None = None
        seen_cursors: set[str] = set()
        for _page in range(_MAX_PAGES):
            data = self._request(
                _LIST_QUERY,
                {
                    "owner": self.org,
                    "name": self.repo,
                    "categoryId": category_id,
                    "after": after,
                },
            )
            repository = _mapping(data.get("repository"), "repository")
            connection = _mapping(repository.get("discussions"), "discussions")
            for node in _nodes(connection):
                discussion = _discussion(node)
                if discussion.owned and has_exact_top_level_marker(discussion.body, identity):
                    matches.append(discussion)
            after = _next_cursor(connection)
            if after is None:
                break
            if after in seen_cursors:
                raise RuntimeError("GitHub GraphQL returned a repeated page cursor")
            seen_cursors.add(after)
        else:
            raise RuntimeError("discussion discovery exceeded the bounded read limit")
        if len(matches) > 1:
            raise RuntimeError("multiple automation-owned discussions have one identity")
        return matches[0] if matches else None

    def _load(self, summary: _Discussion) -> _Discussion:
        comments: list[_Comment] = []
        after: str | None = None
        seen_cursors: set[str] = set()
        for _page in range(_MAX_PAGES):
            data = self._request(_COMMENTS_QUERY, {"id": summary.id, "after": after})
            node = _mapping(data.get("node"), "discussion")
            connection = _mapping(node.get("comments"), "discussion comments")
            comments.extend(_comment(comment) for comment in _nodes(connection))
            after = _next_cursor(connection)
            if after is None:
                break
            if after in seen_cursors:
                raise RuntimeError("GitHub GraphQL returned a repeated page cursor")
            seen_cursors.add(after)
        else:
            raise RuntimeError("discussion comments exceeded the bounded read limit")
        return replace(summary, comments=tuple(comments))

    def _find(self, identity: str) -> _Discussion | None:
        _repository_id, category_id = self._repository()
        summary = self._find_summary(identity, category_id)
        return self._load(summary) if summary is not None else None

    def _get_or_create(self, identity: str, title: str) -> _Discussion:
        repository_id, category_id = self._repository()
        summary = self._find_summary(identity, category_id)
        if summary is not None:
            return self._load(summary)
        body = _bounded_body(f"{identity}\n\n{title}")
        data = self._request(
            _CREATE_MUTATION,
            {
                "repositoryId": repository_id,
                "categoryId": category_id,
                "title": title,
                "body": body,
            },
        )
        payload = _mapping(data.get("createDiscussion"), "createDiscussion payload")
        return _discussion(_mapping(payload.get("discussion"), "created discussion"))

    def _add_comment(
        self, discussion_id: str, body: str, reply_to_id: str | None = None
    ) -> _Comment:
        data = self._request(
            _ADD_COMMENT_MUTATION,
            {
                "discussionId": discussion_id,
                "body": _bounded_body(body),
                "replyToId": reply_to_id,
            },
        )
        payload = _mapping(data.get("addDiscussionComment"), "add comment payload")
        return _comment(_mapping(payload.get("comment"), "created comment"))

    def _update_comment(self, comment_id: str, body: str) -> _Comment:
        data = self._request(
            _UPDATE_COMMENT_MUTATION,
            {"commentId": comment_id, "body": _bounded_body(body)},
        )
        payload = _mapping(data.get("updateDiscussionComment"), "update comment payload")
        return _comment(_mapping(payload.get("comment"), "updated comment"))


class DiscussionArtifactStore(_DiscussionStore):
    """Store issue artifacts in one automation-owned discussion per issue."""

    @staticmethod
    def _identity(issue_number: int) -> str:
        number = _positive_number(issue_number, "issue_number")
        return f"{_ISSUE_MARKER_PREFIX}{number} -->"

    @staticmethod
    def _artifact(kind: ArtifactKind, comment: _Comment, discussion: _Discussion) -> StoredArtifact:
        body = comment.body.partition("\n")[2]
        return StoredArtifact(
            kind,
            body,
            ArtifactRef(
                _BACKEND,
                comment.id,
                _digest(body),
                comment.url or discussion.url,
                comment.owned,
                created_at=comment.created_at,
                updated_at=comment.updated_at,
            ),
        )

    @staticmethod
    def _matching(comments: tuple[_Comment, ...], key: str) -> list[_Comment]:
        return [
            comment for comment in comments if comment.owned and _first_line(comment.body) == key
        ]

    def _upsert(
        self, discussion: _Discussion, key: str, body: str, kind: ArtifactKind
    ) -> StoredArtifact:
        rendered = _bounded_body(f"{key}\n{body}")
        matches = self._matching(discussion.comments, key)
        if len(matches) > 1:
            raise RuntimeError("multiple artifact comments have one marker")
        if matches:
            comment = matches[0]
            if comment.body != rendered:
                comment = self._update_comment(comment.id, rendered)
        else:
            comment = self._add_comment(discussion.id, rendered)
        return self._artifact(kind, comment, discussion)

    def read_current(self, issue_number: int, kind: ArtifactKind) -> StoredArtifact | None:
        """Return the current plan or plan review when its marker exists."""
        if kind is ArtifactKind.HISTORY:
            return None
        discussion = self._find(self._identity(issue_number))
        if discussion is None:
            return None
        key = _PLAN_MARKER if kind is ArtifactKind.PLAN else _PLAN_REVIEW_MARKER
        matches = self._matching(discussion.comments, key)
        if len(matches) > 1:
            raise RuntimeError("multiple current artifacts have one marker")
        return self._artifact(kind, matches[0], discussion) if matches else None

    def read_all(
        self, issue_number: int, kind: ArtifactKind | None = None
    ) -> tuple[StoredArtifact, ...]:
        """Return selected current and historical artifacts in comment order."""
        discussion = self._find(self._identity(issue_number))
        if discussion is None:
            return ()
        kinds = (kind,) if kind is not None else tuple(ArtifactKind)
        artifacts: list[StoredArtifact] = []
        for selected in kinds:
            if selected is ArtifactKind.HISTORY:
                artifacts.extend(
                    self._artifact(selected, comment, discussion)
                    for comment in discussion.comments
                    if comment.owned and _is_history_key(_first_line(comment.body))
                )
                continue
            key = _PLAN_MARKER if selected is ArtifactKind.PLAN else _PLAN_REVIEW_MARKER
            matches = self._matching(discussion.comments, key)
            if len(matches) > 1:
                raise RuntimeError("multiple current artifacts have one marker")
            artifacts.extend(self._artifact(selected, comment, discussion) for comment in matches)
        return tuple(artifacts)

    def write_current(self, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        """Create or replace the marker-keyed current artifact."""
        if kind is ArtifactKind.HISTORY:
            raise ValueError("history is append-only and has no current document")
        key = _PLAN_MARKER if kind is ArtifactKind.PLAN else _PLAN_REVIEW_MARKER
        _bounded_body(f"{key}\n{body}")
        discussion = self._get_or_create(
            self._identity(issue_number), f"Hephaestus issue #{issue_number} artifacts"
        )
        return self._upsert(discussion, key, body, kind)

    def write_history(self, issue_number: int, marker: str, body: str) -> StoredArtifact:
        """Replace one keyed history record without appending a duplicate."""
        key = _history_key(marker, body)
        _bounded_body(f"{key}\n{body}")
        discussion = self._get_or_create(
            self._identity(issue_number), f"Hephaestus issue #{issue_number} artifacts"
        )
        return self._upsert(discussion, key, body, ArtifactKind.HISTORY)

    def append(
        self,
        issue_number: int,
        body: str,
        kind: ArtifactKind = ArtifactKind.HISTORY,
        *,
        marker: str | None = None,
    ) -> StoredArtifact:
        """Append immutable history, with idempotent replay for a keyed record."""
        if kind is not ArtifactKind.HISTORY:
            raise ValueError("only history artifacts can be appended")
        key = _HISTORY_MARKER if marker is None else _history_key(marker, body)
        _bounded_body(f"{key}\n{body}")
        discussion = self._get_or_create(
            self._identity(issue_number), f"Hephaestus issue #{issue_number} artifacts"
        )
        if marker is not None:
            matches = self._matching(discussion.comments, key)
            if len(matches) > 1:
                raise RuntimeError(f"duplicate immutable journal marker {marker!r}")
            if matches:
                existing = self._artifact(kind, matches[0], discussion)
                if existing.body != body:
                    raise RuntimeError(f"immutable journal conflict for marker {marker!r}")
                return existing
            return self._upsert(discussion, key, body, kind)
        comment = self._add_comment(discussion.id, f"{key}\n{body}")
        return self._artifact(kind, comment, discussion)


class DiscussionReviewStore(_DiscussionStore):
    """Store review findings in one automation-owned discussion per pull request."""

    @staticmethod
    def _identity(pr_number: int) -> str:
        number = _positive_number(pr_number, "pr_number")
        return f"{_REVIEW_MARKER_PREFIX}{number} -->"

    @staticmethod
    def _location(finding: ReviewFinding) -> str:
        location = finding.location.path or "(body only)"
        if finding.location.line is not None:
            location = f"{location}:{finding.location.line}"
        return location

    @classmethod
    def _render_finding(cls, finding: ReviewFinding, bucket: str) -> str:
        metadata = {
            "id": finding.finding_id.value,
            "bucket": bucket,
            "location": {
                "path": finding.location.path,
                "line": finding.location.line,
                "side": finding.location.side,
                "placeable": finding.location.placeable,
            },
            "severity": finding.severity,
            "scope_retraction_paths": list(finding.scope_retraction_paths),
        }
        encoded = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return _bounded_body(
            f"{_FINDING_PREFIX}{encoded} -->\n"
            f"Location: `{cls._location(finding)}`\n\n{finding.body}"
        )

    @classmethod
    def _parse_finding(cls, comment: _Comment) -> _StoredRecord | None:
        if not comment.owned:
            return None
        first_line = _first_line(comment.body)
        if not first_line.startswith(_FINDING_PREFIX):
            return None
        if not first_line.endswith(" -->"):
            raise ValueError("malformed finding note metadata")
        try:
            metadata = json.loads(first_line[len(_FINDING_PREFIX) : -4])
        except (json.JSONDecodeError, ValueError) as error:
            raise ValueError("malformed finding note metadata") from error
        if not isinstance(metadata, dict):
            raise ValueError("malformed finding note metadata")
        location = metadata.get("location")
        finding_id = metadata.get("id")
        bucket = metadata.get("bucket")
        if (
            not isinstance(location, dict)
            or not isinstance(finding_id, str)
            or bucket not in {"inline", "body"}
        ):
            raise ValueError("malformed finding note identity")
        header, separator, finding_body = comment.body.partition("\n\n")
        if not separator:
            raise ValueError("malformed finding note body")
        raw_line = location.get("line")
        line = (
            raw_line
            if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0
            else None
        )
        finding = ReviewFinding(
            body=finding_body,
            location=Location(
                path=str(location.get("path") or ""),
                line=line,
                side=str(location.get("side") or "RIGHT"),
                placeable=location.get("placeable") is True,
            ),
            severity=(
                metadata.get("severity") if isinstance(metadata.get("severity"), str) else None
            ),
            scope_retraction_paths=tuple(
                str(value) for value in metadata.get("scope_retraction_paths", [])
            ),
        )
        expected_header = f"{first_line}\nLocation: `{cls._location(finding)}`"
        if header != expected_header or finding.finding_id.value != finding_id:
            raise ValueError("malformed finding note header or identity")
        stored = StoredFinding(
            finding,
            FindingHandle(finding.finding_id, comment.id, _BACKEND),
            tuple(ReviewReply(reply.body, reply.author) for reply in comment.replies),
        )
        resolved = any(
            reply.owned and exact_resolution_record(reply.body, finding_id)
            for reply in comment.replies
        )
        return _StoredRecord(bucket, stored, resolved)

    @classmethod
    def _records(cls, discussion: _Discussion) -> tuple[_StoredRecord, ...]:
        return tuple(
            record
            for comment in discussion.comments
            if (record := cls._parse_finding(comment)) is not None
        )

    @staticmethod
    def _review(records: Sequence[_StoredRecord], *, include_resolved: bool) -> StoredReview:
        # Keep the newest record per (bucket, stable ID). Stale revision
        # evidence never wins: a republished finding supersedes its prior
        # comment entirely, and a resolved winner stays closed even if older
        # records are unresolved.
        winner: dict[tuple[str, str], _StoredRecord] = {}
        for record in records:
            winner[(record.bucket, record.stored.handle.finding_id.value)] = record
        inline: dict[str, StoredFinding] = {}
        body: dict[str, StoredFinding] = {}
        for record in winner.values():
            if record.resolved and not include_resolved:
                continue
            target = inline if record.bucket == "inline" else body
            target[record.stored.handle.finding_id.value] = record.stored
        return StoredReview(tuple(inline.values()), tuple(body.values()))

    @staticmethod
    def _same_revision(stored: ReviewFinding, incoming: ReviewFinding) -> bool:
        return (
            stored.location.path == incoming.location.path
            and stored.location.line == incoming.location.line
            and stored.location.side == incoming.location.side
            and stored.location.placeable == incoming.location.placeable
        )

    @staticmethod
    def _placed(finding: ReviewFinding, bucket: str) -> ReviewFinding:
        placeable = bucket == "inline"
        if finding.location.placeable == placeable:
            return finding
        return replace(finding, location=replace(finding.location, placeable=placeable))

    def _discussion(self, pr_number: int) -> _Discussion:
        return self._get_or_create(
            self._identity(pr_number), f"Hephaestus pull request #{pr_number} review"
        )

    def publish(
        self,
        pr_number: int,
        findings: Sequence[ReviewFinding],
        body_only: Sequence[ReviewFinding],
        *,
        summary: str = "",
    ) -> StoredReview:
        """Publish new findings and retain unresolved findings from prior rounds."""
        incoming_inline, incoming_body = collapse_findings(findings, body_only)
        incoming_buckets = (("inline", incoming_inline), ("body", incoming_body))
        rendered_round = _bounded_body(f"{_REVIEW_ROUND_MARKER}\n{summary}")
        for bucket, incoming in incoming_buckets:
            for finding in incoming:
                self._render_finding(self._placed(finding, bucket), bucket)

        discussion = self._discussion(pr_number)
        records = self._records(discussion)
        existing: dict[tuple[str, str], _StoredRecord] = {}
        for record in records:
            existing[(record.bucket, record.stored.handle.finding_id.value)] = record
        for bucket, incoming in incoming_buckets:
            for finding in incoming:
                placed = self._placed(finding, bucket)
                key = (bucket, placed.finding_id.value)
                existing_record = existing.get(key)
                if existing_record is not None and self._same_revision(
                    existing_record.stored.finding, placed
                ):
                    continue
                self._add_comment(discussion.id, self._render_finding(placed, bucket))
        self._add_comment(discussion.id, rendered_round)
        return self.read_open(pr_number)

    def read_open(self, pr_number: int) -> StoredReview:
        """Return normalized findings that no exact resolution marker closes."""
        discussion = self._find(self._identity(pr_number))
        if discussion is None:
            return StoredReview()
        return self._review(self._records(discussion), include_resolved=False)

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        """Append decisions after validating every stable ID or thread reference."""
        discussion = self._find(self._identity(pr_number))
        if discussion is None:
            if decisions:
                raise ValueError("unknown stable finding ID")
            return StoredReview()
        records = self._records(discussion)
        selected = self._select_records(records, decisions)

        for decision in decisions:
            _bounded_body(f"[Response] {decision.response.strip()}")
            _bounded_body(f"[Review] Still unresolved: {decision.feedback.strip()}")
        for stored_record, decision in selected:
            self._append_decision(discussion, stored_record.stored, decision)
        return self.read_open(pr_number)

    @staticmethod
    def _select_records(
        records: Sequence[_StoredRecord], decisions: Sequence[FindingDecision]
    ) -> list[tuple[_StoredRecord, FindingDecision]]:
        by_thread = {record.stored.handle.thread_ref: record for record in records}
        by_stable_id: dict[str, list[_StoredRecord]] = {}
        for record in records:
            by_stable_id.setdefault(record.stored.handle.finding_id.value, []).append(record)

        selected: list[tuple[_StoredRecord, FindingDecision]] = []
        for decision in decisions:
            candidates = (
                [by_thread[decision.thread_id]]
                if decision.thread_id in by_thread
                else by_stable_id.get(decision.thread_id, [])
            )
            if not candidates:
                raise ValueError(f"unknown stable finding ID: {decision.thread_id!r}")
            for record in candidates:
                selected.append((record, decision))
        return selected

    def _append_decision(
        self,
        discussion: _Discussion,
        stored: StoredFinding,
        decision: FindingDecision,
    ) -> None:
        if decision.response.strip():
            response = decision.response.strip()
            if not response.startswith("[Response] "):
                response = f"[Response] {response}"
            self._add_comment(discussion.id, response, stored.handle.thread_ref)
        if decision.feedback.strip():
            self._add_comment(
                discussion.id,
                f"[Review] Still unresolved: {decision.feedback.strip()}",
                stored.handle.thread_ref,
            )
        if decision.resolved:
            self._add_comment(
                discussion.id,
                resolution_marker(stored.handle.finding_id.value),
                stored.handle.thread_ref,
            )


__all__ = [
    "DiscussionArtifactStore",
    "DiscussionReviewStore",
    "GraphQLResponse",
    "GraphQLTransport",
    "GraphQLValue",
    "GraphQLVariables",
]
