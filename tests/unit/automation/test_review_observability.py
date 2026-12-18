"""Bounded review-panel and review-coverage observability tests."""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.observability import (
    STAGE_PLAN_REVIEW,
    STAGE_PR_REVIEW,
    emit_coverage_decision,
    emit_coverage_full_fallback,
    emit_coverage_uncovered,
    emit_panel_aggregation_failure,
    emit_panel_aggregation_success,
    emit_panel_deadline_expiry,
    emit_panel_participant_failure,
    emit_panel_participant_retry,
    emit_panel_participant_success,
    emit_panel_publication,
    emit_panel_recovery,
    emit_panel_round_cancel,
    emit_panel_round_complete,
    emit_panel_round_start,
    normalize_failure_class,
)
from hephaestus.automation.pipeline.coordinator_types import PipelineConfig
from hephaestus.automation.pipeline.github_jobs import (
    FrozenJson,
    MergeWaitCycleCompleted,
    PrReviewReconciled,
    ReconcilePrReviewRequest,
    RunMergeWaitCycleRequest,
)
from hephaestus.automation.pipeline.jobs import JobResult
from hephaestus.automation.pipeline.panel_recovery import emit_panel_incompatible_once
from hephaestus.automation.pipeline.routing import Disposition, StageName
from hephaestus.automation.pipeline.stage_base import StageContext
from hephaestus.automation.pipeline.stages import Continue, StageOutcome
from hephaestus.automation.pipeline.stages.durable_request import PENDING_GITHUB_REQUEST
from hephaestus.automation.pipeline.stages.merge_wait import MergeWaitStage
from hephaestus.automation.pipeline.stages.plan_review import (
    PlanReviewStage,
    plan_review as plan_review_module,
)
from hephaestus.automation.pipeline.stages.pr_review import PrReviewStage, pr_review_panel
from hephaestus.automation.pipeline.work_item import ItemKind, WorkItem
from hephaestus.automation.review_contracts import (
    ReviewCoverageDecision,
    ReviewerSlot,
    ReviewPanelPolicy,
    ReviewSourceSnapshot,
)
from hephaestus.automation.review_source_capture import RawDiffEntry, build_snapshot
from hephaestus.observability.metrics import MetricsRegistry

_DIFF = "--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+y\n"
_OTHER_DIFF = "--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-p\n+q\n"


class _FakeGitHub:
    """Provide the small GitHub read surface that the stage helpers use."""

    def __init__(self) -> None:
        """Seed one open pull-request state with an external auto-merge request."""
        self.pr_state: dict[str, object] = {
            "state": "OPEN",
            "headRefOid": "a" * 40,
            "baseRefOid": "b" * 40,
            "baseRefName": "main",
            "autoMergeRequest": {"enabledAt": "2026-01-01T00:00:00Z"},
        }

    def list_unresolved_review_threads(self, pr_number: int) -> list[dict[str, object]]:
        """Return no open review threads."""
        del pr_number
        return []

    def gh_pr_state(self, pr_number: int) -> dict[str, object]:
        """Return the scripted open pull-request state."""
        del pr_number
        return dict(self.pr_state)

    def mark_pr_implementation_go(self, pr_number: int) -> None:
        """Accept a GO label request without a live transport."""
        del pr_number

    def mark_pr_implementation_no_go(self, pr_number: int) -> None:
        """Accept a NO-GO label request without a live transport."""
        del pr_number


class _FakeReviewStore:
    """Return an empty open review for the coverage helper."""

    def read_open(self, pr_number: int) -> object:
        """Return one empty stored review."""
        del pr_number
        return SimpleNamespace(unresolved_threads=[], body_only_findings=[])


class _ScriptedCoverage:
    """Return one scripted coverage decision."""

    def __init__(self, decision: str, reason: str) -> None:
        """Bind the decision kind and bounded reason."""
        self.decision = decision
        self.reason = reason

    def read_record(self, pr_number: int) -> object | None:
        """Return a present coverage record."""
        del pr_number
        return object()

    def decide(self, snapshot: Any, *, canonical_readable: bool) -> ReviewCoverageDecision:
        """Return the scripted coverage decision."""
        del snapshot, canonical_readable
        return ReviewCoverageDecision(
            decision=self.decision,
            reason=self.reason,
            covered_content_digest="f" * 64,
        )


def _policy() -> ReviewPanelPolicy:
    """Return one deterministic two-reviewer panel with an aggregator."""
    spec = AgentSpec(agent="claude")
    return ReviewPanelPolicy(
        reviewers=(
            ReviewerSlot(slot_key="slot-0", selection=spec),
            ReviewerSlot(slot_key="slot-1", selection=spec),
        ),
        aggregator=spec,
    )


