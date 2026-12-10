"""Bounded source lookahead and deferred-issue FIFO behavior."""

from __future__ import annotations

from collections import deque
from pathlib import Path

import pytest

from hephaestus.automation.pipeline.coordinator import Coordinator
from hephaestus.automation.pipeline.coordinator_types import (
    _IMPLEMENTATION_FILE_CLAIMS_PAYLOAD,
    PipelineConfig,
    _ActiveRepoIssueSource,
    _DirectIssueSource,
)
from hephaestus.automation.pipeline.routing import Disposition, StageName, StageOutcome
from hephaestus.automation.pipeline.seeding import SeedEntry
from hephaestus.automation.pipeline.stages.repo.repo import RepoIssueSource
from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
from hephaestus.automation.review_journal import CommentJournalReadError
from tests.unit.automation.pipeline.conftest import (
    FakeWorkerPool,
    claim_test_item,
    fake_worker_factories,
)
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub


def _coordinator(
    tmp_path: Path,
    *,
    max_workers: int = 2,
    serialize_file_overlap: bool = False,
    dry_run: bool = True,
) -> Coordinator:
    config = PipelineConfig(
        org="org",
        repos=["repo-a"],
        parallel_repos=1,
        max_workers=max_workers,
        serialize_file_overlap=serialize_file_overlap,
        dry_run=dry_run,
        projects_dir=tmp_path,
        rate_guard_enabled=False,
    )
    return Coordinator(
        config,
        github=FakeStageGitHub(),
        **fake_worker_factories(FakeWorkerPool(), None),
        install_signals=False,
    )


def _item(number: int, stage: StageName = StageName.PLAN_REVIEW) -> WorkItem:
    return WorkItem(repo="repo-a", issue=number, kind=ItemKind.ISSUE, stage=stage)


def _saturate(coordinator: Coordinator) -> list[WorkItem]:
    capacity = coordinator.config.parallel_repos * coordinator.config.max_workers
    items = [_item(900 + offset) for offset in range(capacity)]
    for item in items:
        assert coordinator._push_item(item, item.stage, enter=True)
    return items


def _release(coordinator: Coordinator, item: WorkItem) -> None:
    coordinator._finish(
        claim_test_item(coordinator, item), passed=True, reason="test terminal release"
    )
    finished = coordinator._claim_item(StageName.FINISHED)
    assert finished is item
    coordinator._route(
        claim_test_item(coordinator, finished),
        StageOutcome(Disposition.FINISH_PASS, "finished"),
    )


def _release_all(coordinator: Coordinator) -> None:
    for item in list(coordinator.items):
        if id(item) in coordinator._live_work_permit_ids:
            _release(coordinator, item)


def _install_direct_source(
    coordinator: Coordinator,
    monkeypatch: pytest.MonkeyPatch,
    issues: list[int],
    stages: dict[int, StageName],
) -> tuple[_DirectIssueSource, list[int]]:
    source = _DirectIssueSource(
        repo="repo-a",
        issues=deque(issues),
        base_sha="a" * 40,
        run_nonce="nonce",
    )
    coordinator._direct_issue_source = source
    classified: list[int] = []

    def prepare(_source: _DirectIssueSource, issue: int) -> WorkItem:
        classified.append(issue)
        return _item(issue, stages.get(issue, StageName.PLAN_REVIEW))

    monkeypatch.setattr(coordinator, "_prepare_direct_issue_item", prepare)
    return source, classified


def _install_repo_source(
    coordinator: Coordinator,
    monkeypatch: pytest.MonkeyPatch,
    issues: list[int],
    stages: dict[int, StageName],
    *,
    failures: frozenset[int] = frozenset(),
) -> tuple[_ActiveRepoIssueSource, list[int]]:
    active = _ActiveRepoIssueSource(
        repo="repo-a",
        source=RepoIssueSource(metadata=iter({"number": issue} for issue in issues)),
    )
    coordinator._repo_issue_sources.append(active)
    classified: list[int] = []

    def classify(
        _repo: str,
        _source: RepoIssueSource,
        issue: int,
        _github: FakeStageGitHub,
    ) -> SeedEntry:
        classified.append(issue)
        if issue in failures:
            raise RuntimeError("discovery failed")
        return SeedEntry(
            kind="issue",
            identifier=issue,
            stage=stages.get(issue, StageName.PLAN_REVIEW),
            reason="source lookahead test",
        )

    monkeypatch.setattr(coordinator, "_classify_repo_issue_entry", classify)
    return active, classified


