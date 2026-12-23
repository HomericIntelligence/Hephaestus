"""Job submission and lane-permit ownership for the pipeline coordinator."""

from __future__ import annotations

import logging
import queue as queue_mod
from dataclasses import replace
from math import ceil
from pathlib import Path

import hephaestus.automation.pipeline.coordinator_types as ct
import hephaestus.automation.pipeline.implementer_checkpoint as _checkpoint
from hephaestus.automation.athena_jobs import AthenaSkillJob
from hephaestus.automation.pipeline.jobs import AgentJob, GitJob, JobHandle, JobResult
from hephaestus.git.repo_intake import RepoIntakeError, RepoIntakeReceipt
from hephaestus.resilience import is_transient_subprocess_error

from .coordinator_contract import _CoordinatorHost
from .coordinator_sessions import session_selection_error, store_agent_session_result
from .diagnostics import (
    _JOB_RESULT_ERROR_MAX as _ERR_MAX,
    bounded_pipeline_diagnostic,
    bounded_source_workspace_recovery,
)
from .fleet_execution import is_initial_implementation
from .github_jobs import GitHubJob, RateBudgetRead, ReadRateBudgetRequest
from .jobs import BuildTestJob, CompactJob
from .routing import AUXILIARY_PIPELINE_ORDER

logger = logging.getLogger("hephaestus.automation.pipeline.coordinator")

_PIPELINE_STAGE_LABELS = frozenset(stage.value for stage in ct.StageName)
_JOB_OUTCOME_LABELS = frozenset({"ok", "failed", "interrupted"})
_INTAKE_STABLE_RECEIPT_FIELDS = (
    "schema_version",
    "repository",
    "repository_identity",
    "ownership_key",
    "common_dir",
    "path",
    "state_root",
    "detached",
    "branch",
)


def _validated_source_workspace_log_detail(value: object) -> str | None:
    """Return safe bounded log detail, omitting text that redaction changes."""
    if not isinstance(value, str) or not value:
        return None
    bounded = bounded_pipeline_diagnostic(value, limit=_ERR_MAX)
    if bounded != value:
        return None
    return bounded


def _log_source_workspace_failure(result: JobResult) -> None:
    """Log one failed source-workspace result with its hidden cause and action."""
    value = result.value
    if not isinstance(value, dict):
        return
    recovery = bounded_source_workspace_recovery(value.get("source_workspace_recovery"))
    detail = _validated_source_workspace_log_detail(value.get("source_workspace_log_detail"))
    manual_action = None if recovery is None else recovery["manual_action"]
    if detail is not None and manual_action is not None:
        logger.warning(
            "source workspace failure: %s; recovery: %s",
            detail,
            manual_action,
        )
    elif detail is not None:
        logger.warning("source workspace failure: %s", detail)
    elif manual_action is not None:
        logger.warning("source workspace recovery action: %s", manual_action)


def _intake_materialization_error(receipt: RepoIntakeReceipt) -> str | None:
    """Return an error when receipt paths are not materialized Git paths."""
    git_entry = receipt.path / ".git"
    if (
        receipt.common_dir.is_symlink()
        or not receipt.common_dir.is_dir()
        or receipt.path.is_symlink()
        or not receipt.path.is_dir()
        or git_entry.is_symlink()
        or not (git_entry.is_file() or git_entry.is_dir())
    ):
        return "repository-intake receipt paths are not materialized Git paths"
    return None