def _make_ctx(tmp_path: Path, registry: MetricsRegistry | None) -> tuple[StageContext, _FakeGitHub]:
    """Build one stage context with the optional metrics registry."""
    github = _FakeGitHub()
    config = PipelineConfig(
        org="test-org",
        repos=["test-repo"],
        repo_state_roots={"test-repo": tmp_path},
        pr_review_panel=_policy(),
        plan_review_panel=_policy(),
    )
    ctx = StageContext(
        config=config,
        org="test-org",
        dry_run=False,
        github=cast(Any, github),
        paths=cast(Any, SimpleNamespace(repo_root=tmp_path, worktree=tmp_path)),
        now_fn=lambda: 1000.0,
        review_backend=cast(Any, _FakeReviewStore()),
        metrics_registry=(lambda: registry) if registry is not None else None,
    )
    return ctx, github


def _make_item() -> WorkItem:
    """Build one pull-request work item with captured review inputs."""
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.PR,
        issue=1,
        pr=1001,
        stage=StageName.PR_REVIEW,
        state="PANEL_WAIT",
    )
    item.payload.update(
        {
            "reviewed_pr_head_sha": "a" * 40,
            "pr_base_sha": "b" * 40,
            "pr_base_branch": "main",
            "pr_diff": _DIFF,
            "pr_title": "title",
            "pr_description": "description",
            "issue_body": "body",
        }
    )
    return item


def _review_body(text: str = "review") -> str:
    """Return one review body with a valid JSON audit envelope."""
    payload = {"verdict": "GO", "grade": "A", "summary": "ok", "comments": []}
    return f"{text}\n\n```json\n{json.dumps(payload)}\n```"


def _coverage_snapshot() -> Any:
    """Return one complete pull-request coverage snapshot."""
    return build_snapshot(
        repository="test-org/test-repo",
        pr_number=1001,
        base_object_id="a" * 40,
        head_object_id="b" * 40,
        merge_base_object_id="c" * 40,
        head_tree_object_id="d" * 40,
        entries=[RawDiffEntry(status="M", path="a.py")],
        patch_digest="0" * 64,
        base_changed_paths=(),
        open_threads_digest="e" * 64,
    )


def _metric_value(registry: MetricsRegistry, metric: str, **labels: str) -> float:
    """Return one rendered counter sample, or zero when it is absent."""
    rendered = registry.render_prometheus()
    label_text = ",".join(f'{name}="{value}"' for name, value in sorted(labels.items()))
    prefix = f"{metric}{{{label_text}}} " if labels else f"{metric} "
    for line in rendered.splitlines():
        if line.startswith(prefix):
            return float(line[len(prefix) :])
    return 0.0


def test_unknown_labels_are_ignored_without_logging_the_value(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """An invalid label is a warning no-op and the log names no value."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)

    with caplog.at_level(logging.WARNING):
        emit_panel_round_start(ctx, stage="private-stage-text", source="fresh")
        emit_panel_participant_failure(
            ctx,
            stage=STAGE_PR_REVIEW,
            slot="slot-99",
            failure_class="agent_error",
        )
        emit_coverage_decision(ctx, decision="delta", reason="private reason text")
        emit_panel_participant_success(ctx, stage=STAGE_PR_REVIEW, slot="slot-0")

    rendered = registry.render_prometheus()
    assert "hephaestus_review_panel_round_start_total" not in rendered
    assert "hephaestus_review_panel_participant_failure_total" not in rendered
    assert "hephaestus_review_coverage_decision_total" not in rendered
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_success_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
        )
        == 1.0
    )
    assert "private-stage-text" not in caplog.text
    assert "private reason text" not in caplog.text
    assert normalize_failure_class("session_lost") == "other"


def test_pr_review_panel_round_start_resume_and_completion(tmp_path: Path) -> None:
    """A panel emits one start, one compatible recovery, and one completion."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()

    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="fresh",
        )
        == 1.0
    )

    # A restart loses the payload marker and reports the resume once.
    item.payload.pop(pr_review_panel.PANEL_ROUND_REPORTED_KEY, None)
    resumed = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    assert resumed.panel.round_id == session.panel.round_id
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="resume",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PR_REVIEW,
            outcome="compatible",
        )
        == 1.0
    )

    for slot in session.panel.policy.reviewers:
        session = pr_review_panel.record_job_result(
            item,
            ctx,
            session,
            pending={
                "kind": "participant",
                "scope": pr_review_panel.PANEL_SCOPE_REVIEW,
                "slot_key": slot.slot_key,
            },
            ok=True,
            value="participant review",
            error=None,
            now_epoch=1000,
        )
    session = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={"kind": "aggregate", "scope": pr_review_panel.PANEL_SCOPE_REVIEW},
        ok=True,
        value=_review_body(),
        error=None,
        now_epoch=1000,
    )

    for slot_key in ("slot-0", "slot-1"):
        assert (
            _metric_value(
                registry,
                "hephaestus_review_panel_participant_success_total",
                stage=STAGE_PR_REVIEW,
                slot=slot_key,
            )
            == 1.0
        )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_aggregation_success_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )

    result = PrReviewStage()._complete_panel(item, ctx, session, pr_review_panel.PANEL_SCOPE_REVIEW)
    assert isinstance(result, Continue)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_complete_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )
    again = PrReviewStage()._complete_panel(item, ctx, session, pr_review_panel.PANEL_SCOPE_REVIEW)
    assert isinstance(again, Continue)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_complete_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )

    item.payload["pr_diff"] = _OTHER_DIFF
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PR_REVIEW,
            outcome="incompatible",
        )
        == 1.0
    )
    # A changed digest restarts the panel for the same round id. The round
    # start counts once per round in the process, so the fresh series holds.
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="fresh",
        )
        == 1.0
    )


