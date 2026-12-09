from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

import pytest

from hephaestus.automation.artifact_store import (
    ArtifactKind,
    FindingDecision,
    ReviewFinding,
    resolution_marker,
)
from hephaestus.automation.artifact_store_discussion import (
    DiscussionArtifactStore,
    DiscussionReviewStore,
)


class FakeGraphQL:
    """Keep a bounded in-memory GitHub Discussions graph."""

    def __init__(self) -> None:
        self.discussions: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.documents: list[str] = []
        self._next_discussion = 1
        self._next_comment = 1

    def __call__(self, query: str, variables: Mapping[str, object]) -> dict[str, object]:
        match = re.match(r"\s*(?:query|mutation)\s+(\w+)", query)
        assert match is not None
        operation = match.group(1)
        copied = deepcopy(dict(variables))
        self.calls.append((operation, copied))
        self.documents.append(query)
        handlers = {
            "DiscussionStoreRepository": self._repository,
            "DiscussionStoreList": self._list,
            "DiscussionStoreComments": self._comments,
            "DiscussionStoreCreate": self._create,
            "DiscussionStoreAddComment": self._add_comment,
            "DiscussionStoreUpdateComment": self._update_comment,
        }
        return {"data": handlers[operation](copied)}

    @staticmethod
    def _connection(nodes: list[dict[str, Any]], after: object) -> dict[str, Any]:
        start = int(after) if isinstance(after, str) else 0
        selected = nodes[start : start + 2]
        end = start + len(selected)
        return {
            "nodes": deepcopy(selected),
            "pageInfo": {
                "hasNextPage": end < len(nodes),
                "endCursor": str(end) if end < len(nodes) else None,
            },
        }

    @staticmethod
    def _comment_node(comment: dict[str, Any]) -> dict[str, Any]:
        node = deepcopy(comment)
        replies = node.get("replies", [])
        node["replies"] = {
            "nodes": replies,
            "pageInfo": {"hasNextPage": False, "endCursor": None},
        }
        return node

    def _repository(self, variables: dict[str, object]) -> dict[str, object]:
        assert variables == {"owner": "octo-org", "name": "octo-repo"}
        return {
            "repository": {
                "id": "REPO_1",
                "discussionCategories": {"nodes": [{"id": "CATEGORY_1", "name": "Automation"}]},
            }
        }

    def _list(self, variables: dict[str, object]) -> dict[str, object]:
        assert variables["owner"] == "octo-org"
        assert variables["name"] == "octo-repo"
        discussions = [
            {
                "id": item["id"],
                "body": item["body"],
                "url": item["url"],
                "viewerDidAuthor": item["viewerDidAuthor"],
            }
            for item in self.discussions
            if item["categoryId"] == variables["categoryId"]
        ]
        return {
            "repository": {"discussions": self._connection(discussions, variables.get("after"))}
        }

    def _comments(self, variables: dict[str, object]) -> dict[str, object]:
        discussion = self._discussion_by_id(str(variables["id"]))
        connection = self._connection(discussion["comments"], variables.get("after"))
        connection["nodes"] = [self._comment_node(comment) for comment in connection["nodes"]]
        return {
            "node": {
                "id": discussion["id"],
                "body": discussion["body"],
                "url": discussion["url"],
                "viewerDidAuthor": discussion["viewerDidAuthor"],
                "comments": connection,
            }
        }

    def _create(self, variables: dict[str, object]) -> dict[str, object]:
        assert variables["repositoryId"] == "REPO_1"
        assert variables["categoryId"] == "CATEGORY_1"
        discussion_id = f"DISCUSSION_{self._next_discussion}"
        self._next_discussion += 1
        discussion = {
            "id": discussion_id,
            "body": variables["body"],
            "url": f"https://example.test/discussions/{self._next_discussion - 1}",
            "viewerDidAuthor": True,
            "categoryId": variables["categoryId"],
            "comments": [],
            "state": "OPEN",
        }
        self.discussions.append(discussion)
        return {
            "createDiscussion": {
                "discussion": {
                    key: deepcopy(discussion[key])
                    for key in ("id", "body", "url", "viewerDidAuthor")
                }
            }
        }

    def _new_comment(self, body: object) -> dict[str, Any]:
        comment_id = f"COMMENT_{self._next_comment}"
        self._next_comment += 1
        return {
            "id": comment_id,
            "body": body,
            "url": f"https://example.test/comments/{comment_id}",
            "viewerDidAuthor": True,
            "author": {"login": "automation"},
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
            "replies": [],
        }

    def _add_comment(self, variables: dict[str, object]) -> dict[str, object]:
        discussion = self._discussion_by_id(str(variables["discussionId"]))
        comment = self._new_comment(variables["body"])
        reply_to_id = variables.get("replyToId")
        if reply_to_id is None:
            discussion["comments"].append(comment)
        else:
            parent = self._comment_by_id(str(reply_to_id))
            parent["replies"].append(comment)
        return {"addDiscussionComment": {"comment": self._comment_node(comment)}}

    def _update_comment(self, variables: dict[str, object]) -> dict[str, object]:
        comment = self._comment_by_id(str(variables["commentId"]))
        comment["body"] = variables["body"]
        comment["updatedAt"] = "2026-01-02T00:00:00Z"
        return {"updateDiscussionComment": {"comment": self._comment_node(comment)}}

    def _discussion_by_id(self, discussion_id: str) -> dict[str, Any]:
        return next(item for item in self.discussions if item["id"] == discussion_id)

    def _comment_by_id(self, comment_id: str) -> dict[str, Any]:
        for discussion in self.discussions:
            for comment in discussion["comments"]:
                if comment["id"] == comment_id:
                    return comment
                for reply in comment["replies"]:
                    if reply["id"] == comment_id:
                        return reply
        raise AssertionError(f"unknown comment {comment_id}")

    def reply(self, comment_id: str, body: str) -> None:
        comment = self._new_comment(body)
        self._comment_by_id(comment_id)["replies"].append(comment)