def _intake_reuse_error(
    *,
    previous_receipt: dict[str, object] | None,
    receipt: RepoIntakeReceipt,
    current_root: Path,
    receipt_root: Path,
    previous_state_root: Path | None,
    state_root: Path,
) -> str | None:
    """Reject a receipt that changes an adopted intake identity or its roots."""
    if previous_receipt is None:
        return None
    current_receipt = receipt.to_dict()
    if set(previous_receipt) != set(current_receipt) or any(
        previous_receipt[field] != current_receipt[field] for field in _INTAKE_STABLE_RECEIPT_FIELDS
    ):
        return "repository-intake re-adoption changed ownership identity"
    previous_generation = previous_receipt.get("generation")
    previous_revision = previous_receipt.get("revision")
    previous_default_branch = previous_receipt.get("default_branch")
    if (
        not isinstance(previous_generation, int)
        or isinstance(previous_generation, bool)
        or not isinstance(previous_revision, str)
        or not isinstance(previous_default_branch, str)
    ):
        return "repository-intake previous receipt has invalid dynamic fields"
    dynamic_values_changed = (
        previous_revision != receipt.revision or previous_default_branch != receipt.default_branch
    )
    generation_unchanged = receipt.generation == previous_generation
    generation_advanced = receipt.generation == previous_generation + 1
    if (generation_unchanged and dynamic_values_changed) or (
        generation_advanced and not dynamic_values_changed
    ):
        return "repository-intake re-adoption has invalid generation continuity"
    if not generation_unchanged and not generation_advanced:
        return "repository-intake re-adoption has invalid generation continuity"
    try:
        if receipt_root != current_root.resolve():
            return "repository-intake receipt changed the verified intake path"
        if (
            previous_state_root is not None
            and previous_state_root.resolve() != state_root.resolve()
        ):
            return "repository-intake receipt changed the durable state root"
    except (OSError, RuntimeError):
        return "verified repository-intake path cannot be resolved"
    return None