def test_pr_review_resume_counts_round_start_once(tmp_path: Path) -> None:
    """Repeated resumes of one round emit one start and one recovery."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()

    first = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    second = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    assert first.record.round_id == second.record.round_id
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="resume",
        )
        == 0.0
    )

    # A restarted item loses the reported marker; the resume counts once.
    item.payload.pop(pr_review_panel.PANEL_ROUND_REPORTED_KEY, None)
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)

    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="resume",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PR_REVIEW,
            outcome="compatible",
        )
        == 1.0
    )


def test_fresh_panel_restart_counts_one_fresh_start(tmp_path: Path) -> None:
    """A same-process fresh restart of one round counts one fresh start."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()

    first = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    pr_review_panel.clear_panel(item, ctx)
    second = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    assert first.record.round_id == second.record.round_id
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="fresh",
        )
        == 1.0
    )


def test_pr_review_incompatible_recovery_counts_once_per_cause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each distinct incompatible cause counts once; repeats do not."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    item.payload["pr_diff"] = _OTHER_DIFF
    monkeypatch.setattr(pr_review_panel, "save_journal", lambda *args, **kwargs: None)

    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PR_REVIEW,
            outcome="incompatible",
        )
        == 1.0
    )

    item.payload["pr_diff"] = "--- a/c.py\n+++ b/c.py\n@@ -1 +1 @@\n-m\n+n\n"
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    pr_review_panel.start_or_resume_panel(item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PR_REVIEW,
            outcome="incompatible",
        )
        == 2.0
    )


def test_malformed_reconciliation_counts_failed_at_exhaustion(tmp_path: Path) -> None:
    """A malformed reconciliation result counts failed once, at the cap."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    item.state = "POST"

    for attempt in range(1, 4):
        PrReviewStage().on_job_done(item, JobResult(ok=True, value="not a receipt"), ctx)
        expected = 1.0 if attempt > 2 else 0.0
        assert (
            _metric_value(
                registry,
                "hephaestus_review_panel_publication_total",
                stage=STAGE_PR_REVIEW,
                result="failed",
            )
            == expected
        )


def test_pr_review_participant_failure_and_retry(tmp_path: Path) -> None:
    """A failed slot records one failure and one authorized retry."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    pending: dict[str, object] = {
        "kind": "participant",
        "scope": pr_review_panel.PANEL_SCOPE_REVIEW,
        "slot_key": "slot-0",
    }

    retrying = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending=pending,
        ok=False,
        value=None,
        error="agent crashed",
        now_epoch=1000,
    )
    assert retrying.panel.progress.phase == "reviewing"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
            failure_class="agent_error",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_retry_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
        )
        == 1.0
    )

    failed = pr_review_panel.record_job_result(
        item,
        ctx,
        retrying,
        pending=pending,
        ok=False,
        value=None,
        error="agent crashed",
        now_epoch=1000,
    )
    assert failed.panel.progress.phase == "failed"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
            failure_class="agent_error",
        )
        == 2.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_retry_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
        )
        == 1.0
    )


