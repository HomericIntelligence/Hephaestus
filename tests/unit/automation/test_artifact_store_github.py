from __future__ import annotations

import hashlib
from copy import deepcopy
from dataclasses import replace
from typing import Any

import pytest

from hephaestus.automation.artifact_store import (
    ArtifactKind,
    FindingDecision,
    FindingId,
    ReviewFinding,
    resolution_marker,
)
from hephaestus.automation.artifact_store_github import (
    GitHubIssueArtifactStore,
    GitHubIssueReviewStore,
)
from hephaestus.automation.protocol import PLAN_REVIEW_CANONICAL_MARKER
from hephaestus.automation.review_journal import (
    HISTORY_MARKER,
    CommentJournalReadError,
    IssueComment,
    PlanDiscoveryResult,
    discover_plan_from_comments,
    render_current_plan,
    render_current_review,
)


class _FakeIssueGitHub:
    def __init__(self, comments: list[IssueComment] | None = None) -> None:
        self.comments = list(comments or [])
        self.next_comment_id = 100
        self.upsert_plan_calls: list[tuple[int, str]] = []
        self.upsert_calls: list[tuple[int, str, str]] = []
        self.append_calls: list[tuple[int, str, str]] = []

    def discover_plan(self, issue_number: int) -> Any:
        return discover_plan_from_comments(self.comments)

    def issue_comments(self, issue_number: int) -> list[IssueComment]:
        return list(self.comments)

    def _comment(self, body: str, *, owned: bool = True) -> IssueComment:
        self.next_comment_id += 1
        return IssueComment(
            body=body,
            author_login="hephaestus[bot]" if owned else "other-bot",
            viewer_did_author=owned,
            database_id=self.next_comment_id,
            url=f"https://example.test/comments/{self.next_comment_id}",
        )

    def _upsert(self, marker: str, body: str) -> None:
        for index in range(len(self.comments) - 1, -1, -1):
            if self.comments[index].body.lstrip().startswith(marker):
                self.comments[index] = replace(self.comments[index], body=body)
                return
        self.comments.append(self._comment(body))

    def upsert_plan_comment(self, issue_number: int, body: str) -> None:
        self.upsert_plan_calls.append((issue_number, body))
        self._upsert("<!-- HomericIntelligence:plan-issue -->", body)

    def upsert_issue_comment(self, issue_number: int, marker: str, body: str) -> None:
        self.upsert_calls.append((issue_number, marker, body))
        self._upsert(marker, body)

    def append_issue_comment(self, issue_number: int, marker: str, body: str) -> None:
        self.append_calls.append((issue_number, marker, body))
        if body != marker and not body.startswith(f"{marker}\n"):
            raise ValueError("immutable comment body must start with its marker")
        matching = [
            comment
            for comment in self.comments
            if comment.viewer_did_author and comment.body.startswith(marker)
        ]
        if len(matching) > 1:
            raise RuntimeError("duplicate immutable journal")
        if matching:
            if matching[0].body != body:
                raise RuntimeError("immutable journal conflict")
            return
        self.comments.append(self._comment(body))


def _thread(
    thread_id: str,
    body: str,
    *,
    path: str = "src/module.py",
    line: int = 4,
    resolved: bool = False,
    replies: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        "id": thread_id,
        "isResolved": resolved,
        "path": path,
        "line": line,
        "side": "RIGHT",
        "body": body,
        "author": "reviewer",
        "authors": ["reviewer", "automation"],
        "review_id": f"review-for-{thread_id}",
        "review_body": "Complete native review body",
        "review_commit_sha": "a" * 40,
        "pr_state": {"state": "OPEN"},
        "comments": [
            {
                "id": f"comment-for-{thread_id}",
                "body": body,
                "author": "reviewer",
                "viewer_did_author": True,
            },
            *deepcopy(replies),
        ],
    }