def _artifact_store(graphql: FakeGraphQL) -> DiscussionArtifactStore:
    return DiscussionArtifactStore("octo-org", "octo-repo", "Automation", graphql)


def _review_store(graphql: FakeGraphQL) -> DiscussionReviewStore:
    return DiscussionReviewStore("octo-org", "octo-repo", "Automation", graphql)


def _finding_comments(graphql: FakeGraphQL) -> list[dict[str, Any]]:
    return [
        comment
        for discussion in graphql.discussions
        for comment in discussion["comments"]
        if comment["body"].startswith("<!-- HomericIntelligence:finding:")
    ]


def test_discussion_discovery_create_and_current_replacement() -> None:
    """Create one owned discussion and replace its current plan comment."""
    graphql = FakeGraphQL()
    store = _artifact_store(graphql)

    assert store.read_current(42, ArtifactKind.PLAN) is None
    first = store.write_current(42, ArtifactKind.PLAN, "# Plan\n\nFirst")
    second = store.write_current(42, ArtifactKind.PLAN, "# Plan\n\nSecond")

    assert len(graphql.discussions) == 1
    assert len(graphql.discussions[0]["comments"]) == 1
    assert second.ref.artifact_id == first.ref.artifact_id
    assert second.ref.version != first.ref.version
    assert second.ref.backend == "github-discussion"
    assert second.ref.url == f"https://example.test/comments/{second.ref.artifact_id}"
    assert second.ref.owned is True
    assert second.ref.version == hashlib.sha256(b"# Plan\n\nSecond").hexdigest()
    assert second.ref.created_at == first.ref.created_at == "2026-01-01T00:00:00Z"
    assert second.ref.updated_at == "2026-01-02T00:00:00Z"
    reopened = _artifact_store(graphql).read_current(42, ArtifactKind.PLAN)
    assert reopened is not None
    assert reopened.body == "# Plan\n\nSecond"
    assert len(graphql.discussions) == 1


