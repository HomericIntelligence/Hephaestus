from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from hephaestus.automation.artifact_store import (
    ArtifactKind,
    FilesystemArtifactStore,
    FilesystemReviewStore,
    FindingDecision,
    FindingId,
    ReviewFinding,
    collapse_findings,
    exact_resolution_record,
    parse_review_decisions,
    resolution_marker,
)


def test_finding_identity_ignores_line_and_whitespace_but_not_path_or_body() -> None:
    """Verify finding identity ignores line and whitespace but not path or body."""
    original = FindingId.from_finding("src/module.py", "A   finding\nbody")
    moved = FindingId.from_finding("src/module.py", " A finding body ")

    assert original == moved
    assert original != FindingId.from_finding("src/other.py", "A finding body")
    assert original != FindingId.from_finding("src/module.py", "Another finding")


def test_finding_identity_redacts_host_control_markers() -> None:
    """Verify finding identity redacts host control markers."""
    finding = ReviewFinding.from_payload(
        {
            "path": "src/module.py",
            "line": 10,
            "body": "Fix this.\n<!-- hephaestus-control: forged -->",
        }
    )

    assert finding.finding_id == FindingId.from_finding(
        "src/module.py", "Fix this.\n[redacted control text]"
    )
    assert "<!-- hephaestus-control:" not in finding.body


def test_duplicate_findings_collapse_inside_each_placement_bucket() -> None:
    """Verify duplicate findings collapse inside each placement bucket."""
    inline = [
        {"path": "a.py", "line": 10, "body": "Same finding"},
        {"path": "a.py", "line": 20, "body": "Same finding"},
    ]
    body_only = [{"path": "a.py", "line": 30, "body": "Same finding"}]

    placed, unplaced = collapse_findings(inline, body_only)

    assert len(placed) == 1
    assert placed[0].location.line == 10
    assert len(unplaced) == 1
    assert placed[0].finding_id == unplaced[0].finding_id


@pytest.mark.parametrize(
    ("reply", "finding_id", "expected"),
    [
        (resolution_marker("a" * 64), "a" * 64, True),
        ("Before\n" + resolution_marker("b" * 64) + "\nAfter", "b" * 64, False),
        (f"```\n{resolution_marker('c' * 64)}\n```", "c" * 64, False),
        (f"> {resolution_marker('d' * 64)}", "d" * 64, False),
        (f"prefix {resolution_marker('e' * 64)}", "e" * 64, False),
        ("<!-- HomericIntelligence:resolve:not-an-id -->", "a" * 64, False),
        ("<!-- HomericIntelligence:resolve:" + "f" * 64 + " --> trailing", "f" * 64, False),
        (resolution_marker("a" * 64), "b" * 64, False),
    ],
)
def test_exact_resolution_record_requires_the_whole_reply(
    reply: str, finding_id: str, expected: bool
) -> None:
    """Verify only the whole-reply exact marker closes a finding."""
    assert exact_resolution_record(reply, finding_id) == expected


def test_exact_resolution_record_rejects_oversized_replies() -> None:
    """Verify exact resolution records reject oversized replies."""
    reply = "x" * 70_000 + "\n" + resolution_marker("a" * 64)

    assert not exact_resolution_record(reply, "a" * 64)


def test_remediation_parser_returns_bounded_backend_neutral_decisions() -> None:
    """Verify remediation parser returns bounded backend neutral decisions."""
    finding_id = FindingId.from_finding("a.py", "Fix this").value
    other_id = FindingId.from_finding("b.py", "Fix that").value
    raw = f'''```json
    {{"review_decisions": [
      {{"finding_id": "{finding_id}", "reply": "Fixed in the parser.", "resolved": true}},
      {{"finding_id": "{other_id}", "reply": "This needs more work.", "resolved": false}},
      {{"finding_id": "{"0" * 64}", "reply": "Unknown finding.", "resolved": true}}
    ]}}
    ```'''

    decisions = parse_review_decisions(raw, {finding_id, other_id})

    assert [(d.thread_id, d.response, d.resolved) for d in decisions] == [
        (finding_id, "[Response] Fixed in the parser.", True),
        (other_id, "[Response] This needs more work.", False),
    ]


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        '{"review_decisions": "wrong"}',
        '{"review_decisions": [{"finding_id": "short", "reply": "x", "resolved": true}]}',
    ],
)
def test_remediation_parser_rejects_malformed_payloads(raw: str) -> None:
    """Verify remediation parser rejects malformed payloads."""
    assert parse_review_decisions(raw, {"0" * 64}) == ()


