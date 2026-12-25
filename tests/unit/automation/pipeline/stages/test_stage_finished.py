"""FinishedStage tests: ledger record, cleanup branches (#1817).

Doc section "finished": record ItemResult [M]; worktree cleanup [W:G] —
remove on pass, preserve on fail (preserved list feeds the summary footer).
Terminal: no outgoing routes.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hephaestus.automation.issue_waves import (
    WAVE_LEASE_PAYLOAD,
    WAVE_NON_CODE_PAYLOAD,
    IssueWaveStore,
)
from hephaestus.automation.pipeline.direct_scope_keys import DIRECT_SCOPE_RESERVATION_KEY
from hephaestus.automation.pipeline.jobs import GitJob, JobResult
from hephaestus.automation.pipeline.routing import Disposition, StageName
from hephaestus.automation.pipeline.stage_base import Continue, JobRequest, StageOutcome
from hephaestus.automation.pipeline.stages.finished import (
    FinishedStage,
    finished as finished_module,
)
from hephaestus.automation.pipeline.work_item import (
    ItemKind,
    ItemResult,
    PostProcessingRecord,
    WorkItem,
)

# tests/unit/automation/pipeline/stages/ -> parents[5] = repo root
ROOT = Path(__file__).resolve().parents[5]
ARCHITECTURE_DOC = ROOT / "docs" / "architecture.md"


@pytest.fixture
def ledger() -> list[ItemResult]:
    """Fresh coordinator-owned run ledger."""
    return []


@pytest.fixture
def preserved() -> list[tuple[str, int, str]]:
    """Fresh preserved-worktree list."""
    return []


@pytest.fixture
def recovery_preserved() -> list[tuple[str, int, str]]:
    """Fresh recovery-checkout list retained after a later pass."""
    return []


@pytest.fixture
def stage(
    ledger: list[ItemResult],
    preserved: list[tuple[str, int, str]],
    recovery_preserved: list[tuple[str, int, str]],
) -> FinishedStage:
    """FinishedStage bound to the fixture ledger/preserved lists."""
    return FinishedStage(ledger, preserved, recovery_preserved)


def _item(
    *,
    passed: bool = True,
    reason: str = "ok",
    worktree: str = "",
    state: str = "ENTER",
    kind: ItemKind = ItemKind.ISSUE,
    issue: int | None = 42,
    pr: int | None = None,
) -> WorkItem:
    item = WorkItem(
        repo="repo-a",
        kind=kind,
        issue=issue,
        pr=pr,
        stage=StageName.FINISHED,
        state=state,
        worktree=worktree,
    )
    item.result = ItemResult(passed=passed, reason=reason, final_stage=StageName.MERGE_WAIT)
    return item


def _finished_doc_section() -> str:
    """Return the architecture doc's finished-stage section."""
    text = ARCHITECTURE_DOC.read_text(encoding="utf-8")
    match = re.search(
        r"### \d+\.\d*\s+`?finished`?[^\n]*\n(?P<section>.*?)(?=## )",
        text,
        re.M | re.S,
    )
    assert match is not None
    return match.group("section")


def _state_list(text: str) -> str:
    """Extract and normalize a single-line state list."""
    match = re.search(r"(?:\*\*)?States(?:\*\*)?[:.]\s*(?P<states>[^\n]+?)(?=[\.\n])", text)
    assert match is not None
    return (
        match.group("states").strip().replace("→", "->").replace("**", "").replace("`", "").strip()
    )


class TestRecord:
    """Step 1 [M]: record the ItemResult in the run ledger."""

    def test_architecture_doc_states_match_stage_contract(self) -> None:
        """The normative architecture doc lists every FinishedStage state."""
        assert _state_list(_finished_doc_section()) == _state_list(finished_module.__doc__ or "")

    def test_enter_advances_to_record(self, stage: FinishedStage, make_ctx: Any) -> None:
        result = stage.step(_item(), make_ctx())

        assert isinstance(result, Continue) and result.next_state == "RECORD"

    def test_record_appends_result_once(
        self, stage: FinishedStage, ledger: list[ItemResult], make_ctx: Any
    ) -> None:
        """Re-stepping RECORD never double-records (idempotent sink)."""
        ctx = make_ctx()
        item = _item(state="RECORD")

        first = stage.step(item, ctx)
        second = stage.step(item, ctx)

        assert isinstance(first, Continue) and first.next_state == "CLEANUP"
        assert isinstance(second, Continue)
        assert ledger == [item.result]

    def test_reviewed_non_code_result_completes_wave_without_merge_receipt(
        self,
        tmp_path: Path,
        stage: FinishedStage,
        make_ctx: Any,
    ) -> None:
        """A reviewed tracker/obsolete issue is a durable passing wave outcome."""
        store = IssueWaveStore(tmp_path, "acme", "hephaestus")
        lease = store.seal_selection(store.plan_admission("a" * 40, 1), [42])
        reason = "independently confirmed tracker"
        store.record_non_code_intent(
            lease,
            issue_number=42,
            reason=reason,
            repository_revision="a" * 40,
            extra_labels=("epic",),
        )
        item = _item(state="RECORD", reason=reason, pr=99)
        item.repo = "hephaestus"
        item.payload[WAVE_LEASE_PAYLOAD] = lease
        item.payload[WAVE_NON_CODE_PAYLOAD] = True
        ctx = make_ctx(
            org="acme",
            paths=SimpleNamespace(repo_root=tmp_path, worktree=tmp_path / "worktree"),
        )

        result = stage.step(item, ctx)

        checkpoint = store.load()
        assert isinstance(result, Continue) and result.next_state == "CLEANUP"
        assert checkpoint is not None
        assert len(checkpoint.current_wave.outcomes) == 1
        outcome = checkpoint.current_wave.outcomes[0]
        assert outcome.issue_number == 42
        assert outcome.passed is True
        assert outcome.non_code is True
        assert outcome.pr_number is None
        assert checkpoint.current_wave.merge_receipts == ()