def test_artifact_round_trip_and_keyed_history_upsert() -> None:
    """Round-trip current artifacts and replace keyed history in place."""
    graphql = FakeGraphQL()
    store = _artifact_store(graphql)
    marker = "<!-- HomericIntelligence:decomposition -->"
    first_history = f"{marker}\nFirst"
    replacement = f"{marker}\nReplacement"

    store.write_current(42, ArtifactKind.PLAN, "Current plan")
    store.write_current(42, ArtifactKind.PLAN_REVIEW, "Current review")
    store.append(42, "Immutable history")
    original = store.write_history(42, marker, first_history)
    replaced = store.write_history(42, marker, replacement)
    repeated = store.write_history(42, marker, replacement)

    assert replaced.ref.artifact_id == original.ref.artifact_id
    assert repeated.ref.artifact_id == original.ref.artifact_id
    assert repeated.ref.version == replaced.ref.version
    assert [item.body for item in store.read_all(42, ArtifactKind.HISTORY)] == [
        "Immutable history",
        replacement,
    ]
    assert [item.kind for item in store.read_all(42)] == [
        ArtifactKind.PLAN,
        ArtifactKind.PLAN_REVIEW,
        ArtifactKind.HISTORY,
        ArtifactKind.HISTORY,
    ]
    assert store.read_current(42, ArtifactKind.HISTORY) is None


def test_keyed_append_is_immutable_idempotent_and_rejects_duplicates() -> None:
    """Replay keyed history but reject changed bodies and duplicate markers."""
    graphql = FakeGraphQL()
    store = _artifact_store(graphql)
    marker = "<!-- HomericIntelligence:decomposition -->"
    body = f"{marker}\nImmutable decomposition"

    with pytest.raises(ValueError, match="leading marker"):
        store.append(42, "Missing marker", marker=marker)

    first = store.append(42, body, marker=marker)
    replay = store.append(42, body, marker=marker)

    assert replay.ref == first.ref
    assert replay.body == body
    assert len(graphql.discussions[0]["comments"]) == 1
    with pytest.raises(RuntimeError, match="conflict"):
        store.append(42, f"{marker}\nChanged", marker=marker)

    duplicate = deepcopy(graphql.discussions[0]["comments"][0])
    duplicate["id"] = "COMMENT_DUPLICATE"
    graphql.discussions[0]["comments"].append(duplicate)
    with pytest.raises(RuntimeError, match=r"duplicate|multiple"):
        store.append(42, body, marker=marker)


def test_configured_category_is_required_and_payloads_are_bounded() -> None:
    """Require a category and reject oversized comment bodies before transport."""
    graphql = FakeGraphQL()

    with pytest.raises(ValueError, match="category"):
        DiscussionArtifactStore("octo-org", "octo-repo", " ", graphql)
    with pytest.raises(ValueError, match="too large"):
        _artifact_store(graphql).write_current(42, ArtifactKind.PLAN, "x" * 65_537)

    assert graphql.calls == []


def test_graphql_values_are_parameterized() -> None:
    """Keep repository identity and untrusted bodies out of query documents."""
    graphql = FakeGraphQL()
    body = "Do not interpolate @/etc/passwd or query { repository { name } }"

    _artifact_store(graphql).write_current(42, ArtifactKind.PLAN, body)

    assert body not in "\n".join(graphql.documents)
    assert "octo-org" not in "\n".join(graphql.documents)
    assert "octo-repo" not in "\n".join(graphql.documents)
    mutation_bodies = [
        variables.get("body")
        for operation, variables in graphql.calls
        if operation in {"DiscussionStoreCreate", "DiscussionStoreAddComment"}
    ]
    assert any(isinstance(value, str) and body in value for value in mutation_bodies)