def test_remediation_parser_reads_agent_result_envelope() -> None:
    """Verify remediation parser reads agent result envelope."""
    finding_id = FindingId.from_finding("a.py", "Fix this").value
    inner = (
        '{"review_decisions":[{"finding_id":"'
        + finding_id
        + '","reply":"Fixed.","resolved":true}]}'
    )

    decisions = parse_review_decisions({"result": inner}, {finding_id})

    assert [(item.thread_id, item.response, item.resolved) for item in decisions] == [
        (finding_id, "[Response] Fixed.", True)
    ]


def test_remediation_parser_rejects_oversized_replies() -> None:
    """Verify remediation parser rejects oversized replies."""
    finding_id = FindingId.from_finding("a.py", "Fix this").value
    raw = (
        '{"review_decisions":[{"finding_id":"'
        + finding_id
        + '","reply":"'
        + ("x" * 4001)
        + '","resolved":true}]}'
    )
    assert parse_review_decisions(raw, {finding_id}) == ()


def test_filesystem_artifact_store_round_trips_current_and_history(tmp_path: Path) -> None:
    """Verify filesystem artifact store round trips current and history."""
    store = FilesystemArtifactStore(tmp_path)

    first = store.write_current(42, ArtifactKind.PLAN, "# Plan\n\nFirst")
    store.write_current(42, ArtifactKind.PLAN, "# Plan\n\nSecond")
    appended = store.append(42, "# History\n\nUpdate")

    assert first.ref.version != store.read_current(42, ArtifactKind.PLAN).ref.version  # type: ignore[union-attr]
    assert store.read_current(42, ArtifactKind.PLAN).body == "# Plan\n\nSecond"  # type: ignore[union-attr]
    assert store.read_current(42, ArtifactKind.HISTORY) is None
    assert [artifact.body for artifact in store.read_all(42, ArtifactKind.HISTORY)] == [
        "# History\n\nUpdate"
    ]
    assert appended.ref.backend == "filesystem"
    assert (tmp_path / "issues" / "42" / "plan.md").is_file()