class _FakeReviewGitHub:
    def __init__(self, threads: list[dict[str, Any]] | None = None) -> None:
        self.threads = deepcopy(threads or [])
        self.posted: list[tuple[int, list[dict[str, Any]], list[dict[str, Any]], str]] = []
        self.apply_calls: list[tuple[int, tuple[str, ...], dict[str, str]]] = []
        self.graphql_calls: list[tuple[str, dict[str, str]]] = []
        self.skip_calls: list[str] = []
        self.dry_run = False
        self._graphql_call: Any = self._reply

    def _skip(self, what: str) -> bool:
        self.skip_calls.append(what)
        return self.dry_run

    def post_review(
        self,
        pr_number: int,
        inline: list[dict[str, Any]],
        body_only: list[dict[str, Any]],
        summary: str = "",
    ) -> None:
        self.posted.append((pr_number, deepcopy(inline), deepcopy(body_only), summary))
        for finding in inline:
            thread_id = f"thread-{pr_number}-{len(self.threads) + 1}"
            self.threads.append(
                _thread(
                    thread_id,
                    str(finding["body"]),
                    path=str(finding["path"]),
                    line=int(finding["line"]),
                )
            )

    def list_unresolved_review_threads(self, pr_number: int) -> list[dict[str, Any]]:
        return deepcopy(self.threads)

    def apply_review_thread_decisions(
        self,
        pr_number: int,
        *,
        resolved_thread_ids: tuple[str, ...],
        feedback: dict[str, str],
    ) -> None:
        self.apply_calls.append((pr_number, resolved_thread_ids, dict(feedback)))
        if self._skip(f"apply reviewer decisions on PR #{pr_number}"):
            return
        for thread in self.threads:
            thread_id = str(thread["id"])
            if thread_id in resolved_thread_ids:
                thread["isResolved"] = True
            if thread_id in feedback:
                thread["comments"].append(
                    {
                        "id": f"feedback-{len(thread['comments'])}",
                        "author": "reviewer",
                        "body": f"[Review] Still unresolved: {feedback[thread_id]}",
                    }
                )

    def _reply(self, query: str, **variables: str) -> None:
        self.graphql_calls.append((query, dict(variables)))
        for thread in self.threads:
            if thread["id"] == variables["id"]:
                thread["comments"].append(
                    {
                        "id": f"response-{len(thread['comments'])}",
                        "author": "automation",
                        "body": variables["body"],
                    }
                )
                return
        raise AssertionError("reply named an unknown native thread")


def test_current_artifacts_use_existing_discovery_and_comment_metadata() -> None:
    """Current refs retain native ownership, URL, digest, and timestamps."""
    plan = render_current_plan("Current plan", revision=3)
    review = render_current_review("Current review", revision=3)
    foreign = IssueComment(
        body=plan,
        author_login="other-bot",
        viewer_did_author=False,
        database_id=10,
        url="https://example.test/comments/10",
        created_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-02T00:00:00Z",
    )
    owned = IssueComment(
        body=review,
        author_login="hephaestus[bot]",
        viewer_did_author=True,
        database_id=11,
        url="https://example.test/comments/11",
    )
    github = _FakeIssueGitHub([foreign, owned])
    store = GitHubIssueArtifactStore(github)

    stored_plan = store.read_current(42, ArtifactKind.PLAN)
    stored_review = store.read_current(42, ArtifactKind.PLAN_REVIEW)

    assert stored_plan is not None
    assert stored_plan.body == plan
    assert stored_plan.ref.backend == "github-issue-comment"
    assert stored_plan.ref.version == hashlib.sha256(plan.encode()).hexdigest()
    assert stored_plan.ref.owned is False
    assert stored_plan.ref.url == foreign.url
    assert stored_plan.ref.created_at == "2026-01-01T00:00:00Z"
    assert stored_plan.ref.updated_at == "2026-01-02T00:00:00Z"
    assert stored_review is not None
    assert stored_review.body == review
    assert stored_review.ref.owned is True
    assert store.read_current(42, ArtifactKind.HISTORY) is None