def test_pr_review_empty_participant_records_empty_output_failure(tmp_path: Path) -> None:
    """An empty participant response records the empty-output class."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )

    updated = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={
            "kind": "participant",
            "scope": pr_review_panel.PANEL_SCOPE_REVIEW,
            "slot_key": "slot-0",
        },
        ok=True,
        value=" ",
        error=None,
        now_epoch=1000,
    )

    assert updated.panel.progress.phase == "reviewing"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
            failure_class="empty_output",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_retry_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
        )
        == 1.0
    )


def test_pr_review_aggregation_failure_and_success(tmp_path: Path) -> None:
    """Aggregation records one failure and one eventual success."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    for slot in session.panel.policy.reviewers:
        session = pr_review_panel.record_job_result(
            item,
            ctx,
            session,
            pending={
                "kind": "participant",
                "scope": pr_review_panel.PANEL_SCOPE_REVIEW,
                "slot_key": slot.slot_key,
            },
            ok=True,
            value="participant review",
            error=None,
            now_epoch=1000,
        )

    retrying = pr_review_panel.record_job_result(
        item,
        ctx,
        session,
        pending={"kind": "aggregate", "scope": pr_review_panel.PANEL_SCOPE_REVIEW},
        ok=True,
        value=" ",
        error=None,
        now_epoch=1000,
    )
    assert retrying.panel.progress.phase == "aggregating"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_aggregation_failure_total",
            stage=STAGE_PR_REVIEW,
            failure_class="empty_aggregate",
        )
        == 1.0
    )

    completed = pr_review_panel.record_job_result(
        item,
        ctx,
        retrying,
        pending={"kind": "aggregate", "scope": pr_review_panel.PANEL_SCOPE_REVIEW},
        ok=True,
        value=_review_body(),
        error=None,
        now_epoch=1000,
    )
    assert completed.panel.progress.phase == "complete"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_aggregation_success_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )


def test_pr_review_deadline_and_cancel_metrics(tmp_path: Path) -> None:
    """A deadline expiry and a cancellation each emit one bounded event."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    item.payload["review_panel_now_epoch"] = 1000
    session = pr_review_panel.start_or_resume_panel(
        item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    item.payload["review_panel_now_epoch"] = session.panel.progress.deadline_epoch_seconds + 1

    expired = PrReviewStage()._panel_wait(item, ctx)

    assert isinstance(expired, Continue)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_deadline_expiry_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PR_REVIEW,
            slot="slot-0",
            failure_class="deadline_exceeded",
        )
        == 1.0
    )

    cancel_root = tmp_path / "cancel"
    cancel_root.mkdir()
    cancel_ctx, _ = _make_ctx(cancel_root, registry)
    cancel_item = _make_item()
    pr_review_panel.start_or_resume_panel(
        cancel_item, cancel_ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
    )
    cancel_ctx.cancellation.set()

    cancelled = PrReviewStage()._panel_wait(cancel_item, cancel_ctx)

    assert isinstance(cancelled, StageOutcome)
    assert cancelled.note == "review_panel_cancelled"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_cancel_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )
    # A retried wait while cancellation is still latched counts nothing more.
    PrReviewStage()._panel_wait(cancel_item, cancel_ctx)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_cancel_total",
            stage=STAGE_PR_REVIEW,
        )
        == 1.0
    )


@pytest.mark.parametrize(
    ("decision", "reason", "expect_decision", "expect_full", "expect_uncovered"),
    [
        (
            "unchanged",
            "the current content and base interaction are covered",
            True,
            False,
            False,
        ),
        (
            "delta",
            "the head changed in a classifiable text-only way",
            True,
            False,
            False,
        ),
        (
            "full",
            "no compatible coverage record",
            False,
            True,
            False,
        ),
    ],
)
def test_coverage_decisions_emit_bounded_metrics(
    tmp_path: Path,
    decision: str,
    reason: str,
    expect_decision: bool,
    expect_full: bool,
    expect_uncovered: bool,
) -> None:
    """Each coverage decision emits only its bounded label family."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    ctx = replace(ctx, review_coverage=_ScriptedCoverage(decision, reason))
    item = _make_item()
    item.state = "EVAL"
    item.payload["review_coverage_snapshot"] = _coverage_snapshot()

    outcome = PrReviewStage()._coverage_decision(item, ctx)

    if decision == "unchanged":
        assert outcome == "unchanged"
    else:
        assert isinstance(outcome, StageOutcome)
        assert outcome.note == "review_coverage_uncovered"
    assert _metric_value(
        registry,
        "hephaestus_review_coverage_uncovered_total",
        site="gate",
        reason=reason,
    ) == (1.0 if expect_uncovered else 0.0)
    assert _metric_value(
        registry,
        "hephaestus_review_coverage_decision_total",
        decision=decision,
        reason=reason,
    ) == (1.0 if expect_decision else 0.0)
    assert _metric_value(
        registry,
        "hephaestus_review_coverage_full_fallback_total",
        reason=reason,
    ) == (1.0 if expect_full else 0.0)


