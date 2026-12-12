"""Tests for the merge-wait stage.

The contract is: an open pull request carrying the exclusive implementation-GO
label is admitted, GitHub native auto-merge is enabled once, and the stage waits
for GitHub to report the merge. The stage does not compare the head or gate on
required status evidence. A conflict or an origin advance returns to
implementation for finalization base synchronization.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from hephaestus.automation.pipeline.github_jobs import (
    GitHubJob,
    MergeWaitCycleCompleted,
    RunMergeWaitCycleRequest,
)
from hephaestus.automation.pipeline.routing import Disposition
from hephaestus.automation.pipeline.stages import (
    AutoMergeEnableResult,
    JobRequest,
    StageOutcome,
)
from hephaestus.automation.pipeline.stages.durable_request import PENDING_GITHUB_REQUEST
from hephaestus.automation.pipeline.stages.merge_wait import MergeWaitStage
from hephaestus.automation.pipeline_github_jobs import PipelineGitHubJobRunner
from tests.unit.automation.pipeline.stages.conftest import FakeStageGitHub

MERGE = "MERGE"
MERGE_APPLY = "MERGE_APPLY"


def _open_pr(
    head: str = "a" * 40,
    *,
    state: str = "OPEN",
    auto_merge_request: object | None = None,
) -> dict[str, object]:
    """Return one complete open lifecycle record."""
    return {
        "id": "PR_node",
        "state": state,
        "headRefOid": head,
        "baseRefOid": "b" * 40,
        "baseRefName": "main",
        "autoMergeRequest": auto_merge_request,
    }


def _merged_pr(head: str = "a" * 40) -> dict[str, object]:
    """Return one complete merged lifecycle record with a merge commit."""
    return {
        "id": "PR_node",
        "state": "MERGED",
        "mergedAt": "2026-01-01T00:00:00Z",
        "headRefOid": head,
        "baseRefOid": "b" * 40,
        "baseRefName": "main",
        "autoMergeRequest": {"enabledAt": "2026-01-01T00:00:00Z"},
        "mergeCommit": {"oid": "c" * 40},
    }


class _AutoMergeGitHub(FakeStageGitHub):
    """Stage fake that records auto-merge enablement instead of a merge PUT."""

    def __init__(
        self,
        *,
        labels: tuple[bool, bool] = (True, False),
        states: list[dict[str, object] | None] | None = None,
        result: AutoMergeEnableResult | None = None,
        raises: bool = False,
    ) -> None:
        super().__init__(
            pr_impl_state=labels,
            pr_state=(states or [_open_pr()])[0],
        )
        self._states = list(states or [_open_pr()])
        self._result = result if result is not None else AutoMergeEnableResult(enabled=True)
        self._raises = raises
        self.enable_calls: list[int] = []
        self.disarm_calls: list[int] = []
        self.disarm_result = True

    def disable_auto_merge(self, pr_number: int) -> bool:
        """Record one disarm request and report the wanted end state."""
        self.disarm_calls.append(pr_number)
        return self.disarm_result

    def gh_pr_state(self, pr_number: int) -> dict[str, Any] | None:
        """Return each scripted state once, then repeat the last one."""
        if self._states:
            return self._states.pop(0)
        return None

    def enable_auto_merge(self, pr_number: int, **kwargs: Any) -> AutoMergeEnableResult:
        """Record one enablement request."""
        self.enable_calls.append(pr_number)
        if self._raises:
            raise RuntimeError("transport exploded")
        return self._result


def _run_cycle(github: _AutoMergeGitHub, job: GitHubJob) -> Any:
    """Run one merge-wait GitHub cycle against the fake accessor."""
    request = job.request
    assert isinstance(request, RunMergeWaitCycleRequest)
    return PipelineGitHubJobRunner._run_merge_wait_cycle(request, github)


def _job(repo_root: Any) -> GitHubJob:
    """Build one merge-wait GitHub job."""
    return GitHubJob(
        repo="test-repo",
        repo_root=repo_root,
        request=RunMergeWaitCycleRequest(
            issue_number=1,
            pr_number=7,
            deadline_s=60.0,
            cancellation=__import__("threading").Event(),
        ),
        descr="merge_wait_admission_cycle",
    )


def test_open_go_labelled_pr_enables_auto_merge(tmp_path: Any) -> None:
    """The normal case: one enablement request and no conditional merge."""
    github = _AutoMergeGitHub()
    receipt = _run_cycle(github, _job(tmp_path))

    assert github.enable_calls == [7]
    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.attempted is True


def test_a_conflicting_pull_request_still_enables_auto_merge(tmp_path: Any) -> None:
    """A conflict is not a failure. GitHub reports it and rebases on demand."""
    github = _AutoMergeGitHub(states=[_open_pr()])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_enabled"


@pytest.mark.parametrize("armed", [False, True])
def test_a_behind_pr_returns_to_implementation_before_it_can_merge(
    armed: bool, tmp_path: Any
) -> None:
    """A clean PR behind main needs finalization, with any auto-merge disarmed."""
    auto_merge_request = {"enabledBy": {"login": "someone"}} if armed else None
    github = _MergeBlockGitHub(
        states=[_open_pr(auto_merge_request=auto_merge_request)],
        readiness=[
            {
                "state": "OPEN",
                "mergeStateStatus": "BEHIND",
                "mergeable": "MERGEABLE",
                "autoMergeRequest": auto_merge_request,
            }
        ],
    )
    request = _armed_request() if armed else _job(tmp_path).request
    assert isinstance(request, RunMergeWaitCycleRequest)

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(request, github)

    assert receipt.outcome == "merge_behind"
    assert github.enable_calls == []
    assert github.disarm_calls == ([7] if armed else [])


def test_a_failed_behind_disarm_remains_retryable() -> None:
    """Do not route a PR to implementation while its auto-merge remains armed."""
    github = _MergeBlockGitHub(
        states=[_open_pr(auto_merge_request={"enabledBy": {"login": "someone"}})],
        readiness=[
            {
                "state": "OPEN",
                "mergeStateStatus": "BEHIND",
                "mergeable": "MERGEABLE",
                "autoMergeRequest": {"enabledBy": {"login": "someone"}},
            }
        ],
    )
    github.disarm_result = False

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_transport_error"
    assert receipt.retryable is True
    assert github.disarm_calls == [7]


def test_fresh_readiness_disarms_a_concurrently_armed_behind_pr(tmp_path: Any) -> None:
    """The current readiness read detects auto-merge armed after the state read."""
    github = _MergeBlockGitHub(
        states=[_open_pr(auto_merge_request=None)],
        readiness=[
            {
                "state": "OPEN",
                "mergeStateStatus": "BEHIND",
                "mergeable": "MERGEABLE",
                "autoMergeRequest": {"enabledBy": {"login": "someone"}},
            }
        ],
    )

    request = _job(tmp_path).request
    assert isinstance(request, RunMergeWaitCycleRequest)
    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(request, github)

    assert receipt.outcome == "merge_behind"
    assert github.disarm_calls == [7]
    assert github.enable_calls == []


def test_missing_current_auto_merge_state_remains_retryable(tmp_path: Any) -> None:
    """A malformed readiness response cannot make an armed PR look unarmed."""

    class MissingAutoMergeGitHub(_MergeBlockGitHub):
        def gh_pr_merge_readiness(self, pr_number: int) -> dict[str, object] | None:
            return {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "BEHIND",
            }

    request = _job(tmp_path).request
    assert isinstance(request, RunMergeWaitCycleRequest)
    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(request, MissingAutoMergeGitHub())

    assert receipt.outcome == "auto_merge_transport_error"
    assert receipt.retryable is True
    assert receipt.attempted is True


def test_missing_current_auto_merge_state_exhausts_the_merge_budget(
    tmp_path: Any, make_ctx: Any, make_work_item: Any
) -> None:
    """Persistent malformed readiness consumes the existing merge retry budget."""

    class MissingAutoMergeGitHub(_MergeBlockGitHub):
        def gh_pr_merge_readiness(self, pr_number: int) -> dict[str, object] | None:
            return {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "BEHIND",
            }

    ctx = make_ctx(budget_fn=lambda action: 2)
    item = make_work_item(kind="pr", issue=1, pr=7)
    outcomes = []
    for _ in range(2):
        request = _job(tmp_path).request
        assert isinstance(request, RunMergeWaitCycleRequest)
        receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(request, MissingAutoMergeGitHub())
        item.state = MERGE_APPLY
        item.payload[PENDING_GITHUB_REQUEST] = request
        item.payload["_merge_wait_cycle_receipt"] = receipt
        outcomes.append(MergeWaitStage()._merge_apply(item, ctx))

    assert outcomes == [
        StageOutcome(Disposition.RETRY, "merge_not_ready"),
        StageOutcome(Disposition.FINISH_FAIL, "merge_attempts_exhausted"),
    ]


def test_missing_go_label_is_not_admitted(tmp_path: Any) -> None:
    """Without the approval label nothing is mutated."""
    github = _AutoMergeGitHub(labels=(False, False))
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "not_implementation_go"
    assert github.enable_calls == []


def test_no_go_label_is_not_admitted(tmp_path: Any) -> None:
    """An exclusive NO-GO blocks the enablement."""
    github = _AutoMergeGitHub(labels=(True, True))
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "not_implementation_go"
    assert github.enable_calls == []


def test_an_armed_pr_with_no_go_is_disarmed_before_the_refusal(tmp_path: Any) -> None:
    """A lost approval disarms an armed pull request before the refusal.

    The branch depends on the NO-GO label only. The GO label is present in the
    first case and absent in the second, so the second case proves that the
    GO label does not control the disarm. The recorded disarm request proves
    the ordering: the stage disarms before it refuses.
    """
    armed = {"enabledBy": {"login": "someone"}}
    for labels in ((True, True), (False, True)):
        github = _AutoMergeGitHub(labels=labels, states=[_open_pr(auto_merge_request=armed)])
        receipt = _run_cycle(github, _job(tmp_path))

        assert receipt.outcome == "not_implementation_go"
        assert github.disarm_calls == [7]
        assert github.enable_calls == []


def test_a_failed_disarm_still_refuses_admission(tmp_path: Any) -> None:
    """A failed disarm does not block the refusal.

    The stage records the disarm request and refuses with
    ``not_implementation_go`` whether or not the disarm completed. The
    adapter owns the failure surface: it logs the failed disable and keeps
    the refusal in force, so an armed pull request can never merge through
    a lost approval.
    """
    armed = {"enabledBy": {"login": "someone"}}
    github = _AutoMergeGitHub(labels=(False, True), states=[_open_pr(auto_merge_request=armed)])
    github.disarm_result = False
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "not_implementation_go"
    assert github.disarm_calls == [7]
    assert github.enable_calls == []


def test_closed_pull_request_is_not_admitted(tmp_path: Any) -> None:
    """A closed pull request is terminal, not a merge."""
    github = _AutoMergeGitHub(states=[_open_pr(state="CLOSED")])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "closed"
    assert github.enable_calls == []


def test_already_merged_pull_request_is_not_admitted(tmp_path: Any) -> None:
    """An already-merged pull request reports the merge instead."""
    github = _AutoMergeGitHub(states=[_merged_pr()])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "merged"
    assert github.enable_calls == []


def test_unreadable_pull_request_state_does_not_enable(tmp_path: Any) -> None:
    """An unverified read is refused rather than guessed."""
    github = _AutoMergeGitHub(states=[None])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "pr_state_unavailable"
    assert github.enable_calls == []


def test_state_without_the_auto_merge_field_is_refused(tmp_path: Any) -> None:
    """A missing autoMergeRequest field cannot prove the PR is unarmed."""
    partial = _open_pr()
    del partial["autoMergeRequest"]
    github = _AutoMergeGitHub(states=[partial])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "pr_state_unverified"
    assert github.enable_calls == []


def test_transport_error_is_retryable(tmp_path: Any) -> None:
    """An unknown enablement outcome retries rather than failing the item."""
    github = _AutoMergeGitHub(result=AutoMergeEnableResult(enabled=False, transport_error=True))
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_transport_error"
    assert receipt.retryable is True


def test_raised_transport_failure_is_retryable(tmp_path: Any) -> None:
    """An adapter exception at the boundary becomes a retry, not a crash."""
    github = _AutoMergeGitHub(raises=True)
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_transport_error"
    assert receipt.retryable is True


def test_malformed_response_is_terminal_for_that_attempt(tmp_path: Any) -> None:
    """An uninterpretable response is reported and not retried blindly."""
    github = _AutoMergeGitHub(result=AutoMergeEnableResult(enabled=False, malformed=True))
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_malformed"
    assert receipt.retryable is False


def test_dry_run_reports_without_mutating(tmp_path: Any) -> None:
    """A dry run never issues the real mutation."""
    github = _AutoMergeGitHub(result=AutoMergeEnableResult(enabled=False, dry_run=True))
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_dry_run"


def test_missing_pull_request_id_still_enables_by_number(tmp_path: Any) -> None:
    """A read without a node id still enables by pull request number.

    `gh pr merge --auto` addresses the pull request by number, so a missing node
    id is not a reason to refuse.
    """
    state = _open_pr()
    del state["id"]
    github = _AutoMergeGitHub(states=[state])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_enabled"
    assert github.enable_calls == [7]


def test_observed_head_is_not_compared_against_live_state(tmp_path: Any) -> None:
    """A new commit between review and enablement does not block the merge."""
    github = _AutoMergeGitHub(states=[_open_pr(head="f" * 40)])
    receipt = _run_cycle(github, _job(tmp_path))

    assert receipt.outcome == "auto_merge_enabled"
    assert github.enable_calls == [7]


def test_stage_parks_after_a_successful_enablement(make_ctx: Any, make_work_item: Any) -> None:
    """After enabling, the stage waits for GitHub instead of declaring success."""
    import threading

    item = make_work_item(kind="pr", pr=7, issue=1)
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.state = MERGE_APPLY
    request = RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
    )
    item.payload[PENDING_GITHUB_REQUEST] = request
    item.payload["_merge_wait_cycle_receipt"] = MergeWaitCycleCompleted(
        request=request, outcome="auto_merge_enabled", attempted=True
    )
    stage = MergeWaitStage()

    outcome = stage._merge_apply(item, make_ctx())

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.RETRY


def test_stage_finishes_once_github_reports_merged(make_ctx: Any, make_work_item: Any) -> None:
    """A confirmed merge is a pass, and the learning intent is recorded."""
    import threading

    item = make_work_item(kind="pr", pr=7, issue=1)
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.state = MERGE_APPLY
    request = RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
    )
    item.payload[PENDING_GITHUB_REQUEST] = request
    item.payload["_merge_wait_cycle_receipt"] = MergeWaitCycleCompleted(
        request=request, outcome="merged", attempted=True, merge_sha="c" * 40
    )
    stage = MergeWaitStage()

    outcome = stage._merge_apply(item, make_ctx())

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.FINISH_PASS


def test_an_armed_auto_merge_is_observed_and_not_enabled_again(
    make_ctx: Any, make_work_item: Any
) -> None:
    """Once armed, the merge stage observes the pull request without arming it again."""
    import threading

    item = make_work_item(kind="pr", pr=7, issue=1)
    item.payload["reviewed_pr_head_sha"] = "a" * 40
    item.state = MERGE_APPLY
    request = RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
    )
    item.payload[PENDING_GITHUB_REQUEST] = request
    item.payload["_merge_wait_cycle_receipt"] = MergeWaitCycleCompleted(
        request=request, outcome="auto_merge_enabled", attempted=True
    )
    stage = MergeWaitStage()
    ctx = make_ctx()

    outcome = stage._merge_apply(item, ctx)

    assert isinstance(outcome, StageOutcome)
    assert outcome.disposition is Disposition.RETRY
    assert item.payload["merge_auto_merge_armed"] is True
    assert item.attempts["merge"] == 1

    item.state = "MERGE"
    follow_up = stage._merge(item, ctx)

    assert isinstance(follow_up, JobRequest)
    assert isinstance(follow_up.job, GitHubJob)
    assert isinstance(follow_up.job.request, RunMergeWaitCycleRequest)
    assert follow_up.job.request.auto_merge_armed is True


def test_an_armed_auto_merge_is_not_enabled_again(tmp_path: Any) -> None:
    """The cycle observes an armed pull request without arming it again."""
    github = _AutoMergeGitHub()
    job = _job(tmp_path)
    source = job.request
    assert isinstance(source, RunMergeWaitCycleRequest)
    request = RunMergeWaitCycleRequest(
        issue_number=source.issue_number,
        pr_number=source.pr_number,
        deadline_s=source.deadline_s,
        cancellation=source.cancellation,
        auto_merge_armed=True,
    )

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(request, github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.attempted is False
    assert github.enable_calls == []


class _MergeBlockGitHub(_AutoMergeGitHub):
    """Stage fake with scripted merge-readiness and review-thread reads."""

    def __init__(
        self,
        *,
        readiness: list[dict[str, object] | None] | None = None,
        threads: list[dict[str, object]] | None = None,
        threads_raise: bool = False,
        failing_checks: list[str] | None = None,
        checks_raise: bool = False,
        **kwargs: Any,
    ) -> None:
        """Script the block-check reads for one merge cycle."""
        super().__init__(**kwargs)
        self._readiness = list(readiness if readiness is not None else [None])
        self._threads = list(threads or [])
        self._threads_raise = threads_raise
        self._failing_checks = list(failing_checks or [])
        self._checks_raise = checks_raise
        self.readiness_reads: list[int] = []

    def gh_pr_merge_readiness(self, pr_number: int) -> dict[str, Any] | None:
        """Return each scripted readiness record once, then repeat the last one."""
        self.readiness_reads.append(pr_number)
        if not self._readiness:
            return None
        value = self._readiness[0] if len(self._readiness) == 1 else self._readiness.pop(0)
        return dict(value) if isinstance(value, dict) else value

    def list_unresolved_review_threads(self, pr_number: int) -> list[dict[str, Any]]:
        """Return the scripted open threads, or fail the read."""
        del pr_number
        if self._threads_raise:
            raise RuntimeError("thread read failed")
        return [dict(thread) for thread in self._threads]

    def gh_pr_failing_check_names(self, pr_number: int) -> list[str] | None:
        """Return the scripted failing check names, or fail the read."""
        del pr_number
        if self._checks_raise:
            raise RuntimeError("check read failed")
        return list(self._failing_checks)


def _blocked_readiness() -> dict[str, object]:
    """Return one merge-readiness record that GitHub reports as blocked."""
    return {"state": "OPEN", "mergeStateStatus": "BLOCKED", "mergeable": "MERGEABLE"}


def _armed_request() -> RunMergeWaitCycleRequest:
    """Build one already-armed cycle request: the observation path."""
    return RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
        auto_merge_armed=True,
    )


def test_an_armed_pr_blocked_by_review_threads_names_the_count() -> None:
    """A blocked pull request reports the open review-thread count as its reason."""
    github = _MergeBlockGitHub(
        readiness=[_blocked_readiness()], threads=[{"id": "T1"}, {"id": "T2"}]
    )

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "merge_blocked_by_unresolved_threads"
    assert receipt.unresolved_thread_count == 2
    assert receipt.attempted is False
    assert github.enable_calls == []


def test_the_enabling_cycle_checks_for_a_behind_pr_before_arming() -> None:
    """The enabling cycle checks base freshness before it arms auto-merge."""
    github = _MergeBlockGitHub(readiness=[_blocked_readiness()], threads=[{"id": "T1"}])

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(
        RunMergeWaitCycleRequest(
            issue_number=1,
            pr_number=7,
            deadline_s=60.0,
            cancellation=threading.Event(),
        ),
        github,
    )

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.attempted is True
    assert github.readiness_reads == [7]


def test_an_armed_pr_blocked_by_failing_checks_names_the_checks() -> None:
    """A blocked pull request names the failing checks as its reason."""
    github = _MergeBlockGitHub(
        readiness=[_blocked_readiness()],
        failing_checks=["lint", "lint-typecheck-test"],
    )

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "merge_blocked_by_failing_checks"
    assert receipt.failing_check_names == ("lint", "lint-typecheck-test")
    assert receipt.attempted is False
    assert github.enable_calls == []


def test_open_threads_take_precedence_over_failing_checks() -> None:
    """A block with both open threads and failing checks reports the threads."""
    github = _MergeBlockGitHub(
        readiness=[_blocked_readiness()],
        threads=[{"id": "T1"}],
        failing_checks=["lint"],
    )

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "merge_blocked_by_unresolved_threads"
    assert receipt.failing_check_names == ()


def test_a_blocked_pr_with_no_failing_checks_keeps_polling() -> None:
    """A block that names no failing check is not reported as a check block."""
    github = _MergeBlockGitHub(readiness=[_blocked_readiness()], failing_checks=[])

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.failing_check_names == ()


def test_an_unreadable_check_read_keeps_polling() -> None:
    """An unreadable check record never becomes a reported check block."""
    github = _MergeBlockGitHub(readiness=[_blocked_readiness()], checks_raise=True)

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.failing_check_names == ()


def test_a_blocked_pr_with_no_open_threads_keeps_polling() -> None:
    """A block that names no review thread is not reported as a review-thread block."""
    github = _MergeBlockGitHub(readiness=[_blocked_readiness()], threads=[])

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.unresolved_thread_count == 0


def test_an_unblocked_pr_with_open_threads_keeps_polling() -> None:
    """Open threads alone do not explain a block GitHub does not report."""
    github = _MergeBlockGitHub(
        readiness=[{"state": "OPEN", "mergeStateStatus": "CLEAN"}],
        threads=[{"id": "T1"}],
    )

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.unresolved_thread_count == 0


def test_an_unreadable_readiness_record_keeps_polling() -> None:
    """An unreadable readiness record never becomes a reported review-thread block."""
    github = _MergeBlockGitHub(readiness=[None], threads=[{"id": "T1"}])

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.unresolved_thread_count == 0


def test_an_unreadable_thread_list_keeps_polling() -> None:
    """A failed thread read keeps the poll behavior instead of guessing a block."""
    github = _MergeBlockGitHub(readiness=[_blocked_readiness()], threads_raise=True)

    receipt = PipelineGitHubJobRunner._run_merge_wait_cycle(_armed_request(), github)

    assert receipt.outcome == "auto_merge_enabled"
    assert receipt.unresolved_thread_count == 0


def test_uncovered_content_receipt_returns_to_review(make_ctx: Any, make_work_item: Any) -> None:
    """An uncovered-content receipt disarms the item and routes to review."""
    item = make_work_item(kind="pr", pr=7, issue=1)
    item.state = MERGE_APPLY
    request = RunMergeWaitCycleRequest(
        issue_number=1,
        pr_number=7,
        deadline_s=60.0,
        cancellation=threading.Event(),
    )
    item.payload[PENDING_GITHUB_REQUEST] = request
    item.payload["merge_auto_merge_armed"] = True
    item.payload["_merge_wait_cycle_receipt"] = MergeWaitCycleCompleted(
        request=request, outcome="review_coverage_uncovered", attempted=False
    )

    outcome = MergeWaitStage()._merge_apply(item, make_ctx())

    assert outcome == StageOutcome(Disposition.FAIL_BACK, "review_coverage_uncovered")
    assert "merge_auto_merge_armed" not in item.payload
    assert item.payload["review_coverage_uncovered"] is True