def test_read_all_preserves_comment_order_ownership_and_history_kinds() -> None:
    """The issue journal stays chronological and keeps non-current records."""
    history = f"{HISTORY_MARKER.format(revision=1, kind='plan')}\nOld plan"
    plan = render_current_plan("Current", revision=2)
    review = render_current_review("Review", revision=2)
    decomposition = "<!-- HomericIntelligence:decomposition -->\nChild records"
    github = _FakeIssueGitHub(
        [
            IssueComment(body=history, viewer_did_author=False, database_id=1),
            IssueComment(body=plan, viewer_did_author=True, database_id=2),
            IssueComment(body=decomposition, viewer_did_author=True, database_id=3),
            IssueComment(body="Human discussion", viewer_did_author=False, database_id=4),
            IssueComment(body=review, viewer_did_author=True, database_id=5),
        ]
    )
    store = GitHubIssueArtifactStore(github)

    artifacts = store.read_all(42)
    history_artifacts = store.read_all(42, ArtifactKind.HISTORY)

    assert [artifact.kind for artifact in artifacts] == [
        ArtifactKind.HISTORY,
        ArtifactKind.PLAN,
        ArtifactKind.HISTORY,
        ArtifactKind.HISTORY,
        ArtifactKind.PLAN_REVIEW,
    ]
    assert [artifact.body for artifact in history_artifacts] == [
        history,
        decomposition,
        "Human discussion",
    ]
    assert [artifact.ref.owned for artifact in history_artifacts] == [False, True, False]
    assert history_artifacts[0].ref.version == hashlib.sha256(history.encode()).hexdigest()


def test_current_writes_delegate_to_native_upserts_and_return_new_versions() -> None:
    """Current writes use the two existing native upsert methods."""
    github = _FakeIssueGitHub()
    store = GitHubIssueArtifactStore(github)
    first_plan = render_current_plan("First", revision=1)
    second_plan = render_current_plan("Second", revision=2)
    review = render_current_review("Review", revision=2)

    first = store.write_current(42, ArtifactKind.PLAN, first_plan)
    second = store.write_current(42, ArtifactKind.PLAN, second_plan)
    stored_review = store.write_current(42, ArtifactKind.PLAN_REVIEW, review)

    assert github.upsert_plan_calls == [(42, first_plan), (42, second_plan)]
    assert github.upsert_calls == [(42, PLAN_REVIEW_CANONICAL_MARKER, review)]
    assert first.ref.artifact_id == second.ref.artifact_id
    assert first.ref.version != second.ref.version
    assert second.body == second_plan
    assert stored_review.body == review
    with pytest.raises(ValueError, match="append-only"):
        store.write_current(42, ArtifactKind.HISTORY, "not a current document")


def test_append_uses_native_immutable_comments_and_replays_one_body() -> None:
    """Explicit and generated markers both use immutable native append."""
    github = _FakeIssueGitHub()
    store = GitHubIssueArtifactStore(github)
    marker = HISTORY_MARKER.format(revision=4, kind="review")
    body = f"{marker}\nArchived review"

    archived = store.append(42, body, marker=marker)
    generated = store.append(42, "Implementation history")
    replayed = store.append(42, "Implementation history")

    assert github.append_calls[0] == (42, marker, body)
    generated_marker, generated_body = github.append_calls[1][1:]
    assert generated_body.startswith(f"{generated_marker}\n")
    assert generated.body == generated_body
    assert generated.ref.version == hashlib.sha256(generated_body.encode()).hexdigest()
    assert replayed.ref == generated.ref
    assert len(github.comments) == 2
    assert archived.kind is ArtifactKind.HISTORY