def test_gate_without_a_snapshot_counts_one_uncovered_refusal(tmp_path: Path) -> None:
    """A gate refusal without a coverage decision emits uncovered only."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    ctx = replace(ctx, review_coverage=_ScriptedCoverage("unchanged", "ok"))
    item = _make_item()
    item.state = "EVAL"

    outcome = PrReviewStage()._coverage_decision(item, ctx)

    assert isinstance(outcome, StageOutcome)
    assert outcome.note == "review_coverage_uncovered"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_uncovered_total",
            site="gate",
            reason="the current review content was not captured",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_decision_total",
            decision="unchanged",
            reason="ok",
        )
        == 0.0
    )


def test_merge_admission_uncovered_metric(tmp_path: Path) -> None:
    """An uncovered merge-admission refusal emits the fallback reason."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.PR,
        issue=1,
        pr=7,
        stage=StageName.MERGE_WAIT,
        state="MERGE_APPLY",
    )
    request = RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
    )
    item.payload[PENDING_GITHUB_REQUEST] = request
    item.payload["merge_auto_merge_armed"] = True
    item.payload["_merge_wait_cycle_receipt"] = MergeWaitCycleCompleted(
        request=request,
        outcome="review_coverage_uncovered",
        attempted=False,
    )

    outcome = MergeWaitStage()._merge_apply(item, ctx)

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "review_coverage_uncovered")
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_uncovered_total",
            site="merge_admission",
            reason="merge admission uncovered",
        )
        == 1.0
    )


def test_coverage_reason_domains_are_family_specific(tmp_path: Path) -> None:
    """Each coverage counter accepts only the reasons its call sites emit."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)

    emit_coverage_full_fallback(ctx, reason="merge admission uncovered")
    emit_coverage_uncovered(ctx, site="gate", reason="no compatible coverage record")
    emit_coverage_full_fallback(ctx, reason="no compatible coverage record")
    emit_coverage_uncovered(ctx, site="gate", reason="coverage evaluation failed")
    emit_coverage_uncovered(ctx, site="merge_admission", reason="merge admission uncovered")

    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_full_fallback_total",
            reason="no compatible coverage record",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_full_fallback_total",
            reason="merge admission uncovered",
        )
        == 0.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_uncovered_total",
            site="gate",
            reason="no compatible coverage record",
        )
        == 0.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_uncovered_total",
            site="gate",
            reason="coverage evaluation failed",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_coverage_uncovered_total",
            site="merge_admission",
            reason="merge admission uncovered",
        )
        == 1.0
    )


def test_publication_metric_records_ok_and_failed(tmp_path: Path) -> None:
    """A publication emits one result: ok on success, failed on exhaustion."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    item.state = "POST"

    # A retryable reconciliation failure is not a publication result.
    for attempt in range(1, 4):
        PrReviewStage().on_job_done(item, JobResult(ok=False, error="transport failed"), ctx)
        expected = 1.0 if attempt > 2 else 0.0
        assert (
            _metric_value(
                registry,
                "hephaestus_review_panel_publication_total",
                stage=STAGE_PR_REVIEW,
                result="failed",
            )
            == expected
        )

    ok_item = _make_item()
    ok_item.state = "POST"
    request = ReconcilePrReviewRequest(
        pr_number=1001,
        findings=FrozenJson.snapshot([]),
        review_diff=_DIFF,
        deadline_s=60.0,
    )
    reconciled = PrReviewReconciled(
        request=request,
        unresolved_threads=FrozenJson.snapshot([]),
    )
    PrReviewStage().on_job_done(ok_item, JobResult(ok=True, value=reconciled), ctx)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_publication_total",
            stage=STAGE_PR_REVIEW,
            result="ok",
        )
        == 1.0
    )


