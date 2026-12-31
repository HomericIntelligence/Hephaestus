"""Production dispatcher for closed worker-owned GitHub operations."""

from __future__ import annotations

import hashlib
import logging
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import CancelledError
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event
from typing import Any

from hephaestus.automation.artifact_backends import build_backend_stores
from hephaestus.automation.artifact_journal import ArtifactJournal
from hephaestus.automation.artifact_store import (
    FindingDecision,
    ReviewStore,
    collapse_findings,
    parse_review_decisions,
)
from hephaestus.automation.comment_identity import CommentAliasConflictError
from hephaestus.automation.current_plan import read_current_plan
from hephaestus.automation.operation_deadlines import operation_deadline_after
from hephaestus.automation.pipeline.admission import parse_publication_scope_files
from hephaestus.automation.pipeline.github_jobs import (
    ApplyPrReviewDecisionsRequest,
    CurrentPlanScopeRead,
    DecompositionChildLabelsApplied,
    DecompositionChildLabelsRequest,
    DecompositionChildrenCreated,
    DecompositionChildrenRequest,
    DecompositionParentTransitioned,
    DecompositionParentTransitionRequest,
    DirtyDirectPrStateRead,
    FrozenJson,
    GitHubJob,
    GitHubReceipt,
    InspectDirtyDirectPrStateRequest,
    InspectRebaseConflictRequest,
    MergeWaitCycleCompleted,
    PrReviewReconciled,
    RateBudgetRead,
    ReadCurrentPlanScopeRequest,
    ReadRateBudgetRequest,
    ReadRepositoryValidationCIRequest,
    RebaseConflictInspected,
    ReconcilePrReviewRequest,
    RepositoryValidationCIRead,
    RunMergeWaitCycleRequest,
)
from hephaestus.automation.pipeline.repository_validation import RepositoryValidationGap
from hephaestus.automation.pipeline.scope_retraction import is_safe_scope_retraction_path
from hephaestus.automation.pipeline.stage_github import StageGitHub
from hephaestus.automation.pipeline_github import PipelineGitHub
from hephaestus.automation.pipeline_github_reviews import render_review_body
from hephaestus.automation.pipeline_github_transport import rate_limit_remaining
from hephaestus.automation.review_anchors import place_findings
from hephaestus.automation.review_coverage_journal import ReviewCoverageJournal
from hephaestus.automation.review_journal import CommentJournalReadError, PlanDiscoveryStatus
from hephaestus.automation.review_source_capture import ReviewCoverageService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PipelineGitHubJobRunner:
    """Dispatch closed requests through a fresh repository-scoped accessor."""

    org: str
    dry_run: bool
    gh_timeout: int = 120
    repo_state_roots: Mapping[str, Path] = field(default_factory=dict)
    artifact_backend: str = "github-issue-comment"
    artifact_discussion_category: str = ""
    # Optional test seam: return whether the PR's current content is covered.
    # Production derives the decision from the private coverage journal and a
    # fresh content capture in the repository checkout.
    review_coverage_admission: Callable[[str, int], bool | None] | None = None

    def run(
        self,
        job: GitHubJob,
        *,
        shutdown: Event | None = None,
        deadline_s: float | None = None,
    ) -> GitHubReceipt:
        """Execute one request without sharing a coordinator/client instance."""
        if isinstance(
            job.request,
            (
                InspectDirtyDirectPrStateRequest,
                InspectRebaseConflictRequest,
                ReadCurrentPlanScopeRequest,
                ReadRepositoryValidationCIRequest,
            ),
        ) and (job.request.repository.casefold() != f"{self.org}/{job.repo}".casefold()):
            raise ValueError("dirty direct request repository does not match the runner")
        github = PipelineGitHub(
            self.org,
            repo=job.repo,
            dry_run=self.dry_run,
            repo_root=job.repo_root,
            gh_timeout=self.gh_timeout,
        )
        state_root = self.repo_state_roots.get(job.repo, job.repo_root)
        artifact_journal, review_store = build_backend_stores(
            github=github,
            org=self.org,
            repo=job.repo,
            backend=self.artifact_backend,
            state_root=state_root / "build" / ".automation-state",
            discussion_category=self.artifact_discussion_category,
            dry_run=self.dry_run,
        )
        request_deadline_s = (
            job.request.deadline_s
            if isinstance(
                job.request,
                (
                    ReconcilePrReviewRequest,
                    ApplyPrReviewDecisionsRequest,
                    ReadRateBudgetRequest,
                    ReadCurrentPlanScopeRequest,
                    ReadRepositoryValidationCIRequest,
                    RunMergeWaitCycleRequest,
                ),
            )
            else operation_deadline_after(self.gh_timeout)
        )
        operation_deadline_s = operation_deadline_after(self.gh_timeout)
        for bound in (deadline_s, request_deadline_s):
            if bound is not None:
                operation_deadline_s = min(operation_deadline_s, bound)
        try:
            with github.operation_deadline(operation_deadline_s, shutdown=shutdown):
                return self._run_request(
                    job,
                    github,
                    review_store=review_store,
                    artifact_journal=artifact_journal,
                )
        except (subprocess.TimeoutExpired, CancelledError) as error:
            if not isinstance(job.request, ReadRepositoryValidationCIRequest):
                raise
            reason = (
                "ci_request_deadline"
                if isinstance(error, subprocess.TimeoutExpired)
                else "ci_request_cancelled"
            )
            return RepositoryValidationCIRead(
                job.request, gaps=(RepositoryValidationGap("*", reason),)
            )

    @staticmethod
    def _inspect_rebase_conflict(
        request: InspectRebaseConflictRequest,
        github: StageGitHub,
    ) -> RebaseConflictInspected:
        """Bracket fresh GO and conflict reads with exact PR identity reads."""

        def identity_matches(state: object) -> bool:
            return isinstance(state, dict) and (
                state.get("state") == "OPEN"
                and state.get("headRefOid") == request.reviewed_head_sha
                and state.get("baseRefOid") == request.base_sha
                and state.get("baseRefName") == "main"
                and "autoMergeRequest" in state
                and state["autoMergeRequest"] is None
            )

        try:
            before = github.gh_pr_state(request.pr_number)
            if not identity_matches(before):
                return RebaseConflictInspected(request, False, "rebase PR identity changed")
            has_go, has_no_go = github.pr_has_implementation_state_label(request.pr_number)
            if not has_go or has_no_go:
                return RebaseConflictInspected(request, False, "rebase PR is not exclusive GO")
            readiness = github.gh_pr_merge_readiness(request.pr_number)
            if not isinstance(readiness, dict) or (
                readiness.get("state") != "OPEN"
                or readiness.get("headRefOid") != request.reviewed_head_sha
                or readiness.get("baseRefName") != "main"
                or "autoMergeRequest" not in readiness
                or readiness["autoMergeRequest"] is not None
                or not (
                    readiness.get("mergeable") == "CONFLICTING"
                    or readiness.get("mergeStateStatus") in {"DIRTY", "CONFLICTING"}
                    or (
                        readiness.get("mergeable") == "MERGEABLE"
                        and readiness.get("mergeStateStatus") == "BEHIND"
                    )
                )
            ):
                return RebaseConflictInspected(request, False, "rebase conflict is not confirmed")
            after = github.gh_pr_state(request.pr_number)
            if not identity_matches(after):
                return RebaseConflictInspected(request, False, "rebase PR identity changed")
            final_go, final_no_go = github.pr_has_implementation_state_label(request.pr_number)
            if not final_go or final_no_go:
                return RebaseConflictInspected(request, False, "rebase PR is not exclusive GO")
        except Exception:
            return RebaseConflictInspected(request, False, "rebase live state is unavailable")
        return RebaseConflictInspected(request, True, "exact GO conflict confirmed")

    def _run_request(
        self,
        job: GitHubJob,
        github: PipelineGitHub,
        review_store: ReviewStore | None = None,
        artifact_journal: ArtifactJournal | None = None,
    ) -> GitHubReceipt:
        """Dispatch one closed request inside its operation deadline."""
        match job.request:
            case InspectRebaseConflictRequest():
                return self._inspect_rebase_conflict(job.request, github)
            case ReadCurrentPlanScopeRequest():
                return self._read_current_plan_scope(
                    job.request, artifact_journal if artifact_journal is not None else github
                )
            case ReadRepositoryValidationCIRequest():
                return github.read_repository_validation_ci(job.request)
            case ReadRateBudgetRequest():
                facts = rate_limit_remaining(call=github._deadline_gh_call)
                return RateBudgetRead(
                    request=job.request,
                    remaining=facts[0] if facts is not None else None,
                    reset_epoch=facts[1] if facts is not None else None,
                )
            case InspectDirtyDirectPrStateRequest():
                return _read_dirty_direct_state(
                    job.request,
                    github,
                    artifact_journal=artifact_journal,
                )
            case ReconcilePrReviewRequest():
                return self._reconcile_pr_review(job.request, github, review_store=review_store)
            case ApplyPrReviewDecisionsRequest():
                return self._apply_pr_review_decisions(
                    job.request, github, review_store=review_store
                )
            case RunMergeWaitCycleRequest():
                return self._run_merge_wait_cycle(
                    job.request,
                    github,
                    coverage=self._coverage_admission(job, github, review_store),
                )
            case DecompositionChildrenRequest():
                return _create_decomposition_children(
                    job.request, github, artifact_journal=artifact_journal
                )
            case DecompositionParentTransitionRequest():
                return _transition_decomposition_parent(
                    job.request, github, artifact_journal=artifact_journal
                )
            case DecompositionChildLabelsRequest():
                return _apply_decomposition_child_labels(job.request, github)
        # The match is closed: every closed request case returns above.
        raise AssertionError(f"unhandled request: {job.request!r}")

    def _coverage_admission(
        self,
        job: GitHubJob,
        github: Any,
        review_store: ReviewStore | None,
    ) -> bool | None:
        """Return whether the PR's current content is covered by a review.

        The check runs before any auto-merge mutation. An unavailable state
        read, capture, or canonical review returns ``False`` so the merge
        cannot arm. The record is the private journal; no label or new
        authority is consulted.
        """
        request = job.request
        if not isinstance(request, RunMergeWaitCycleRequest):
            return None
        if self.review_coverage_admission is not None:
            return self.review_coverage_admission(job.repo, request.pr_number)
        try:
            state = github.gh_pr_state(request.pr_number)
        except Exception:
            return False
        if not isinstance(state, dict):
            return False
        head = str(state.get("headRefOid") or "")
        base = str(state.get("baseRefOid") or "")
        base_branch = str(state.get("baseRefName") or "main")
        if not _is_full_sha(head) or not _is_full_sha(base):
            return False
        state_root = (
            self.repo_state_roots.get(job.repo, job.repo_root) / "build" / ".automation-state"
        )
        from hephaestus.automation.review_coverage import (
            UNCHANGED,
            thread_snapshot_digest,
        )

        service = ReviewCoverageService(
            journal=ReviewCoverageJournal(state_root),
            backend=self.artifact_backend,
            org=self.org,
            repo=job.repo,
        )
        record = service.read_record(request.pr_number)
        if record is None:
            return False
        try:
            threads = github.list_unresolved_review_threads(request.pr_number)
        except Exception:
            threads = []
        try:
            snapshot = service.capture(
                pr_number=request.pr_number,
                worktree=job.repo_root,
                base_object_id=base,
                head_object_id=head,
                base_branch=base_branch,
                open_threads_digest=thread_snapshot_digest(
                    threads if isinstance(threads, list) else []
                ),
            )
        except Exception:
            return False
        canonical_readable = True
        if review_store is not None:
            try:
                review_store.read_open(request.pr_number)
            except Exception:
                canonical_readable = False
        decision = service.decide(snapshot, canonical_readable=canonical_readable)
        return decision.decision == UNCHANGED

    @staticmethod
    def _read_current_plan_scope(
        request: ReadCurrentPlanScopeRequest, github: Any
    ) -> CurrentPlanScopeRead:
        """Return scope only after a complete current-plan read."""
        plan = read_current_plan(request.issue_number, github).plan
        if plan.status is PlanDiscoveryStatus.IDENTITY_CONFLICT:
            raise CommentAliasConflictError(plan.error or "plan identity conflict")
        if plan.status is PlanDiscoveryStatus.READ_ERROR:
            raise CommentJournalReadError(plan.error or "plan scope read failed")
        if plan.status is not PlanDiscoveryStatus.FOUND or plan.plan_text is None:
            raise ValueError("current plan scope is unavailable")
        declared = sorted(parse_publication_scope_files(plan.plan_text))
        usable = []
        for path in declared:
            if is_safe_scope_retraction_path(path):
                usable.append(path)
            else:
                logger.warning(
                    "plan scope for #%s declares an unusable path %r; ignoring it",
                    request.issue_number,
                    path,
                )
        return CurrentPlanScopeRead(
            request=request,
            paths=tuple(usable),
            plan_sha256=hashlib.sha256(plan.plan_text.encode("utf-8")).hexdigest(),
        )

    @staticmethod
    def _reconcile_pr_review(
        request: ReconcilePrReviewRequest,
        github: Any,
        review_store: ReviewStore | None = None,
    ) -> PrReviewReconciled:
        """Publish findings and read the selected review store back."""
        findings = request.findings.thaw()
        findings = findings if isinstance(findings, list) else []
        inline, body_only = place_findings(
            [finding for finding in findings if isinstance(finding, dict)],
            request.review_diff,
        )
        feedback = request.feedback.thaw()
        feedback = feedback if isinstance(feedback, dict) else {}
        resolved = set(request.resolved_thread_ids)
        decisions = [
            *(FindingDecision(thread_id=thread_id, resolved=True) for thread_id in resolved),
            *(
                FindingDecision(thread_id=thread_id, feedback=str(detail))
                for thread_id, detail in feedback.items()
                if thread_id not in resolved
            ),
        ]
        if review_store is None:
            from hephaestus.automation.artifact_store_github import GitHubReviewStore

            review_store = GitHubReviewStore(github)
            review_store.apply_decisions(request.pr_number, decisions)
            # Keep native publication payloads unchanged, including duplicates.
            if inline or body_only or request.summary:
                inline, body_only = PipelineGitHubJobRunner._post_review_with_fallback(
                    github, request.pr_number, inline, body_only, request.summary
                )
            stored = review_store.read_open(request.pr_number)
        else:
            stored = review_store.apply_decisions(request.pr_number, decisions)
            if inline or body_only or request.summary:
                placed, unplaced = collapse_findings(inline, body_only)
                stored = review_store.publish(
                    request.pr_number, placed, unplaced, summary=request.summary
                )
        unresolved = list(stored.unresolved_threads)
        return PrReviewReconciled(
            request=request,
            unresolved_threads=FrozenJson.snapshot(unresolved),
            body_only_findings=FrozenJson.snapshot(body_only),
            publication_id=f"{type(review_store).__name__}:{request.pr_number}",
        )

    @staticmethod
    def _post_review_with_fallback(
        github: Any,
        pr_number: int,
        inline: list[dict[str, Any]],
        body_only: list[dict[str, Any]],
        summary: str,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Post one review; on a moved inline anchor, demote every finding to the body.

        Returns:
            The final ``(inline, body_only)`` split. A demoted finding remains
            in ``body_only`` so the gate still sees it.

        Raises:
            ReviewBodyOverflowError: When the demoted body cannot hold every
                finding. The caller publishes nothing.

        """
        try:
            github.post_review(pr_number, inline, body_only, summary)
            return inline, body_only
        except subprocess.CalledProcessError as error:
            output = f"{error.stderr or ''}\n{error.stdout or ''}"
            if "422" not in output and "Unprocessable" not in output:
                raise
        demoted = [*inline, *body_only]
        render_review_body(summary, demoted)
        github.post_review(pr_number, [], demoted, summary)
        return [], demoted

    @staticmethod
    def _apply_pr_review_decisions(
        request: ApplyPrReviewDecisionsRequest,
        github: Any,
        review_store: ReviewStore | None = None,
    ) -> PrReviewReconciled:
        """Apply implementation decisions through host-owned storage operations."""
        if review_store is None:
            from hephaestus.automation.artifact_store_github import GitHubReviewStore

            review_store = GitHubReviewStore(github)
        raw_threads_value = request.remediation_threads.thaw()
        raw_threads = raw_threads_value if isinstance(raw_threads_value, list) else []
        allowed = {
            str(thread.get("finding_id") or thread.get("thread_id") or "").strip()
            for thread in raw_threads
            if isinstance(thread, dict)
        }
        decisions = parse_review_decisions(request.response, allowed - {""})
        stored = review_store.read_open(request.pr_number)
        open_ids = {
            str(value)
            for thread in (*stored.unresolved_threads, *stored.body_only_findings)
            for key in ("finding_id", "thread_id", "id")
            if isinstance((value := thread.get(key)), str) and value
        }
        pending = tuple(decision for decision in decisions if decision.thread_id in open_ids)
        if pending:
            stored = review_store.apply_decisions(request.pr_number, pending)
        return PrReviewReconciled(
            request=request,
            unresolved_threads=FrozenJson.snapshot(list(stored.unresolved_threads)),
            body_only_findings=FrozenJson.snapshot(list(stored.body_only_findings)),
        )

    @staticmethod
    def _run_merge_wait_cycle(  # noqa: C901
        request: RunMergeWaitCycleRequest,
        github: Any,
        *,
        coverage: bool | None = None,
    ) -> MergeWaitCycleCompleted:
        """Admit an open, GO-labelled pull request and enable native auto-merge."""
        terminal_merge_sha: str | None = None

        def complete(
            outcome: str,
            *,
            attempted: bool = False,
            can_retry: bool = False,
            merge_sha: str | None = None,
            unresolved_thread_count: int = 0,
            failing_check_names: tuple[str, ...] = (),
        ) -> MergeWaitCycleCompleted:
            return MergeWaitCycleCompleted(
                request=request,
                outcome=outcome,
                attempted=attempted,
                retryable=can_retry,
                merge_sha=merge_sha,
                unresolved_thread_count=unresolved_thread_count,
                failing_check_names=failing_check_names,
            )

        def terminal(state: object) -> str | None:
            if not isinstance(state, dict):
                return None
            lifecycle = str(state.get("state") or "").upper()
            if lifecycle == "MERGED" or state.get("mergedAt"):
                return "merged"
            if lifecycle == "CLOSED":
                return "closed"
            return None

        def merge_sha_from_state(state: object) -> str | None:
            """Return a validated server merge commit from terminal PR state."""
            merge_commit = state.get("mergeCommit") if isinstance(state, dict) else None
            merge_sha = merge_commit.get("oid") if isinstance(merge_commit, dict) else None
            if not isinstance(merge_sha, str):
                return None
            normalized = merge_sha.casefold()
            if len(normalized) not in (40, 64) or any(
                character not in "0123456789abcdef" for character in normalized
            ):
                return None
            return normalized

        def operation_boundary() -> str | None:
            if request.cancellation.is_set():
                return "merge_cycle_cancelled"
            return None

        def admit() -> dict[str, object] | str:
            """Admit an open pull request carrying the exclusive GO label.

            The head is deliberately not compared. The approval label is the
            contract, and GitHub merges whatever is current.
            """
            nonlocal terminal_merge_sha
            try:
                state = github.gh_pr_state(request.pr_number)
            except Exception:
                return "pr_state_unavailable"
            terminal_outcome = terminal(state)
            if terminal_outcome is not None:
                terminal_merge_sha = merge_sha_from_state(state)
                return terminal_outcome
            if state is None:
                return "pr_state_unavailable"
            if not isinstance(state, dict):
                return "pr_state_unverified"
            if state.get("state") != "OPEN" or "autoMergeRequest" not in state:
                return "pr_state_unverified"
            try:
                has_go, has_no_go = github.pr_has_implementation_state_label(request.pr_number)
            except Exception:
                return "implementation_state_unavailable"
            if has_no_go and state.get("autoMergeRequest") is not None:
                _disarm_auto_merge(github, request.pr_number)
            if not has_go or has_no_go:
                return "not_implementation_go"
            return state

        boundary = operation_boundary()
        if boundary is not None:
            return complete(boundary)
        state = admit()
        if isinstance(state, str):
            return complete(state, merge_sha=terminal_merge_sha)
        if coverage is False:
            # The current content is not covered by a readable canonical
            # review. Do not arm auto-merge. Disarm a host-armed request when
            # possible; a failed disarm stays retryable and fail-closed.
            armed = state.get("autoMergeRequest") is not None
            if armed and not _disarm_auto_merge(github, request.pr_number):
                return complete("auto_merge_transport_error", attempted=True, can_retry=True)
            return complete("review_coverage_uncovered", attempted=armed)
        try:
            readiness = github.gh_pr_merge_readiness(request.pr_number)
        except Exception:
            readiness = None
        if isinstance(readiness, dict) and readiness.get("mergeStateStatus") == "BEHIND":
            current_auto_merge = readiness.get("autoMergeRequest")
            if "autoMergeRequest" not in readiness or not isinstance(
                current_auto_merge, dict | None
            ):
                return complete("auto_merge_transport_error", attempted=True, can_retry=True)
            armed = (
                request.auto_merge_armed
                or state.get("autoMergeRequest") is not None
                or current_auto_merge is not None
            )
            if armed and not _disarm_auto_merge(github, request.pr_number):
                return complete("auto_merge_transport_error", attempted=True, can_retry=True)
            return complete("merge_behind", attempted=armed)
        if request.auto_merge_armed:
            # The auto-merge is already armed. Observe the pull request
            # without enabling it again. GitHub owns the merge from here.
            blocked_threads = _blocked_unresolved_review_thread_count(github, request.pr_number)
            if blocked_threads:
                # GitHub reports the pull request blocked and lists open review
                # threads. Name the count: the merge cannot happen until the
                # review loop returns decisions and the host applies replies and
                # resolves those threads.
                return complete(
                    "merge_blocked_by_unresolved_threads",
                    unresolved_thread_count=blocked_threads,
                )
            failing_checks = _blocked_failing_check_names(github, request.pr_number)
            if failing_checks:
                # GitHub reports the pull request blocked and names failing
                # required checks. No merge can happen until a commit drives
                # those checks green, so the item needs the implementation
                # stage rather than a wait that can never end.
                return complete(
                    "merge_blocked_by_failing_checks",
                    failing_check_names=failing_checks,
                )
            return complete("auto_merge_enabled", attempted=False)
        # The implementation-GO label is the whole merge contract. GitHub owns
        # everything after this: branch protection, the required checks, any merge
        # queue, and a rebase when the merge reports a real conflict. A
        # conflicting pull request is not a failure here; GitHub surfaces it.
        node_id = state.get("id")
        try:
            result = github.enable_auto_merge(
                request.pr_number,
                pull_request_id=node_id if isinstance(node_id, str) else None,
                deadline_s=request.deadline_s,
                cancellation=request.cancellation,
            )
        except Exception:
            return complete("auto_merge_transport_error", attempted=True, can_retry=True)
        if result.dry_run:
            return complete("auto_merge_dry_run", attempted=True)
        if result.enabled:
            # Auto-merge is armed. GitHub owns the merge and its required checks.
            return complete("auto_merge_enabled", attempted=True)
        if result.transport_error:
            return complete("auto_merge_transport_error", attempted=True, can_retry=True)
        if result.malformed:
            return complete("auto_merge_malformed", attempted=True)
        return complete("auto_merge_not_enabled", attempted=True, can_retry=True)


def _disarm_auto_merge(github: Any, pr_number: int) -> bool:
    """Disarm auto-merge, and report whether the host confirmed the state."""
    try:
        return bool(github.disable_auto_merge(pr_number))
    except Exception:
        return False


def _is_full_sha(value: str) -> bool:
    """Return whether one value is a full lowercase Git object ID."""
    normalized = value.casefold()
    return len(normalized) in (40, 64) and all(
        character in "0123456789abcdef" for character in normalized
    )


def _blocked_unresolved_review_thread_count(github: Any, pr_number: int) -> int:
    """Return the open review-thread count when GitHub reports the PR blocked.

    A failed read, a state other than ``BLOCKED``, or an empty thread list
    returns zero. The merge cycle then keeps its observe-and-poll behavior: an
    unreadable block is never reported as a review-thread block.
    """
    try:
        readiness = github.gh_pr_merge_readiness(pr_number)
        if not isinstance(readiness, dict) or readiness.get("mergeStateStatus") != "BLOCKED":
            return 0
        threads = github.list_unresolved_review_threads(pr_number)
    except Exception as error:
        logger.warning(
            "merge_wait: PR #%s: could not check the review-thread block (%s); "
            "continuing to poll the merge",
            pr_number,
            type(error).__name__,
        )
        return 0
    if not isinstance(threads, list):
        return 0
    return len(threads)


def _blocked_failing_check_names(github: Any, pr_number: int) -> tuple[str, ...]:
    """Return failing required-check names when GitHub reports the PR blocked.

    A failed read, a state other than ``BLOCKED``, or an empty list returns no
    names. The merge cycle then keeps its observe-and-poll behavior: an
    unreadable block is never reported as a failing required check.
    """
    try:
        readiness = github.gh_pr_merge_readiness(pr_number)
        if not isinstance(readiness, dict) or readiness.get("mergeStateStatus") != "BLOCKED":
            return ()
        names = github.gh_pr_failing_check_names(pr_number)
    except Exception as error:
        logger.warning(
            "merge_wait: PR #%s: could not check the failing-check block (%s); "
            "continuing to poll the merge",
            pr_number,
            type(error).__name__,
        )
        return ()
    if not isinstance(names, list):
        return ()
    return tuple(name for name in names if isinstance(name, str) and name)


def _read_dirty_direct_state(
    request: InspectDirtyDirectPrStateRequest,
    github: StageGitHub,
    *,
    artifact_journal: ArtifactJournal | None = None,
) -> DirtyDirectPrStateRead:
    """Read complete PR and actor-owned plan evidence through one fresh accessor."""
    branches = github.open_prs_for_branch(request.branch)
    issue_pr = github.find_pr_for_issue(request.issue_number)
    journal = artifact_journal if artifact_journal is not None else github
    comments = journal.issue_comments(request.issue_number)
    issue = github.gh_issue_json(request.issue_number)
    issue_number = issue.get("number")
    if type(issue_number) is not int or issue_number != request.issue_number:
        raise RuntimeError("dirty direct issue identity evidence is incomplete")
    labels = issue.get("labels")
    if not isinstance(labels, list) or not all(
        isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels
    ):
        raise RuntimeError("dirty direct issue label evidence is incomplete")
    state = issue.get("state")
    if not isinstance(state, str):
        raise RuntimeError("dirty direct issue state evidence is incomplete")
    return DirtyDirectPrStateRead(
        repository=request.repository,
        issue_number=request.issue_number,
        branch=request.branch,
        branch_prs=tuple(branches),
        issue_pr_number=issue_pr,
        plan_journal=FrozenJson.snapshot([asdict(comment) for comment in comments]),
        issue_state=state,
        issue_labels=tuple(label["name"] for label in labels),
    )


def _read_parent_preservation_digests(github: PipelineGitHub, issue_number: int) -> tuple[str, str]:
    """Return exact SHA256 digests of the parent title and body."""
    payload = github.gh_issue_json(issue_number)
    title = str(payload.get("title") or "")
    body = str(payload.get("body") or "")
    return (
        hashlib.sha256(title.encode("utf-8")).hexdigest(),
        hashlib.sha256(body.encode("utf-8")).hexdigest(),
    )


def _create_decomposition_children(
    request: DecompositionChildrenRequest,
    github: PipelineGitHub,
    *,
    artifact_journal: ArtifactJournal | None = None,
) -> DecompositionChildrenCreated:
    """Create or recover every child, then verify one exact readback each.

    The deterministic marker derived from the repository, parent, epoch,
    generation, and node id is the only recovery identity. An ambiguous
    create operation fails closed instead of guessing.
    """
    from hephaestus.automation.plan_decomposition import (
        child_recovery_marker,
        normalize_work_tree,
        render_child_body,
        tree_digest,
    )

    journal = artifact_journal if artifact_journal is not None else github
    failures: list[str] = []
    units = normalize_work_tree(request.tree.thaw())
    if units is None:
        return DecompositionChildrenCreated(
            request=request,
            children=FrozenJson.snapshot([]),
            seal_digest="0" * 64,
            failures=("sealed tree is not a valid normalized work tree",),
        )
    units_by_id = {unit.node_id: unit for unit in units}
    layers = request.layers.thaw()
    assert isinstance(layers, list)  # noqa: S101 - request validation guarantees the shape
    layer_of = {node_id: layer for layer, nodes in enumerate(layers) for node_id in nodes}
    open_issues = _open_issue_bodies(github)
    existing: dict[int, dict[str, object]] = {}
    children: list[dict[str, object]] = []
    bound_issues: dict[str, int] = {}
    for unit in units:
        marker = child_recovery_marker(
            repository=request.repository,
            parent_issue=request.issue_number,
            requirements_epoch=request.requirements_epoch,
            generation=1,
            node_id=unit.node_id,
        )
        matches = [
            payload
            for number, payload in open_issues.items()
            # The rendered child body carries the marker at its end; the
            # marker identity, not its byte offset, is the recovery key.
            if marker in str(payload.get("body") or "")
        ]
        issue_number: int | None = None
        if len(matches) > 1:
            failures.append(f"ambiguous child marker for node {unit.node_id}")
            continue
        if len(matches) == 1:
            raw_number = matches[0]["number"]
            if not isinstance(raw_number, int):
                failures.append(f"child marker match for node {unit.node_id} is malformed")
                continue
            issue_number = raw_number
            existing[issue_number] = matches[0]
            children.append({"node_id": unit.node_id, "issue": issue_number, "adopted": True})
        else:
            prerequisite_issues = {
                prerequisite: bound_issues[prerequisite]
                for prerequisite in unit.prerequisites
                if prerequisite in bound_issues
            }
            body = render_child_body(
                parent_issue=request.issue_number,
                unit=unit,
                prerequisite_issues=prerequisite_issues,
                plan_revision=_read_parent_revision(journal, request.issue_number),
                requirements_epoch=request.requirements_epoch,
                marker=marker,
            )
            try:
                issue_number = github.create_issue(unit.title, body)
            except Exception as error:
                failures.append(f"child {unit.node_id} creation failed: {error}")
                continue
            if not isinstance(issue_number, int) or issue_number <= 0:
                failures.append(f"child {unit.node_id} creation returned no issue number")
                continue
            children.append({"node_id": unit.node_id, "issue": issue_number, "adopted": False})
        bound_issues[unit.node_id] = issue_number
    # Exact readback of every child before the receipt confirms admission.
    verified: list[dict[str, object]] = []
    for entry in children:
        node_id = str(entry["node_id"])
        raw_issue = entry["issue"]
        if not isinstance(raw_issue, int):
            failures.append(f"child {node_id} carries no issue number")
            continue
        issue_number = raw_issue
        unit = units_by_id[node_id]
        marker = child_recovery_marker(
            repository=request.repository,
            parent_issue=request.issue_number,
            requirements_epoch=request.requirements_epoch,
            generation=1,
            node_id=node_id,
        )
        prerequisite_issues = {
            prerequisite: bound_issues[prerequisite]
            for prerequisite in unit.prerequisites
            if prerequisite in bound_issues
        }
        expected_body = render_child_body(
            parent_issue=request.issue_number,
            unit=unit,
            prerequisite_issues=prerequisite_issues,
            plan_revision=_read_parent_revision(journal, request.issue_number),
            requirements_epoch=request.requirements_epoch,
            marker=marker,
        )
        try:
            payload = github.gh_issue_json(issue_number)
        except Exception as error:
            failures.append(f"child {node_id} readback failed: {error}")
            continue
        title = str(payload.get("title") or "")
        body = str(payload.get("body") or "")
        if title != unit.title or body != expected_body:
            failures.append(
                f"child {node_id} issue #{issue_number} does not match the sealed specification"
            )
            continue
        verified.append(
            {
                "node_id": node_id,
                "issue": issue_number,
                "adopted": bool(entry["adopted"]),
                "layer": layer_of.get(node_id, 0),
            }
        )
    verified = sorted(
        verified,
        key=lambda entry: (layer_of.get(str(entry["node_id"]), 0), str(entry["node_id"])),
    )
    return DecompositionChildrenCreated(
        request=request,
        children=FrozenJson.snapshot(verified),
        seal_digest=tree_digest(units),
        failures=tuple(failures),
    )


def _read_parent_revision(github: Any, issue_number: int) -> int:
    """Read the parent's current plan revision for child provenance."""
    try:
        from hephaestus.automation.review_journal import journal_snapshot

        comments = github.issue_comments(issue_number)
        return journal_snapshot(comments).revision
    except Exception:
        return 1


def _open_issue_bodies(github: PipelineGitHub) -> dict[int, dict[str, object]]:
    """Return one bounded snapshot of open issue title and body payloads."""
    result = github._gh(
        [
            "issue",
            "list",
            "--state",
            "open",
            "--json",
            "number,title,body",
            "--limit",
            "500",
        ]
    )
    import json as _json

    try:
        payload = _json.loads(result.stdout or "[]")
    except (TypeError, ValueError) as error:
        raise RuntimeError(f"open issue snapshot failed: {error}") from error
    issues: dict[int, dict[str, object]] = {}
    for entry in payload:
        if isinstance(entry, dict) and isinstance(entry.get("number"), int):
            issues[int(entry["number"])] = entry
    return issues


def _transition_decomposition_parent(
    request: DecompositionParentTransitionRequest,
    github: PipelineGitHub,
    *,
    artifact_journal: ArtifactJournal | None = None,
) -> DecompositionParentTransitioned:
    """Publish the summary, apply the exclusive labels, and read everything back."""
    failures: list[str] = []
    title_before, body_before = _read_parent_preservation_digests(github, request.issue_number)
    try:
        if artifact_journal is not None:
            artifact_journal.upsert_issue_comment(
                request.issue_number, request.summary_marker, request.summary_body
            )
        else:
            from hephaestus.automation.github_api.issues import gh_issue_upsert_comment

            owner, name = github._owner_name()
            gh_issue_upsert_comment(
                request.issue_number,
                request.summary_marker,
                request.summary_body,
                repo=(owner, name),
            )
    except Exception as error:
        failures.append(f"summary publication failed: {error}")
    try:
        github.edit_labels(
            request.issue_number,
            add=list(request.labels_to_add),
            remove=list(request.labels_to_remove),
        )
    except Exception as error:
        failures.append(f"parent label transition failed: {error}")
    payload = github.gh_issue_json(request.issue_number)
    raw_labels = payload.get("labels")
    labels_after = [
        str(entry.get("name") if isinstance(entry, dict) else entry)
        for entry in (raw_labels if isinstance(raw_labels, list) else [])
    ]
    for label in request.labels_to_add:
        if label not in labels_after:
            failures.append(f"parent label {label} was not confirmed")
    for label in request.labels_to_remove:
        if label in labels_after:
            failures.append(f"parent label {label} was not removed")
    title_after, body_after = _read_parent_preservation_digests(github, request.issue_number)
    if (title_before, body_before) != (title_after, body_after):
        failures.append("parent title or body changed during the transition")
    return DecompositionParentTransitioned(
        request=request,
        labels_after=FrozenJson.snapshot(labels_after),
        title_digest_before=title_before,
        title_digest_after=title_after,
        body_digest_before=body_before,
        body_digest_after=body_after,
        failures=tuple(failures),
    )


def _apply_decomposition_child_labels(
    request: DecompositionChildLabelsRequest, github: PipelineGitHub
) -> DecompositionChildLabelsApplied:
    """Add and read back the confirmed labels on every bound child."""
    failures: list[str] = []
    confirmed: list[dict[str, object]] = []
    children = request.children.thaw()
    assert isinstance(children, list)  # noqa: S101 - request validation guarantees the shape
    for entry in children:
        assert isinstance(entry, dict)  # noqa: S101 - request validation guarantees the shape
        node_id = str(entry.get("node_id") or "")
        issue_number = entry.get("issue")
        if not node_id or not isinstance(issue_number, int) or issue_number <= 0:
            failures.append(f"child manifest entry is incomplete for {node_id or '?'}")
            continue
        try:
            github.edit_labels(issue_number, add=list(request.labels_to_add), remove=[])
            payload = github.gh_issue_json(issue_number)
        except Exception as error:
            failures.append(f"child {node_id} label write failed: {error}")
            continue
        raw_labels = payload.get("labels")
        labels = [
            str(item.get("name") if isinstance(item, dict) else item)
            for item in (raw_labels if isinstance(raw_labels, list) else [])
        ]
        missing = [label for label in request.labels_to_add if label not in labels]
        if missing:
            failures.append(f"child {node_id} labels {missing} were not confirmed")
            continue
        confirmed.append({"node_id": node_id, "issue": issue_number})
    return DecompositionChildLabelsApplied(
        request=request,
        confirmed=FrozenJson.snapshot(confirmed),
        failures=tuple(failures),
    )