def test_review_publish_unions_rounds_and_collapses_each_bucket() -> None:
    """Retain earlier findings and deduplicate stable IDs inside each bucket."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    inline = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Same finding"}, placeable=True
    )
    body_only = ReviewFinding.from_payload({"path": "a.py", "body": "Same finding"})
    second = ReviewFinding.from_payload(
        {"path": "b.py", "line": 8, "body": "Second finding"}, placeable=True
    )
    assert inline.finding_id == body_only.finding_id

    store.publish(7, [inline], [body_only], summary="Round one")
    store.publish(7, [inline, second, second], [body_only], summary="Round two")
    store.publish(7, [], [], summary="Round three")

    review = store.read_open(7)
    assert [item.finding.body for item in review.findings] == [
        "Same finding",
        "Second finding",
    ]
    assert [item.finding.body for item in review.body_only] == ["Same finding"]
    assert review.findings[0].handle.finding_id == review.body_only[0].handle.finding_id
    assert review.findings[0].handle.thread_ref != review.body_only[0].handle.thread_ref
    assert all(item.handle.backend == "github-discussion" for item in review.findings)
    assert len(_finding_comments(graphql)) == 3
    finding_body = _finding_comments(graphql)[0]["body"]
    assert "Location: `a.py:4`" in finding_body
    assert inline.finding_id.value in finding_body
    assert "Same finding" in finding_body


def test_decisions_append_replies_and_exact_marker_keeps_finding_closed() -> None:
    """Append decision replies and keep resolved findings closed across rounds."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    published = store.publish(7, [finding], [])
    handle = published.findings[0].handle

    store.apply_decisions(
        7,
        [
            FindingDecision(
                thread_id=handle.thread_ref,
                response="Fixed in the latest commit.",
                feedback="Verify the regression test.",
                resolved=True,
            )
        ],
    )

    comment = graphql._comment_by_id(handle.thread_ref)
    assert [reply["body"] for reply in comment["replies"]] == [
        "[Response] Fixed in the latest commit.",
        "[Review] Still unresolved: Verify the regression test.",
        resolution_marker(finding.finding_id.value),
    ]
    assert store.read_open(7).findings == ()

    graphql.discussions[0]["state"] = "CLOSED"
    store.publish(7, [finding], [], summary="A later round must not reopen it")
    graphql.discussions[0]["state"] = "OPEN"
    assert store.read_open(7).findings == ()


def test_apply_decisions_rejects_unknown_ids_before_mutating() -> None:
    """Reject an unknown stable ID before writing any decision reply."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    published = store.publish(7, [finding], [])
    handle = published.findings[0].handle

    with pytest.raises(ValueError, match=r"unknown|ambiguous"):
        store.apply_decisions(
            7,
            [
                FindingDecision(thread_id=finding.finding_id.value, response="Known"),
                FindingDecision(thread_id="f" * 64, resolved=True),
            ],
        )
    assert graphql._comment_by_id(handle.thread_ref)["replies"] == []

    store.apply_decisions(
        7, [FindingDecision(thread_id=finding.finding_id.value, response="Known")]
    )
    assert [reply["body"] for reply in graphql._comment_by_id(handle.thread_ref)["replies"]] == [
        "[Response] Known"
    ]


def test_foreign_artifact_and_finding_markers_are_inert() -> None:
    """Ignore marker comments that the automation actor does not own."""
    graphql = FakeGraphQL()
    artifacts = _artifact_store(graphql)
    owned = artifacts.write_current(42, ArtifactKind.PLAN, "Owned plan")
    foreign = deepcopy(graphql.discussions[0]["comments"][0])
    foreign["id"] = "COMMENT_FOREIGN_PLAN"
    foreign["viewerDidAuthor"] = False
    foreign["body"] = foreign["body"].replace("Owned plan", "Foreign plan")
    graphql.discussions[0]["comments"].append(foreign)

    current = artifacts.read_current(42, ArtifactKind.PLAN)
    assert current is not None
    assert current.ref.artifact_id == owned.ref.artifact_id
    assert current.body == "Owned plan"

    reviews = _review_store(graphql)
    finding = ReviewFinding.from_payload({"body": "Foreign finding"}, placeable=True)
    foreign_finding = graphql._new_comment(reviews._render_finding(finding, "inline"))
    foreign_finding["viewerDidAuthor"] = False
    discussion_id = reviews._discussion(7).id
    discussion = graphql._discussion_by_id(discussion_id)
    discussion["comments"].append(foreign_finding)
    assert reviews.read_open(7).findings == ()


def test_foreign_resolution_and_prefixed_response_stay_host_controlled() -> None:
    """Ignore a foreign resolution marker and do not double-prefix host replies."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload({"body": "Fix this"}, placeable=True)
    handle = store.publish(7, [finding], []).findings[0].handle
    graphql.reply(handle.thread_ref, resolution_marker(finding.finding_id.value))
    comment = graphql._comment_by_id(handle.thread_ref)
    comment["replies"][0]["viewerDidAuthor"] = False

    assert len(store.read_open(7).findings) == 1
    store.apply_decisions(
        7,
        [FindingDecision(thread_id=handle.thread_ref, response="[Response] Fixed")],
    )
    assert comment["replies"][-1]["body"] == "[Response] Fixed"