def test_plan_review_panel_round_slot_aggregation_and_completion_metrics(
    tmp_path: Path,
) -> None:
    """The plan-review panel emits round, slot, aggregation, and completion events."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=700,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    item.payload.update({"plan_text": "Plan v1", "plan_revision": 1})
    source = ReviewSourceSnapshot(
        source_kind="plan",
        snapshot_id="plan-1-v1",
        content_digest=hashlib.sha256(b"Plan v1").hexdigest(),
        plan_revision=1,
    )
    stage = PlanReviewStage()
    policy = _policy()

    panel = stage._start_panel(item, ctx, policy, source)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PLAN_REVIEW,
            source="fresh",
        )
        == 1.0
    )

    item.payload[plan_review_module._PANEL_CURRENT_KEY] = {
        "kind": "participant",
        "slot_key": "slot-0",
        "stream_key": "",
    }
    item.payload[plan_review_module._PANEL_FAILURE_KEY] = {"class": "timeout"}
    panel = stage._panel_apply_result(item, ctx, panel, policy)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PLAN_REVIEW,
            slot="slot-0",
            failure_class="timeout",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_retry_total",
            stage=STAGE_PLAN_REVIEW,
            slot="slot-0",
        )
        == 1.0
    )

    for slot_key in ("slot-0", "slot-1"):
        item.payload[plan_review_module._PANEL_CURRENT_KEY] = {
            "kind": "participant",
            "slot_key": slot_key,
            "stream_key": "",
        }
        item.payload[plan_review_module._PANEL_RAW_KEY] = f"participant {slot_key}"
        panel = stage._panel_apply_result(item, ctx, panel, policy)
    assert panel.progress.phase == "aggregating"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_success_total",
            stage=STAGE_PLAN_REVIEW,
            slot="slot-0",
        )
        == 1.0
    )
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_success_total",
            stage=STAGE_PLAN_REVIEW,
            slot="slot-1",
        )
        == 1.0
    )

    item.payload[plan_review_module._PANEL_CURRENT_KEY] = {
        "kind": "aggregate",
        "slot_key": "",
        "stream_key": "",
    }
    item.payload[plan_review_module._PANEL_FAILURE_KEY] = {"class": "timeout"}
    panel = stage._panel_apply_result(item, ctx, panel, policy)
    assert panel.progress.phase == "aggregating"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_aggregation_failure_total",
            stage=STAGE_PLAN_REVIEW,
            failure_class="timeout",
        )
        == 1.0
    )

    item.payload[plan_review_module._PANEL_CURRENT_KEY] = {
        "kind": "aggregate",
        "slot_key": "",
        "stream_key": "",
    }
    item.payload[plan_review_module._PANEL_RAW_KEY] = "aggregate\n\nstate:plan-go"
    panel = stage._panel_apply_result(item, ctx, panel, policy)
    assert panel.progress.phase == "complete"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_aggregation_success_total",
            stage=STAGE_PLAN_REVIEW,
        )
        == 1.0
    )

    outcome = stage._panel_accept_completed_round(item, ctx, panel)
    assert isinstance(outcome, Continue)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_complete_total",
            stage=STAGE_PLAN_REVIEW,
        )
        == 1.0
    )
    repeated = stage._panel_accept_completed_round(item, ctx, panel)
    assert isinstance(repeated, Continue)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_complete_total",
            stage=STAGE_PLAN_REVIEW,
        )
        == 1.0
    )


def test_plan_review_cancel_and_incompatible_recovery_count_once(tmp_path: Path) -> None:
    """Plan-review cancel and incompatible recovery are latched per cause."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    ctx = replace(ctx, artifact_store=SimpleNamespace(issue_comments=lambda _issue: []))
    stage = PlanReviewStage()
    policy = _policy()

    cancel_item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=705,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    cancel_item.payload.update({"plan_text": "Plan v1", "plan_revision": 1})
    source = plan_review_module._panel_source(cancel_item)
    panel = stage._start_panel(cancel_item, ctx, policy, source)
    cancelled_state = panel.cancel().to_dict()
    cancel_item.payload[plan_review_module._PANEL_STATE_KEY] = cancelled_state

    first_cancel = stage._panel_review_step(cancel_item, ctx)
    assert first_cancel == StageOutcome(Disposition.BLOCKED, "plan review panel cancelled")
    cancel_item.payload[plan_review_module._PANEL_STATE_KEY] = cancelled_state
    second_cancel = stage._panel_review_step(cancel_item, ctx)
    assert second_cancel == StageOutcome(Disposition.BLOCKED, "plan review panel cancelled")
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_cancel_total",
            stage=STAGE_PLAN_REVIEW,
        )
        == 1.0
    )

    change_item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=706,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    change_item.payload.update({"plan_text": "Plan v1", "plan_revision": 1})
    original_source = plan_review_module._panel_source(change_item)
    original_state = stage._start_panel(change_item, ctx, policy, original_source).to_dict()
    change_item.payload["plan_text"] = "Plan changed"
    changed = stage._panel_review_step(change_item, ctx)
    assert changed == StageOutcome(Disposition.FAIL_BACK, "plan_changed")
    change_item.payload[plan_review_module._PANEL_STATE_KEY] = original_state
    stage._panel_review_step(change_item, ctx)
    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PLAN_REVIEW,
            outcome="incompatible",
        )
        == 1.0
    )


