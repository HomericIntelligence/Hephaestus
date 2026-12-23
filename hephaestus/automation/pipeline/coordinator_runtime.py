from __future__ import annotations

import heapq
import logging
import signal
import time
from contextlib import suppress
from pathlib import Path

import hephaestus.automation.pipeline.coordinator_observability as _observability
import hephaestus.automation.pipeline.coordinator_types as ct
import hephaestus.automation.pipeline.direct_scope_keys as direct_scope_keys
import hephaestus.automation.pipeline.implementer_checkpoint as _checkpoint
import hephaestus.automation.pipeline.stage_base as stage_base_mod
import hephaestus.automation.pipeline.stages as stages_mod
import hephaestus.automation.pipeline.summary as summary_mod
import hephaestus.automation.pipeline.work_item as work_item_mod
from hephaestus.automation.direct_review_recovery import (
    is_inspection_only_detached_push_failure,
    list_direct_review_recovery_paths,
)
from hephaestus.automation.issue_waves import IssueWaveError, IssueWaveStore
from hephaestus.automation.pipeline.events import StageEvent
from hephaestus.automation.pipeline.github_jobs import MergeWaitCycleCompleted
from hephaestus.automation.pipeline.jobs import WORKTREE_MATERIALIZED_KEY, GitJob, JobResult
from hephaestus.automation.pipeline.routing import Disposition, Route
from hephaestus.automation.pipeline.worker_pool import _classify_github_failure
from hephaestus.resilience import is_transient_subprocess_error
from hephaestus.utils import subprocess_registry

from .coordinator_contract import _CoordinatorHost
from .coordinator_handoffs import PendingHandoffCoordinator
from .coordinator_shutdown import shutdown_signal_message
from .diagnostics import (
    bounded_source_workspace_recovery,
    redact_diagnostic_text,
)
from .fleet_execution import MODE_PLACEMENT
from .job_failures import (
    durable_error_class,
    is_durable_failure_kind,
    repository_contention_event_fields,
    repository_operation_lock_event_fields,
)

logger = logging.getLogger("hephaestus.automation.pipeline.coordinator")

#: Global per-item retry budget (#3896). Every RETRY funnels through
#: ``_route_retry``; after this many retries an item finishes as blocked instead
#: of parking again, guaranteeing no item can park forever and stop the
#: coordinator from reaching ``_all_idle()``.
_COORDINATOR_MAX_RETRIES_PER_ITEM = 48

_DIRECT_SCOPE_BOOTSTRAP_KEY = direct_scope_keys.DIRECT_SCOPE_BOOTSTRAP_KEY
_JOB_OUTCOME_LABELS = frozenset({"ok", "failed", "interrupted"})

#: Bounded item signal that names a retry cause from the closed RetryCause set.
_TIMING_RETRY_CAUSE_KEY = "_timing_retry_cause"


def _bounded_retry_cause(item: ct.WorkItem) -> work_item_mod.RetryCause:
    """Return a closed retry cause from a bounded work-item signal."""
    signal = item.payload.get(_TIMING_RETRY_CAUSE_KEY)
    try:
        return work_item_mod.RetryCause(signal)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return work_item_mod.RetryCause.NONE