def test_non_top_level_resolution_marker_does_not_close_finding() -> None:
    """Ignore quoted or fenced resolution markers."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload({"body": "General finding"})
    published = store.publish(7, [], [finding])
    handle = published.body_only[0].handle

    graphql.reply(
        handle.thread_ref,
        f"```markdown\n{resolution_marker(finding.finding_id.value)}\n```",
    )

    assert len(store.read_open(7).body_only) == 1
    store.apply_decisions(7, [FindingDecision(thread_id=handle.thread_ref, resolved=True)])
    assert store.read_open(7).body_only == ()


def test_malformed_owned_discussion_finding_fails_closed() -> None:
    """A prefixed owned comment that does not parse must fail the read."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "Fix"})
    store.publish(7, [finding], [])

    comment = next(
        comment
        for discussion in graphql.discussions
        for comment in discussion["comments"]
        if comment["body"].startswith("<!-- HomericIntelligence:finding:")
    )
    comment["body"] = "<!-- HomericIntelligence:finding:not-json -->\nLocation: `a.py:4`\n\nFix"

    with pytest.raises(ValueError, match="malformed finding"):
        store.read_open(7)


def test_malformed_header_fails_closed_against_an_invalid_finding() -> None:
    """A well-formed finding whose header no longer matches must fail closed."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "Fix"})
    store.publish(7, [finding], [])

    comment = next(
        comment
        for discussion in graphql.discussions
        for comment in discussion["comments"]
        if comment["body"].startswith("<!-- HomericIntelligence:finding:")
    )
    first_line, rest = comment["body"].split("\n", 1)
    other_location = rest.replace("Location: `a.py:4`", "Location: `other.py:9`")
    comment["body"] = f"{first_line}\n{other_location}"

    with pytest.raises(ValueError, match="malformed finding"):
        store.read_open(7)


def test_decisions_fan_out_to_inline_and_body_findings_with_the_same_stable_id() -> None:
    """A decision for one stable ID applies to every matching occurrence."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "Same finding"})
    store.publish(7, [finding], [finding])

    findings = [
        comment
        for discussion in graphql.discussions
        for comment in discussion["comments"]
        if comment["body"].startswith("<!-- HomericIntelligence:finding:")
    ]

    store.apply_decisions(
        7,
        [FindingDecision(thread_id=finding.finding_id.value, response="Fixed", resolved=True)],
    )

    assert len(findings) == 2
    for comment in findings:
        bodies = [reply["body"] for reply in comment["replies"]]
        assert bodies == [
            "[Response] Fixed",
            resolution_marker(finding.finding_id.value),
        ]
    assert store.read_open(7).unresolved_threads == ()
    assert store.read_open(7).body_only_findings == ()