def test_plan_review_session_lost_normalizes_to_agent_job_failed(tmp_path: Path) -> None:
    """Lost-session failures share the PR-review bounded failure class."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    ctx = replace(ctx, artifact_store=SimpleNamespace(issue_comments=lambda _issue: []))
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=707,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    item.payload.update({"plan_text": "Plan v1", "plan_revision": 1})
    source = plan_review_module._panel_source(item)
    stage = PlanReviewStage()
    policy = _policy()
    panel = stage._start_panel(item, ctx, policy, source)
    item.payload[plan_review_module._PANEL_CURRENT_KEY] = {
        "kind": "participant",
        "slot_key": "slot-0",
        "stream_key": "",
    }

    stage.on_job_done(item, JobResult(ok=False, session_lost=True, error="lost"), ctx)
    assert item.payload[plan_review_module._PANEL_FAILURE_KEY]["class"] == "agent_job_failed"
    stage._panel_apply_result(item, ctx, panel, policy)

    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PLAN_REVIEW,
            slot="slot-0",
            failure_class="agent_job_failed",
        )
        == 1.0
    )


def test_plan_review_incompatible_recovery_counts_each_cause_once(tmp_path: Path) -> None:
    """Plan-review incompatible recovery counts each distinct cause once."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=708,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    policy = _policy()

    emit_panel_incompatible_once(
        item,
        ctx,
        stage=STAGE_PLAN_REVIEW,
        marker_key=plan_review_module._PANEL_INCOMPATIBLE_REPORTED_KEY,
        round_id="r-1",
        source_digest="d-1",
        policy=policy,
        cause="first",
    )
    emit_panel_incompatible_once(
        item,
        ctx,
        stage=STAGE_PLAN_REVIEW,
        marker_key=plan_review_module._PANEL_INCOMPATIBLE_REPORTED_KEY,
        round_id="r-1",
        source_digest="d-1",
        policy=policy,
        cause="second",
    )
    emit_panel_incompatible_once(
        item,
        ctx,
        stage=STAGE_PLAN_REVIEW,
        marker_key=plan_review_module._PANEL_INCOMPATIBLE_REPORTED_KEY,
        round_id="r-1",
        source_digest="d-1",
        policy=policy,
        cause="first",
    )

    assert (
        _metric_value(
            registry,
            "hephaestus_review_recovery_total",
            stage=STAGE_PLAN_REVIEW,
            outcome="incompatible",
        )
        == 2.0
    )


def test_plan_review_failure_class_is_normalized_for_controller_and_metric(
    tmp_path: Path,
) -> None:
    """The panel controller and metric see the same bounded failure class."""
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    ctx = replace(ctx, artifact_store=SimpleNamespace(issue_comments=lambda _issue: []))
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=709,
        stage=StageName.PLAN_REVIEW,
        state="REVIEW_WAIT",
    )
    item.payload.update({"plan_text": "Plan v1", "plan_revision": 1})
    source = plan_review_module._panel_source(item)
    stage = PlanReviewStage()
    policy = _policy()
    panel = stage._start_panel(item, ctx, policy, source)
    item.payload[plan_review_module._PANEL_CURRENT_KEY] = {
        "kind": "participant",
        "slot_key": "slot-0",
        "stream_key": "",
    }
    item.payload[plan_review_module._PANEL_FAILURE_KEY] = {"class": "pre_agent_failure"}

    updated = stage._panel_apply_result(item, ctx, panel, policy)

    assert updated.progress.failure_class == "other"
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_participant_failure_total",
            stage=STAGE_PLAN_REVIEW,
            slot="slot-0",
            failure_class="other",
        )
        == 1.0
    )