def test_direct_source_defers_ordinary_fifo_and_probes_one_planner_at_capacity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise bounded source lookahead and deferred FIFO admission."""
    coordinator = _coordinator(tmp_path)
    _saturate(coordinator)
    source, classified = _install_direct_source(
        coordinator,
        monkeypatch,
        [101, 102, 103, 104],
        {103: StageName.PLANNING, 104: StageName.PLANNING},
    )

    assert coordinator._drain_direct_issue_source() == 1
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in source.deferred] == [101, 102]
    assert list(source.issues) == [104]
    assert [item.issue for item in coordinator.queues[StageName.PLANNING].snapshot()] == [103]
    assert (
        coordinator.live_work_count
        == coordinator.config.parallel_repos * coordinator.config.max_workers + 1
    )

    assert coordinator._drain_direct_issue_source() == 0
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in source.deferred] == [101, 102]
    assert list(source.issues) == [104]


def test_direct_source_retries_deferred_fifo_before_new_rows_and_planner_bypasses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise bounded source lookahead and deferred FIFO admission."""
    coordinator = _coordinator(tmp_path)
    saturating = _saturate(coordinator)
    source, classified = _install_direct_source(
        coordinator,
        monkeypatch,
        [101, 102, 103, 104, 105],
        {105: StageName.PLANNING},
    )

    assert coordinator._drain_direct_issue_source() == 0
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in source.deferred] == [101, 102, 103]
    assert list(source.issues) == [104, 105]

    for item in saturating:
        _release(coordinator, item)

    assert coordinator._drain_direct_issue_source() == 3
    assert classified == [101, 102, 103, 104, 105]
    assert [record.item.issue for record in source.deferred] == [103, 104]
    assert list(source.issues) == []
    assert [item.issue for item in coordinator.queues[StageName.PLAN_REVIEW].snapshot()] == [
        101,
        102,
    ]
    assert [item.issue for item in coordinator.queues[StageName.PLANNING].snapshot()] == [105]
    assert coordinator._direct_issue_source is source

    _release_all(coordinator)
    assert coordinator._drain_direct_issue_source() == 2
    assert [record.item.issue for record in source.deferred] == []
    assert coordinator._direct_issue_source is None

    _release_all(coordinator)
    assert coordinator._drain_direct_issue_source() == 0
    assert coordinator._direct_issue_source is None
    assert classified == [101, 102, 103, 104, 105]