def test_marker_for_another_finding_never_closes_the_current_one() -> None:
    """Only a marker bound to the current finding ID closes it."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    other = ReviewFinding.from_payload(
        {"path": "b.py", "line": 7, "body": "Other finding"}, placeable=True
    )
    store.publish(7, [finding, other], [])

    comment = next(
        comment
        for discussion in graphql.discussions
        for comment in discussion["comments"]
        if comment["body"].startswith("<!-- HomericIntelligence:finding:")
        and "Fix this" in comment["body"]
    )
    graphql.reply(comment["id"], resolution_marker(other.finding_id.value))

    stored = store.read_open(7)
    bodies = sorted(str(thread["body"]) for thread in stored.unresolved_threads)
    assert bodies == ["Fix this", "Other finding"]
    # The marker bound to the current finding ID still closes it.
    graphql.reply(comment["id"], resolution_marker(finding.finding_id.value))
    bodies = sorted(str(thread["body"]) for thread in store.read_open(7).unresolved_threads)
    assert bodies == ["Other finding"]


def test_read_open_binds_resolution_to_the_current_finding_id_and_thread_ref() -> None:
    """Both the finding ID and the thread ref are bound by the resolution."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    finding = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    published = store.publish(7, [finding], [])
    handle = published.findings[0].handle

    assert handle.finding_id.value == finding.finding_id.value
    assert handle.thread_ref == published.findings[0].handle.thread_ref
    assert handle.backend == "github-discussion"

    store.apply_decisions(
        7,
        [FindingDecision(thread_id=handle.thread_ref, resolved=True)],
    )
    assert store.read_open(7).findings == ()
    comment = graphql._comment_by_id(handle.thread_ref)
    assert [reply["body"] for reply in comment["replies"]] == [
        resolution_marker(finding.finding_id.value)
    ]


def test_republished_location_revision_is_exposed(tmp_path=None) -> None:
    """Resolving a.py:4 then republishing at a.py:9 exposes the revised finding."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    first = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    published = store.publish(7, [first], [], summary="Round one")
    handle = published.findings[0].handle
    store.apply_decisions(
        7,
        [FindingDecision(thread_id=handle.thread_ref, resolved=True)],
    )
    assert store.read_open(7).findings == ()

    revised = ReviewFinding.from_payload(
        {"path": "a.py", "line": 9, "body": "Fix this"}, placeable=True
    )
    assert revised.finding_id == first.finding_id
    store.publish(7, [revised], [], summary="Round two")

    stored = store.read_open(7)
    assert len(stored.findings) == 1
    assert stored.findings[0].finding.location.line == 9
    assert stored.findings[0].finding.finding_id.value == first.finding_id.value
    # The revised finding's marker does not close it until it is re-decided.
    assert [thread["body"] for thread in stored.unresolved_threads] == ["Fix this"]
    assert stored.unresolved_threads[0]["line"] == 9


def test_republish_unchanged_revised_finding_stays_resolved() -> None:
    """Resolved A -> resolved revised B -> republish unchanged B: B stays closed."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    first = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    published_a = store.publish(7, [first], [], summary="Round one")
    handle_a = published_a.findings[0].handle
    store.apply_decisions(7, [FindingDecision(thread_id=handle_a.thread_ref, resolved=True)])
    assert store.read_open(7).findings == ()

    revised = ReviewFinding.from_payload(
        {"path": "a.py", "line": 9, "body": "Fix this"}, placeable=True
    )
    assert revised.finding_id == first.finding_id
    published_b = store.publish(7, [revised], [], summary="Round two")
    handle_b = published_b.findings[0].handle
    assert handle_b.thread_ref != handle_a.thread_ref
    store.apply_decisions(7, [FindingDecision(thread_id=handle_b.thread_ref, resolved=True)])
    assert store.read_open(7).findings == ()

    # Unchanged revision must not reopen B.
    store.publish(7, [revised], [], summary="Round three")
    assert store.read_open(7).findings == ()


def test_resolve_revised_finding_does_not_expose_stale_revision() -> None:
    """Unresolved A -> revised B -> resolve B: stale A stays hidden."""
    graphql = FakeGraphQL()
    store = _review_store(graphql)
    first = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "Fix this"}, placeable=True
    )
    store.publish(7, [first], [], summary="Round one")

    revised = ReviewFinding.from_payload(
        {"path": "a.py", "line": 9, "body": "Fix this"}, placeable=True
    )
    published_b = store.publish(7, [revised], [], summary="Round two")
    handle_b = published_b.findings[0].handle

    store.apply_decisions(7, [FindingDecision(thread_id=handle_b.thread_ref, resolved=True)])

    stored = store.read_open(7)
    assert stored.findings == ()
    assert stored.unresolved_threads == ()