class CoordinatorRuntime(PendingHandoffCoordinator, _CoordinatorHost):
    """Own the event loop, timers, completions, routing, and shutdown."""

    _event_log_disabled: bool
    _last_snapshot_emit: float | None
    _idle_since: float | None
    _direct_scope_repo: str | None
    _direct_scope_base_sha: str | None
    _watch_refresh_failed: bool
    _terminal_issue_keys: set[tuple[str, int]]
    _excluded_issue_keys: set[tuple[str, int]]
    _grace_deadline: float | None
    _last_fair_stage: ct.StageName
    _observed_circuit_breaker_states: dict[str, str]
    _observed_inflight_repos: set[str]
    _pool_shut_down: bool
    # One shared same-run generated-identity set across every stage context
    # (issue #2982). A fresh Coordinator starts an empty set.
    _generated_issue_ids: set[int]

    def _default_stages(self) -> dict[ct.StageName, stages_mod.Stage]:
        return {
            ct.StageName.REPO: stages_mod.RepoStage(),
            ct.StageName.PLANNING: stages_mod.PlanningStage(),
            ct.StageName.PLAN_REVIEW: stages_mod.PlanReviewStage(),
            ct.StageName.IMPLEMENTATION: stages_mod.ImplementationStage(),
            ct.StageName.PR_REVIEW: stages_mod.PrReviewStage(),
            ct.StageName.MERGE_WAIT: stages_mod.MergeWaitStage(),
            ct.StageName.LEARNING: stages_mod.LearningStage(),
            ct.StageName.FINISHED: stages_mod.FinishedStage(
                self.ledger,
                self.preserved,
                self.recovery_preserved,
            ),
        }

    def _ctx_for_repo(self, repo: str) -> stages_mod.StageContext:
        ctx = self._ctx_cache.get(repo)
        if ctx is not None:
            self._ctx_cache.move_to_end(repo)
            return ctx
        root = ct._effective_repo_root(self.config, repo)
        from hephaestus.automation.learning_journal import LearningJournalStore
        from hephaestus.automation.plan_review_session import PlanReviewSessionStore
        from hephaestus.automation.review_coverage_journal import ReviewCoverageJournal
        from hephaestus.automation.review_source_capture import ReviewCoverageService
        from hephaestus.git.source_worktree import SourceWorkspaceManager

        def source_workspaces() -> SourceWorkspaceManager:
            if not (root / ".git").exists():
                raise RuntimeError(f"source repository is missing: {root}")
            return SourceWorkspaceManager(root, repository=repo)

        def learning_state_dir() -> Path:
            return self.config.repo_state_roots.get(repo, root) / "build" / ".automation-state"

        github_factory = self._github_factory
        github = github_factory(repo, root) if github_factory is not None else self.github
        from hephaestus.automation.artifact_backends import build_backend_stores

        artifact_store, review_backend = build_backend_stores(
            github=github,
            org=self.config.org,
            repo=repo,
            backend=getattr(self.config, "artifact_backend", "github-issue-comment"),
            state_root=learning_state_dir(),
            discussion_category=getattr(self.config, "artifact_discussion_category", ""),
            dry_run=self.config.dry_run,
        )
        ctx = stages_mod.StageContext(
            config=self.config,
            org=self.config.org,
            dry_run=self.config.dry_run,
            github=github,
            artifact_store=artifact_store,
            review_backend=review_backend,
            paths=ct._Paths(
                repo_root=root,
                worktree=root,
                projects_dir=Path(self.config.projects_dir),
                source_workspaces=source_workspaces,
            ),
            now_fn=self._monotonic,
            budget_fn=self._budget_for,
            event_fn=self._record_stage_event,
            learning_journal=LearningJournalStore(
                learning_state_dir,
                claim_registry=self._learning_claim_registry,
            ),
            plan_review_sessions=PlanReviewSessionStore(learning_state_dir),
            review_coverage=ReviewCoverageService(
                journal=ReviewCoverageJournal(learning_state_dir()),
                backend=getattr(self.config, "artifact_backend", "github-issue-comment"),
                org=self.config.org,
                repo=repo,
            ),
            metrics_registry=lambda: self._metrics_registry,
            cancellation=self.shutdown,
            plan_review_session_resets=set(self.config.reset_plan_review_sessions),
            branch_worktree_owner_status=self._branch_worktree_owner_status,
            generated_issue_ids=self._generated_issue_ids,
        )
        if len(self._ctx_cache) >= self._ctx_cache_capacity:
            self._ctx_cache.popitem(last=False)
        self._ctx_cache[repo] = ctx
        return ctx

    def _ctx_for(self, item: ct.WorkItem) -> stages_mod.StageContext:
        """Return the (cached, per-repo) ct.StageContext for *item*."""
        return self._ctx_for_repo(item.repo)

    def _budget_for(self, name: str) -> int:
        """Return a configured budget override or the route default."""
        override = self.config.budget_overrides.get(name)
        if override is not None:
            return override
        return ct._budget_lookup(name)

    def _record_stage_event(self, event: StageEvent) -> None:
        """Validate and persist a closed-schema event emitted by a stage."""
        _observability.record_stage_event(event, record_fn=self._emit_event)

    def _emit_event(self, event: str, *fields: ct.Any) -> None:
        """Supply the None-returning callback used by observability helpers."""
        self._record_event(event, *fields)

    def _record_event(self, event: str, *fields: ct.Any, heartbeat: bool = True) -> bool:
        """Record an admitted event and return whether the gate accepted it.

        The emitter passes ``heartbeat=False`` for a deduplicated snapshot
        tick that must stay in memory only.
        """
        if not self._maybe_record_event(event):
            return False
        _observability.record_event(
            self,
            event,
            *fields,
            now_fn=self._wall_time,
            logger=logger,
            heartbeat=heartbeat,
        )
        return True

    def _snapshot_writer_suppressed(self, now: float) -> bool:
        """Return whether the idle grace period has elapsed."""
        idle_since = self._idle_since
        return (
            self.config.snapshot_idle_grace_s > 0
            and idle_since is not None
            and self._all_idle()
            and now - idle_since >= self.config.snapshot_idle_grace_s
        )

    def _maybe_record_event(self, event: str) -> bool:
        """Gate only metrics snapshots; all operational events pass through."""
        if event != "metrics_snapshot":
            return True
        now = self._monotonic()
        last_emit = self._last_snapshot_emit
        if last_emit is not None and now - last_emit < self.config.snapshot_min_interval_s:
            return False
        if self._snapshot_writer_suppressed(now):
            return False
        self._last_snapshot_emit = now
        return True

    def _observe_timing(
        self,
        item: ct.WorkItem,
        *,
        activity: work_item_mod.PhaseActivity = work_item_mod.PhaseActivity.ACTIVE,
        retry_cause: work_item_mod.RetryCause | None = None,
    ) -> work_item_mod.TimingReceipt:
        """Update one item's single timing receipt without changing routing.

        Consecutive observations tile time: a new window starts where the
        previous receipt ended. The receipt is the only timing state retained.
        """
        return _observability.observe_timing(
            item,
            activity=activity,
            retry_cause=retry_cause,
            now_fn=self._wall_time,
            retry_cause_fn=_bounded_retry_cause,
        )

    def _observability_snapshot(self) -> dict[str, ct.Any]:
        """Read the coordinator lifecycle values that observability exposes."""
        return _observability.observability_snapshot(self, logger=logger)

    def _health_snapshot(self) -> dict[str, ct.Any]:
        """Return the local server's JSON readiness response without external I/O."""
        return _observability.health_snapshot(
            self,
            logger=logger,
            stalled_ticks_threshold=self._stall_ticks_before_retry,
        )

    def _observe_implementer_progress(self) -> None:
        """Write due implementer checkpoints and progress events (#3435)."""
        _checkpoint.observe_in_flight(
            self.in_flight,
            ticks=self._impl_checkpoint_ticks,
            now=self._monotonic(),
            interval_s=_checkpoint.interval_from_config(self.config),
            item_key=self._item_key,
            metadata_timeout_s=self.config.metadata_timeout,
            emit=self._emit_event,
        )

    def _observe_agent_heartbeats(self) -> None:
        """Write each due agent heartbeat independently of implementer checkpoints."""
        for heartbeat in self._agent_heartbeats.due():
            self._record_event(
                "agent_heartbeat",
                heartbeat.item_key,
                {
                    "stage": heartbeat.stage,
                    "provider": heartbeat.provider,
                    "elapsed_s": heartbeat.elapsed_s,
                    "pid": heartbeat.pid,
                },
            )

    _gauge_emitter_instance: _observability.CoordinatorGaugeEmitter | None

    @property
    def _gauge_emitter(self) -> _observability.CoordinatorGaugeEmitter:
        """Return the host-bound gauge emitter, built on first use."""
        emitter = getattr(self, "_gauge_emitter_instance", None)
        if emitter is None:
            emitter = _observability.CoordinatorGaugeEmitter(
                snapshot=lambda: self._observability_snapshot(),
                record_event=lambda name, fields, **kwargs: self._record_event(
                    name, fields, **kwargs
                ),
                metrics_registry=lambda: self._metrics_registry,
                alert_tracker=lambda: self._alert_tracker,
                observed_inflight_repos=self._observed_inflight_repos,
                observed_circuit_breaker_states=self._observed_circuit_breaker_states,
                clock=self._monotonic,
            )
            self._gauge_emitter_instance = emitter
        return emitter

    def _emit_observability_tick(self) -> None:
        """Update live gauges and durably record alert state transitions."""
        self._gauge_emitter.emit_observability_tick()

    @staticmethod
    def _emit_lane_gauges(registry: ct.Any, snapshot: dict[str, ct.Any]) -> None:
        """Update the two fixed-cardinality auxiliary-lane gauges."""
        _observability.CoordinatorGaugeEmitter.emit_lane_gauges(registry, snapshot)

    def _record_gh_read_cache_stats(self) -> None:
        """Emit the enabled GitHub read-through cache counters (#3395)."""
        import hephaestus.automation.github_api as github_api

        cache_obj = getattr(github_api, "_gh_read_cache", None)
        if cache_obj is None:
            return
        self._record_event("gh_read_cache_stats", cache_obj.stats())

    def _wake_completion_wait(self) -> None:
        """Wake the coordinator without writing a sentinel into its bounded queue."""
        self._completion_wakeup.set()

    def run(self) -> int:
        """Run the pipeline to quiescence (or interrupt) and return the exit code."""
        started = self._monotonic()
        if self._install_signals:
            self._install_signal_handlers()
        try:
            if self._metrics_server is not None:
                self._metrics_server.start()
            self._record_event(
                "run_start",
                {
                    "org": self.config.org,
                    "repos": self.config.repos,
                    "repo_source": "streamed" if self.config.repo_source_factory else "explicit",
                    "issues": self.config.issues,
                    "prs": self.config.prs,
                    "loops": self.config.loops,
                    "max_workers": self.config.max_workers,
                    "package_version": self.config.package_version,
                    "source_revision": self.config.source_revision,
                    "run_identity": self.config.run_identity,
                },
            )
            self._loops_run = 1
            self._seed_pass()
            while True:
                if self._immediate or self._grace_exceeded():
                    self._teardown_immediate()
                    break
                self._wake_timers()
                self._drain_completions()
                self._emit_observability_tick()
                self._record_gh_read_cache_stats()
                self._observe_implementer_progress()
                self._observe_agent_heartbeats()
                if self.shutdown.is_set():
                    # Graceful: stop admitting; drain in-flight to RESUMABLE.
                    if not self.in_flight and not self.auxiliary_in_flight:
                        break
                    self._wait_for_completion(timeout=0.2)
                    continue
                self._drain_queues()
                self._drain_repo_entry_source()
                self._drain_repo_issue_sources()
                self._drain_direct_pr_source()
                self._drain_direct_issue_source()
                if self._all_idle():
                    if self._idle_since is None:
                        self._idle_since = self._monotonic()
                    if not self._reseed_if_converged():
                        break
                    continue
                self._idle_since = None
                self._idle_wait()
        except Exception:
            logger.exception("pipeline run failed")
            self._fatal = True
        finally:
            try:
                # Reap both lanes before final records and reports. The launch
                # intake remains owned while those consumers use its paths.
                self._shutdown_pool()
                self._finalize_resumable()
                exit_code = self._exit_code()
                stats = summary_mod.RunStats(
                    exit_code=exit_code,
                    loops_run=self._loops_run,
                    agent_job_count=self._agent_job_count,
                    agent_job_time_s=self._agent_job_time_s,
                    wall_s=self._monotonic() - started,
                    auxiliary_job_count=self._auxiliary_job_count,
                    auxiliary_job_time_s=self._auxiliary_job_time_s,
                    auxiliary_job_failure_count=self._auxiliary_job_failure_count,
                    auxiliary_job_deferred_count=self._auxiliary_job_deferred_count,
                )
                summary_items = self._effective_items()
                preserved = self._active_preserved_worktrees()
                recovery_preserved = self._active_recovery_worktrees()
                try:
                    self._record_event(
                        "run_end",
                        {
                            "exit_code": exit_code,
                            "interrupted": stats.interrupted,
                            "items": len(summary_items),
                            "agent_jobs": self._agent_job_count,
                            "wall_s": stats.wall_s,
                        },
                    )
                    summary_mod.print_summary(
                        summary_items,
                        stats,
                        preserved,
                        json_out=self.config.json_out,
                        recovery_preserved=recovery_preserved,
                        terminal_summary=(
                            self._terminal_summary if self._terminal_summary.total else None
                        ),
                    )
                finally:
                    if self._metrics_server is not None:
                        self._metrics_server.stop()
            finally:
                self._cleanup_repo_intakes()
        return exit_code

    def _cleanup_repo_intakes(self) -> None:
        """Remove launch-owned intakes after both worker lanes stop.

        Each preserved failure is reported with its retained path and the
        corrupted-worktree runbook name. Cleanup failures never change the
        computed run exit code.
        """
        try:
            failures = self.pool.cleanup_repo_intakes()
        except Exception:
            logger.exception("repository-intake cleanup boundary failed")
            return
        for failure in failures:
            logger.warning(
                "repository-intake launch cleanup preserved %s; recover with "
                "docs/runbooks/corrupted-worktree.md: %s",
                failure.path,
                failure.error,
            )
            self._record_event(
                "repo_intake_cleanup_preserved",
                {"path": failure.path, "error": failure.error},
            )

    def _effective_items(self) -> list[ct.WorkItem]:
        """Return latest logical items, collapsing superseded re-seed attempts."""
        return summary_mod.latest_logical_items(self.items)

    def _active_preserved_worktrees(self) -> list[work_item_mod.PreservedWorktree]:
        """Return extant failed-item worktrees for the latest logical items."""
        failed_items = {
            (item.repo, item.issue or item.pr or 0)
            for item in self._effective_items()
            if item.result is not None and not item.result.passed
        }
        active: list[work_item_mod.PreservedWorktree] = []
        seen: set[work_item_mod.PreservedWorktree] = set()
        for repo, issue_or_pr, path in self.preserved:
            entry = (repo, issue_or_pr, path)
            if entry in seen or (repo, issue_or_pr) not in failed_items or not Path(path).exists():
                continue
            seen.add(entry)
            active.append(entry)
        return active

    def _active_recovery_worktrees(self) -> list[work_item_mod.PreservedWorktree]:
        """Return extant receipt-backed detached-review recovery worktrees."""
        active: list[work_item_mod.PreservedWorktree] = []
        seen: set[work_item_mod.PreservedWorktree] = set()
        for repo, issue_or_pr, path in self.recovery_preserved:
            entry = (repo, issue_or_pr, path)
            if entry in seen or not Path(path).exists():
                continue
            seen.add(entry)
            active.append(entry)
        return active

    def _exit_code(self) -> int:
        """130 on interrupt; 1 on any effective fail/skip/blocked; 0 clean."""
        if self.shutdown.is_set():
            # Interrupt deliberately takes priority over non-passing ledger
            # entries and fatal coordinator errors: a signal means the run did
            # not complete, so wrappers must classify it as cancellation even
            # if earlier work had already failed.
            return 130
        if self._fatal:
            return 1
        if self._terminal_summary.total:
            passing = self._terminal_summary.dispositions.get("pass", 0)
            return 1 if passing < self._terminal_summary.total else 0
        effective_results = [item.result for item in self._effective_items() if item.result]
        results = effective_results or self.ledger
        if any(not result.passed for result in results):
            return 1
        return 0

    def _all_idle(self) -> bool:
        """Return True when no ready, leased, timed, or in-flight work remains."""
        return (
            all(len(q) == 0 for q in self.queues.values())
            and not self.timers
            and not self.in_flight
            and not self.auxiliary_in_flight
            and not self._leases
            and not self._pending_handoffs
            and self._direct_issue_source is None
            and self._direct_pr_source is None
            and self._repo_entry_source is None
            and not self._repo_issue_sources
        )

    def _record_terminal_result(self, item: ct.WorkItem) -> None:
        """Aggregate one completed/resumable item and trim detailed retention.

        The local result collections are an operator convenience, not recovery
        state.  Keep only the configured newest completed details while a
        constant-space aggregate preserves the full run's pass/fail/total
        reporting and exit status.
        """
        if item.result is None or item.payload.get("_summary_recorded", False):
            return
        item.payload["_summary_recorded"] = True
        if item.kind is work_item_mod.ItemKind.ISSUE and item.issue is not None:
            self._terminal_issue_keys.add((item.repo, item.issue))
        self._observe_timing(item, activity=work_item_mod.PhaseActivity.ACTIVE)
        summary = work_item_mod.sanitized_terminal_summary(
            item, source_revision=self.config.source_revision
        )
        receipt = item.timing_receipt
        self._record_event(
            "terminal_timing_summary",
            summary,
            receipt.to_dict() if receipt is not None else {},
        )
        self._terminal_summary.record(item)
        self._seen_item_ids.discard(id(item))

        # Single identity scan: locate the item; collect recorded indices.
        item_index: int | None = None
        recorded_indices: list[int] = []
        for index, candidate in enumerate(self.items):
            if candidate is item:
                item_index = index
            elif candidate.payload.get("_summary_recorded", False):
                recorded_indices.append(index)

        retained = self.config.terminal_detail_capacity
        keep_older = max(retained - (item_index is not None), 0)
        if item_index is not None:
            del self.items[item_index]
            self.items.append(item)
            recorded_indices = [i - (i > item_index) for i in recorded_indices]

        for index in reversed(recorded_indices[:-keep_older] if keep_older else recorded_indices):
            self.items.pop(index)

        # The sink may record a result before a cleanup job completes.  At
        # most C such items can coexist, so these lists are bounded by N + C
        # between records and by N after every terminal completion.
        if len(self.ledger) > retained:
            del self.ledger[:-retained]
        if len(self.preserved) > retained:
            del self.preserved[:-retained]
        if len(self.recovery_preserved) > retained:
            del self.recovery_preserved[:-retained]

    def _claim_item(self, stage_name: ct.StageName, *, index: int = 0) -> ct.WorkItem | None:
        """Claim one ready item while retaining its source-stage capacity."""
        lease = self.queues[stage_name].claim_at(index)
        if lease is None:
            return None
        item = lease.item
        item_id = id(item)
        self._leases[item_id] = lease
        return item

    def _restore_source_lease(self, item: ct.WorkItem) -> bool:
        """Return an active item lease to its source queue without a transition."""
        self._pending_handoffs.pop(id(item), None)
        lease = self._leases.pop(id(item), None)
        if lease is None:
            return False
        lease.restore()
        return True

    def _release_source_lease(self, item: ct.WorkItem) -> bool:
        """Release an active lease when work leaves every stage queue.

        Timers and terminal sink completion are neither source restores nor
        destination-first handoffs.  The external owner takes responsibility
        for the item, so release its source slot directly without disturbing a
        different queue head selected ahead of it by topo scheduling.
        """
        self._pending_handoffs.pop(id(item), None)
        lease = self._leases.pop(id(item), None)
        if lease is None:
            return False
        lease.release()
        return True

    def _activate_handoff(
        self,
        item: ct.WorkItem,
        target: ct.StageName,
        *,
        enter: bool,
        result: ct.ItemResult | None,
    ) -> None:
        """Publish a route only after its destination accepted the item."""
        source = item.stage
        self._clear_implementation_file_claims_on_exit(item, target)
        source_auxiliary = self._is_auxiliary_stage(source)
        target_auxiliary = self._is_auxiliary_stage(target)
        if not source_auxiliary and target_auxiliary:
            self._live_work_permit_ids.discard(id(item))
            self._learning_work_permit_ids.add(id(item))
        elif source_auxiliary and not target_auxiliary:
            self._learning_work_permit_ids.discard(id(item))
            self._live_work_permit_ids.add(id(item))
        item.stage = target
        if enter:
            item.state = "ENTER"
            item.payload["_enter_pending"] = True
            item.add_history_event(target, item.state, note="enqueued")
        if result is not None:
            item.result = result
        self._record_event("push", target.value, self._item_key(item))

    def _handoff_item(
        self,
        item: ct.WorkItem,
        target: ct.StageName,
        *,
        enter: bool,
        result: ct.ItemResult | None = None,
    ) -> bool:
        """Retain the source lease until the destination accepts the item."""
        lease = self._leases[id(item)]

        if target is item.stage:
            # RETRY to the source is a restore, not a self-handoff: a held
            # lease deliberately blocks its source's ``offer`` method.
            if result is not None:  # pragma: no cover - terminal target is FINISHED
                raise RuntimeError("terminal result cannot route to the source stage")
            return self._restore_source_lease(item)

        if not self._lane_handoff_capacity(item, target):
            accepted = False
        else:
            accepted = lease.handoff(self.queues[target])
        if accepted:
            self._leases.pop(id(item), None)
            self._pending_handoffs.pop(id(item), None)
            self._activate_handoff(item, target, enter=enter, result=result)
            self._progress = True
            return True

        pending = ct._PendingHandoff(item=item, target=target, enter=enter, result=result)
        existing = self._pending_handoffs.setdefault(id(item), pending)
        if existing != pending:  # pragma: no cover - no item can route twice while leased
            raise RuntimeError(f"conflicting pending handoff for {self._item_key(item)}")
        self._record_event(
            "handoff_pending",
            item.stage.value,
            target.value,
            self._item_key(item),
        )
        return False

    def _drain_pending_handoffs(self) -> None:
        """Retry every retained route whose destination may have opened."""
        self._drain_complementary_handoff_pairs()
        for item_id, pending in list(self._pending_handoffs.items()):
            lease = self._leases[item_id]
            item = pending.item
            if not self._lane_handoff_capacity(item, pending.target):
                continue
            if not lease.handoff(self.queues[pending.target]):
                continue
            self._leases.pop(item_id)
            self._pending_handoffs.pop(item_id, None)
            self._activate_handoff(
                item,
                pending.target,
                enter=pending.enter,
                result=pending.result,
            )
            self._record_event(
                "handoff_retry",
                item.stage.value,
                self._item_key(item),
            )
            self._progress = True

    def _grace_exceeded(self) -> bool:
        """Return True when a graceful shutdown has outlived its grace window."""
        return (
            self.shutdown.is_set()
            and self._grace_deadline is not None
            and self._monotonic() >= self._grace_deadline
        )

    def _idle_wait(self) -> None:
        """Wait for completion and retry stalled work through normal queue admission."""
        if self._progress:
            self._progress = False
            self._stalled_ticks = 0
        elif not self.in_flight and not self.auxiliary_in_flight and not self.timers:
            self._stalled_ticks += 1
            if self._stalled_ticks >= self._stall_ticks_before_retry:
                self._retry_stalled_queues()
                if self._progress:
                    return
        timeout = self._idle_poll_s
        if self.timers:
            timeout = min(timeout, max(0.01, self.timers[0][0] - self._monotonic()))
        self._wait_for_completion(timeout=timeout)

    def _retry_stalled_queues(self) -> None:
        """Use normal queue admission after a bounded number of idle ticks."""
        assert not self.in_flight and not self.auxiliary_in_flight, (  # noqa: S101
            "stalled retry requires no in-flight work"
        )
        self._stalled_ticks = 0
        logger.error(
            "pipeline stalled with no in-flight work; retrying queue admission; "
            "inflight_per_repo=%s",
            dict(self.inflight_per_repo),
        )
        self._drain_queues()

    def _timer_park(self, item: ct.WorkItem, delay_s: float) -> None:
        """Park *item* on the timer heap for ``delay_s`` seconds."""
        # A timer is outside every stage queue.  Release a normal drain's
        # source lease before parking so its capacity is not stranded while
        # preserving the timer's single owner for the work item.
        self._release_source_lease(item)
        wake = self._monotonic() + max(0.0, delay_s)
        heapq.heappush(self.timers, (wake, self._seq, item))
        self._seq += 1
        parked = item.payload.get(ct._WATCHDOG_STALL_NET_KEY)
        if parked is not None:
            # A deliberate park is patient waiting, not spinning. Slow-poll
            # steps that wait out a long timer must not accumulate toward
            # the stall budget.
            item.payload[ct._WATCHDOG_STALL_NET_KEY] = max(0.0, parked - max(0.0, delay_s))
        self._observe_timing(
            item,
            activity=work_item_mod.PhaseActivity.WAITING,
            retry_cause=work_item_mod.RetryCause.EXTERNAL_WAIT,
        )
        item.add_history_event(item.stage, item.state, note=f"timer-parked {delay_s:.1f}s")
        self._record_event("timer_park", item.stage.value, self._item_key(item), delay_s)

    def _wake_timers(self) -> None:
        """Move expired timer entries back only after their stage accepts them.

        The timer heap owns an item until its stage queue accepts it.  An
        expired entry whose stage is at capacity remains at the heap head for a
        later tick; it is ordinary bounded backpressure, not a pipeline fault.
        """
        now = self._monotonic()
        while self.timers and self.timers[0][0] <= now:
            _, _, item = self.timers[0]
            if not self._push_item(item, item.stage, enter=False, defer_if_full=True):
                return
            heapq.heappop(self.timers)
            self._progress = True

    def _park_resumable(self, item: ct.WorkItem) -> None:
        """Park *item* as RESUMABLE at its current stage (interrupt semantics).

        Never FAILED: durable writes precede queue pushes, so a restart's
        seeding reconstruction resumes exactly here with no shutdown
        bookkeeping.
        """
        if self._fleet_executor is not None and item.issue == self._fleet_executor.attempt.issue:
            self._hold_fleet_item(item, "reconciliation_required", reason="fleet_run_interrupted")
            return
        self._record_resumable_recovery_worktrees(item)
        self._release_source_lease(item)
        item.result = ct.ItemResult(
            passed=False,
            reason=f"resumable at {item.stage.value}",
            final_stage=item.stage,
        )
        self._record_terminal_result(item)
        self._release_work_permit(item)
        item.add_history_event(item.stage, item.state, note="interrupted; resumable")
        self._record_event("resumable", self._item_key(item), item.stage.value, item.state)
        logger.info(
            "interrupt: item %s RESUMABLE at %s (never failed)",
            self._item_key(item),
            item.stage.value,
        )

    def _record_resumable_recovery_worktrees(self, item: ct.WorkItem) -> None:
        """Retain receipt-backed recovery paths when shutdown skips FinishedStage.

        A worker writes a remote-drift receipt before returning the result that
        triggers a fresh review.  A shutdown can park that item before it ever
        reaches ``FinishedStage``, so collect the same durable evidence here
        for the interrupt summary rather than losing the operator guidance.
        """
        direct_publication_interrupted = (
            item.worktree
            and item.payload.get("direct_pr_worktree") == item.worktree
            and item.state in {"ADDRESS_WAIT", "PUSH_WAIT"}
        )
        if direct_publication_interrupted or (
            item.worktree
            and is_inspection_only_detached_push_failure(item.payload.get("detached_push_failure"))
        ):
            entry = (item.repo, item.issue or item.pr or 0, item.worktree)
            if entry not in self.recovery_preserved:
                self.recovery_preserved.append(entry)
        if item.issue is None or item.pr is None:
            return
        try:
            worktrees = list_direct_review_recovery_paths(
                repo_root=ct._effective_repo_root(self.config, item.repo),
                issue=item.issue,
                pr=item.pr,
            )
        except (OSError, RuntimeError) as error:
            logger.warning(
                "interrupt:%s: could not read detached-review recovery receipts: %s",
                item.issue or item.repo,
                error,
            )
            return
        for worktree in worktrees:
            entry = (item.repo, item.issue, str(worktree))
            if entry not in self.recovery_preserved:
                self.recovery_preserved.append(entry)

    @staticmethod
    def _job_result_event_fields(
        result: JobResult, *, job: object | None = None
    ) -> dict[str, ct.Any]:
        """Return bounded, output-free job result fields for durable event logs."""
        return _observability.job_result_event_fields(
            result,
            job=job,
            error_class_fn=CoordinatorRuntime._job_result_error_class,
            add_lock_fields_fn=CoordinatorRuntime._maybe_add_lock_fields,
            add_source_workspace_recovery_fn=(
                CoordinatorRuntime._maybe_add_source_workspace_recovery
            ),
            add_rebase_failure_diagnostic_fn=(
                CoordinatorRuntime._maybe_add_rebase_failure_diagnostic
            ),
            add_merge_admission_fn=CoordinatorRuntime._maybe_add_merge_admission,
        )

    @staticmethod
    def _maybe_add_lock_fields(fields: dict[str, ct.Any], value: object, error: str | None) -> None:
        """Add lock-related fields if the result indicates a lock failure."""
        if error not in {"lock_timeout", "lock_metadata_error"}:
            return
        lock_fields = repository_operation_lock_event_fields(value)
        if lock_fields is not None:
            fields["lock"] = lock_fields
            return
        if not (
            isinstance(value, dict)
            and value.get("failure_kind") in {"lock_timeout", "lock_metadata_error"}
        ):
            lock_contention = repository_contention_event_fields(value)
            if lock_contention is not None:
                fields["lock_contention"] = lock_contention

    @staticmethod
    def _maybe_add_source_workspace_recovery(fields: dict[str, ct.Any], value: object) -> None:
        """Add source workspace recovery fields if present."""
        if not isinstance(value, dict):
            return
        if value.get("failure_kind") != "source_workspace_ownership":
            return
        recovery = bounded_source_workspace_recovery(value.get("source_workspace_recovery"))
        if recovery is not None:
            fields["source_workspace_recovery"] = recovery

    @staticmethod
    def _maybe_add_rebase_failure_diagnostic(
        fields: dict[str, ct.Any], value: object, diagnostics: dict[str, str]
    ) -> None:
        """Add rebase failure diagnostic if the result indicates a rebase failure."""
        if not isinstance(value, dict):
            return
        if value.get("failure_kind") not in {"signing", "continuation"}:
            return
        if value.get("phase") not in {"stage_conflicts", "validate_index", "rebase_continue"}:
            return
        fields["rebase_failure_diagnostic"] = {
            "failure_kind": value["failure_kind"],
            "phase": value["phase"],
            "returncode": value.get("returncode"),
            "receipt_error": redact_diagnostic_text(str(value.get("receipt_error") or ""))[-500:],
            "stdout_tail": diagnostics.get("stdout_tail", ""),
            "stderr_tail": diagnostics.get("stderr_tail", ""),
        }

    @staticmethod
    def _maybe_add_merge_admission(fields: dict[str, ct.Any], value: object) -> None:
        """Add merge admission outcome and bounded evidence if present."""
        if not isinstance(value, MergeWaitCycleCompleted):
            return
        fields["merge_admission"] = {
            "outcome": value.outcome,
            "attempted": value.attempted,
        }
        if value.unresolved_thread_count:
            # Name the reason a blocked merge could not proceed.
            fields["merge_admission"]["unresolved_thread_count"] = value.unresolved_thread_count

    @staticmethod
    def _job_result_error_class(result: JobResult) -> str | None:
        """Classify job failures without persisting raw error text."""
        if result.error is None:
            return None
        if result.interrupted:
            return "interrupted"
        if result.error.startswith("worker_crash:"):
            return "worker_crash"
        if error_class := durable_error_class(result.error):
            return error_class
        value = result.value if isinstance(result.value, dict) else {}
        failure_kind = value.get("failure_kind")
        if is_durable_failure_kind(failure_kind):
            return failure_kind
        if result.error == "timeout":
            return "timeout"
        return "error"

    def _drain_planning_one(self) -> bool:
        """Dispatch at most one eligible PLANNING item and preserve retry order."""
        stage_name = ct.StageName.PLANNING
        queue = self.queues[stage_name]
        for index, candidate in enumerate(queue.snapshot()):
            if self.shutdown.is_set():
                return False
            if id(candidate) in self._delay_less_retry_ids:
                continue
            item = self._claim_item(stage_name, index=index)
            if item is not candidate:  # pragma: no cover - coordinator-thread atomic
                if item is not None:
                    self._restore_source_lease(item)
                continue
            if not self._admit(item):
                self._restore_source_lease(item)
                continue
            self._record_event("drain", stage_name.value, self._item_key(item))
            self._run_item(item)
            return True
        return False

    def _drain_fair_planning_implementation(self) -> None:
        """Alternate turns with bounded attempts and next-tick retry eligibility."""
        remaining = {
            stage_name: len(self.queues[stage_name])
            for stage_name in (ct.StageName.PLANNING, ct.StageName.IMPLEMENTATION)
        }
        unavailable: set[ct.StageName] = set()
        while not self.shutdown.is_set():
            preferred = (
                ct.StageName.IMPLEMENTATION
                if self._last_fair_stage is ct.StageName.PLANNING
                else ct.StageName.PLANNING
            )
            fallback = (
                ct.StageName.PLANNING
                if preferred is ct.StageName.IMPLEMENTATION
                else ct.StageName.IMPLEMENTATION
            )
            for stage_name in (preferred, fallback):
                if stage_name in unavailable:
                    continue
                if remaining[stage_name] == 0:
                    unavailable.add(stage_name)
                    continue
                dispatched = (
                    self._drain_implementation(max_dispatches=1)
                    if stage_name is ct.StageName.IMPLEMENTATION
                    else self._drain_planning_one()
                )
                if not dispatched:
                    unavailable.add(stage_name)
                    continue
                remaining[stage_name] -= 1
                self._last_fair_stage = stage_name
                self._drain_pending_handoffs()
                break
            else:
                return

    def _drain_queues(self) -> None:
        """Drain queues downstream-first with admission control."""
        self._delay_less_retry_ids.clear()
        # A transition that previously found a full target owns its source
        # lease.  Retry it before ordinary draining, then again after each
        # stage: draining a target can open exactly the slot it needs.
        self._drain_pending_handoffs()
        for stage_name in ct._DRAIN_ORDER:
            if self.shutdown.is_set():
                return
            if stage_name is ct.StageName.IMPLEMENTATION:
                self._drain_fair_planning_implementation()
                self._drain_pending_handoffs()
                continue
            if stage_name is ct.StageName.PLANNING:
                for _ in range(len(self.queues[stage_name])):
                    if not self._drain_planning_one():
                        break
                    self._last_fair_stage = ct.StageName.PLANNING
                    self._drain_pending_handoffs()
                continue
            q = self.queues[stage_name]
            for _ in range(len(q)):
                if self.shutdown.is_set():
                    return
                item = self._claim_item(stage_name)
                if item is None:  # pragma: no cover - len/claim are coordinator-thread atomic
                    break
                if not self._admit(item):
                    self._restore_source_lease(item)
                    continue
                self._record_event("drain", stage_name.value, self._item_key(item))
                self._run_item(item)
            self._drain_pending_handoffs()

    def _run_item(self, item: ct.WorkItem) -> None:  # noqa: C901
        """Drive one item: on_enter, then step until ct.JobRequest or outcome.

        Per-item try/except — a poisoned item routes to finished(fail) and
        never kills the loop.
        """
        self._progress = True
        self._observe_timing(item, activity=work_item_mod.PhaseActivity.ACTIVE)
        stage = self.stages[item.stage]
        ctx = self._ctx_for(item)
        pending_done = item.payload.pop("_pending_job_done", None)
        if isinstance(pending_done, dict) and isinstance(pending_done.get("result"), JobResult):
            try:
                stage.on_job_done(item, pending_done["result"], ctx)
            except Exception as exc:
                if self._park_recoverable_exception(item, exc):
                    if item.result is None:
                        item.payload["_pending_job_done"] = pending_done
                    return
                logger.exception(
                    "on_job_done poisoned item %s at %s",
                    self._item_key(item),
                    item.stage.value,
                )
                self._finish(item, passed=False, reason="poisoned: on_job_done raised")
                return
            item.payload.pop("_recoverable_github_retries", None)
            self._register_pipeline_writer_worktree(
                item, pending_done.get("job"), pending_done["result"]
            )
            on_done_state = pending_done.get("on_done_state")
            item.state = (
                on_done_state.value
                if isinstance(on_done_state, ct.StageName)
                else str(on_done_state)
            )
            if self.shutdown.is_set() or self._pool_shut_down:
                self._park_resumable(item)
                return
        try:
            if item.payload.pop("_enter_pending", False):
                outcome = stage.on_enter(item, ctx)
                if outcome is not None:
                    self._route(item, outcome)
                    return
            for _ in range(ct._MAX_STEPS_PER_TICK):
                result = self._step_with_watchdog(stage, item, ctx)
                if isinstance(result, ct.Continue):
                    item.state = result.next_state
                    item.add_history_event(item.stage, item.state)
                    if (
                        item.kind is work_item_mod.ItemKind.REPO
                        and item.state == "SOURCE"
                        and isinstance(item.payload.get("_repo_issue_source"), ct.RepoIssueSource)
                    ):
                        source = item.payload["_repo_issue_source"]
                        # Setup work has completed. Move only its bounded
                        # cursor into the fair registry, releasing the REPO
                        # lease and provisional permit so one repository
                        # cannot monopolize the stage while it streams.
                        if not self._externalize_repo_issue_source(item, source):
                            # Admission reserves a registry slot before a
                            # setup item enters REPO. This fallback preserves
                            # liveness for an injected/custom queue that
                            # violates that invariant: a bounded timer owns
                            # the item until a cursor slot becomes free.
                            logger.debug("repo:%s: waiting for a source-registry slot", item.repo)
                            self._timer_park(item, ct._SOURCE_REGISTRY_RETRY_DELAY_S)
                        return
                    continue
                if isinstance(result, ct.JobRequest):
                    if self.config.dry_run:
                        descr = getattr(result.job, "descr", "") or type(result.job).__name__
                        logger.info(
                            "[dry-run] would submit %s: %s", type(result.job).__name__, descr
                        )
                        self._route(
                            item,
                            ct.StageOutcome(Disposition.ADVANCE, f"[dry-run] would {descr}"),
                        )
                        return
                    self._observe_timing(item, activity=work_item_mod.PhaseActivity.WAITING)
                    self._submit(item, result)
                    return
                self._route(item, result)
                return
            raise RuntimeError(
                f"stage {item.stage.value} exceeded {ct._MAX_STEPS_PER_TICK} steps in one tick"
            )
        except Exception as exc:
            if self._park_recoverable_exception(item, exc):
                return
            logger.exception(
                "pipeline item %s poisoned at %s; routing to finished(fail)",
                self._item_key(item),
                item.stage.value,
            )
            self._finish(item, passed=False, reason=f"poisoned: {exc}")

    def _park_recoverable_exception(self, item: ct.WorkItem, exc: BaseException) -> bool:
        """Park one recoverable stage exception and report whether it was parked."""
        if isinstance(exc, InterruptedError) and self.shutdown.is_set():
            logger.warning(
                "shutdown interrupted item %s at %s; parking resumable",
                self._item_key(item),
                item.stage.value,
            )
            self._park_resumable(item)
            return True
        if is_transient_subprocess_error(exc):
            logger.warning(
                "transient provider failure for item %s at %s; parking resumable",
                self._item_key(item),
                item.stage.value,
            )
            self._park_resumable(item)
            return True
        github_failure = _classify_github_failure(exc, now_epoch=time.time())
        if github_failure is not None:
            kind, retry_after = github_failure
            if kind == "github_rate_limit":
                # The account budget is spent. This is a wait, not a defect in
                # the item, so park until the quota resets instead of failing
                # the item permanently.
                delay = max(0.0, float(retry_after) + 5.0)
                logger.warning(
                    "GitHub rate limit reached for item %s at %s; parking resumable "
                    "for %.0fs until the quota resets",
                    self._item_key(item),
                    item.stage.value,
                    delay,
                )
                self._timer_park(item, delay)
                return True
            allowed = {
                "github_unavailable",
                "comment_journal_read_error",
                "github_cli_error",
            }
            if kind == "github_timeout" and type(exc).__name__ != "TimeoutExpired":
                allowed.add(kind)
            if kind not in allowed:
                return False
            retries = int(item.payload.get("_recoverable_github_retries", 0)) + 1
            item.payload["_recoverable_github_retries"] = retries
            if retries > 5:
                logger.warning(
                    "recoverable GitHub failure (%s) persisted for item %s at %s; "
                    "parking resumable after %d retries",
                    kind,
                    self._item_key(item),
                    item.stage.value,
                    retries - 1,
                )
                self._park_resumable(item)
                return True
            delay = max(float(retry_after), min(60.0, float(2 ** (retries - 1))))
            logger.warning(
                "transient GitHub failure (%s) for item %s at %s; parking retry %d/5 for %.0fs",
                kind,
                self._item_key(item),
                item.stage.value,
                retries,
                delay,
            )
            self._timer_park(item, delay)
            return True
        return False

    def _step_with_watchdog(
        self, stage: stages_mod.Stage, item: ct.WorkItem, ctx: stages_mod.StageContext
    ) -> ct.StageStepResult:
        """Run one stage.step, warning when it breaches the <~60s contract.

        Every no-progress step (Continue or RETRY) is charged to the item's
        net-stall budget, including steps inside the contract. A step that
        yields progress clears the budget; a timer park subtracts its delay.
        When the net total exceeds ``_WATCHDOG_STALL_BUDGET_S`` the item is
        poisoned: a fast or slow no-progress loop must fail the item instead
        of looping forever.
        """
        t0 = self._monotonic()
        result = stage.step(item, ctx)
        elapsed = self._monotonic() - t0
        if isinstance(result, ct.JobRequest) or (
            isinstance(result, ct.StageOutcome) and result.disposition is not Disposition.RETRY
        ):
            # Progress or a routed outcome: the spin signature is absent.
            item.payload.pop(ct._WATCHDOG_STALL_NET_KEY, None)
            if elapsed > self._step_watchdog_s:
                logger.warning(
                    "stage.step stalled: %s %s took %.1fs (contract: <%.0fs)",
                    item.stage.value,
                    self._item_key(item),
                    elapsed,
                    self._step_watchdog_s,
                )
            return result
        if elapsed > self._step_watchdog_s:
            logger.warning(
                "stage.step stalled: %s %s took %.1fs (contract: <%.0fs)",
                item.stage.value,
                self._item_key(item),
                elapsed,
                self._step_watchdog_s,
            )
        net = float(item.payload.get(ct._WATCHDOG_STALL_NET_KEY) or 0.0) + elapsed
        item.payload[ct._WATCHDOG_STALL_NET_KEY] = net
        if net >= self._watchdog_stall_budget_s:
            raise RuntimeError(
                f"watchdog: {item.stage.value} {self._item_key(item)} exceeded "
                f"{self._watchdog_stall_budget_s:.0f}s of net stalled steps "
                f"({net:.0f}s accumulated) without submitting a job or advancing"
            )
        return result

    def _route(  # noqa: C901 - disposition table includes an auxiliary detour
        self, item: ct.WorkItem, outcome: ct.StageOutcome
    ) -> None:
        """Apply the Disposition-to-action table (plan #1817)."""
        if outcome.disposition is not Disposition.RETRY:
            item.payload.pop("_recoverable_github_retries", None)
        if item.stage is ct.StageName.REPO and item.payload.get(_DIRECT_SCOPE_BOOTSTRAP_KEY, False):
            self._route_direct_scope_bootstrap(item, outcome)
            return
        fleet_placement = (
            self._fleet_executor is not None and self._fleet_executor.attempt.mode == MODE_PLACEMENT
        )
        if (
            self._fleet_executor is not None
            and item.issue == self._fleet_executor.attempt.issue
            and (
                outcome.disposition is not Disposition.ADVANCE
                or item.stage
                not in {
                    ct.StageName.PLANNING,
                    ct.StageName.PLAN_REVIEW,
                    *({ct.StageName.IMPLEMENTATION} if fleet_placement else set()),
                }
            )
        ):
            hold = (
                "new_admission_required"
                if outcome.disposition is Disposition.ADVANCE
                else "reconciliation_required"
            )
            self._hold_fleet_item(item, hold, reason=outcome.note)
            return
        route = self._routes.get(item.stage)
        if route is None:
            # A stage absent from this run's (possibly scope-trimmed) route
            # table has no next/fail mapping — routing it would KeyError. This
            # happens when a seeder-created REPO item is poisoned under a
            # partial ``--stages`` scope whose ``trimmed_routes`` omits REPO
            # (#2294). Fail closed to the sink instead of crashing the whole
            # run, which the poison handler that called us already intends.
            logger.error(
                "coordinator: %s has no route in this run's stage scope; "
                "finishing failed instead of crashing (%s)",
                item.stage.value,
                outcome.note or "unroutable",
            )
            reason = outcome.note or f"unroutable:{item.stage.value}"
            self._finish(item, passed=False, reason=reason)
            return
        disposition = outcome.disposition

        if item.stage is ct.StageName.FINISHED:
            # Sink outcomes are terminal: the result is already recorded.
            self._record_event("done", self._item_key(item), outcome.note)
            self._record_terminal_result(item)
            self._release_source_lease(item)
            self._release_work_permit(item)
            return

        if disposition is Disposition.ADVANCE:
            if item.stage is ct.StageName.PLAN_REVIEW and item.learning_intents:
                # Preserve the scope-trimmed primary destination before the
                # auxiliary detour. A planner-only run must return to its sink
                # instead of escaping into implementation.
                item.learning_resume_stage = route.next
                self._persist_learning_intents(item)
                target = ct.StageName.LEARNING
            else:
                target = route.next
            if target is ct.StageName.FINISHED:
                reason = str(item.payload.pop("_learning_primary_reason", ""))
                if item.post_processing is not None:
                    self._handoff_item(
                        item,
                        ct.StageName.FINISHED,
                        enter=True,
                        result=item.post_processing.result,
                    )
                else:
                    self._finish(item, passed=True, reason=reason or outcome.note or "advance")
            else:
                self._handoff_item(item, target, enter=True)
            return

        if disposition is Disposition.RETRY:
            self._route_retry(item, outcome)
            return

        if disposition is Disposition.FAIL_BACK:
            self._route_fail_back(item, outcome, route)
            return

        if disposition is Disposition.SKIP:
            self._finish(item, passed=False, reason=f"skip: {outcome.note}")
            return
        if disposition is Disposition.EJECT:
            item.result = ct.ItemResult(
                passed=True,
                reason=f"ejected: {outcome.note}",
                final_stage=item.stage,
            )
            self._record_terminal_result(item)
            self._release_source_lease(item)
            self._release_work_permit(item)
            return
        if disposition is Disposition.BLOCKED:
            self._finish(item, passed=False, reason=f"blocked: {outcome.note}")
            return
        if disposition is Disposition.FINISH_PASS:
            if item.stage is ct.StageName.MERGE_WAIT and item.learning_intents:
                primary_reason = outcome.note or "merged"
                item.payload["_learning_primary_reason"] = primary_reason
                terminal_result = ct.ItemResult(
                    passed=True,
                    reason=primary_reason,
                    final_stage=ct.StageName.MERGE_WAIT,
                )
                try:
                    item.compact_for_post_processing(terminal_result)
                    self._persist_learning_intents(item)
                except (OSError, RuntimeError, TypeError, ValueError) as exc:
                    logger.warning(
                        "merge_wait:%s: could not persist ancillary learning: %s",
                        item.issue or item.repo,
                        exc,
                    )
                    item.payload.setdefault("learning_failures", []).append(
                        {"key": "post_merge", "error": str(exc)[:1000]}
                    )
                    item.learning_intents.clear()
                    self._handoff_item(
                        item,
                        ct.StageName.FINISHED,
                        enter=True,
                        result=terminal_result,
                    )
                    return
                self._handoff_item(
                    item,
                    ct.StageName.LEARNING,
                    enter=True,
                    result=terminal_result,
                )
                return
            self._finish(item, passed=True, reason=outcome.note or "pass")
            return
        # FINISH_FAIL (exhaustive over Disposition)
        self._finish(item, passed=False, reason=outcome.note or "fail")

    def _route_direct_scope_bootstrap(self, item: ct.WorkItem, outcome: ct.StageOutcome) -> None:
        """Activate direct cursors only after their checkout proof succeeds.

        A partial pipeline scope deliberately omits ``REPO`` from its route
        table.  This internal setup item therefore has its own tiny terminal
        protocol instead of widening the operator-selected stage scope.  It
        never reaches an agent-capable stage unless the repo stage completed
        clone-plus-sync and then prepared the label vocabulary.
        """
        if outcome.disposition is Disposition.RETRY:
            self._route_retry(item, outcome)
            return
        if outcome.disposition is not Disposition.FINISH_PASS:
            self._direct_scope_bootstrap_pending = False
            self._finish(
                item,
                passed=False,
                reason=outcome.note or "direct scope checkout preparation failed",
            )
            return
        base_sha = item.payload.get(direct_scope_keys.DIRECT_SCOPE_BASE_SHA_KEY)
        if not direct_scope_keys.is_full_commit_sha(base_sha):
            if not self.config.dry_run:
                self._direct_scope_bootstrap_pending = False
                self._finish(
                    item,
                    passed=False,
                    reason="direct scope checkout returned an invalid default-branch SHA",
                )
                return
            # Dry-run never submits checkout or implementation jobs, so it
            # cannot truthfully obtain an immutable checkout SHA. Do not
            # attach a fake pin: direct items retain normal preview behavior
            # while real runs still fail closed without the proof.
            base_sha = ""
        try:
            repo_root = Path(str(self._ctx_for_repo(item.repo).paths.repo_root))
            store = None
            if repo_root.is_dir():
                state_root = ct._effective_repo_state_root(self.config, item.repo)
                store = IssueWaveStore(state_root, self.config.org, item.repo)
                checkpoint = store.load()
            elif self.config.dry_run:
                checkpoint = None
            else:
                raise IssueWaveError("direct scope checkout is missing")
            if checkpoint is not None and checkpoint.status == "active":
                assert store is not None  # noqa: S101
                linked_issues = set(self.config.issues)
                for pr_number in self.config.prs:
                    issue_number = self._ctx_for_repo(item.repo).github.find_issue_for_pr(pr_number)
                    if issue_number is None:
                        raise IssueWaveError(f"PR #{pr_number} has no linked wave issue")
                    linked_issues.add(issue_number)
                self._direct_wave_lease = store.bind_recovery_scope(
                    issue_numbers=linked_issues,
                    current_main_sha=base_sha,
                )
            else:
                self._direct_wave_lease = None
            if self._direct_wave_lease is not None:
                self._wave_mode_active = True
            # This is intentionally after recovery membership validation: an
            # invalid direct scope must not create or mutate state labels.
            self._ctx_for_repo(item.repo).github.ensure_state_labels()
            self._begin_direct_pr_source(item.repo, base_sha)
            self._begin_direct_issue_source(item.repo, base_sha)
            self._direct_scope_repo = item.repo
            self._direct_scope_base_sha = base_sha
        except Exception as exc:
            self._direct_scope_bootstrap_pending = False
            logger.warning(
                "direct scope for %s could not initialize after sync: %s", item.repo, exc
            )
            self._finish(item, passed=False, reason=f"direct scope initialization failed: {exc}")
            return

        # A successful bootstrap is coordinator plumbing, not an issue/repo
        # result.  Free its sole bounded slot before admitting the first
        # direct entry, mirroring successful REPO-source externalization.
        self._release_source_lease(item)
        self._release_work_permit(item)
        self._direct_scope_bootstrap_pending = False
        self._seen_item_ids.discard(id(item))
        with suppress(ValueError):
            self.items.remove(item)
        self._record_event("direct_scope_ready", item.repo)

    def _route_retry(self, item: ct.WorkItem, outcome: ct.StageOutcome) -> None:
        """Apply the RETRY row: heap-park on a recorded delay, else next tick.

        RETRY timer contract (base.py): the stage records its backoff in
        ``payload["retry_delay_s"]`` immediately before returning; a missing
        key means "retry on the next drain tick".

        A preview cannot make the label or comment change that a retry waits
        for, so under dry-run the item finishes with the planned work. A
        delay-less retry would otherwise read the same unchanged state on every
        tick and keep later issues out of the preview (#2948).
        """
        delay = item.payload.pop("retry_delay_s", None)
        if self.config.dry_run:
            pending = f"would wait {delay}s" if delay is not None else "would retry"
            self._finish(item, passed=False, reason=f"[dry-run] {pending}: {outcome.note}")
            return
        # Global retry budget (#3896). Every RETRY funnels through here, so a
        # per-item cap guarantees no item can park on the timer heap forever and
        # keep the coordinator's _all_idle() from ever becoming true. Stage-local
        # caps (dependency, git, merge) fire first; this is the safety net that
        # catches any unbounded retry loop.
        retries = int(item.payload.get("_coordinator_retry_total", 0)) + 1
        item.payload["_coordinator_retry_total"] = retries
        if retries > _COORDINATOR_MAX_RETRIES_PER_ITEM:
            logger.warning(
                "coordinator:%s: retry budget exhausted after %d retries; marking blocked: %s",
                item.issue or item.repo,
                retries - 1,
                outcome.note,
            )
            self._finish(item, passed=False, reason=f"retry_budget_exhausted: {outcome.note}")
            return
        if delay is None:
            if not self._restore_source_lease(item):
                raise RuntimeError("retry requires an owned source lease")
            self._delay_less_retry_ids.add(id(item))
        else:
            self._timer_park(item, float(delay))

    def _register_pipeline_writer_worktree(
        self,
        item: ct.WorkItem,
        job: object,
        result: JobResult,
    ) -> None:
        """Register a successful implementation writer worktree.

        The registry is coordinator-owned evidence: a future collision may
        supersede only when its holder path exactly matches this live,
        successful pipeline allocation.  It deliberately does not infer
        ownership from a conventional path such as ``issue-123``.
        """
        materialized = (
            isinstance(result.value, dict) and result.value.get(WORKTREE_MATERIALIZED_KEY) is True
        )
        if (
            not isinstance(job, GitJob)
            or job.op != "create_worktree"
            or (not result.ok and not materialized)
        ):
            return
        if item.stage is not ct.StageName.IMPLEMENTATION or not item.branch or not item.worktree:
            return
        expected_branch = job.kwargs.get("branch_name")
        if expected_branch != item.branch or bool(job.kwargs.get("isolated", False)):
            return
        key = (item.repo, item.branch)
        existing = self._pipeline_writer_worktrees.get(key)
        if existing is not None and existing is not item and existing.result is None:
            logger.error(
                "coordinator: refusing to replace live writer registration for %s at %s",
                item.repo,
                item.branch,
            )
            return
        self._pipeline_writer_worktrees[key] = item

    def _branch_worktree_owner_status(
        self, item: ct.WorkItem, branch: str, owner_path: str
    ) -> stage_base_mod.BranchWorktreeOwnerStatus:
        """Classify a branch holder as verified, pending, or unverified.

        A Git holder result by itself is not evidence of pipeline ownership.
        It becomes eligible for the documented first-writer-wins policy only
        when this run recorded the exact path after a successful writer
        worktree job and that sibling is still live. A matching in-flight
        create-worktree job may have obtained the holder before its completion
        is dequeued, so it is retried without consuming a work budget. All
        absent, stale, external, malformed, or cross-repository holders route
        to a terminal fail instead of silently dropping work.
        """
        if not branch or branch != item.branch or not owner_path:
            return "unverified"
        owner = self._pipeline_writer_worktrees.get((item.repo, branch))
        if (
            owner is not None
            and owner is not item
            and owner.result is None
            and owner.stage is not ct.StageName.FINISHED
            and owner.branch == branch
            and owner.worktree
            and Path(owner.worktree).resolve() == Path(owner_path).resolve()
        ):
            return "verified"
        for handle, candidate in self.in_flight.items():
            job = handle.job
            if (
                candidate is not item
                and candidate.repo == item.repo
                and candidate.branch == branch
                and candidate.stage is ct.StageName.IMPLEMENTATION
                and isinstance(job, GitJob)
                and job.op == "create_worktree"
                and job.kwargs.get("branch_name") == branch
                and not bool(job.kwargs.get("isolated", False))
            ):
                return "pending"
        return "unverified"

    def _route_fail_back(self, item: ct.WorkItem, outcome: ct.StageOutcome, route: Route) -> None:
        """Apply the FAIL_BACK row: reason-keyed regression, globally capped.

        Dry-run mutators never write the gate labels the earlier stage would
        re-check, so a dry-run regression would ping-pong until the safety
        cap while burning live reads — the item finishes with the
        would-regress note instead (its entry classification is the dry-run
        deliverable).
        """
        if self.config.dry_run:
            self._finish(item, passed=False, reason=f"[dry-run] would fail_back: {outcome.note}")
            return
        fail_backs = int(item.payload.get("_fail_backs", 0)) + 1
        item.payload["_fail_backs"] = fail_backs
        if fail_backs > ct._FAIL_BACK_CAP:
            self._finish(
                item,
                passed=False,
                reason=f"fail_back safety cap ({ct._FAIL_BACK_CAP}) exceeded: {outcome.note}",
            )
            return
        target = route.fail_routes.get(
            outcome.note, route.fail_routes.get("*", ct.StageName.FINISHED)
        )
        if target is ct.StageName.FINISHED:
            self._finish(item, passed=False, reason=outcome.note or "fail_back")
        else:
            if (
                item.stage is ct.StageName.PLAN_REVIEW
                and target is ct.StageName.PLANNING
                and outcome.note == "plan_changed"
            ):
                # A new drift event must not reuse the previous planning epoch.
                item.payload.pop("forced_planning_epoch_started", None)
                item.payload["update_plan_required"] = True
            self._handoff_item(item, target, enter=True)

    def _finish(self, item: ct.WorkItem, *, passed: bool, reason: str) -> None:
        """Set the item's result and hand it to the finished sink."""
        if self._fleet_executor is not None and item.issue == self._fleet_executor.attempt.issue:
            self._hold_fleet_item(item, "reconciliation_required", reason=reason)
            return
        writer_key = (item.repo, item.branch)
        if self._pipeline_writer_worktrees.get(writer_key) is item:
            self._pipeline_writer_worktrees.pop(writer_key, None)
        if item.stage is ct.StageName.REPO and item.payload.get(_DIRECT_SCOPE_BOOTSTRAP_KEY, False):
            self._direct_scope_bootstrap_pending = False
        if item.stage is ct.StageName.FINISHED:
            # Poisoned inside the sink: record directly, never re-queue.
            item.result = ct.ItemResult(passed=passed, reason=reason, final_stage=item.stage)
            if not item.payload.get("_recorded", False):
                self.ledger.append(item.result)
                item.payload["_recorded"] = True
            self._record_terminal_result(item)
            self._release_source_lease(item)
            self._release_work_permit(item)
            return
        result = ct.ItemResult(passed=passed, reason=reason, final_stage=item.stage)
        self._handoff_item(item, ct.StageName.FINISHED, enter=True, result=result)

    def _install_signal_handlers(self) -> None:
        """SIGINT/SIGTERM/SIGHUP -> one shutdown Event (first graceful, second immediate)."""

        def _handler(signum: int, frame: object) -> None:
            if self.shutdown.is_set():
                logger.warning(shutdown_signal_message(signum, self.config.grace_s, immediate=True))
                self._immediate = True
                self._escalate_teardown()
                self._wake_completion_wait()
            else:
                logger.warning(
                    shutdown_signal_message(signum, self.config.grace_s, immediate=False)
                )
                self.shutdown.set()
                self._worker_shutdown.set()
                self._grace_deadline = self._monotonic() + self.config.grace_s
                self._wake_completion_wait()

        sigs = [signal.SIGINT, signal.SIGTERM]
        if hasattr(signal, "SIGHUP"):  # pragma: no branch - always true on POSIX
            sigs.append(signal.SIGHUP)
        for sig in sigs:
            try:
                signal.signal(sig, _handler)
            except ValueError:  # pragma: no cover - not on the main thread
                logger.debug("cannot install handler for %s off the main thread", sig)

    def _escalate_teardown(self) -> None:
        """Send ``SIGKILL`` to every owned child group again.

        A repeated signal must act, even after a completed pool shutdown
        (#2966). This method only sends signals and does not wait, so a signal
        handler can call it. The bounded wait stays in the event loop.
        """
        killed = subprocess_registry.force_kill()
        if killed:
            logger.warning("forced teardown killed %d child process group(s)", len(killed))

    def _teardown_immediate(self) -> None:
        """Cancel the pool and synthesize interrupted results for in-flight items."""
        self.shutdown.set()
        self._worker_shutdown.set()
        self._force_shutdown.set()
        self._shutdown_pool()
        self._escalate_teardown()

    def _shutdown_pool(self) -> None:
        """Cancel the pool and park in-flight items RESUMABLE. Idempotent.

        Called on BOTH exit paths: the signal path (via
        :meth:`_teardown_immediate`) and — critically — the ``run()`` ``finally``
        block, so a fatal exception (which never sets ``self.shutdown``) still
        cancels the executor and reaps in-flight ``AgentJob`` subprocesses
        instead of leaking them (#2059). Guarded by ``_pool_shut_down`` so a
        signal-then-fatal (or double ``finally``) sequence shuts down once.
        """
        if self._pool_shut_down:
            return
        self._pool_shut_down = True
        if self._fatal:
            # Both pools share the host executor. Mark both lanes before
            # either pool can cancel work in the other lane.
            self._worker_shutdown.set()
            self._force_shutdown.set()
        try:
            # The worker event is separate from the operator-signal event.
            # Thus, a fatal exit cancels active work without changing exit 1
            # to an operator-interrupt exit (#2431).
            self.pool.shutdown(mark_interrupted=self._worker_shutdown.is_set() or self._fatal)
        except Exception:  # pragma: no cover - defensive
            logger.exception("pool shutdown raised")
        try:
            self.auxiliary_pool.shutdown(
                mark_interrupted=self._force_shutdown.is_set() or self._fatal
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception("auxiliary pool shutdown raised")
        try:
            self._drain_completions()
        except RuntimeError as exc:
            if str(exc) != "completion queue saturated":
                raise
        for item in list(self.in_flight.values()):
            self._park_resumable(item)
        for item in list(self.auxiliary_in_flight.values()):
            self._park_resumable(item)
        self.in_flight.clear()
        self.auxiliary_in_flight.clear()
        self.inflight_per_repo.clear()

    def _finalize_resumable(self) -> None:
        """Mark every still-live item RESUMABLE at its stage (never FAILED)."""
        if not self.shutdown.is_set() and not self._fatal:
            return
        leftovers: list[ct.WorkItem] = [item for _, _, item in self.timers]
        for stage_name, q in self.queues.items():
            if stage_name is ct.StageName.FINISHED:
                continue
            leftovers.extend(q.snapshot())
        leftovers.extend(self.in_flight.values())
        leftovers.extend(self.auxiliary_in_flight.values())
        leftovers.extend(lease.item for lease in self._leases.values())
        leftovers.extend(pending.item for pending in self._pending_handoffs.values())
        seen: set[int] = set()
        for item in leftovers:
            if id(item) in seen:
                continue
            seen.add(id(item))
            if item.result is None:
                self._park_resumable(item)