class TestCleanup:
    """Step 2 [W:G]: remove on pass, preserve on fail."""

    def test_pass_with_worktree_submits_remove_job(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-fix"
        item.payload["_worktree_cleanup_head_sha"] = "a" * 40

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob) and result.job.op == "remove_worktree"
        assert result.job.expected_repository == f"{ctx.org}/repo-a"
        assert result.job.kwargs == {
            "worktree_path": "/wt/issue-42",
            "repo_root": str(ctx.paths.repo_root),
            "issue_number": 42,
            "force": False,
            "expected_branch": "42-fix",
            "expected_head": "a" * 40,
        }
        assert result.on_done_state == "CLEANUP"

    def test_worktree_cleanup_retries_twice_then_preserves_primary_result(
        self,
        stage: FinishedStage,
        ledger: list[ItemResult],
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """Cleanup failure is separate from the previously recorded primary result."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="RECORD")
        item.branch = "42-fix"
        primary = item.result
        assert stage.step(item, ctx) == Continue(next_state="CLEANUP")
        item.state = "CLEANUP"

        first = stage.step(item, ctx)
        assert isinstance(first, JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="active receipt remains"), ctx)

        second = stage.step(item, ctx)
        assert isinstance(second, JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="active receipt remains"), ctx)

        terminal = stage.step(item, ctx)
        assert terminal == Continue(next_state="DONE")
        assert preserved == [("repo-a", 42, "/wt/issue-42")]
        assert item.result is primary
        assert ledger == [primary]
        assert item.payload["_learning_cleanup_succeeded"] is False
        assert item.payload["_learning_cleanup_error"] == "active receipt remains"

    def test_worktree_cleanup_failure_preserves_failed_primary_result(
        self,
        stage: FinishedStage,
        ledger: list[ItemResult],
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """Cleanup evidence does not replace an earlier failed primary result."""
        ctx = make_ctx()
        item = _item(
            passed=False,
            reason="implementation failed",
            worktree="/wt/issue-42",
            state="RECORD",
        )
        item.payload["_direct_scope_local_branch_cleanup"] = {
            "branch": "42-fix",
            "base_sha": "a" * 40,
        }
        item.branch = "42-fix"
        primary = item.result
        assert stage.step(item, ctx) == Continue(next_state="CLEANUP")
        item.state = "CLEANUP"

        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="cleanup failed"), ctx)
        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="cleanup failed"), ctx)

        assert item.result is primary
        assert ledger == [primary]
        assert preserved == [("repo-a", 42, "/wt/issue-42")]

    def test_cleanup_exhaustion_records_durable_post_processing_failure(
        self,
        stage: FinishedStage,
        ledger: list[ItemResult],
        make_ctx: Any,
    ) -> None:
        """Cleanup exhaustion writes journal evidence without changing the result."""
        completions: list[tuple[str, bool, str]] = []
        ctx = make_ctx(
            learning_journal=SimpleNamespace(
                load=lambda key: {"status": "succeeded"},
                finish_cleanup=lambda key, *, succeeded, error: completions.append(
                    (key, succeeded, error)
                ),
            )
        )
        item = _item(passed=True, worktree="/wt/issue-42", state="RECORD")
        primary = item.result
        assert primary is not None
        item.post_processing = PostProcessingRecord(
            result=primary,
            resume_stage=StageName.FINISHED,
            intent_keys=("post_merge:repo-a:42:142",),
            cleanup_payload={},
        )
        assert stage.step(item, ctx) == Continue(next_state="CLEANUP")
        item.state = "CLEANUP"

        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="first failure"), ctx)
        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="second failure"), ctx)

        assert completions == [("post_merge:repo-a:42:142", False, "second failure")]
        assert item.result is primary
        assert ledger == [primary]

    def test_successful_worktree_cleanup_reaches_done_without_a_second_request(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """A successful retry transition does not submit duplicate cleanup."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")

        request = stage.step(item, ctx)
        assert isinstance(request, JobRequest)
        stage.on_job_done(item, JobResult(ok=True), ctx)

        assert stage.step(item, ctx) == Continue(next_state="DONE")

    def test_successful_cleanup_retry_does_not_record_a_terminal_failure(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """A recovered cleanup attempt records the final successful state."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")

        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="temporary failure"), ctx)
        assert "_learning_cleanup_succeeded" not in item.payload
        assert "_learning_cleanup_error" not in item.payload

        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=True), ctx)

        assert stage.step(item, ctx) == Continue(next_state="DONE")
        assert "_learning_cleanup_succeeded" not in item.payload
        assert "_learning_cleanup_error" not in item.payload

    def test_progressive_cleanup_can_finish_after_more_than_two_batches(
        self,
        stage: FinishedStage,
        make_ctx: Any,
    ) -> None:
        """Bounded forward progress does not consume the failure retry cap."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")

        for _batch in range(3):
            assert isinstance(stage.step(item, ctx), JobRequest)
            stage.on_job_done(
                item,
                JobResult(
                    ok=False,
                    value={"cleanup_progress": True},
                    error="Codex session root cleanup limit exceeded",
                ),
                ctx,
            )

        assert item.payload["_worktree_cleanup_progress_batches"] == 3
        assert item.payload.get("_worktree_cleanup_attempts", 0) == 0
        assert "_worktree_cleanup_exhausted" not in item.payload
        assert isinstance(stage.step(item, ctx), JobRequest)

        stage.on_job_done(item, JobResult(ok=True), ctx)

        assert stage.step(item, ctx) == Continue(next_state="DONE")
        assert "_learning_cleanup_succeeded" not in item.payload
        assert "_learning_cleanup_error" not in item.payload

    def test_worktree_cleanup_retry_count_survives_stage_reconstruction(
        self,
        ledger: list[ItemResult],
        preserved: list[tuple[str, int, str]],
        recovery_preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """Restarted terminal cleanup honors the stored attempt cap."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="RECORD")
        first_stage = FinishedStage(ledger, preserved, recovery_preserved)
        assert first_stage.step(item, ctx) == Continue(next_state="CLEANUP")
        item.state = "CLEANUP"

        assert isinstance(first_stage.step(item, ctx), JobRequest)
        first_stage.on_job_done(item, JobResult(ok=False, error="first failure"), ctx)

        restarted = FinishedStage(ledger, preserved, recovery_preserved)
        assert isinstance(restarted.step(item, ctx), JobRequest)
        restarted.on_job_done(item, JobResult(ok=False, error="second failure"), ctx)

        assert restarted.step(item, ctx) == Continue(next_state="DONE")
        assert item.payload["_worktree_cleanup_attempts"] == 2
        assert item.result is not None and item.result.passed is True
        assert ledger == [item.result]

    def test_cleanup_failure_survives_bounded_ledger_detail_eviction(
        self,
        stage: FinishedStage,
        ledger: list[ItemResult],
        make_ctx: Any,
    ) -> None:
        """A trimmed detail entry does not hide the item's terminal failure."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="RECORD")
        assert stage.step(item, ctx) == Continue(next_state="CLEANUP")
        item.state = "CLEANUP"
        ledger.clear()

        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="first failure"), ctx)
        assert isinstance(stage.step(item, ctx), JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="second failure"), ctx)

        assert item.result is not None and item.result.passed is True
        assert item.result.reason == "ok"
        assert ledger == []

    def test_pending_learning_preserves_worktree_before_cleanup(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """Finished cannot remove a writer worktree before learning is terminal."""
        ctx = make_ctx(
            learning_journal=SimpleNamespace(
                load=lambda key: {"status": "pending"} if key == "post_merge:pending" else None
            )
        )
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")
        assert item.result is not None
        item.post_processing = PostProcessingRecord(
            result=item.result,
            resume_stage=StageName.FINISHED,
            intent_keys=("post_merge:pending",),
            cleanup_payload={},
        )
        result = stage.step(item, ctx)

        assert result == StageOutcome(Disposition.EJECT, "learning_cleanup_pending")
        assert preserved == [("repo-a", 42, "/wt/issue-42")]
        assert "_learning_cleanup_succeeded" not in item.payload
        assert "_learning_cleanup_error" not in item.payload
        assert item.state == "CLEANUP"

    def test_fresh_review_completion_retains_only_receipt_backed_recovery_checkouts(
        self,
        stage: FinishedStage,
        recovery_preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """A successful re-review must retain only durable recovery evidence."""
        item = _item(passed=True, worktree="/wt/fresh", state="CLEANUP", pr=1001)

        with patch.object(
            finished_module,
            "list_direct_review_recovery_paths",
            return_value=[Path("/wt/recovery")],
        ):
            result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert ("repo-a", 42, "/wt/recovery") in recovery_preserved

    def test_fail_submits_lane_teardown_instead_of_blind_preservation(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """Preserve-on-fail: teardown submitted, preserve recorded on preservation."""
        item = _item(passed=False, reason="boom", worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"

        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "cleanup_impl_lane"
        assert preserved == []

        stage.on_job_done(
            item,
            JobResult(ok=True, value={"preserved": True, "reason": "uncommitted changes"}),
            make_ctx(),
        )
        assert preserved == [("repo-a", 42, "/wt/issue-42")]

    def test_failed_writer_receipt_preserves_worktree_and_terminal_reason(
        self,
        stage: FinishedStage,
        ledger: list[ItemResult],
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """A deterministic receipt reason survives recording and failed-item cleanup."""
        reason = "writer_receipt: receipt.content; expected utf8_json_object; actual invalid"
        item = _item(
            passed=False,
            reason=reason,
            worktree="/wt/issue-42",
            state="RECORD",
        )
        item.payload["receipt_disposition"] = "deterministic"
        item.payload["receipt_diagnostic"] = {
            "field": "receipt.content",
            "expected": "utf8_json_object",
            "actual": "invalid",
        }
        ctx = make_ctx()

        recorded = stage.step(item, ctx)
        item.state = "CLEANUP"
        cleaned = stage.step(item, ctx)

        assert recorded == Continue(next_state="CLEANUP")
        assert isinstance(cleaned, JobRequest)
        assert isinstance(cleaned.job, GitJob)
        assert cleaned.job.op == "cleanup_impl_lane"
        assert ledger == [ItemResult(passed=False, reason=reason, final_stage=StageName.MERGE_WAIT)]
        assert item.result is not None and item.result.reason == reason

        stage.on_job_done(
            item,
            JobResult(ok=True, value={"preserved": True, "reason": "uncommitted changes"}),
            ctx,
        )
        assert preserved == [("repo-a", 42, "/wt/issue-42")]

    def test_partial_dirty_recovery_failure_preserves_commit_or_stash_evidence(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """Finished preserves a worktree after the recovery action was applied."""
        item = _item(
            passed=False,
            reason="dirty_recovery_remote_postflight_drift",
            worktree="/wt/issue-2920",
            state="CLEANUP",
        )
        item.payload["dirty_recovery_receipt"] = {
            "outcome": "failed",
            "action_applied": True,
            "current_head": "b" * 40,
            "stash_object": None,
        }
        item.branch = "42-auto-impl"

        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "cleanup_impl_lane"

        stage.on_job_done(
            item,
            JobResult(ok=True, value={"preserved": True, "reason": "uncommitted changes"}),
            make_ctx(),
        )
        assert preserved == [("repo-a", 42, "/wt/issue-2920")]

    @pytest.mark.parametrize(
        "failure",
        [
            "remote_changed",
            "remote_changed_unrecorded",
            "remote_unchanged",
            "remote_unconfirmed",
            "retry_checkout_changed",
            "retry_checkout_unconfirmed",
        ],
    )
    def test_failed_detached_push_uses_inspection_only_preservation(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        recovery_preserved: list[tuple[str, int, str]],
        make_ctx: Any,
        failure: str,
    ) -> None:
        """Any terminal detached-push failure can contain an unpublished commit."""
        item = _item(passed=False, worktree="/wt/review-pr-42", state="CLEANUP", pr=1001)
        item.payload["detached_push_failure"] = failure

        result = stage.step(item, make_ctx())

        assert result == Continue(next_state="DONE")
        assert preserved == []
        assert recovery_preserved == [("repo-a", 42, "/wt/review-pr-42")]

    def test_receipt_backed_failed_checkout_never_reaches_force_remove_footer(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        recovery_preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """A capped remote-drift retry remains inspection-only after receipt discovery."""
        item = _item(passed=False, worktree="/wt/review-pr-42", state="CLEANUP", pr=1001)

        with patch.object(
            finished_module,
            "list_direct_review_recovery_paths",
            return_value=[Path(item.worktree)],
        ):
            result = stage.step(item, make_ctx())

        assert result == Continue(next_state="DONE")
        assert preserved == []
        assert recovery_preserved == [("repo-a", 42, "/wt/review-pr-42")]

    def test_fail_preserve_is_idempotent(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        ctx = make_ctx()
        item = _item(passed=False, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"

        first = stage.step(item, ctx)
        assert isinstance(first, JobRequest)
        stage.on_job_done(
            item,
            JobResult(ok=True, value={"preserved": True, "reason": "uncommitted changes"}),
            ctx,
        )
        item.state = "CLEANUP"
        stage.step(item, ctx)
        item.state = "CLEANUP"
        stage.step(item, ctx)

        assert preserved == [("repo-a", 42, "/wt/issue-42")]

    def test_failed_direct_scope_releases_unused_reservation_before_preserving_worktree(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """A terminal failure releases only the reservation this attempt created."""
        ctx = make_ctx()
        item = _item(passed=False, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_reservation"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": True,
        }

        release = stage.step(item, ctx)

        assert isinstance(release, JobRequest)
        assert isinstance(release.job, GitJob)
        assert release.job.op == "release_branch_reservation"
        assert release.job.kwargs == {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": True,
            "repo_root": str(ctx.paths.repo_root),
        }
        assert release.on_done_state == "CLEANUP"

        stage.on_job_done(item, JobResult(ok=True, value=True), ctx)
        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert result.job.op == "cleanup_impl_lane"
        stage.on_job_done(
            item,
            JobResult(ok=True, value={"preserved": True, "reason": "uncommitted changes"}),
            ctx,
        )
        assert preserved == [("repo-a", 42, "/wt/issue-42")]

    def test_passed_direct_scope_releases_before_removing_worktree(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """The release runs for every unpublished reservation this attempt created."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_reservation"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": True,
        }

        first = stage.step(item, ctx)
        assert isinstance(first, JobRequest)
        assert isinstance(first.job, GitJob)
        assert first.job.op == "release_branch_reservation"

        stage.on_job_done(item, JobResult(ok=True, value=True), ctx)
        second = stage.step(item, ctx)

        assert isinstance(second, JobRequest)
        assert isinstance(second.job, GitJob)
        assert second.job.op == "remove_worktree"

    def test_finished_preserves_a_recovered_remote_reservation(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """Cleanup has no delete authority over a branch recovered from another run."""
        item = _item(passed=True, worktree="", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_reservation"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": False,
        }

        result = stage.step(item, make_ctx())

        assert result == Continue(next_state="DONE")
        assert item.payload["_direct_scope_reservation_release_attempted"] is True
        assert "_learning_cleanup_succeeded" not in item.payload

    def test_reservation_cleanup_rejects_a_different_item_branch(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """A damaged receipt cannot release an unrelated same-SHA branch."""
        item = _item(passed=False, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-owned"
        item.payload["_direct_scope_reservation"] = {
            "branch": "unrelated",
            "base_sha": "a" * 40,
        }

        result = stage.step(item, make_ctx())

        assert isinstance(result, JobRequest)
        assert result.job.op == "cleanup_impl_lane"
        assert item.payload["_learning_cleanup_succeeded"] is False
        assert item.payload["_learning_cleanup_error"] == "cleanup ownership changed"

    def test_failed_reservation_release_retries_before_terminal_cleanup(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """An operational lease failure is retried instead of being misclassified as stale."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_reservation"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
            "created_by_this_attempt": True,
        }

        first = stage.step(item, ctx)
        assert isinstance(first, JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="network unavailable"), ctx)

        second = stage.step(item, ctx)

        assert isinstance(second, JobRequest)
        assert isinstance(second.job, GitJob)
        assert second.job.op == "release_branch_reservation"

        stage.on_job_done(item, JobResult(ok=False, error="still unavailable"), ctx)

        assert item.payload["_learning_cleanup_succeeded"] is False
        assert item.payload["_learning_cleanup_error"] == "still unavailable"

    def test_noop_local_branch_cleanup_is_coupled_to_worktree_removal(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """A direct no-op removes its local deterministic branch after detaching it."""
        ctx = make_ctx()
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_local_branch_cleanup"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
        }

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "remove_worktree"
        assert result.job.kwargs["local_branch_cleanup"] == {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
        }

    def test_failed_direct_noop_removes_clean_worktree_and_local_branch(
        self, stage: FinishedStage, make_ctx: Any
    ) -> None:
        """A skipped no-op must not strand the deterministic local branch."""
        ctx = make_ctx()
        item = _item(passed=False, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_local_branch_cleanup"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
        }

        result = stage.step(item, ctx)

        assert isinstance(result, JobRequest)
        assert isinstance(result.job, GitJob)
        assert result.job.op == "remove_worktree"
        assert result.job.kwargs == {
            "worktree_path": "/wt/issue-42",
            "repo_root": str(ctx.paths.repo_root),
            "issue_number": 42,
            "force": False,
            "expected_branch": "42-auto-impl",
            "local_branch_cleanup": {
                "branch": "42-auto-impl",
                "base_sha": "a" * 40,
            },
        }

    def test_failed_direct_noop_preserves_worktree_when_safe_cleanup_fails(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """A late human edit blocks no-op cleanup without being discarded."""
        item = _item(passed=False, worktree="/wt/issue-42", state="CLEANUP")
        item.branch = "42-auto-impl"
        item.payload["_direct_scope_local_branch_cleanup"] = {
            "branch": "42-auto-impl",
            "base_sha": "a" * 40,
        }
        ctx = make_ctx()

        result = stage.step(item, ctx)
        assert isinstance(result, JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="worktree contains changes"), ctx)
        retry = stage.step(item, ctx)
        assert isinstance(retry, JobRequest)
        stage.on_job_done(item, JobResult(ok=False, error="worktree contains changes"), ctx)

        assert preserved == [("repo-a", 42, "/wt/issue-42")]

    def test_pr_only_failure_preserves_pr_number(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        """PR-only failures are attributable in the preserved summary."""
        item = _item(
            passed=False,
            reason="boom",
            worktree="/wt/pr-777",
            state="CLEANUP",
            kind=ItemKind.PR,
            issue=None,
            pr=777,
        )

        result = stage.step(item, make_ctx())

        assert isinstance(result, Continue) and result.next_state == "DONE"
        assert preserved == [("repo-a", 777, "/wt/pr-777")]

    def test_distinct_pr_only_failures_do_not_dedupe_on_zero_key(
        self,
        stage: FinishedStage,
        preserved: list[tuple[str, int, str]],
        make_ctx: Any,
    ) -> None:
        ctx = make_ctx()
        first = _item(
            passed=False,
            worktree="/wt/shared-pr",
            state="CLEANUP",
            kind=ItemKind.PR,
            issue=None,
            pr=777,
        )
        second = _item(
            passed=False,
            worktree="/wt/shared-pr",
            state="CLEANUP",
            kind=ItemKind.PR,
            issue=None,
            pr=888,
        )

        stage.step(first, ctx)
        stage.step(second, ctx)

        assert preserved == [
            ("repo-a", 777, "/wt/shared-pr"),
            ("repo-a", 888, "/wt/shared-pr"),
        ]

    def test_no_worktree_skips_cleanup(self, stage: FinishedStage, make_ctx: Any) -> None:
        result = stage.step(_item(state="CLEANUP"), make_ctx())

        assert isinstance(result, Continue) and result.next_state == "DONE"

    def test_dry_run_pass_never_submits_removal(self, stage: FinishedStage, make_ctx: Any) -> None:
        item = _item(passed=True, worktree="/wt/issue-42", state="CLEANUP")

        result = stage.step(item, make_ctx(dry_run=True))

        assert isinstance(result, Continue) and result.next_state == "DONE"


class TestTerminal:
    """DONE is terminal and unmatched job failures remain visible."""

    def test_done_emits_terminal_pass(self, stage: FinishedStage, make_ctx: Any) -> None:
        result = stage.step(_item(state="DONE"), make_ctx())

        assert isinstance(result, StageOutcome)
        assert result.disposition is Disposition.FINISH_PASS

    def test_unknown_state_fails(self, stage: FinishedStage, make_ctx: Any) -> None:
        result = stage.step(_item(state="BOGUS"), make_ctx())

        assert isinstance(result, StageOutcome)
        assert result.disposition is Disposition.FINISH_FAIL

    def test_on_enter_never_routes_away(self, stage: FinishedStage, make_ctx: Any) -> None:
        assert stage.on_enter(_item(), make_ctx()) is None

    def test_cleanup_failure_logged_non_fatal(
        self,
        stage: FinishedStage,
        make_ctx: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        item = _item(worktree="/wt/issue-42", state="CLEANUP")

        with caplog.at_level(logging.WARNING):
            stage.on_job_done(item, JobResult(ok=False, error="dirty tree"), make_ctx())

        assert any("cleanup failed" in record.message for record in caplog.records)

    def test_cleanup_success_logs_nothing(
        self,
        stage: FinishedStage,
        make_ctx: Any,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        with caplog.at_level(logging.WARNING):
            stage.on_job_done(_item(state="CLEANUP"), JobResult(ok=True), make_ctx())

        assert caplog.records == []


def test_invalid_terminal_reference_preserves_reservation_and_records_failure(
    stage: FinishedStage, ledger: list[ItemResult], make_ctx: Any
) -> None:
    """Missing terminal evidence cannot release a reserved branch."""
    item = _item(state="RECORD", passed=True)
    item.branch = "reserved"
    item.payload.update(
        source_workspace_preserve=True,
        source_workspace_terminal=None,
    )
    reservation = {"branch": "reserved", "base_sha": "a" * 40}
    item.payload[DIRECT_SCOPE_RESERVATION_KEY] = reservation
    stage.step(item, make_ctx())
    assert not ledger[0].passed
    assert ledger[0].reason.startswith("source_workspace_recovery_receipt_invalid:")
    item.state = "CLEANUP"
    result = stage.step(item, make_ctx())
    assert isinstance(result, Continue)
    assert result.next_state == "DONE"
    assert "_direct_scope_reservation_release_attempted" not in item.payload
    assert item.payload[DIRECT_SCOPE_RESERVATION_KEY] == reservation


def test_ledger_reason_carries_the_named_uncommitted_work(
    tmp_path: Path,
    stage: FinishedStage,
    ledger: list[ItemResult],
    make_ctx: Any,
) -> None:
    """The recorded reason names the work the stranded lane holds."""
    from hephaestus.git.source_worktree import (
        SourceWorkspaceTerminalView,
        normalize_source_workspace_creation_failure,
    )

    action = (
        "Preserve /state/42-impl and its records. Obtain valid ownership evidence. "
        "It holds 1 uncommitted change: M kept-work.py."
    )
    item = _item(state="RECORD")
    item.payload["source_workspace_preserve"] = True
    item.payload["source_workspace_terminal"] = {
        "identity": "42-impl-terminal.json",
        "content_sha256": "b" * 64,
    }
    view = SourceWorkspaceTerminalView(
        phase="unproven_legacy",
        outcome="manual_recovery_required",
        cause="source_workspace_recovery_receipt_invalid",
        action=action,
        path=tmp_path / "42-impl",
        requested_branch=None,
        requested_base_sha=None,
        creation_failure=normalize_source_workspace_creation_failure(None),
    )
    with patch.object(finished_module, "SourceWorkspaceManager") as manager:
        manager.return_value.read_terminal_failure.return_value = view
        stage.step(item, make_ctx(org="acme", paths=SimpleNamespace(repo_root=tmp_path)))

    assert ledger[0].reason == (
        f"source_workspace_recovery_receipt_invalid: {action} creation_failure=unknown"
    )


@pytest.mark.parametrize("failure", ["none", "read", "constructor"])
@pytest.mark.parametrize(
    "category",
    [
        "unknown",
        "remote_refresh",
        "writer_transition",
        "worktree_create",
        "writer_ownership",
        "writer_receipt",
        "post_create_preparation",
        None,
        "private category probe",
        7,
        "invalid_object",
    ],
)
def test_terminal_wave_and_ledger_use_same_validated_result(
    tmp_path: Path,
    stage: FinishedStage,
    ledger: list[ItemResult],
    make_ctx: Any,
    failure: str,
    category: object,
) -> None:
    """Both stores receive the result from the manager evidence check."""
    from hephaestus.git.source_worktree import (
        SourceWorkspaceError,
        SourceWorkspaceTerminalView,
        normalize_source_workspace_creation_failure,
    )

    store = IssueWaveStore(tmp_path, "acme", "hephaestus")
    lease = store.seal_selection(store.plan_admission("a" * 40, 1), [42])
    item = _item(state="RECORD")
    item.repo = "hephaestus"
    item.branch = "42-auto"
    reservation = {"branch": "42-auto", "base_sha": "a" * 40}
    item.payload[DIRECT_SCOPE_RESERVATION_KEY] = reservation
    item.payload[WAVE_LEASE_PAYLOAD] = lease
    item.payload["source_workspace_preserve"] = True
    safe = (
        category
        if isinstance(category, str)
        and category not in {"private category probe", "invalid_object"}
        else "unknown"
    )
    if category == "invalid_object":
        category = MagicMock()
        category.configure_mock(
            **{"__str__.side_effect": AssertionError("arbitrary conversion is forbidden")}
        )
    if category is not None:
        item.payload["source_workspace_creation_failure"] = category
    item.payload["source_workspace_terminal"] = {
        "identity": "42-impl-terminal.json",
        "content_sha256": "b" * 64,
    }
    ctx = make_ctx(org="acme", paths=SimpleNamespace(repo_root=tmp_path))
    view = SourceWorkspaceTerminalView(
        phase="successor_created",
        outcome="incomplete",
        cause="source_workspace_transition_incomplete",
        action="Retry the same request.",
        path=tmp_path / "absent-writer",
        requested_branch="42-auto",
        requested_base_sha="a" * 40,
        creation_failure=normalize_source_workspace_creation_failure(category),
    )
    private = "https://user:credential-probe@example.invalid ENV_PROBE=secret /private/probe"
    with patch.object(finished_module, "SourceWorkspaceManager") as manager:
        read = manager.return_value.read_terminal_failure
        if failure == "none":
            read.return_value = view
        elif failure == "constructor":
            manager.side_effect = RuntimeError(private)
        else:
            read.side_effect = SourceWorkspaceError(private)
        stage.step(item, ctx)
    checkpoint = store.load()
    assert checkpoint is not None
    outcome = checkpoint.current_wave.outcomes[0]
    assert outcome.reason == ledger[0].reason
    assert outcome.passed is ledger[0].passed is False
    expected = view.cause if failure == "none" else "source_workspace_recovery_receipt_invalid"
    assert outcome.reason.startswith(expected + ":")
    item.state = "CLEANUP"
    result = stage.step(item, ctx)
    assert isinstance(result, Continue) and result.next_state == "DONE"
    assert item.payload[DIRECT_SCOPE_RESERVATION_KEY] == reservation
    assert "_direct_scope_reservation_release_attempted" not in item.payload
    assert "private category probe" not in outcome.reason
    for sentinel in ("credential-probe", "ENV_PROBE", "/private/probe"):
        assert sentinel not in outcome.reason
    assert f"creation_failure={safe}" in outcome.reason


def test_terminal_evidence_restores_creation_failure_without_item_payload(
    tmp_path: Path,
    stage: FinishedStage,
    ledger: list[ItemResult],
    make_ctx: Any,
) -> None:
    """Validated terminal evidence supplies a missing worker failure category."""
    from hephaestus.git.source_worktree import (
        SourceWorkspaceCreationFailure,
        SourceWorkspaceTerminalView,
    )

    item = _item(state="RECORD")
    item.payload["source_workspace_preserve"] = True
    item.payload["source_workspace_terminal"] = {
        "identity": "42-impl-terminal.json",
        "content_sha256": "b" * 64,
    }
    view = SourceWorkspaceTerminalView(
        phase="successor_created",
        outcome="incomplete",
        cause="source_workspace_transition_incomplete",
        action="Retry the same request.",
        path=tmp_path / "absent-writer",
        requested_branch="42-auto",
        requested_base_sha="a" * 40,
        creation_failure=SourceWorkspaceCreationFailure.WRITER_RECEIPT,
    )
    ctx = make_ctx(paths=SimpleNamespace(repo_root=tmp_path))
    with patch.object(finished_module, "SourceWorkspaceManager") as manager:
        manager.return_value.read_terminal_failure.return_value = view
        stage.step(item, ctx)

    assert ledger[0].reason.endswith("creation_failure=writer_receipt")


@pytest.mark.precommit
def test_terminal_recovery_does_not_create_state_inside_intake(
    tmp_path: Path, stage: FinishedStage, make_ctx: Any
) -> None:
    """Invalid terminal evidence must leave the intake checkout unchanged."""
    from tests.unit.automation.test_repo_intake import _make_repository, _manager

    caller, remote = _make_repository(tmp_path)
    intake = _manager(caller, remote).prepare()
    item = _item(state="RECORD")
    item.repo = "repo"
    item.payload["source_workspace_preserve"] = True
    item.payload["source_workspace_terminal"] = {
        "identity": "42-impl-terminal.json",
        "content_sha256": "b" * 64,
    }
    ctx = make_ctx(paths=SimpleNamespace(repo_root=intake.path))

    stage.step(item, ctx)

    assert not (intake.path / "build").exists()


def test_completed_item_archives_and_prunes_opencode_sessions() -> None:
    """Terminal OpenCode sessions are exported, then removed from the database."""
    from hephaestus.automation.pipeline.stages.finished import FinishedStage

    item = _item()
    item.session_ids["implementer"] = "ses_opencode_1"
    item.session_selections["implementer"] = ("opencode", "model")
    item.session_ids["reviewer"] = "ses_opencode_2"
    item.session_selections["reviewer"] = ("opencode2", "model")
    item.session_ids["planner"] = "ses_claude"
    item.session_selections["planner"] = ("claude", "model")
    archived = Path("/home/.agent_brain/transcripts/ses_opencode_1.json")

    with patch(
        "hephaestus.automation.pipeline.stages.finished.finished.archive_and_prune_opencode_session",
        return_value=archived,
    ) as archive:
        FinishedStage._archive_agent_sessions(item)

    assert archive.call_count == 2
    assert sorted(call.args[0] for call in archive.call_args_list) == [
        "ses_opencode_1",
        "ses_opencode_2",
    ]
    # Only OpenCode identities are pruned; other providers keep their sessions.
    assert item.session_ids == {"planner": "ses_claude"}
    assert item.payload["archived_agent_transcripts"] == [
        {"session": "ses_opencode_1", "agent": "opencode", "path": str(archived)},
        {"session": "ses_opencode_2", "agent": "opencode2", "path": str(archived)},
    ]


def test_failed_opencode_export_keeps_the_session() -> None:
    """A session is retained when its transcript could not be preserved."""
    from hephaestus.automation.pipeline.stages.finished import FinishedStage

    item = _item()
    item.session_ids["implementer"] = "ses_opencode_1"
    item.session_selections["implementer"] = ("opencode", "model")

    with patch(
        "hephaestus.automation.pipeline.stages.finished.finished.archive_and_prune_opencode_session",
        return_value=None,
    ):
        FinishedStage._archive_agent_sessions(item)

    assert item.session_ids == {"implementer": "ses_opencode_1"}
    assert "archived_agent_transcripts" not in item.payload


def test_opencode_archive_runs_once_per_item() -> None:
    """The archive step is idempotent across repeated terminal visits."""
    from hephaestus.automation.pipeline.stages.finished import FinishedStage

    item = _item()
    item.session_ids["implementer"] = "ses_opencode_1"
    item.session_selections["implementer"] = ("opencode", "model")

    with patch(
        "hephaestus.automation.pipeline.stages.finished.finished.archive_and_prune_opencode_session",
        return_value=None,
    ) as archive:
        FinishedStage._archive_agent_sessions(item)
        FinishedStage._archive_agent_sessions(item)

    assert archive.call_count == 1


def test_failed_writer_receipt_preserves_worktree_and_terminal_reason(
    stage: FinishedStage,
    ledger: list[ItemResult],
    preserved: list[tuple[str, int, str]],
    make_ctx: Any,
) -> None:
    """Run the accepted failed-writer recording and cleanup contract."""
    TestCleanup().test_failed_writer_receipt_preserves_worktree_and_terminal_reason(
        stage, ledger, preserved, make_ctx
    )
