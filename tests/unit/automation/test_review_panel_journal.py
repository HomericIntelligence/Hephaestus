"""Durable PR-review panel journal and pending-publication codec."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.pipeline.github_jobs import FrozenJson, ReconcilePrReviewRequest
from hephaestus.automation.review_audit import ReviewAudit
from hephaestus.automation.review_contracts import (
    ReviewerSlot,
    ReviewPanelPolicy,
    ReviewSourceSnapshot,
)
from hephaestus.automation.review_panel import ReviewPanel
from hephaestus.automation.review_panel_journal import (
    ReviewPanelJournalError,
    ReviewPanelJournalRecord,
    decode_pending_publication,
    encode_pending_publication,
    is_expired,
    load_journal,
    restore_panel,
    save_journal,
)


def _policy() -> ReviewPanelPolicy:
    spec = AgentSpec(agent="claude")
    return ReviewPanelPolicy(
        reviewers=(
            ReviewerSlot(slot_key="slot-0", selection=spec),
            ReviewerSlot(slot_key="slot-1", selection=spec),
        ),
        aggregator=spec,
    )


def _snapshot() -> ReviewSourceSnapshot:
    return ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id="pr-7-aaaaaaaaaaaa-review",
        content_digest="a" * 64,
        base_object_id="b" * 40,
        head_object_id="a" * 40,
    )


def _record(tmp_path: Path) -> ReviewPanelJournalRecord:
    panel = ReviewPanel.start(
        round_id="pr-7-aaaaaaaaaaaa-review",
        policy=_policy(),
        source=_snapshot(),
        context="the source snapshot",
        now_epoch_seconds=1_000,
    )
    return ReviewPanelJournalRecord(
        round_id=panel.round_id,
        pr_number=7,
        scope="review",
        head_object_id="a" * 40,
        source_digest=panel.source.content_digest,
        panel=panel.to_dict(),
        deadline_epoch_seconds=panel.progress.deadline_epoch_seconds,
    )


def test_panel_state_round_trip(tmp_path: Path) -> None:
    """A saved controller state restores to the same panel."""
    record = _record(tmp_path)

    save_journal(record, tmp_path)
    loaded = load_journal(tmp_path, record.round_id)

    assert loaded == record
    assert restore_panel(loaded) is not None  # type: ignore[arg-type]


def test_unknown_schema_version_is_rejected(tmp_path: Path) -> None:
    """An unknown journal schema is not used."""
    record = _record(tmp_path)
    data = record.to_dict()
    data["schema_version"] = 99
    path = tmp_path / "review-panels" / f"{record.round_id}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(data), encoding="utf-8")

    assert load_journal(tmp_path, record.round_id) is None


def test_atomic_replace_leaves_no_partial_file(tmp_path: Path) -> None:
    """Repeated saves leave one complete file and no temp file."""
    record = _record(tmp_path)

    save_journal(record, tmp_path)
    save_journal(record, tmp_path)

    files = sorted(path.name for path in (tmp_path / "review-panels").iterdir())

    assert files == [f"{record.round_id}.json"]


def test_oversized_journal_is_rejected(tmp_path: Path) -> None:
    """A journal above the size bound is not written."""
    record = _record(tmp_path)
    oversized = ReviewPanelJournalRecord(
        round_id=record.round_id,
        pr_number=record.pr_number,
        scope=record.scope,
        head_object_id=record.head_object_id,
        source_digest=record.source_digest,
        panel={"context": "x" * 2_000_001},
        deadline_epoch_seconds=record.deadline_epoch_seconds,
    )

    with pytest.raises(ReviewPanelJournalError):
        save_journal(oversized, tmp_path)


def test_expired_wall_clock_deadline_is_not_resumed(tmp_path: Path) -> None:
    """An expired record is recognisable as expired."""
    record = _record(tmp_path)

    assert is_expired(record, record.deadline_epoch_seconds)
    assert not is_expired(record, record.deadline_epoch_seconds - 1)


def _request() -> ReconcilePrReviewRequest:
    return ReconcilePrReviewRequest(
        pr_number=7,
        issue_number=3,
        findings=FrozenJson.snapshot([{"path": "a.py", "line": 2, "body": "x"}]),
        review_diff="diff",
        deadline_s=10_000.0,
        resolved_thread_ids=("t1",),
        feedback=FrozenJson.snapshot({"t2": "still wrong"}),
        summary="summary",
    )


def _audit() -> ReviewAudit:
    return ReviewAudit(
        grade="B",
        summary="short",
        findings=({"body": "x", "path": "a.py", "line": 2},),
        raw_feedback="raw",
        valid=True,
        verdict="GO",
        body="the canonical aggregate body",
    )


def test_pending_publication_codec_round_trip() -> None:
    """The pending publication round-trips through the exact fields."""
    encoded = encode_pending_publication(_request(), _audit())

    request, audit = decode_pending_publication(
        encoded, base_deadline_s=20_000.0, now_monotonic=0.0
    )

    assert request.pr_number == 7
    assert request.issue_number == 3
    assert request.resolved_thread_ids == ("t1",)
    assert request.summary == "summary"
    assert audit.body == "the canonical aggregate body"
    assert audit.verdict == "GO"
    assert audit.grade == "B"


def test_pending_publication_preserves_frozen_json_fields() -> None:
    """Findings and feedback stay JSON-rooted after the round trip."""
    encoded = encode_pending_publication(_request(), _audit())

    request, _ = decode_pending_publication(encoded, base_deadline_s=20_000.0, now_monotonic=0.0)

    assert request.findings.thaw() == [{"path": "a.py", "line": 2, "body": "x"}]
    assert request.feedback.thaw() == {"t2": "still wrong"}


def test_pending_publication_rejects_a_bad_deadline() -> None:
    """A non-finite stored duration is rejected."""
    encoded = encode_pending_publication(_request(), _audit())
    encoded["deadline_s"] = float("inf")

    with pytest.raises(ReviewPanelJournalError):
        decode_pending_publication(encoded, base_deadline_s=20_000.0)
