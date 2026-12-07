from __future__ import annotations

from pathlib import Path

from hephaestus.automation.artifact_journal import ArtifactJournal
from hephaestus.automation.artifact_store import FilesystemArtifactStore
from hephaestus.automation.protocol import PLAN_CANONICAL_MARKER, PLAN_REVIEW_CANONICAL_MARKER
from hephaestus.automation.review_journal import (
    extract_current_plan,
    extract_current_review,
    is_plan_comment,
    is_plan_review_comment,
    render_current_plan,
    render_current_review,
)


class _IssueLabels:
    def __init__(self) -> None:
        self.calls: list[int] = []

    def gh_issue_json(self, issue_number: int) -> dict[str, object]:
        self.calls.append(issue_number)
        return {"body": "Issue body", "labels": [{"name": "state:planned"}]}


def _journal(tmp_path: Path) -> tuple[ArtifactJournal, _IssueLabels]:
    github = _IssueLabels()
    return ArtifactJournal(FilesystemArtifactStore(tmp_path), github), github


def test_plan_journal_reads_and_replaces_current_artifacts(tmp_path: Path) -> None:
    """Verify plan journal reads and replaces current artifacts."""
    journal, _ = _journal(tmp_path)
    journal.upsert_plan_comment(7, render_current_plan("First plan", revision=1))
    journal.upsert_issue_comment(
        7,
        PLAN_REVIEW_CANONICAL_MARKER,
        render_current_review("Review one", revision=1),
    )
    journal.upsert_plan_comment(7, render_current_plan("Replacement plan", revision=2))

    comments = journal.issue_comments(7)
    assert [
        extract_current_plan(comment.body)
        for comment in comments
        if is_plan_comment(comment.body) and not is_plan_review_comment(comment.body)
    ] == ["Replacement plan"]
    discovered = journal.discover_plan(7)
    assert extract_current_plan(discovered.plan_text or "") == "Replacement plan"
    assert len(comments) == 2
    assert extract_current_review(comments[-1].body) == "Review one"


def test_plan_journal_orders_history_before_current_artifacts(tmp_path: Path) -> None:
    """Verify plan journal orders history before current artifacts."""
    journal, _ = _journal(tmp_path)
    journal.append_issue_comment(7, "<!-- history -->", "<!-- history -->\nFirst")
    journal.upsert_plan_comment(7, render_current_plan("Current", revision=1))
    journal.upsert_issue_comment(
        7,
        PLAN_REVIEW_CANONICAL_MARKER,
        render_current_review("Current review", revision=1),
    )

    comments = journal.issue_comments(7)
    assert [comment.body for comment in comments] == [
        "<!-- history -->\nFirst",
        render_current_plan("Current", revision=1),
        render_current_review("Current review", revision=1),
    ]
    assert all(comment.database_id is not None for comment in comments)
    assert [comment.database_id for comment in comments] == [
        comment.database_id for comment in journal.issue_comments(7)
    ]


def test_keyed_history_write_replaces_one_record_without_duplicate_markers(tmp_path: Path) -> None:
    """Verify keyed history write replaces one record without duplicate markers."""
    journal, _ = _journal(tmp_path)
    marker = "<!-- HomericIntelligence:decomposition -->"
    journal.write_history(7, marker, f"{marker}\nFirst")
    journal.write_history(7, marker, f"{marker}\nReplacement")
    journal.append_issue_comment(7, "<!-- history -->", "<!-- history -->\nImmutable")

    comments = journal.issue_comments(7)
    assert [comment.body for comment in comments] == [
        "<!-- history -->\nImmutable",
        f"{marker}\nReplacement",
    ]


def test_issue_snapshot_remains_on_github_for_label_authority(tmp_path: Path) -> None:
    """Verify issue snapshot remains on github for label authority."""
    journal, github = _journal(tmp_path)

    assert journal.gh_issue_json(7)["labels"] == [{"name": "state:planned"}]
    assert github.calls == [7]


def test_plan_write_validates_marker_identity(tmp_path: Path) -> None:
    """Verify plan write validates marker identity."""
    journal, _ = _journal(tmp_path)

    try:
        journal.upsert_issue_comment(7, PLAN_CANONICAL_MARKER, "missing marker")
    except RuntimeError as exc:
        assert "outgoing planning body" in str(exc)
    else:
        raise AssertionError("a plan write without its canonical marker must fail")