def test_plan_review_publication_failure_counts_once_on_exhaustion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed plan-review publication counts one failed result at the cap."""
    from hephaestus.automation.pipeline.stages.plan_review.plan_review import (
        PlanReviewStage as Stage,
        _AcceptedPlanReview,
    )
    from hephaestus.automation.review_types import ReviewVerdict

    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    stage = Stage()

    def _fail(self: Any, item: Any, ctx: Any) -> Any:
        raise RuntimeError("publication transport failed")

    monkeypatch.setattr(Stage, "_eval", _fail)
    item = WorkItem(
        repo="test-repo",
        kind=ItemKind.ISSUE,
        issue=700,
        stage=StageName.PLAN_REVIEW,
        state="EVAL",
    )
    item.payload["accepted_plan_review"] = _AcceptedPlanReview(
        verdict=ReviewVerdict(grade=None, verdict="GO", raw="review\n\nstate:plan-go"),
        revision=1,
        plan_comment_body="plan",
    )

    outcome: Any = None
    for _ in range(5):
        outcome = stage._publish_accepted_review(item, ctx)
        failed = _metric_value(
            registry,
            "hephaestus_review_panel_publication_total",
            stage=STAGE_PLAN_REVIEW,
            result="failed",
        )
        exhausted = isinstance(outcome, StageOutcome) and (
            outcome.disposition is Disposition.FINISH_FAIL
        )
        assert failed == (1.0 if exhausted else 0.0)
        if exhausted:
            break
    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.FINISH_FAIL


def test_emitted_metrics_and_warnings_contain_no_sensitive_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Review text, prompts, threads, diffs, and secrets never reach a label."""
    canary = "SECRET_REVIEW_CANARY_7f3a"
    registry = MetricsRegistry()
    ctx, _ = _make_ctx(tmp_path, registry)
    item = _make_item()
    item.payload.update(
        {
            "pr_title": f"title {canary}",
            "pr_description": f"description {canary}",
            "pr_diff": f"--- a/a.py\n+++ b/a.py\n+{canary}\n",
            "issue_body": f"issue body {canary}",
            "review_coverage_prior_review": f"earlier finding {canary}",
        }
    )
    with caplog.at_level(logging.WARNING):
        session = pr_review_panel.start_or_resume_panel(
            item, ctx, scope=pr_review_panel.PANEL_SCOPE_REVIEW
        )
        emit_panel_round_start(ctx, stage=canary, source="fresh")
        for slot in session.panel.policy.reviewers:
            session = pr_review_panel.record_job_result(
                item,
                ctx,
                session,
                pending={
                    "kind": "participant",
                    "scope": pr_review_panel.PANEL_SCOPE_REVIEW,
                    "slot_key": slot.slot_key,
                },
                ok=True,
                value=f"participant review {canary}",
                error=None,
                now_epoch=1000,
            )
        pr_review_panel.record_job_result(
            item,
            ctx,
            session,
            pending={"kind": "aggregate", "scope": pr_review_panel.PANEL_SCOPE_REVIEW},
            ok=True,
            value=_review_body(f"aggregate {canary}"),
            error=None,
            now_epoch=1000,
        )
        emit_coverage_full_fallback(ctx, reason=canary)
        emit_panel_aggregation_failure(ctx, stage=STAGE_PR_REVIEW, failure_class=canary)

    rendered = registry.render_prometheus()
    assert canary not in rendered
    assert canary not in caplog.text
    assert (
        _metric_value(
            registry,
            "hephaestus_review_panel_round_start_total",
            stage=STAGE_PR_REVIEW,
            source="fresh",
        )
        == 1.0
    )


def test_emission_helpers_noop_without_a_registry(tmp_path: Path) -> None:
    """A default StageContext without metrics emits nothing and raises no error."""
    registry = MetricsRegistry()
    unused_ctx, _ = _make_ctx(tmp_path, None)

    emit_panel_round_start(unused_ctx, stage=STAGE_PR_REVIEW, source="fresh")
    emit_panel_round_complete(unused_ctx, stage=STAGE_PR_REVIEW)
    emit_panel_round_cancel(unused_ctx, stage=STAGE_PR_REVIEW)
    emit_panel_participant_success(unused_ctx, stage=STAGE_PR_REVIEW, slot="slot-0")
    emit_panel_participant_failure(
        unused_ctx,
        stage=STAGE_PR_REVIEW,
        slot="slot-0",
        failure_class="agent_error",
    )
    emit_panel_participant_retry(unused_ctx, stage=STAGE_PR_REVIEW, slot="slot-0")
    emit_panel_aggregation_success(unused_ctx, stage=STAGE_PR_REVIEW)
    emit_panel_aggregation_failure(unused_ctx, stage=STAGE_PR_REVIEW, failure_class="agent_error")
    emit_panel_deadline_expiry(unused_ctx, stage=STAGE_PR_REVIEW)
    emit_panel_publication(unused_ctx, stage=STAGE_PR_REVIEW, result="ok")
    emit_coverage_decision(
        unused_ctx,
        decision="delta",
        reason="the head changed in a classifiable text-only way",
    )
    emit_coverage_full_fallback(unused_ctx, reason="no compatible coverage record")
    emit_coverage_uncovered(unused_ctx, site="gate", reason="coverage evaluation failed")
    emit_panel_recovery(unused_ctx, stage=STAGE_PR_REVIEW, outcome="compatible")

    assert registry.render_prometheus() == ""


def test_base_import_does_not_load_automation_observability() -> None:
    """The base import surface never pulls the automation observability module."""
    code = (
        "import sys\n"
        "import hephaestus  # noqa: F401\n"
        "leaked = sorted(\n"
        "    name for name in sys.modules\n"
        "    if name.startswith('hephaestus.automation')\n"
        ")\n"
        "print('LEAKED:' + ','.join(leaked))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.strip() == "LEAKED:"