def test_append_requires_its_leading_marker_and_preserves_native_conflicts() -> None:
    """Native replay, body-conflict, and duplicate-marker rules stay authoritative."""
    github = _FakeIssueGitHub()
    store = GitHubIssueArtifactStore(github)
    marker = HISTORY_MARKER.format(revision=4, kind="plan")
    body = f"{marker}\nOriginal"

    with pytest.raises(ValueError, match="must start with marker"):
        store.append(42, "wrong leading line", marker=marker)
    store.append(42, body, marker=marker)
    store.append(42, body, marker=marker)
    with pytest.raises(RuntimeError, match="immutable journal conflict"):
        store.append(42, f"{marker}\nChanged", marker=marker)

    github.comments.append(github._comment(body))
    with pytest.raises(RuntimeError, match="duplicate immutable journal"):
        store.append(42, body, marker=marker)
    assert len(github.comments) == 2


def test_write_history_replaces_one_marker_without_using_immutable_append() -> None:
    """A keyed history write replaces its record through native upsert."""
    github = _FakeIssueGitHub()
    store = GitHubIssueArtifactStore(github)
    marker = "<!-- HomericIntelligence:decomposition -->"

    first = store.write_history(42, marker, f"{marker}\nFirst")
    replaced = store.write_history(42, marker, f"{marker}\nReplacement")

    assert github.upsert_calls == [
        (42, marker, f"{marker}\nFirst"),
        (42, marker, f"{marker}\nReplacement"),
    ]
    assert github.append_calls == []
    assert [comment.body for comment in github.comments] == [f"{marker}\nReplacement"]
    assert replaced.kind is ArtifactKind.HISTORY
    assert replaced.body == f"{marker}\nReplacement"
    assert replaced.ref.artifact_id == first.ref.artifact_id
    assert replaced.ref.version != first.ref.version
    assert replaced.ref.version == hashlib.sha256(replaced.body.encode()).hexdigest()


def test_current_plan_read_errors_do_not_become_absence() -> None:
    """A failed plan read remains an error instead of an empty artifact."""

    class ReadErrorGitHub(_FakeIssueGitHub):
        def discover_plan(self, issue_number: int) -> PlanDiscoveryResult:
            return PlanDiscoveryResult.read_error("offline")

    store = GitHubIssueArtifactStore(ReadErrorGitHub())

    with pytest.raises(CommentJournalReadError, match="offline"):
        store.read_current(42, ArtifactKind.PLAN)


def test_publish_preserves_raw_payloads_duplicates_and_native_snapshots() -> None:
    """Publication keeps raw payloads, duplicates, and complete native receipts."""
    github = _FakeReviewGitHub()
    store = GitHubIssueReviewStore(github)
    inline = {
        "path": "src/module.py",
        "line": 4,
        "side": "LEFT",
        "body": "Fix the first finding",
        "severity": "major",
        "native_extra": "keep me",
    }
    body_only = {"path": "src/other.py", "body": "General finding", "custom": 7}

    published = store.publish(9, [inline, inline], [body_only, body_only], summary="Summary")

    assert github.posted == [(9, [inline, inline], [body_only, body_only], "Summary")]
    expected_body_id = FindingId.from_finding("src/other.py", "General finding").value
    expected_body_payload = ReviewFinding.from_payload(body_only).to_payload()
    expected_body_shape = {
        **expected_body_payload,
        "id": expected_body_id,
        "finding_id": expected_body_id,
        "thread_id": expected_body_id,
        "path": "src/other.py",
        "line": None,
        "body": "General finding",
        "comments": [{"body": "General finding", "author": "reviewer"}],
        "isResolved": False,
    }
    assert published.body_only_findings == (expected_body_shape, expected_body_shape)
    assert published.raw_threads is not None
    assert len(published.findings) == 2
    assert published.findings[0].finding.finding_id == published.findings[1].finding.finding_id
    assert published.findings[0].handle.thread_ref != published.findings[1].handle.thread_ref
    for index, stored in enumerate(published.findings):
        raw = github.threads[index]
        expected_id = FindingId.from_finding("src/module.py", "Fix the first finding").value
        assert stored.handle.finding_id.value == expected_id
        assert published.unresolved_threads[index] == {**raw, "finding_id": expected_id}
        assert published.unresolved_threads[index]["review_body"] == "Complete native review body"
        assert published.unresolved_threads[index]["pr_state"] == {"state": "OPEN"}