def test_direct_source_discards_live_duplicate_deferred_record_and_continues_fifo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise bounded source lookahead and deferred FIFO admission."""
    coordinator = _coordinator(tmp_path)
    saturating = _saturate(coordinator)
    source, classified = _install_direct_source(
        coordinator,
        monkeypatch,
        [101, 102, 103],
        {103: StageName.PLANNING},
    )
    assert coordinator._drain_direct_issue_source() == 1
    planner = next(item for item in coordinator.items if item.issue == 103)
    for item in [*saturating, planner]:
        _release(coordinator, item)

    duplicate = source.deferred.popleft()
    assert coordinator._push_item(duplicate.item, duplicate.item.stage, enter=True)
    source.deferred.appendleft(duplicate)

    assert coordinator._drain_direct_issue_source() == 1
    assert classified == [101, 102, 103]
    assert list(source.deferred) == []
    assert coordinator._direct_issue_source is None
    assert sorted(
        item.issue
        for item in coordinator.items
        if id(item) in coordinator._live_work_permit_ids and item.issue is not None
    ) == [101, 102]
    assert [item.issue for item in coordinator.queues[StageName.PLAN_REVIEW].snapshot()] == [
        101,
        102,
    ]


def test_direct_deferred_overlap_skips_only_blocked_rows_then_admits_oldest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve deferred FIFO eligibility around a real active file claim."""
    coordinator = _coordinator(tmp_path, serialize_file_overlap=True)
    owner = _item(900, StageName.PR_REVIEW)
    owner_claims = frozenset({(("org", "repo-a"), "src/shared.py")})
    owner.payload[_IMPLEMENTATION_FILE_CLAIMS_PAYLOAD] = owner_claims
    other = _item(901)
    for item in (owner, other):
        assert coordinator._push_item(item, item.stage, enter=True)

    source = _DirectIssueSource(
        repo="repo-a",
        issues=deque([101, 102]),
        base_sha="a" * 40,
        run_nonce="nonce",
    )
    coordinator._direct_issue_source = source
    classified: list[int] = []

    def prepare(_source: _DirectIssueSource, issue: int) -> WorkItem:
        classified.append(issue)
        item = _item(issue, StageName.IMPLEMENTATION)
        claims = owner_claims if issue == 101 else frozenset({(("org", "repo-a"), "src/other.py")})
        item.payload[_IMPLEMENTATION_FILE_CLAIMS_PAYLOAD] = claims
        return item

    monkeypatch.setattr(coordinator, "_prepare_direct_issue_item", prepare)

    assert coordinator._drain_direct_issue_source() == 0
    assert classified == [101, 102]
    assert [record.item.issue for record in source.deferred] == [101, 102]

    _release(coordinator, other)
    assert coordinator._drain_direct_issue_source() == 1
    assert [record.item.issue for record in source.deferred] == [101]
    assert [item.issue for item in coordinator.queues[StageName.IMPLEMENTATION].snapshot()] == [102]
    assert coordinator._direct_issue_source is source

    _release(coordinator, owner)
    assert coordinator._drain_direct_issue_source() == 1
    assert not source.deferred
    assert coordinator._direct_issue_source is None
    assert [item.issue for item in coordinator.queues[StageName.IMPLEMENTATION].snapshot()] == [
        102,
        101,
    ]
    assert classified == [101, 102]


def test_direct_deferred_plan_read_error_uses_existing_timer_without_reclassification(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retain a plan-read failure until deferred implementation admission."""
    coordinator = _coordinator(tmp_path, serialize_file_overlap=True, dry_run=False)
    saturating = _saturate(coordinator)
    source, classified = _install_direct_source(
        coordinator,
        monkeypatch,
        [101],
        {101: StageName.IMPLEMENTATION},
    )
    reads: list[int] = []

    def fail_read(item: WorkItem) -> None:
        reads.append(item.issue or 0)
        raise CommentJournalReadError("temporary transport failure")

    monkeypatch.setattr(coordinator, "_read_implementation_file_claims", fail_read)

    assert coordinator._drain_direct_issue_source() == 0
    assert classified == [101]
    assert reads == [101]
    assert len(source.deferred) == 1
    assert source.deferred[0].plan_read_error is not None
    assert coordinator.timers == []

    for item in saturating:
        _release(coordinator, item)
    assert coordinator._drain_direct_issue_source() == 1

    assert classified == [101]
    assert reads == [101]
    assert not source.deferred
    assert coordinator._direct_issue_source is None
    assert coordinator.queues[StageName.IMPLEMENTATION].snapshot() == []
    assert len(coordinator.timers) == 1
    assert coordinator.timers[0][2].issue == 101


def test_repo_source_defers_ordinary_fifo_and_probes_one_planner_at_capacity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise bounded source lookahead and deferred FIFO admission."""
    coordinator = _coordinator(tmp_path)
    _saturate(coordinator)
    active, classified = _install_repo_source(
        coordinator,
        monkeypatch,
        [101, 102, 103, 104],
        {103: StageName.PLANNING, 104: StageName.PLANNING},
    )

    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in active.deferred] == [101, 102]
    assert active.source.pending is None
    assert active.source.seeded_count == 3
    assert active in coordinator._repo_issue_sources
    assert [item.issue for item in coordinator.queues[StageName.PLANNING].snapshot()] == [103]

    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in active.deferred] == [101, 102]
    assert active.source.seeded_count == 3


