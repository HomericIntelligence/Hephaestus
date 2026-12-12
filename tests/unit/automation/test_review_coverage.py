"""Behavior tests for content-based review coverage.

The coverage classifier is pure. It compares one complete current snapshot
with the content an earlier canonical review covered. Every uncertain result
must be ``full`` because uncertain coverage must cause more review, never
approval.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from hephaestus.automation.pipeline.github_jobs import (
    MergeWaitCycleCompleted,
    RunMergeWaitCycleRequest,
)
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from hephaestus.automation.review_contracts import (
    ReviewChangeSet,
    ReviewContractError,
    ReviewCoverageDecision,
    ReviewCoverageRecord,
    ReviewCoverageSnapshot,
    ReviewFileChange,
)
from hephaestus.automation.review_coverage import (
    BASE_INTERACTION,
    DELTA,
    FULL,
    UNCHANGED,
    base_interaction_digest,
    classify_coverage,
    content_digest,
    record_from_snapshot,
    relevant_base_interaction,
    thread_snapshot_digest,
)
from hephaestus.automation.review_coverage_journal import ReviewCoverageJournal
from hephaestus.automation.review_source_capture import (
    RawDiffEntry,
    build_snapshot,
    capture_git_snapshot,
    parse_numstat,
    parse_raw_diff,
)
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

_BASE = "a" * 40
_HEAD = "b" * 40
_MERGE = "c" * 40
_TREE = "d" * 40


def _change(
    path: str,
    status: str = "modified",
    *,
    old_oid: str = "1" * 40,
    new_oid: str = "2" * 40,
    previous_path: str | None = None,
    binary: bool = False,
    submodule: bool = False,
    old_mode: str = "100644",
    new_mode: str = "100644",
) -> ReviewFileChange:
    """Build one contract file change."""
    return ReviewFileChange(
        path=path,
        status=status,
        old_mode=old_mode,
        new_mode=new_mode,
        old_object_id=None if status == "added" else old_oid,
        new_object_id=None if status == "deleted" else new_oid,
        previous_path=previous_path,
        binary=binary,
        submodule=submodule,
    )


def _snapshot(
    entries: list[ReviewFileChange],
    *,
    base: str = _BASE,
    head: str = _HEAD,
    tree: str = _TREE,
    base_changed: tuple[str, ...] = (),
    patch: str = "0" * 64,
    complete: bool = True,
    pr_number: int = 7,
) -> ReviewCoverageSnapshot:
    """Build one coverage snapshot from contract changes."""
    changes = ReviewChangeSet(changes=tuple(entries), patch_digest=patch)
    return ReviewCoverageSnapshot(
        repository="org/repo",
        pr_number=pr_number,
        source=_source(base, head, changes),
        merge_base_object_id=_MERGE,
        head_tree_object_id=tree,
        changes=changes,
        base_object_id=base,
        base_changed_paths=base_changed,
        base_interaction_digest=base_interaction_digest(
            base_object_id=base, base_changed_paths=base_changed
        ),
        open_threads_digest="e" * 64,
        complete=complete,
    )


def _source(base: str, head: str, changes: ReviewChangeSet) -> Any:
    from hephaestus.automation.review_contracts import ReviewSourceSnapshot
    from hephaestus.automation.review_coverage import content_digest_for

    return ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id=f"{base[:12]}-{head[:12]}",
        content_digest=content_digest_for(_TREE, changes),
        base_object_id=base,
        head_object_id=head,
    )


def _record(snapshot: ReviewCoverageSnapshot, **overrides: Any) -> ReviewCoverageRecord:
    """Build one coverage record that covers ``snapshot``."""
    return record_from_snapshot(
        snapshot,
        decision=str(overrides.pop("decision", "full")),
        reason=str(overrides.pop("reason", "the canonical review covers the content")),
        backend=str(overrides.pop("backend", "native")),
        canonical_publication_id=str(overrides.pop("publication", "review-1")),
        canonical_round_id=str(overrides.pop("round", "round-1")),
        canonical_source_digest=str(overrides.pop("source_digest", snapshot.source.content_digest)),
        open_finding_ids=overrides.pop("open_finding_ids", ()),
        created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00",
    )


def _classify(
    current: ReviewCoverageSnapshot,
    record: ReviewCoverageRecord | None,
    *,
    readable: bool = True,
    backend: str = "native",
) -> ReviewCoverageDecision:
    return classify_coverage(current, record, canonical_readable=readable, backend=backend)


# -- classification rules --------------------------------------------------


def test_metadata_only_commit_is_unchanged() -> None:
    """Equal content and an equal base interaction reuse the earlier review."""
    snapshot = _snapshot([_change("a.py")])
    decision = _classify(snapshot, _record(snapshot))

    assert decision.decision == UNCHANGED


def test_rebase_with_equal_content_is_unchanged_without_ancestry() -> None:
    """A new head commit with equal content is not a full review."""
    covered = _snapshot([_change("a.py")], head="1" * 40)
    current = _snapshot([_change("a.py")], head="2" * 40)

    assert _classify(current, _record(covered)).decision == UNCHANGED


def test_a_base_update_that_touches_a_pr_path_is_base_interaction() -> None:
    """A base change to a path the PR changes needs a base-interaction review."""
    snapshot = _snapshot([_change("src/app.py")], base="9" * 40, base_changed=("src/app.py",))
    covered = _snapshot([_change("src/app.py")])

    assert _classify(snapshot, _record(covered)).decision == BASE_INTERACTION


def test_a_base_update_to_used_metadata_is_base_interaction() -> None:
    """Root dependency metadata applies repository-wide."""
    snapshot = _snapshot([_change("src/app.py")], base="9" * 40, base_changed=("pyproject.toml",))
    covered = _snapshot([_change("src/app.py")])

    assert _classify(snapshot, _record(covered)).decision == BASE_INTERACTION


def test_an_unrelated_base_update_is_unchanged() -> None:
    """A base change to an unrelated document does not invalidate coverage."""
    snapshot = _snapshot([_change("src/app.py")], base="9" * 40, base_changed=("README.md",))
    covered = _snapshot([_change("src/app.py")])

    assert _classify(snapshot, _record(covered)).decision == UNCHANGED


def test_an_added_text_commit_selects_delta() -> None:
    """A further classifiable text change is a delta."""
    covered = _snapshot([_change("a.py")])
    current = _snapshot([_change("a.py"), _change("b.py", "added", new_oid="3" * 40)])

    assert _classify(current, _record(covered)).decision == DELTA


def test_a_force_push_with_equal_content_is_unchanged() -> None:
    """Content decides, not ancestry."""
    covered = _snapshot([_change("a.py")], head="1" * 40)
    current = _snapshot([_change("a.py")], head="2" * 40)

    assert _classify(current, _record(covered)).decision == UNCHANGED


def test_a_mapped_force_push_rewrite_selects_delta() -> None:
    """A text rewrite at a new head is a classifiable delta."""
    covered = _snapshot([_change("a.py", new_oid="2" * 40)])
    current = _snapshot([_change("a.py", new_oid="4" * 40)])

    assert _classify(current, _record(covered)).decision == DELTA


def test_a_copied_file_is_an_ambiguous_rewrite_and_selects_full() -> None:
    """A copy has no reliable one-to-one mapping."""
    covered = _snapshot([_change("a.py")])
    current = _snapshot([_change("b.py", "copied", previous_path="a.py", new_oid="4" * 40)])

    assert _classify(current, _record(covered)).decision == FULL


def test_a_reliable_rename_selects_delta() -> None:
    """A unique rename with paired object IDs classifies its content change."""
    covered = _snapshot([_change("old.py")])
    current = _snapshot(
        [
            _change(
                "new.py",
                "renamed",
                previous_path="old.py",
                old_oid="1" * 40,
                new_oid="4" * 40,
            )
        ]
    )

    assert _classify(current, _record(covered)).decision == DELTA


def test_a_rename_with_no_covered_previous_path_selects_full() -> None:
    """A rename whose old path the review did not cover is ambiguous."""
    covered = _snapshot([_change("other.py")])
    current = _snapshot([_change("new.py", "renamed", previous_path="old.py", new_oid="4" * 40)])

    assert _classify(current, _record(covered)).decision == FULL


def test_a_duplicate_rename_mapping_selects_full() -> None:
    """Two renames from the same previous path are ambiguous."""
    covered = _snapshot([_change("old.py")])
    current = _snapshot(
        [
            _change("one.py", "renamed", previous_path="old.py", new_oid="4" * 40),
            _change("two.py", "renamed", previous_path="old.py", new_oid="5" * 40),
        ]
    )

    assert _classify(current, _record(covered)).decision == FULL


def test_a_changed_binary_selects_full() -> None:
    """A changed binary cannot be reviewed as text."""
    covered = _snapshot([_change("a.py")])
    current = _snapshot([_change("image.png", "added", new_oid="4" * 40, binary=True)])

    assert _classify(current, _record(covered)).decision == FULL


def test_a_changed_submodule_selects_full() -> None:
    """A changed gitlink cannot be reviewed as text."""
    covered = _snapshot([_change("a.py")])
    current = _snapshot(
        [_change("vendor/lib", "modified", new_oid="4" * 40, submodule=True, new_mode="160000")]
    )

    assert _classify(current, _record(covered)).decision == FULL


def test_an_unchanged_binary_entry_is_reused_with_a_text_delta() -> None:
    """An unchanged binary entry does not block a classifiable text delta."""
    binary = _change("logo.png", "modified", new_oid="2" * 40, binary=True)
    covered = _snapshot([binary, _change("a.py", new_oid="2" * 40)])
    current = _snapshot([binary, _change("a.py", new_oid="4" * 40)])

    assert _classify(current, _record(covered)).decision == DELTA


def test_a_missing_record_selects_full() -> None:
    """No coverage record is a conservative full review."""
    assert _classify(_snapshot([_change("a.py")]), None).decision == FULL


def test_a_record_for_a_different_pr_selects_full() -> None:
    """Coverage follows one pull request."""
    snapshot = _snapshot([_change("a.py")])
    record = _record(_snapshot([_change("a.py")], pr_number=8))

    assert _classify(snapshot, record).decision == FULL


def test_a_record_for_a_different_backend_selects_full() -> None:
    """A backend switch invalidates the selected canonical review."""
    snapshot = _snapshot([_change("a.py")])

    assert _classify(snapshot, _record(snapshot), backend="github-issue-comment").decision == FULL


def test_an_unreadable_canonical_review_selects_full() -> None:
    """A record whose review is not readable cannot approve content."""
    snapshot = _snapshot([_change("a.py")])

    assert _classify(snapshot, _record(snapshot), readable=False).decision == FULL


def test_an_incomplete_snapshot_selects_full() -> None:
    """Incomplete capture evidence causes more review, never approval."""
    snapshot = _snapshot([_change("a.py")], complete=False)

    assert _classify(snapshot, _record(snapshot)).decision == FULL


def test_an_unchanged_unsupported_file_type_is_reused() -> None:
    """Exactly unchanged content can reuse coverage even for a symlink entry."""
    link = _change("link", "type_changed", new_oid="2" * 40)
    covered = _snapshot([link, _change("a.py", new_oid="2" * 40)])
    current = _snapshot([link, _change("a.py", new_oid="4" * 40)])

    assert _classify(current, _record(covered)).decision == DELTA


def test_relevant_base_interaction_requires_a_shared_path_or_metadata() -> None:
    """The relevance helper names the exact base-interaction condition."""
    shared = _snapshot([_change("src/app.py")], base_changed=("src/app.py",))
    metadata = _snapshot([_change("src/app.py")], base_changed=("uv.lock",))
    unrelated = _snapshot([_change("src/app.py")], base_changed=("docs/guide.md",))

    assert relevant_base_interaction(shared)
    assert relevant_base_interaction(metadata)
    assert not relevant_base_interaction(unrelated)


def test_thread_identity_is_stable_and_ignores_order() -> None:
    """Thread identity is a stable digest of the stable thread fields."""
    one = {"finding_id": "f1", "path": "a.py", "line": 2}
    two = {"finding_id": "f2", "path": "b.py", "line": 3}

    assert thread_snapshot_digest([one, two]) == thread_snapshot_digest([two, one])


def test_content_digest_ignores_commit_ancestry() -> None:
    """Equal content at different object IDs has an equal content digest."""
    first = _snapshot([_change("a.py")], head="1" * 40)
    second = _snapshot([_change("a.py")], head="2" * 40)

    assert content_digest(first) == content_digest(second)


# -- contracts -------------------------------------------------------------


def test_coverage_record_round_trips_through_json() -> None:
    """The record has an exact versioned decoder."""
    snapshot = _snapshot([_change("a.py")])
    record = _record(snapshot)

    decoded = ReviewCoverageRecord.from_dict(json.loads(json.dumps(record.to_dict())))

    assert decoded == record


def test_a_contract_rejects_an_unknown_field() -> None:
    """Exact decoders reject silent field additions."""
    snapshot = _snapshot([_change("a.py")])
    raw = json.loads(json.dumps(_record(snapshot).to_dict()))
    raw["unexpected"] = True

    with pytest.raises(ReviewContractError):
        ReviewCoverageRecord.from_dict(raw)


# -- journal ---------------------------------------------------------------


def test_journal_write_and_read_round_trip(tmp_path: Path) -> None:
    """One atomic record per repository and pull request."""
    snapshot = _snapshot([_change("a.py")])
    record = _record(snapshot)
    journal = ReviewCoverageJournal(tmp_path)

    journal.write(record)

    assert journal.read(org="org", repo="repo", pr_number=7) == record


def test_journal_missing_record_returns_none(tmp_path: Path) -> None:
    """A missing journal is no coverage, never approval."""
    journal = ReviewCoverageJournal(tmp_path)

    assert journal.read(org="org", repo="repo", pr_number=7) is None


def test_journal_corrupt_record_returns_none(tmp_path: Path) -> None:
    """A corrupt journal fails closed."""
    journal = ReviewCoverageJournal(tmp_path)
    path = journal.path_for(org="org", repo="repo", pr_number=7)
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")

    assert journal.read(org="org", repo="repo", pr_number=7) is None


def test_journal_incompatible_schema_returns_none(tmp_path: Path) -> None:
    """An unsupported schema fails closed."""
    journal = ReviewCoverageJournal(tmp_path)
    snapshot = _snapshot([_change("a.py")])
    raw = json.loads(json.dumps(_record(snapshot).to_dict()))
    raw["schema_version"] = 99
    path = journal.path_for(org="org", repo="repo", pr_number=7)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(raw), encoding="utf-8")

    assert journal.read(org="org", repo="repo", pr_number=7) is None


def test_journal_wrong_repository_returns_none(tmp_path: Path) -> None:
    """A record for another repository cannot cover this pull request."""
    journal = ReviewCoverageJournal(tmp_path)
    snapshot = _snapshot([_change("a.py")])
    path = journal.path_for(org="org", repo="repo", pr_number=7)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_record(snapshot).to_dict()), encoding="utf-8")

    assert journal.read(org="other", repo="repo", pr_number=7) is None


def test_journal_write_replaces_the_previous_record(tmp_path: Path) -> None:
    """Coverage advances to the newest covered content."""
    journal = ReviewCoverageJournal(tmp_path)
    first = _snapshot([_change("a.py")])
    second = _snapshot([_change("a.py"), _change("b.py", "added", new_oid="3" * 40)])
    journal.write(_record(first))

    journal.write(_record(second))

    stored = journal.read(org="org", repo="repo", pr_number=7)
    assert stored is not None
    assert stored.content_digest == content_digest(second)


# -- capture ---------------------------------------------------------------


def _raw_entry(
    status: str,
    *,
    old_mode: str = "100644",
    new_mode: str = "100644",
    old_oid: str = "1" * 40,
    new_oid: str = "2" * 40,
) -> bytes:
    return f":{old_mode} {new_mode} {old_oid} {new_oid} {status}".encode()


def test_parse_raw_diff_reads_modes_and_object_ids() -> None:
    """The raw manifest carries modes, blob IDs, and status."""
    payload = _raw_entry("M") + b"\x00a.py\x00"

    entries = parse_raw_diff(payload)

    assert len(entries) == 1
    assert entries[0].path == "a.py"
    assert entries[0].old_mode == "100644"
    assert entries[0].new_object_id == "2" * 40


def test_parse_raw_diff_reads_a_rename() -> None:
    """A rename carries its previous path."""
    payload = _raw_entry("R100") + b"\x00old.py\x00new.py\x00"

    entries = parse_raw_diff(payload)

    assert entries[0].previous_path == "old.py"
    assert entries[0].path == "new.py"


def test_parse_raw_diff_rejects_a_truncated_manifest() -> None:
    """An incomplete manifest cannot become a snapshot."""
    with pytest.raises(ValueError):
        parse_raw_diff(_raw_entry("R100") + b"\x00old.py\x00")


def test_parse_numstat_marks_binary_paths() -> None:
    """The numstat reader names binary changes."""
    payload = b"-\t-\tlogo.png\x00-\t-\t\x00old.png\x00new.png\x00"

    assert parse_numstat(payload) == {"logo.png", "new.png"}


def test_build_snapshot_marks_binary_and_submodule_entries() -> None:
    """The builder preserves the capture markers."""
    snapshot = build_snapshot(
        repository="org/repo",
        pr_number=7,
        base_object_id=_BASE,
        head_object_id=_HEAD,
        merge_base_object_id=_MERGE,
        head_tree_object_id=_TREE,
        entries=[
            RawDiffEntry(status="M", path="logo.png", binary=True),
            RawDiffEntry(
                status="M",
                path="vendor/lib",
                old_mode="160000",
                new_mode="160000",
                old_object_id="1" * 40,
                new_object_id="2" * 40,
            ),
        ],
        patch_digest="0" * 64,
        base_changed_paths=[],
        open_threads_digest="e" * 64,
    )

    changes = {change.path: change for change in snapshot.changes.changes}
    assert changes["logo.png"].binary is True
    assert changes["vendor/lib"].submodule is True


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    return repo


def test_capture_git_snapshot_reads_a_real_change(tmp_path: Path) -> None:
    """One real Git change produces a complete snapshot with a text delta."""
    repo = _init_repo(tmp_path)
    (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "a.py")
    _git(repo, "commit", "-qm", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "b.py").write_text("y = 1\n", encoding="utf-8")
    _git(repo, "add", "a.py", "b.py")
    _git(repo, "commit", "-qm", "change")
    head = _git(repo, "rev-parse", "HEAD")

    snapshot = capture_git_snapshot(
        repository="org/repo",
        pr_number=7,
        worktree=repo,
        base_object_id=base,
        head_object_id=head,
        open_threads_digest="e" * 64,
    )

    assert snapshot.complete is True
    assert snapshot.head_tree_object_id == _git(repo, "rev-parse", "HEAD^{tree}")
    assert {change.path for change in snapshot.changes.changes} == {"a.py", "b.py"}


# -- merge admission -------------------------------------------------------


class _MergeGitHub(FakeStageGitHub):
    """Record auto-merge enablement and disarm requests."""

    def __init__(self, *, armed: bool = False) -> None:
        super().__init__(pr_impl_state=(True, False), pr_state=None)
        self.enable_calls: list[int] = []
        self.disarm_calls: list[int] = []
        self.disarm_result = True
        self._state = {
            "id": "PR_node",
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "baseRefOid": "b" * 40,
            "baseRefName": "main",
            "autoMergeRequest": {"enabled": True} if armed else None,
        }

    def gh_pr_state(self, pr_number: int) -> dict[str, Any] | None:
        return self._state

    def disable_auto_merge(self, pr_number: int) -> bool:
        self.disarm_calls.append(pr_number)
        return self.disarm_result

    def enable_auto_merge(self, pr_number: int, **kwargs: Any) -> Any:
        from hephaestus.automation.pipeline.stages import AutoMergeEnableResult

        self.enable_calls.append(pr_number)
        return AutoMergeEnableResult(enabled=True)


def _merge_request() -> RunMergeWaitCycleRequest:
    import threading

    return RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
    )


def test_uncovered_content_does_not_enable_auto_merge() -> None:
    """Uncovered content returns to review and arms nothing."""
    github = _MergeGitHub()

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(
        _merge_request(), github, coverage=False
    )

    assert isinstance(receipt, MergeWaitCycleCompleted)
    assert receipt.outcome == "review_coverage_uncovered"
    assert github.enable_calls == []


def test_uncovered_content_disarms_a_host_armed_request() -> None:
    """A host-armed request is disarmed before the routing receipt."""
    github = _MergeGitHub(armed=True)

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(
        _merge_request(), github, coverage=False
    )

    assert receipt.outcome == "review_coverage_uncovered"
    assert github.disarm_calls == [7]
    assert github.enable_calls == []


def test_a_failed_uncovered_disarm_stays_retryable() -> None:
    """A failed disarm stays fail-closed and retryable."""
    github = _MergeGitHub(armed=True)
    github.disarm_result = False

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(
        _merge_request(), github, coverage=False
    )

    assert receipt.outcome == "auto_merge_transport_error"
    assert receipt.retryable is True
    assert github.enable_calls == []


def test_covered_content_keeps_normal_merge_admission() -> None:
    """Covered content keeps the existing arm behavior."""
    github = _MergeGitHub()

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_merge_request(), github, coverage=True)

    assert receipt.outcome == "auto_merge_enabled"
    assert github.enable_calls == [7]


def _commit_file(repo: Path, path: str, text: str, message: str) -> str:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(repo, "add", path)
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


def test_a_moved_base_keeps_the_effective_diff_and_selects_base_interaction(
    tmp_path: Path,
) -> None:
    """A base advance touching a PR path is base_interaction, not delta.

    The capture must use the merge base for the change set. A two-dot diff
    would add reverse base changes and make the content digest drift.
    """
    repo = _init_repo(tmp_path)
    base = _commit_file(repo, "src/app.py", "v0\n", "base")
    _commit_file(repo, "docs.md", "docs\n", "docs")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "feature")
    head = _commit_file(repo, "src/app.py", "v1\n", "feature")
    _git(repo, "checkout", "-q", "--detach", base)
    moved_base = _commit_file(repo, "src/app.py", "base2\n", "base touches pr path")

    covered = capture_git_snapshot(
        repository="org/repo",
        pr_number=7,
        worktree=repo,
        base_object_id=base,
        head_object_id=head,
        open_threads_digest="e" * 64,
    )
    current = capture_git_snapshot(
        repository="org/repo",
        pr_number=7,
        worktree=repo,
        base_object_id=moved_base,
        head_object_id=head,
        open_threads_digest="e" * 64,
    )

    assert covered.complete is True and current.complete is True
    assert content_digest(covered) == content_digest(current)
    assert _classify(current, _record(covered)).decision == BASE_INTERACTION


def test_a_moved_base_without_a_relevant_path_is_unchanged(tmp_path: Path) -> None:
    """A base advance outside the PR content does not invalidate coverage."""
    repo = _init_repo(tmp_path)
    base = _commit_file(repo, "src/app.py", "v0\n", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    head = _commit_file(repo, "src/app.py", "v1\n", "feature")
    _git(repo, "checkout", "-q", "--detach", base)
    moved_base = _commit_file(repo, "docs.md", "docs\n", "unrelated base advance")

    covered = capture_git_snapshot(
        repository="org/repo",
        pr_number=7,
        worktree=repo,
        base_object_id=base,
        head_object_id=head,
        open_threads_digest="e" * 64,
    )
    current = capture_git_snapshot(
        repository="org/repo",
        pr_number=7,
        worktree=repo,
        base_object_id=moved_base,
        head_object_id=head,
        open_threads_digest="e" * 64,
    )

    assert content_digest(covered) == content_digest(current)
    assert _classify(current, _record(covered)).decision == UNCHANGED