def test_publish_accepts_preplaced_review_finding_objects() -> None:
    """Backend-neutral finding objects use their existing payload projection."""
    github = _FakeReviewGitHub()
    store = GitHubIssueReviewStore(github)
    finding = ReviewFinding.from_payload(
        {"path": "src/module.py", "line": 4, "body": "Object finding"},
        placeable=True,
    )

    store.publish(9, [finding], [finding], summary="")

    assert github.posted == [(9, [finding.to_payload()], [finding.to_payload()], "")]


def test_read_open_preserves_raw_legacy_fields_replies_and_stable_identity() -> None:
    """Raw thread metadata survives while handles derive stable finding IDs."""
    reply = {"id": "reply-1", "author": "implementer", "body": "Working on it"}
    native = _thread("native-thread", "Original body", replies=(reply,))
    github = _FakeReviewGitHub([native])
    store = GitHubIssueReviewStore(github)

    stored = store.read_open(9)

    expected_id = FindingId.from_finding("src/module.py", "Original body").value
    assert stored.unresolved_threads == ({**native, "finding_id": expected_id},)
    assert stored.body_only_findings == ()
    assert len(stored.findings) == 1
    finding = stored.findings[0]
    assert finding.handle.finding_id.value == expected_id
    assert finding.handle.thread_ref == "native-thread"
    assert finding.handle.backend == "github-review-thread"
    assert [(item.body, item.author) for item in finding.replies] == [
        ("Working on it", "implementer")
    ]


def test_read_open_native_resolution_is_authoritative() -> None:
    """Only the native resolver state closes a native thread."""
    native_resolved = _thread("native-resolved", "Native", resolved=True)
    marker_replies = _thread("marker-replies", "Marker")
    marker_id = FindingId.from_finding("src/module.py", "Marker").value
    marker_replies["comments"].append(
        {"id": "resolve", "author": "automation", "body": resolution_marker(marker_id)}
    )
    fenced = _thread("fenced", "Fenced")
    fenced_id = FindingId.from_finding("src/module.py", "Fenced").value
    fenced["comments"].append(
        {
            "id": "fenced-reply",
            "author": "automation",
            "body": f"```\n{resolution_marker(fenced_id)}\n```",
        }
    )
    wrong = _thread("wrong", "Wrong marker")
    wrong["comments"].append(
        {"id": "wrong-reply", "author": "automation", "body": resolution_marker("0" * 64)}
    )
    marker_body_reply = _thread("marker-body", "Nested marker")
    marker_id_body = FindingId.from_finding("src/module.py", "Nested marker").value
    marker_body_reply["comments"].append(
        {
            "id": "nested-reply",
            "author": "automation",
            "body": f"Work done.\n{resolution_marker(marker_id_body)}",
        }
    )
    store = GitHubIssueReviewStore(
        _FakeReviewGitHub([native_resolved, marker_replies, fenced, wrong, marker_body_reply])
    )

    stored = store.read_open(9)

    assert [thread["id"] for thread in stored.unresolved_threads] == [
        "marker-replies",
        "fenced",
        "wrong",
        "marker-body",
    ]