def test_repo_source_drains_deferred_before_new_rows_and_retains_exhausted_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise bounded source lookahead and deferred FIFO admission."""
    coordinator = _coordinator(tmp_path)
    saturating = _saturate(coordinator)
    active, classified = _install_repo_source(
        coordinator,
        monkeypatch,
        [101, 102, 103, 104, 105],
        {105: StageName.PLANNING},
    )

    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in active.deferred] == [101, 102, 103]
    assert active.source.pending is None
    assert active.source.seeded_count == 3

    for item in saturating:
        _release(coordinator, item)
    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in active.deferred] == [102, 103]
    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103]
    assert [record.item.issue for record in active.deferred] == [103]
    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103, 104, 105]
    assert [record.item.issue for record in active.deferred] == [103, 104]
    assert active.source.seeded_count == 5
    assert not active.exhausted
    assert active in coordinator._repo_issue_sources

    coordinator._drain_repo_issue_sources()
    assert not active.exhausted
    assert active.deferred
    _release_all(coordinator)
    coordinator._drain_repo_issue_sources()
    assert [record.item.issue for record in active.deferred] == [104]
    item103 = next(item for item in coordinator.items if item.issue == 103)
    _release(coordinator, item103)
    coordinator._drain_repo_issue_sources()
    assert not active.deferred
    assert active in coordinator._repo_issue_sources
    item104 = next(item for item in coordinator.items if item.issue == 104)
    _release(coordinator, item104)
    coordinator._drain_repo_issue_sources()
    assert active.exhausted
    assert active not in coordinator._repo_issue_sources
    assert active.source.seeded_count == 5
    assert classified == [101, 102, 103, 104, 105]
    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103, 104, 105]


def test_repo_source_discards_live_duplicate_and_exhausts_after_fifo_continuation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Discard a repository-source duplicate, admit its peer, and finish the cursor."""
    coordinator = _coordinator(tmp_path)
    saturating = _saturate(coordinator)
    active, classified = _install_repo_source(
        coordinator,
        monkeypatch,
        [101, 102, 103],
        {103: StageName.PLANNING},
    )
    coordinator._drain_repo_issue_sources()
    assert [record.item.issue for record in active.deferred] == [101, 102]

    planner = next(item for item in coordinator.items if item.issue == 103)
    for item in [*saturating, planner]:
        _release(coordinator, item)
    duplicate = active.deferred.popleft()
    assert coordinator._push_item(duplicate.item, duplicate.item.stage, enter=True)
    active.deferred.appendleft(duplicate)

    coordinator._drain_repo_issue_sources()

    assert classified == [101, 102, 103]
    assert not active.deferred
    assert active in coordinator._repo_issue_sources
    assert [item.issue for item in coordinator.queues[StageName.PLAN_REVIEW].snapshot()] == [
        101,
        102,
    ]
    assert sorted(
        item.issue
        for item in coordinator.items
        if id(item) in coordinator._live_work_permit_ids and item.issue is not None
    ) == [101, 102]

    coordinator._drain_repo_issue_sources()

    assert active.exhausted
    assert active not in coordinator._repo_issue_sources
    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102, 103]
    assert active.source.seeded_count == 3


def test_failed_repo_source_releases_cursor_after_deferred_rows_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Remove a failed cursor after its last deferred row is admitted."""
    coordinator = _coordinator(tmp_path)
    saturating = _saturate(coordinator)
    active, classified = _install_repo_source(
        coordinator,
        monkeypatch,
        [101, 102],
        {},
        failures=frozenset({102}),
    )

    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102]
    assert active.exhausted
    assert [record.item.issue for record in active.deferred] == [101]
    assert active in coordinator._repo_issue_sources

    for item in saturating:
        _release(coordinator, item)
    coordinator._drain_repo_issue_sources()
    assert not active.deferred
    assert active not in coordinator._repo_issue_sources
    coordinator._drain_repo_issue_sources()
    assert classified == [101, 102]