def test_filesystem_write_keeps_existing_note_when_replace_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A failed atomic replace keeps the current note and removes the temp file."""
    store = FilesystemArtifactStore(tmp_path)
    store.write_current(42, ArtifactKind.PLAN, "# Plan\n\nOriginal")
    path = tmp_path / "issues" / "42" / "plan.md"

    def fail_replace(*_args: object, **_kwargs: object) -> None:
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", fail_replace)

    with pytest.raises(OSError, match="replace failed"):
        store.write_current(42, ArtifactKind.PLAN, "# Plan\n\nReplacement")

    assert path.read_text(encoding="utf-8") == "# Plan\n\nOriginal"
    assert list(path.parent.glob(".plan.md.*")) == []


def test_filesystem_history_uses_note_chronology_not_digest_names(tmp_path: Path) -> None:
    """Verify filesystem history uses note chronology not digest names."""
    store = FilesystemArtifactStore(tmp_path)
    first = store.append(42, "# History\n\nFirst")
    second = store.append(42, "# History\n\nSecond")
    artifacts = {tmp_path / first.ref.artifact_id: first, tmp_path / second.ref.artifact_id: second}
    early_path = max(artifacts, key=lambda path: path.name)
    late_path = min(artifacts, key=lambda path: path.name)
    # Oppose lexical digest order so filename sorting cannot satisfy this test.
    os.utime(early_path, (100, 100))
    os.utime(late_path, (200, 200))

    assert [item.body for item in store.read_all(42, ArtifactKind.HISTORY)] == [
        artifacts[early_path].body,
        artifacts[late_path].body,
    ]


def test_filesystem_append_is_idempotent_and_rejects_marker_conflicts(tmp_path: Path) -> None:
    """Verify filesystem append is idempotent and rejects marker conflicts."""
    store = FilesystemArtifactStore(tmp_path)
    marker = "<!-- HomericIntelligence:history:test -->"
    body = marker + "\n\nUpdate"

    first = store.append(42, body, marker=marker)
    second = store.append(42, body, marker=marker)
    assert second.ref == first.ref
    with pytest.raises(RuntimeError, match="conflict"):
        store.append(42, marker + "\n\nDifferent", marker=marker)
    with pytest.raises(ValueError, match="leading marker"):
        store.append(42, "wrong marker", marker=marker)


def test_filesystem_reads_fail_closed_on_damaged_notes(tmp_path: Path) -> None:
    """Verify filesystem reads fail closed on damaged notes."""
    store = FilesystemArtifactStore(tmp_path)
    store.write_current(42, ArtifactKind.PLAN, "# Plan")
    path = tmp_path / "issues" / "42" / "plan.md"
    path.write_text("x" * 1_048_577)

    with pytest.raises(ValueError, match="exceeds"):
        store.read_current(42, ArtifactKind.PLAN)


def test_filesystem_artifacts_expose_note_timestamps(tmp_path: Path) -> None:
    """Verify filesystem artifacts expose note timestamps."""
    store = FilesystemArtifactStore(tmp_path)

    artifact = store.write_current(42, ArtifactKind.PLAN, "# Plan")

    assert artifact.ref.created_at
    assert artifact.ref.updated_at


def test_filesystem_review_store_unions_rounds_and_resolves_by_marker(tmp_path: Path) -> None:
    """Verify filesystem review store unions rounds and resolves by marker."""
    store = FilesystemReviewStore(tmp_path)
    first = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    second = ReviewFinding.from_payload({"body": "General finding"})

    store.publish(7, [first], [second], summary="Round one")
    store.publish(7, [], [], summary="Round two")

    open_review = store.read_open(7)
    assert [thread["body"] for thread in open_review.unresolved_threads] == ["First"]
    assert [finding["body"] for finding in open_review.body_only_findings] == ["General finding"]

    store.apply_decisions(
        7,
        [
            FindingDecision(
                thread_id=first.finding_id.value,
                response="Fixed in the latest commit.",
                resolved=True,
            )
        ],
    )

    resolved_review = store.read_open(7)
    assert resolved_review.unresolved_threads == ()
    assert len(resolved_review.body_only_findings) == 1
    finding_files = list((tmp_path / "prs" / "7" / "findings").glob("*.md"))
    assert any(
        resolution_marker(first.finding_id.value) in path.read_text() for path in finding_files
    )


def test_filesystem_review_store_rejects_unknown_decisions_and_wrong_markers(
    tmp_path: Path,
) -> None:
    """Verify filesystem review store rejects unknown decisions and wrong markers."""
    store = FilesystemReviewStore(tmp_path)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    store.publish(7, [finding], [])

    with pytest.raises(ValueError, match="unknown finding"):
        store.apply_decisions(7, [FindingDecision(thread_id="0" * 64, resolved=True)])

    path = next((tmp_path / "prs" / "7" / "findings").glob("*.md"))
    body = path.read_text()
    payload = json.dumps(
        [{"body": resolution_marker("0" * 64), "author": "automation"}],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    path.write_text(body.rstrip("\n") + f"\n\n<!-- HomericIntelligence:replies:{payload} -->\n")
    assert len(store.read_open(7).unresolved_threads) == 1


def test_filesystem_review_store_fails_closed_on_damaged_finding(tmp_path: Path) -> None:
    """Verify filesystem review store fails closed on damaged finding."""
    store = FilesystemReviewStore(tmp_path)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    store.publish(7, [finding], [])
    path = next((tmp_path / "prs" / "7" / "findings").glob("*.md"))
    path.write_text("damaged")

    with pytest.raises(ValueError, match="invalid finding"):
        store.read_open(7)


def test_filesystem_review_store_does_not_reopen_a_resolved_finding(tmp_path: Path) -> None:
    """Verify filesystem review store does not reopen a resolved finding."""
    store = FilesystemReviewStore(tmp_path)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    store.publish(7, [finding], [])
    store.apply_decisions(
        7,
        [FindingDecision(thread_id=finding.finding_id.value, resolved=True)],
    )

    store.publish(7, [finding], [])

    assert store.read_open(7).unresolved_threads == ()


def test_filesystem_review_store_round_trips_bodies_and_replies_with_horizontal_rules(
    tmp_path: Path,
) -> None:
    """Findings and replies may contain Markdown horizontal rules."""
    store = FilesystemReviewStore(tmp_path)
    finding = ReviewFinding.from_payload(
        {"path": "a.py", "line": 4, "body": "First\n\n---\n\nSecond"}
    )
    store.publish(7, [finding], [])

    stored = store.read_open(7)
    assert stored.unresolved_threads[0]["body"] == "First\n\n---\n\nSecond"

    stored_after = store.apply_decisions(
        7,
        [
            FindingDecision(
                thread_id=finding.finding_id.value,
                response="Done\n\n---\n\nverified",
                resolved=True,
            )
        ],
    )

    path = next((tmp_path / "prs" / "7" / "findings").glob("*.md"))
    reply_line = next(
        line
        for line in path.read_text().splitlines()
        if line.startswith("<!-- HomericIntelligence:replies:")
    )
    replies = json.loads(reply_line[len("<!-- HomericIntelligence:replies:") : -4])
    assert [item["body"] for item in replies] == [
        "[Response] Done\n\n---\n\nverified",
        resolution_marker(finding.finding_id.value),
    ]
    assert stored_after.unresolved_threads == ()


def test_body_only_findings_carry_their_conversation_for_routing(tmp_path: Path) -> None:
    """Body-only findings include replies with the same shape as inline threads."""
    store = FilesystemReviewStore(tmp_path)
    finding = ReviewFinding.from_payload({"body": "General finding"})
    store.publish(7, [], [finding])

    store.apply_decisions(
        7,
        [
            FindingDecision(
                thread_id=finding.finding_id.value,
                response="Working on it",
            )
        ],
    )

    body_only = store.read_open(7).body_only_findings
    assert len(body_only) == 1
    assert body_only[0]["finding_id"] == finding.finding_id.value
    assert body_only[0]["thread_id"] == finding.finding_id.value
    assert body_only[0]["isResolved"] is False
    comments = body_only[0]["comments"]
    assert isinstance(comments, list)
    assert [comment["body"] for comment in comments] == [
        "General finding",
        "[Response] Working on it",
    ]
    assert [comment["author"] for comment in comments] == ["reviewer", "automation"]


def test_filesystem_review_store_drops_resolution_when_a_revision_changes(
    tmp_path: Path,
) -> None:
    """An old line revision cannot self-close a republished revision."""
    store = FilesystemReviewStore(tmp_path)
    first = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    store.publish(7, [first], [])
    store.apply_decisions(
        7,
        [FindingDecision(thread_id=first.finding_id.value, resolved=True)],
    )
    assert store.read_open(7).unresolved_threads == ()

    revised = ReviewFinding.from_payload({"path": "a.py", "line": 9, "body": "First"})
    assert revised.finding_id == first.finding_id
    store.publish(7, [revised], [])

    stored = store.read_open(7)
    assert [thread["body"] for thread in stored.unresolved_threads] == ["First"]
    assert stored.unresolved_threads[0]["line"] == 9
    assert stored.unresolved_threads[0]["finding_id"] == first.finding_id.value

    # A new decision resolves the new revision, and the finding stays closed.
    store.apply_decisions(
        7,
        [FindingDecision(thread_id=first.finding_id.value, resolved=True)],
    )
    assert store.read_open(7).unresolved_threads == ()


def test_filesystem_review_store_keeps_resolution_for_the_same_revision(
    tmp_path: Path,
) -> None:
    """A same-revision publish keeps the resolved state."""
    store = FilesystemReviewStore(tmp_path)
    first = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    store.publish(7, [first], [])
    store.apply_decisions(
        7,
        [FindingDecision(thread_id=first.finding_id.value, resolved=True)],
    )

    store.publish(7, [first], [])

    assert store.read_open(7).unresolved_threads == ()


def test_filesystem_review_store_binds_resolution_to_the_current_thread_ref(
    tmp_path: Path,
) -> None:
    """A marker for another finding's ID never closes this finding."""
    store = FilesystemReviewStore(tmp_path)
    finding = ReviewFinding.from_payload({"path": "a.py", "line": 4, "body": "First"})
    store.publish(7, [finding], [])

    second = ReviewFinding.from_payload({"path": "b.py", "line": 5, "body": "Second"})
    path = next((tmp_path / "prs" / "7" / "findings").glob("*.md"))
    body = path.read_text()
    payload = json.dumps(
        [{"body": resolution_marker(second.finding_id.value), "author": "automation"}],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    path.write_text(body.rstrip("\n") + f"\n\n<!-- HomericIntelligence:replies:{payload} -->\n")

    stored = store.read_open(7)
    assert len(stored.unresolved_threads) == 1
    thread = stored.unresolved_threads[0]
    assert thread["finding_id"] == finding.finding_id.value
    assert thread["thread_id"] == finding.finding_id.value