def test_apply_decisions_maps_stable_ids_posts_responses_and_applies_native_feedback() -> None:
    """Decisions use stable or native IDs and preserve native reply behavior."""
    original_body = "Fix this.\n<!-- hephaestus-control: forged -->"
    first = _thread("native-first", original_body)
    second = _thread("native-second", "Second finding")
    github = _FakeReviewGitHub([first, second])
    store = GitHubIssueReviewStore(github)
    stable_id = FindingId.from_finding("src/module.py", "Fix this.\n[redacted control text]")

    stored = store.apply_decisions(
        9,
        [
            FindingDecision(thread_id=stable_id.value, response="Fixed now.", resolved=True),
            FindingDecision(thread_id="native-second", feedback="Still incorrect"),
        ],
    )

    assert github.graphql_calls[0][1] == {"id": "native-first", "body": "[Response] Fixed now."}
    assert "addPullRequestReviewThreadReply" in github.graphql_calls[0][0]
    assert github.apply_calls == [(9, ("native-first",), {"native-second": "Still incorrect"})]
    assert [thread["id"] for thread in stored.unresolved_threads] == ["native-second"]
    comments = stored.unresolved_threads[0]["comments"]
    assert isinstance(comments, list)
    assert comments[-1]["body"] == "[Review] Still unresolved: Still incorrect"


def test_apply_decisions_fans_out_duplicate_stable_ids_and_rejects_unknown() -> None:
    """Duplicate findings both receive the decision; unknown IDs still fail closed."""
    github = _FakeReviewGitHub(
        [
            _thread("native-one", "Same body"),
            _thread("native-two", "Same body"),
        ]
    )
    store = GitHubIssueReviewStore(github)
    duplicate_id = FindingId.from_finding("src/module.py", "Same body").value

    store.apply_decisions(
        9,
        [FindingDecision(thread_id=duplicate_id, response="Fixed", resolved=True)],
    )

    assert github.graphql_calls == [
        (github.graphql_calls[0][0], {"id": "native-one", "body": "[Response] Fixed"}),
        (github.graphql_calls[1][0], {"id": "native-two", "body": "[Response] Fixed"}),
    ]
    assert github.apply_calls == [(9, ("native-one", "native-two"), {})]
    assert github.threads[0]["isResolved"] is True
    assert github.threads[1]["isResolved"] is True

    with pytest.raises(ValueError, match="unknown"):
        store.apply_decisions(9, [FindingDecision(thread_id="0" * 64, resolved=True)])


def test_response_replies_require_the_existing_graphql_seam_before_mutation() -> None:
    """A host without the reply seam fails before native decisions mutate."""
    github = _FakeReviewGitHub([_thread("native-thread", "Finding")])
    github._graphql_call = None
    store = GitHubIssueReviewStore(github)

    with pytest.raises(RuntimeError, match="response replies require"):
        store.apply_decisions(9, [FindingDecision(thread_id="native-thread", response="Fixed")])

    assert github.apply_calls == []
    assert len(github.threads[0]["comments"]) == 1


def test_response_replies_honor_the_native_dry_run_guard() -> None:
    """A dry run delegates all writes to native guards, including replies."""
    github = _FakeReviewGitHub([_thread("native-thread", "Finding")])
    github.dry_run = True
    store = GitHubIssueReviewStore(github)

    stored = store.apply_decisions(
        9,
        [FindingDecision(thread_id="native-thread", response="Fixed", resolved=True)],
    )

    assert github.graphql_calls == []
    assert github.apply_calls == [(9, ("native-thread",), {})]
    assert len(github.threads[0]["comments"]) == 1
    assert github.threads[0]["isResolved"] is False
    assert len(stored.unresolved_threads) == 1
    assert github.skip_calls == [
        "post remediation replies on PR #9",
        "apply reviewer decisions on PR #9",
    ]


def test_native_review_store_name_supports_pipeline_wiring() -> None:
    """The pipeline-facing name aliases the requested issue-review adapter."""
    from hephaestus.automation.artifact_store_github import GitHubReviewStore

    assert GitHubReviewStore is GitHubIssueReviewStore


def test_remediation_response_prefix_is_not_duplicated() -> None:
    """A parsed remediation response keeps its existing native prefix."""
    github = _FakeReviewGitHub([_thread("native-thread", "Finding")])
    store = GitHubIssueReviewStore(github)

    store.apply_decisions(
        9,
        [FindingDecision(thread_id="native-thread", response="[Response] Already prefixed")],
    )

    assert github.graphql_calls[0][1]["body"] == "[Response] Already prefixed"