class ExecutionCoordinator(_CoordinatorHost):
    """Own job dispatch and independent main/learning permit budgets."""

    @property
    def live_work_count(self) -> int:
        """Return the number of nonterminal main-lane permits."""
        return len(self._live_work_permit_ids)

    @property
    def learning_work_count(self) -> int:
        """Return the number of nonterminal auxiliary permits."""
        return len(self._learning_work_permit_ids)

    def _try_acquire_work_permit(
        self, item: ct.WorkItem, stage: ct.StageName | None = None
    ) -> bool:
        """Reserve capacity in the lane that owns the target stage."""
        item_id = id(item)
        target = stage or item.stage
        if self._is_auxiliary_stage(target):
            if item_id in self._learning_work_permit_ids:
                return True
            if self.learning_work_count >= self.config.learning_queue_capacity:
                return False
            self._learning_work_permit_ids.add(item_id)
            return True
        if item_id in self._live_work_permit_ids:
            return True
        work_window = ct._work_window(self.config)
        permit_limit = work_window + (target is ct.StageName.PLANNING)
        if self.live_work_count >= permit_limit:
            return False
        self._live_work_permit_ids.add(item_id)
        return True

    def _release_work_permit(self, item: ct.WorkItem) -> None:
        """Release every lane permit held by an item."""
        self._live_work_permit_ids.discard(id(item))
        self._learning_work_permit_ids.discard(id(item))

    def _lane_handoff_capacity(self, item: ct.WorkItem, target: ct.StageName) -> bool:
        """Check destination capacity before source ownership is released."""
        # FINISHED is a terminal sink, not a working lane: it must never reject
        # a handoff or a burst of terminalizations would wedge the source drain
        # (its lease stays active and the drain bails). This is the
        # #2057 duplicate-collapse path — three copies of one issue terminalize
        # in a single drain round while the first copy dispatches.
        if target is ct.StageName.FINISHED:
            return True
        source_auxiliary = self._is_auxiliary_stage(item.stage)
        target_auxiliary = self._is_auxiliary_stage(target)
        if not source_auxiliary and target_auxiliary:
            return self.learning_work_count < self.config.learning_queue_capacity
        if source_auxiliary and not target_auxiliary:
            work_window = ct._work_window(self.config)
            permit_limit = work_window + (target is ct.StageName.PLANNING)
            return self.live_work_count < permit_limit
        return True

    @staticmethod
    def _is_auxiliary_stage(stage: ct.StageName) -> bool:
        """Return whether a stage uses the auxiliary permit and worker lane."""
        return stage in AUXILIARY_PIPELINE_ORDER

    def _persist_learning_intents(self, item: ct.WorkItem) -> None:
        """Write every intent before a destination queue owns the item."""
        journal = self._ctx_for_repo(item.repo).learning_journal
        for intent in item.learning_intents:
            journal.ensure_pending(
                intent.key,
                kind=intent.kind.value,
                identity=item.learning_journal_identity(intent),
            )

    def _submit(self, item: ct.WorkItem, request: ct.JobRequest) -> None:
        """Submit a frozen job to its lane and register its ownership.

        Every job that consumes the shared GitHub budget passes the quota
        check first, not only agent jobs. A GitHub read that runs while the
        account budget is exhausted is exactly what poisons an item, so a
        ``GitHubJob`` needs the same admission control an ``AgentJob`` has.
        The quota read itself is submitted directly to avoid recursion.
        """
        spends_github_budget = isinstance(request.job, (AgentJob, GitHubJob))
        if spends_github_budget and self.config.rate_guard_enabled:
            item.payload["_pending_admission_request"] = request
            quota_job = GitHubJob(
                repo=item.repo,
                repo_root=Path(self._ctx_for(item).paths.repo_root),
                request=ReadRateBudgetRequest(self._monotonic() + self.config.gh_timeout),
                descr="read_rate_budget",
            )
            self._submit_ready_job(item, ct.JobRequest(quota_job, "RATE_BUDGET"))
            return
        self._submit_ready_job(item, request)

    def _submit_ready_job(self, item: ct.WorkItem, request: ct.JobRequest) -> None:
        """Submit one job whose admission work is complete."""
        assert not self.config.dry_run, "dry-run must never submit jobs"  # noqa: S101
        job = self._bind_fleet_job(item, request.job)
        if job is None:
            return
        if isinstance(job, AgentJob):
            if self.config.phase_timeout_s and self.config.phase_timeout_s > 0:
                timeout = min(job.timeout_s, self.config.phase_timeout_s)
                deadline = self._monotonic() + timeout
                if job.deadline_s is not None:
                    deadline = min(deadline, job.deadline_s)
                job = replace(job, timeout_s=ceil(timeout), deadline_s=deadline)
            job = replace(
                job,
                disable_pi_automation=self.config.disable_pi_automation,
                auth_status_timeout=self.config.auth_status_timeout,
                pi_isolation_adapter=self.config.pi_isolation_adapter,
                pi_dir=self.config.pi_dir,
                plugin_skills_dir=self.config.plugin_skills_dir,
            )
        elif isinstance(job, CompactJob):
            job = replace(
                job,
                disable_pi_automation=self.config.disable_pi_automation,
                auth_status_timeout=self.config.auth_status_timeout,
                pi_isolation_adapter=self.config.pi_isolation_adapter,
                pi_dir=self.config.pi_dir,
            )
        if isinstance(job, (AgentJob, CompactJob)):
            job = replace(job, session_selection_error=session_selection_error(item, job))
        auxiliary = self._is_auxiliary_stage(item.stage)
        if auxiliary:
            handle = self.auxiliary_pool.submit(job, request.on_done_state)
            self.auxiliary_in_flight[handle] = item
        else:
            handle = self.pool.submit(
                job,
                request.on_done_state,
                claim_key=self._item_key(item),
                claim_stage=item.stage.value,
            )
            self.in_flight[handle] = item
            self.inflight_per_repo[item.repo] += 1
        self._record_event(
            "submit",
            type(job).__name__,
            self._item_key(item),
            request.on_done_state,
            {"lane": "auxiliary" if auxiliary else "main"},
        )

    def _bind_fleet_job(self, item: ct.WorkItem, job: ct.Any) -> ct.Any:
        """Permit only the first admitted implementation model request."""
        executor = self._fleet_executor
        if executor is None or not isinstance(job, (AgentJob, CompactJob, AthenaSkillJob)):
            return job
        if (
            not isinstance(job, AgentJob)
            or not is_initial_implementation(job)
            or item.payload.get("_fleet_model_dispatched")
        ):
            self._hold_fleet_item(item, "new_admission_required", reason="fleet_model_not_admitted")
            return None
        item.payload["_fleet_model_dispatched"] = True
        sealed = item.payload.get("_fleet_plan_sha256")
        if isinstance(sealed, str) and sealed and sealed != executor.attempt.plan_sha256:
            # Rebind the admitted attempt to the sealed plan recorded by the
            # planning step; the job carries the admitted evidence.
            executor.attempt = replace(executor.attempt, plan_sha256=sealed)
            executor.bind_private_plan(sealed)
            item.payload["_fleet_attempt_digest"] = executor.attempt.binding_digest
        return replace(job, fleet_attempt=executor.attempt)

    def _complete_rate_budget(self, item: ct.WorkItem, result: JobResult) -> None:
        """Apply returned quota facts without another coordinator-side read."""
        request = item.payload.pop("_pending_admission_request", None)
        if result.interrupted or self.shutdown.is_set() or self._pool_shut_down:
            self._park_resumable(item)
            return
        if (
            not isinstance(request, ct.JobRequest)
            or not isinstance(request.job, (AgentJob, GitHubJob))
            or not result.ok
            or not isinstance(result.value, RateBudgetRead)
        ):
            self._finish(item, passed=False, reason="quota read returned an invalid result")
            return
        facts = result.value
        if facts.remaining is not None and facts.remaining < self.config.rate_guard_threshold:
            assert facts.reset_epoch is not None  # noqa: S101
            delay = max(0.0, facts.reset_epoch - self._wall_time() + 5.0)
            self._timer_park(item, delay)
            return
        self._submit_ready_job(item, request)

    def _drain_completions(self) -> None:
        """Drain all ready completions from both worker lanes."""
        self._completion_wakeup.clear()
        while True:
            try:
                handle, result = self.completion_q.get_nowait()
            except queue_mod.Empty:
                break
            self._handle_completion(handle, result)
        while True:
            try:
                handle, result = self.auxiliary_completion_q.get_nowait()
            except queue_mod.Empty:
                break
            self._handle_completion(handle, result, auxiliary=True)
        if self._completion_saturation.is_set():
            self._record_event("completion_saturation")
            raise RuntimeError("completion queue saturated")

    def _wait_for_completion(self, timeout: float) -> None:
        """Wait for a completion, saturation fault, or signal wake-up."""
        if self.completion_q.empty() and not self._completion_saturation.is_set():
            self._completion_wakeup.wait(timeout=timeout)
        self._drain_completions()

    def _handle_completion(  # noqa: C901 - one protocol serves both closed lanes
        self, handle: JobHandle, result: JobResult, *, auxiliary: bool = False
    ) -> None:
        """Record and route one result from the lane that owned the job."""
        self._progress = True
        registry = self.auxiliary_in_flight if auxiliary else self.in_flight
        item = registry.pop(handle, None)
        if item is None:
            self._record_event(
                "complete_unknown",
                type(handle.job).__name__,
                handle.on_done_state,
                self._job_result_event_fields(result, job=handle.job),
            )
            logger.warning("completion for unknown handle (already torn down?): %s", handle)
            return
        self._record_event(
            "complete",
            type(handle.job).__name__,
            self._item_key(item),
            item.stage.value,
            handle.on_done_state,
            {
                "descr": getattr(handle.job, "descr", ""),
                "lane": "auxiliary" if auxiliary else "main",
                **self._job_result_event_fields(result, job=handle.job),
            },
        )
        if isinstance(handle.job, GitJob) and not result.ok and not result.interrupted:
            _log_source_workspace_failure(result)
        if not auxiliary:
            self.inflight_per_repo[item.repo] -= 1
            if self.inflight_per_repo[item.repo] <= 0:
                del self.inflight_per_repo[item.repo]
        if isinstance(handle.job, AgentJob):
            self._agent_job_count += 1
            self._agent_job_time_s += result.duration_s
        if auxiliary:
            self._auxiliary_job_count += 1
            self._auxiliary_job_time_s += result.duration_s
            if not result.ok and (result.error or "").startswith("learning_deferred:"):
                self._auxiliary_job_deferred_count += 1
            elif not result.ok:
                self._auxiliary_job_failure_count += 1
        self._record_completion_metrics(item, handle, result, auxiliary=auxiliary)

        if self._fleet_executor is not None and result.fleet_hold is not None:
            self._hold_fleet_item(item, result.fleet_hold, reason=result.error or "")
            return
        if (
            self._fleet_executor is not None
            and item.issue == self._fleet_executor.attempt.issue
            and (
                result.interrupted
                or self.shutdown.is_set()
                or self._pool_shut_down
                or (not result.ok and not isinstance(handle.job, BuildTestJob))
            )
        ):
            self._hold_fleet_item(
                item,
                "reconciliation_required",
                reason=result.error or "fleet_completion_unconfirmed",
            )
            return

        if isinstance(handle.job, GitHubJob) and isinstance(
            handle.job.request, ReadRateBudgetRequest
        ):
            self._complete_rate_budget(item, result)
            return

        if isinstance(handle.job, GitJob) and handle.job.op == "prepare_intake" and result.ok:
            adoption_error = self._adopt_repo_intake(item, result)
            if adoption_error is not None:
                self._finish(item, passed=False, reason=adoption_error)
                return

        stage = self.stages[item.stage]
        ctx = self._ctx_for(item)
        if result.interrupted:
            if item.stage is ct.StageName.LEARNING and result.error == "interrupted_before_start":
                stage.on_cancelled_before_start(item, ctx)
            self._park_resumable(item)
            return
        if isinstance(handle.job, AgentJob):
            result = _checkpoint.apply_timeout_session_continuity(
                item,
                result,
                job=handle.job,
                interval_s=_checkpoint.interval_from_config(self.config),
            )
            session_error = store_agent_session_result(item, handle.job, result)
            if session_error is not None:
                self._finish(item, passed=False, reason=session_error)
                return
            _checkpoint.classify_agent_completion(
                item,
                result,
                interval_s=_checkpoint.interval_from_config(self.config),
                metadata_timeout_s=self.config.metadata_timeout,
                now=self._monotonic(),
            )
        try:
            stage.on_job_done(item, result, ctx)
        except Exception as exc:
            if is_transient_subprocess_error(exc):
                logger.warning(
                    "transient provider failure in on_job_done "
                    "for item %s at %s; parking resumable",
                    self._item_key(item),
                    item.stage.value,
                )
                self._park_resumable(item)
                return
            logger.exception(
                "on_job_done poisoned item %s at %s", self._item_key(item), item.stage.value
            )
            if item.stage is ct.StageName.LEARNING:
                item.payload.setdefault("learning_failures", []).append(
                    {
                        "key": "journal",
                        "error": "journal_completion_failed",
                    }
                )
                self._park_resumable(item)
                return
            self._finish(item, passed=False, reason="poisoned: on_job_done raised")
            return
        self._register_pipeline_writer_worktree(item, handle.job, result)
        item.state = (
            handle.on_done_state.value
            if isinstance(handle.on_done_state, ct.StageName)
            else handle.on_done_state
        )
        if self.shutdown.is_set() or self._pool_shut_down:
            self._park_resumable(item)
            return
        self._run_item(item)

    def _hold_fleet_item(self, item: ct.WorkItem, hold: str, *, reason: str = "") -> None:
        """End this local run while retaining external admission and source ownership."""
        item.result = ct.ItemResult(
            passed=False,
            reason=f"{hold}: {reason}" if reason else hold,
            final_stage=item.stage,
        )
        if not item.payload.get("_recorded", False):
            self.ledger.append(item.result)
            item.payload["_recorded"] = True
        if item.worktree:
            preserved = (item.repo, item.issue or item.pr or 0, item.worktree)
            if preserved not in self.preserved:
                self.preserved.append(preserved)
        self._record_terminal_result(item)
        self._release_source_lease(item)
        self._release_work_permit(item)
        self._record_event("fleet_hold", self._item_key(item), hold)

    def _adopt_repo_intake(self, item: ct.WorkItem, result: JobResult) -> str | None:
        """Adopt a worker-verified intake root before repository reads."""
        try:
            receipt = RepoIntakeReceipt.from_dict(result.value)
        except (RepoIntakeError, TypeError) as exc:
            return f"repository-intake receipt invalid: {exc}"
        expected_repository = f"{self.config.org}/{item.repo}"
        if receipt.repository.casefold() != expected_repository.casefold():
            return "repository-intake receipt repository does not match the requested repository"
        current_root = ct._effective_repo_root(self.config, item.repo)
        caller_root = ct._effective_repo_caller_root(self.config, item.repo)
        try:
            resolved_receipt = receipt.path.resolve()
            resolved_caller = caller_root.resolve()
            if resolved_receipt == resolved_caller:
                return "repository-intake receipt points to the caller checkout"
        except (OSError, RuntimeError):
            return "repository-intake receipt path cannot be resolved"
        try:
            state_root = receipt.state_root.resolve()
        except (OSError, RuntimeError):
            return "repository-intake durable state root cannot be resolved"
        reuse_error = _intake_reuse_error(
            previous_receipt=self.config.repo_intake_receipts.get(item.repo),
            receipt=receipt,
            current_root=current_root,
            receipt_root=resolved_receipt,
            previous_state_root=self.config.repo_state_roots.get(item.repo),
            state_root=state_root,
        )
        if reuse_error is not None:
            return reuse_error
        if materialization_error := _intake_materialization_error(receipt):
            return materialization_error
        self.config.repo_caller_roots.setdefault(item.repo, resolved_caller)
        self.config.repo_roots[item.repo] = resolved_receipt
        # The intake worktree can be rebound and removed when the remote
        # default branch advances. Keep durable journals beside its receipt.
        self.config.repo_state_roots[item.repo] = state_root
        self.config.repo_intake_receipts[item.repo] = receipt.to_dict()
        self._ctx_cache.pop(item.repo, None)
        return None

    def _record_completion_metrics(
        self,
        item: ct.WorkItem,
        handle: JobHandle,
        result: JobResult,
        *,
        auxiliary: bool,
    ) -> None:
        """Update the bounded metric series for one completed job."""
        if self._metrics_registry is None:
            return
        outcome = "interrupted" if result.interrupted else ("ok" if result.ok else "failed")
        self._metrics_registry.counter(
            "hephaestus_pipeline_jobs_total",
            "Completed pipeline jobs by stage and outcome.",
            allowed_labels={
                "stage": _PIPELINE_STAGE_LABELS,
                "outcome": _JOB_OUTCOME_LABELS,
            },
            series_cap=len(_PIPELINE_STAGE_LABELS) * len(_JOB_OUTCOME_LABELS),
        ).inc(labels={"stage": item.stage.value, "outcome": outcome})
        if isinstance(handle.job, AgentJob):
            self._metrics_registry.counter(
                "hephaestus_pipeline_agent_job_seconds_total",
                "Cumulative agent job wall-clock seconds.",
                allowed_labels={},
                series_cap=1,
            ).inc(max(result.duration_s, 0.0))
        if auxiliary:
            self._metrics_registry.counter(
                "hephaestus_pipeline_auxiliary_job_seconds_total",
                "Cumulative auxiliary-lane job wall-clock seconds.",
                allowed_labels={},
                series_cap=1,
            ).inc(max(result.duration_s, 0.0))
