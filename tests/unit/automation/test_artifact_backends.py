from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import pytest

from hephaestus.automation.artifact_backends import build_backend_stores
from hephaestus.automation.artifact_store import (
    ArtifactKind,
    CompositeReviewStore,
    FindingDecision,
    FindingHandle,
    ReviewFinding,
    StoredFinding,
    StoredReview,
)


class _NativeReviewStore:
    def __init__(self) -> None:
        self.decisions: list[FindingDecision] = []

    def read_open(self, pr_number: int) -> StoredReview:
        assert pr_number == 7
        finding = ReviewFinding.from_payload({"path": "human.py", "line": 2, "body": "Human"})
        return StoredReview(
            findings=(
                StoredFinding(
                    finding, FindingHandle(finding.finding_id, "thread-native", "github")
                ),
            ),
            raw_threads=(
                {
                    "id": "thread-native",
                    "thread_id": "thread-native",
                    "finding_id": finding.finding_id.value,
                    "path": "human.py",
                    "line": 2,
                    "body": "Human",
                    "comments": [{"body": "Human", "author": "maintainer"}],
                    "review_id": "native-review",
                },
            ),
        )

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        self.decisions.extend(decisions)
        return self.read_open(pr_number)


def test_default_backend_preserves_native_accessors() -> None:
    """Verify default backend preserves native accessors."""
    assert build_backend_stores(
        github=object(),
        org="org",
        repo="repo",
        backend="github-issue-comment",
        state_root=Path("state"),
    ) == (None, None)


def test_filesystem_dry_run_suppresses_artifact_writes(tmp_path: Path) -> None:
    """Verify filesystem dry run suppresses artifact writes."""
    journal, _review = build_backend_stores(
        github=object(),
        org="org",
        repo="repo",
        backend="filesystem",
        state_root=tmp_path,
        dry_run=True,
    )
    assert journal is not None

    journal.store.write_current(4, ArtifactKind.PLAN, "body")

    assert not (tmp_path / "artifacts").exists()


def test_discussion_backend_requires_a_category(tmp_path: Path) -> None:
    """Verify discussion backend requires a category."""
    with pytest.raises(ValueError, match="category"):
        build_backend_stores(
            github=object(),
            org="org",
            repo="repo",
            backend="github-discussion",
            state_root=tmp_path,
        )


def test_composite_retains_native_threads_and_routes_stable_decisions(tmp_path: Path) -> None:
    """Verify composite retains native threads and routes stable decisions."""
    from hephaestus.automation.artifact_store import FilesystemReviewStore

    primary = FilesystemReviewStore(tmp_path)
    native = _NativeReviewStore()
    store = CompositeReviewStore(primary, native)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 3, "body": "Automated"})
    primary.publish(7, [finding], [])

    review = store.read_open(7)

    assert [thread["id"] for thread in review.unresolved_threads] == [
        "thread-native",
        finding.finding_id.value,
    ]
    assert review.unresolved_threads[0]["review_id"] == "native-review"
    store.apply_decisions(
        7,
        [
            FindingDecision(thread_id=finding.finding_id.value, resolved=True),
            FindingDecision(thread_id="thread-native", response="Done", resolved=True),
            FindingDecision(thread_id="0" * 64, resolved=True),
        ],
    )
    assert [decision.thread_id for decision in native.decisions] == ["thread-native"]
    assert store.primary.read_open(7).unresolved_threads == ()


def test_composite_fans_out_shared_stable_id_to_both_stores(tmp_path: Path) -> None:
    """A stable ID present in both stores applies to every occurrence."""
    from hephaestus.automation.artifact_store import FilesystemReviewStore

    primary = FilesystemReviewStore(tmp_path)

    class SharedNative:
        def __init__(self) -> None:
            self.decisions: list[FindingDecision] = []

        def read_open(self, pr_number: int) -> StoredReview:
            finding = ReviewFinding.from_payload({"path": "a.py", "line": 3, "body": "Automated"})
            return StoredReview(
                findings=(
                    StoredFinding(
                        finding, FindingHandle(finding.finding_id, "thread-native", "github")
                    ),
                ),
                raw_threads=(
                    {
                        "id": "thread-native",
                        "thread_id": "thread-native",
                        "finding_id": finding.finding_id.value,
                        "path": "a.py",
                        "line": 3,
                        "body": "Automated",
                        "comments": [{"body": "Automated", "author": "reviewer"}],
                        "review_id": "native-review",
                    },
                ),
            )

        def apply_decisions(
            self, pr_number: int, decisions: Sequence[FindingDecision]
        ) -> StoredReview:
            self.decisions.extend(decisions)
            return self.read_open(pr_number)

    native = SharedNative()
    store = CompositeReviewStore(primary, native)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 3, "body": "Automated"})
    primary.publish(7, [finding], [])

    store.apply_decisions(
        7,
        [FindingDecision(thread_id=finding.finding_id.value, resolved=True)],
    )

    assert [decision.thread_id for decision in native.decisions] == [finding.finding_id.value]
    assert store.primary.read_open(7).unresolved_threads == ()
