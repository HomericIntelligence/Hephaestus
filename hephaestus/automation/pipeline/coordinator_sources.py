from __future__ import annotations

import logging
import uuid
from collections import deque
from contextlib import suppress

import hephaestus.automation.issue_waves as issue_waves_mod
import hephaestus.automation.loop_repo_manager as _repo_manager
import hephaestus.automation.pipeline.admission as _admission
import hephaestus.automation.pipeline.coordinator_types as ct
import hephaestus.automation.pipeline.seeding as _seeding
from hephaestus.automation.github_api.issues import parse_issue_dependencies
from hephaestus.automation.review_journal import CommentJournalReadError
from hephaestus.automation.state_labels import STATE_IMPLEMENTATION_GO

from .coordinator_contract import _CoordinatorHost
from .coordinator_issue_classification import _PERMANENT_ROW_CLASSIFICATION_ERRORS
from .direct_scope_keys import DIRECT_SCOPE_BOOTSTRAP_KEY
from .stages import StageGitHub
from .stages.repo.repo import SYNCED_MAIN_SHA_KEY
from .work_item import ItemKind

logger = logging.getLogger("hephaestus.automation.pipeline.coordinator")


class SourceCoordinator(_CoordinatorHost):
    """Own bounded repository, issue, and PR source cursors."""

    _repo_entry_source: ct._RepoEntrySource | None
    _idle_since: float | None
    _watch_refresh_failed: bool
    _excluded_issue_keys: set[tuple[str, int]]

    def _externalize_repo_issue_source(self, item: ct.WorkItem, source: ct.RepoIssueSource) -> bool:
        """Retire setup work and enroll its cursor in the bounded FIFO registry."""
        if len(self._repo_issue_sources) >= ct._work_window(self.config):
            return False

        item.payload.pop("_repo_issue_source", None)
        self._wave_mode_active |= source.wave_lease is not None
        self._repo_issue_sources.append(ct._ActiveRepoIssueSource(repo=item.repo, source=source))
        self._release_source_lease(item)
        self._release_work_permit(item)
        self._seen_item_ids.discard(id(item))
        with suppress(ValueError):  # provisional item is normally tracked
            self.items.remove(item)
        self._record_event("repo_source_activate", item.repo, len(self._repo_issue_sources))
        return True

    def _repo_source_slots_used(self) -> int:
        """Count active cursors and live REPO setup reservations."""
        candidates: dict[int, ct.WorkItem] = {}
        for queue in self.queues.values():
            for item in queue.snapshot():
                candidates[id(item)] = item
        for _wake, _sequence, item in self.timers:
            candidates[id(item)] = item
        for item in self.in_flight.values():
            candidates[id(item)] = item
        for lease in self._leases.values():
            candidates[id(lease.item)] = lease.item
        reservations = sum(
            item.kind is ItemKind.REPO and id(item) in self._live_work_permit_ids
            for item in candidates.values()
        )
        return len(self._repo_issue_sources) + reservations

    def _repo_source_can_admit(self) -> bool:
        """Return whether a detached repo cursor may classify and admit one issue."""
        return self.live_work_count < ct._work_window(self.config) and all(
            self.queues[stage].can_offer() for stage in ct._DIRECT_ISSUE_ENTRY_STAGES
        )

    def _drain_repo_issue_sources(self) -> None:
        """Run one round-robin admission attempt for every active repo cursor."""
        for _ in range(len(self._repo_issue_sources)):
            active = self._repo_issue_sources.popleft()
            if self._drain_repo_issue_source(active):
                self._repo_issue_sources.append(active)

    def _planning_probe_available(self, deferred: deque[ct._DeferredIssue]) -> bool:
        """Return whether a saturated source may classify into the planning reserve."""
        work_window = ct._work_window(self.config)
        planning_enabled = (
            self.config.scope is None or ct.StageName.PLANNING in self.config.scope.stages
        )
        return (
            planning_enabled
            and self.live_work_count >= work_window
            and self.live_work_count < work_window + 1
            and len(deferred) < work_window + 1
            and self.queues[ct.StageName.PLANNING].can_offer()
        )

    @staticmethod
    def _is_ordinary_main_stage(stage: ct.StageName) -> bool:
        """Return whether source lookahead defers an item instead of routing it."""
        return stage not in {
            ct.StageName.PLANNING,
            ct.StageName.REPO,
            ct.StageName.FINISHED,
            ct.StageName.LEARNING,
        }

    def _retry_repo_deferred(self, active: ct._ActiveRepoIssueSource) -> tuple[int, bool]:
        """Retry the oldest deferred row and preserve one admission per round."""
        deferred = active.deferred
        for _ in range(len(deferred)):
            record = deferred.popleft()
            item = record.item
            if item.issue is not None and (item.repo, item.issue) in self._live_issue_keys():
                self._progress = True
                continue
            if self._push_item(item, item.stage, enter=True, defer_if_full=True):
                self._progress = True
                return 1, False
            if item.issue is not None and (item.repo, item.issue) in self._live_issue_keys():
                self._progress = True
                continue
            deferred.appendleft(record)
            return 0, True
        return 0, False

    def _drain_repo_issue_source(  # noqa: C901 - source lifecycle is intentionally linear
        self, active: ct._ActiveRepoIssueSource
    ) -> bool:
        """Admit one eligible row, or probe a bounded FIFO for one planner."""
        repo = active.repo
        source = active.source
        pushed, blocked = self._retry_repo_deferred(active)
        if active.exhausted:
            return bool(active.deferred)
        if pushed or (blocked and not self._planning_probe_available(active.deferred)):
            return True

        work_window = ct._work_window(self.config)
        classifications = 0
        while classifications < work_window + 1:
            below_capacity = self._repo_source_can_admit()
            at_capacity = self.live_work_count >= work_window
            probe = self._planning_probe_available(active.deferred)
            if not below_capacity and not probe:
                return True
            metadata = source.pending
            if metadata is None:
                try:
                    metadata = next(source.metadata)
                except StopIteration:
                    active.exhausted = True
                    self._record_event("repo_source_complete", repo, source.seeded_count)
                    return bool(active.deferred)
                except Exception as exc:
                    logger.warning("repo:%s: discovery source failed: %s", repo, exc)
                    self._record_repo_source_failure(repo, f"discovery failed: {exc}")
                    active.exhausted = True
                    return bool(active.deferred)

            try:
                number = int(metadata["number"])
            except (KeyError, TypeError, ValueError) as exc:
                self._record_repo_source_failure(
                    repo, f"discovery failed: malformed metadata: {exc}"
                )
                active.exhausted = True
                return bool(active.deferred)
            github = self._ctx_for_repo(repo).github
            try:
                entry = self._classify_repo_issue_entry(repo, source, number, github)
            except Exception as exc:
                logger.warning("repo:%s: discovery source failed: %s", repo, exc)
                self._record_repo_source_failure(repo, f"discovery failed: {exc}")
                active.exhausted = True
                return bool(active.deferred)
            classifications += 1
            if entry is None:
                return True
            if entry.stage is None:
                logger.info("[%s] excluded: %s", repo, entry.reason)
                source.pending = None
                self._progress = True
                return True
            new_item = self._entry_to_item(entry, repo)
            if new_item.stage is ct.StageName.FINISHED and new_item.result is None:
                new_item.result = ct.ItemResult(
                    passed=entry.passed,
                    reason=entry.reason,
                    final_stage=ct.StageName.FINISHED,
                )
            self._restore_learning_intents(new_item, entry.stage, entry.reason)
            if new_item.stage not in {
                ct.StageName.REPO,
                ct.StageName.FINISHED,
                ct.StageName.LEARNING,
            }:
                self._pass_work_count += 1
            if source.wave_lease is not None:
                new_item.payload[issue_waves_mod.WAVE_LEASE_PAYLOAD] = source.wave_lease
                if entry.non_code:
                    if entry.stage is ct.StageName.FINISHED:
                        new_item.payload[issue_waves_mod.WAVE_NON_CODE_PAYLOAD] = True
                    else:
                        new_item.payload[issue_waves_mod.WAVE_NON_CODE_INTENT_PAYLOAD] = {
                            "reason": entry.reason,
                            "extra_labels": list(entry.non_code_labels),
                            "repository_revision": entry.non_code_repository_revision,
                            "explanation": entry.non_code_explanation,
                            "retired": entry.non_code_retired,
                        }
            if source.base_main_sha is not None:
                new_item.payload[SYNCED_MAIN_SHA_KEY] = source.base_main_sha
            if (
                at_capacity
                and self._is_ordinary_main_stage(new_item.stage)
                and len(active.deferred) < work_window + 1
            ):
                if new_item.issue is not None and (repo, new_item.issue) in self._live_issue_keys():
                    source.pending = None
                    self._progress = True
                    return True
                active.deferred.append(ct._DeferredIssue(new_item))
                source.pending = None
                source.seeded_count += 1
                self._progress = True
                continue
            if self._push_item(new_item, new_item.stage, enter=True, defer_if_full=True):
                source.pending = None
                source.seeded_count += 1
                self._progress = True
                return True
            if new_item.issue is not None and (repo, new_item.issue) in self._live_issue_keys():
                source.pending = None
                self._progress = True
                return True
            source.pending = metadata
            return True
        return True

    def _record_repo_source_failure(self, repo: str, reason: str) -> None:
        """Retain a bounded terminal failure after a detached cursor aborts."""
        item = ct.WorkItem(repo=repo, kind=ItemKind.REPO, stage=ct.StageName.FINISHED)
        item.result = ct.ItemResult(passed=False, reason=reason, final_stage=ct.StageName.REPO)
        item.payload["entry_stage"] = ct.StageName.REPO.value
        self.items.append(item)
        self._record_terminal_result(item)

    @staticmethod
    def _live_issue_key(item: ct.WorkItem) -> tuple[str, int] | None:
        """Return the idempotency key for a live issue item."""
        if item.kind is ItemKind.ISSUE and item.issue is not None:
            return item.repo, item.issue
        return None

    def _live_issue_keys(self) -> set[tuple[str, int]]:
        """Return issue identities owned by queues, execution, timers, or sources.

        Cross-repo same-number issues are distinct (#2058). Deferred source
        records own their identities until admission or duplicate removal.
        """
        items = [item for queue in self.queues.values() for item in queue.snapshot()]
        items.extend(self.in_flight.values())
        items.extend(self.auxiliary_in_flight.values())
        items.extend(lease.item for lease in self._leases.values())
        items.extend(item for _wake, _sequence, item in self.timers)
        if self._direct_issue_source is not None:
            items.extend(record.item for record in self._direct_issue_source.deferred)
        for active in self._repo_issue_sources:
            items.extend(record.item for record in active.deferred)
        return {key for item in items if (key := self._live_issue_key(item)) is not None}

    def _push_item(
        self,
        item: ct.WorkItem,
        stage: ct.StageName,
        enter: bool,
        *,
        defer_if_full: bool = False,
    ) -> bool:
        """Push *item* into *stage*'s queue (the single push chokepoint).

        Every durable GitHub mutation for this transition already happened
        inside the stage, immediately before the outcome that got us here.

        Upstream idempotency guard (#2107): a genuinely NEW ISSUE work item whose
        ``(repo, issue)`` is already queued (any stage) or in-flight is refused —
        it never enters the pipeline, so the drain-level dedup (#2058) is not even
        exercised. Object identity (``_seen_item_ids``) distinguishes a new item
        from an already-tracked item re-pushing itself on timer/retry/fail-back/
        advance, which must always be allowed through.

        ``defer_if_full`` makes bounded capacity an ordinary backpressure
        result rather than an exception. It is reserved for timer wake-ups,
        whose heap entry must remain the item's owner until the stage accepts
        it. All ordinary callers retain the strict overflow invariant.

        Returns:
            ``True`` when the queue accepted the item; ``False`` when a
            duplicate seed was skipped or a deferred queue is full.

        """
        is_new_item = id(item) not in self._seen_item_ids
        if (
            is_new_item
            and item.kind is ItemKind.ISSUE
            and item.issue is not None
            and (item.repo, item.issue) in self._live_issue_keys()
        ):
            logger.info("seed skipped: #%s already queued/in-flight in %s", item.issue, item.repo)
            return False
        if is_new_item and not self._try_acquire_work_permit(item, stage):
            logger.debug(
                "global live-work capacity reached (%d); deferring %s",
                ct._work_window(self.config),
                self._item_key(item),
            )
            return False
        acquired_permit = is_new_item
        if not self.queues[stage].offer(item):
            if acquired_permit:
                self._release_work_permit(item)
            if defer_if_full:
                return False
            raise OverflowError("StageQueue is full")
        if item.payload.get("update_plan_required") and item.issue is not None:
            self._plan_updates_selected.add((item.repo, item.issue))
        if item.payload.get("manual_rebase_required"):
            self._manual_rebase_selected.update(
                item.payload.get("manual_rebase_selection_keys", ())
            )
        self._clear_implementation_file_claims_on_exit(item, stage)
        item.stage = stage
        if enter:
            item.state = "ENTER"
            item.payload["_enter_pending"] = True
            item.add_history_event(stage, item.state, note="enqueued")
        if is_new_item:
            self._seen_item_ids.add(id(item))
            self.items.append(item)
            item.payload.setdefault("entry_stage", stage.value)
        self._record_event("push", stage.value, self._item_key(item))
        return True

    @staticmethod
    def _item_key(item: ct.WorkItem) -> str:
        """Human-readable item identity for logs and the event log."""
        if item.kind is ItemKind.REPO:
            return item.repo
        if item.kind is ItemKind.PR:
            return f"{item.repo}!{item.pr}"
        return f"{item.repo}#{item.issue}"

    def _seed_pass(self) -> int:
        """Seed one pass from CLI scope (repos / --issues / --prs).

        Returns:
            The number of items pushed (repo seeds included).

        """
        # A reseed pass creates fresh WorkItems for the same logical issues.
        # Keep final status semantics aligned with _effective_items(): the
        # latest pass supersedes earlier attempts without retaining an
        # unbounded logical-identity map in the terminal aggregate.
        self._terminal_summary.reset()
        self._pass_work_count = 0
        has_direct_scope = bool(self.config.issues or self.config.prs)
        discovery_repos = [] if has_direct_scope else self.config.repos
        self._begin_repo_entry_source(discovery_repos)
        default_repo = self.config.repos[0] if self.config.repos else ""
        pushed = 0
        if has_direct_scope:
            pushed += self._begin_direct_scope_bootstrap(default_repo)
        else:
            # No explicit cursor exists in an unscoped pass. Keep the calls
            # for their established empty-source cleanup semantics without
            # manufacturing a checkout pin outside the direct bootstrap.
            self._begin_direct_pr_source(default_repo, "")
            self._begin_direct_issue_source(default_repo, "")
        return (
            pushed
            + self._drain_repo_entry_source()
            + (0 if has_direct_scope else self._drain_direct_pr_source())
            + (0 if has_direct_scope else self._drain_direct_issue_source())
        )

    def _begin_direct_scope_bootstrap(self, repo: str) -> int:
        """Enqueue the one checkout proof required by an explicit CLI scope."""
        self._direct_scope_bootstrap_pending = True
        if not repo:
            self._direct_scope_bootstrap_pending = False
            item = ct.WorkItem(repo="", kind=ItemKind.REPO, stage=ct.StageName.FINISHED)
            item.result = ct.ItemResult(
                passed=False,
                reason="explicit --issues/--prs scope requires exactly one repository",
                final_stage=ct.StageName.FINISHED,
            )
            return int(self._push_item(item, ct.StageName.FINISHED, enter=True))
        item = ct.WorkItem(repo=repo, kind=ItemKind.REPO, stage=ct.StageName.REPO)
        item.payload[DIRECT_SCOPE_BOOTSTRAP_KEY] = True
        return int(self._push_item(item, ct.StageName.REPO, enter=True))

    def _begin_repo_entry_source(self, repos: list[str]) -> None:
        """Initialize one FIFO source for this pass's repository discovery.

        Strict source-order fairness is intentional: an active repository
        holds its REPO-stage lease until its bounded issue cursor finishes, so
        the next repository is admitted only after that stage slot is free.
        This prevents both an unbounded source spill and starvation from
        repeatedly retrying a later repository ahead of an earlier one.
        """
        if self.config.repo_source_factory is not None:
            self._repo_entry_source = ct._RepoEntrySource(
                repos=self.config.repo_source_factory(self.shutdown)
            )
        elif repos:
            self._repo_entry_source = ct._RepoEntrySource(repos=iter(repos))
        else:
            self._repo_entry_source = None

    def _drain_repo_entry_source(self) -> int:
        """Admit repository discovery items from the FIFO source when safe."""
        source = self._repo_entry_source
        if source is None:
            return 0

        pushed = 0
        while (
            self.live_work_count < ct._work_window(self.config)
            and self.queues[ct.StageName.REPO].can_offer()
            and self._repo_source_slots_used() < ct._work_window(self.config)
        ):
            repo = source.pending
            if repo is None:
                try:
                    repo = next(source.repos)
                except StopIteration:
                    self._repo_entry_source = None
                    break
                except Exception as exc:
                    raise RuntimeError(f"repository discovery source failed: {exc}") from exc
            item = ct.WorkItem(repo=repo, kind=ItemKind.REPO, stage=ct.StageName.REPO)
            if not self._push_item(item, ct.StageName.REPO, enter=True):
                # The coordinator is single-threaded and the predicate above
                # reserves both capacities. Retain exactly one retry value if
                # an injected/custom queue declines unexpectedly.
                source.pending = repo
                break
            source.pending = None
            pushed += 1
        return pushed

    def _begin_direct_issue_source(self, repo: str, base_sha: str) -> None:
        """Initialize one bounded cursor for this pass's ``--issues`` input."""
        self._direct_issue_source = None
        if not self.config.issues:
            return
        open_issues = _admission._filter_open_issues(
            (self.config.org, repo),
            self.config.issues,
            github=self._ctx_for_repo(repo).github,
            deadline_s=self._monotonic() + self.config.gh_timeout,
            shutdown=self.shutdown,
        )
        unique_open_issues = list(dict.fromkeys(open_issues))
        self._direct_issue_source = ct._DirectIssueSource(
            repo=repo,
            issues=deque(unique_open_issues),
            base_sha=base_sha,
            run_nonce=uuid.uuid4().hex,
            wave_lease=self._direct_wave_lease,
        )

    def _begin_direct_pr_source(self, repo: str, base_sha: str) -> None:
        """Initialize one bounded cursor for this pass's ``--prs`` input."""
        self._direct_pr_source = None
        if self.config.prs:
            self._direct_pr_source = ct._DirectPrSource(
                repo=repo,
                prs=iter(self.config.prs),
                base_sha=base_sha,
                wave_lease=self._direct_wave_lease,
            )

    def _direct_issue_queues_can_accept(self) -> bool:
        """Return whether one direct issue can be classified and enqueued now."""
        return self.live_work_count < ct._work_window(self.config) and all(
            self.queues[stage].can_offer() for stage in ct._DIRECT_ISSUE_ENTRY_STAGES
        )

    def _prepare_direct_issue_item(
        self,
        source: ct._DirectIssueSource,
        issue: int,
    ) -> ct.WorkItem | None:
        """Classify one source issue before queue admission."""
        existing_pr, branch = self._direct_issue_identity(source.repo, issue, source.run_nonce)
        github = self._ctx_for_repo(source.repo).github
        if source.wave_lease is None:
            entry = self._seed_direct_issue_entry(source.repo, issue, github=github)
        else:
            facts = _seeding.seed_issue_from_github(issue, github)
            entry = issue_waves_mod.wave_entry_from_facts(
                source.wave_lease,
                facts,
                _seeding.seed_entry_from_facts(facts),
                repo_root=ct._effective_repo_state_root(self.config, source.repo),
                org=self.config.org,
                repo=source.repo,
            )
        if entry.stage is None:
            logger.info("seed excluded: %s", entry.reason)
            self._excluded_issue_keys.add((source.repo, issue))
            return None
        item = self._prepare_direct_item(entry, source.repo, source.base_sha, source.run_nonce)
        self._restore_learning_intents(item, entry.stage, entry.reason)
        if existing_pr is not None:
            item.branch = branch
        if source.wave_lease is not None:
            item.payload[issue_waves_mod.WAVE_LEASE_PAYLOAD] = source.wave_lease
            if entry.non_code:
                if entry.stage is ct.StageName.FINISHED:
                    item.payload[issue_waves_mod.WAVE_NON_CODE_PAYLOAD] = True
                else:
                    item.payload[issue_waves_mod.WAVE_NON_CODE_INTENT_PAYLOAD] = {
                        "reason": entry.reason,
                        "extra_labels": list(entry.non_code_labels),
                        "repository_revision": entry.non_code_repository_revision,
                        "explanation": entry.non_code_explanation,
                        "retired": entry.non_code_retired,
                    }
        return item

    def _read_direct_issue_candidate(
        self, source: ct._DirectIssueSource, issue: int, *, overlap_enabled: bool
    ) -> tuple[ct.WorkItem | None, CommentJournalReadError | None]:
        """Classify one row and retain temporary plan errors for queue retry."""
        item = None
        try:
            item = self._prepare_direct_issue_item(source, issue)
            if overlap_enabled and item is not None and item.stage is ct.StageName.IMPLEMENTATION:
                self._read_implementation_file_claims(item)
        except _PERMANENT_ROW_CLASSIFICATION_ERRORS as error:
            self._record_issue_classification_failure(source.repo, issue, error)
            self._progress = True
            return None, None
        except CommentJournalReadError as error:
            if item is None:
                raise
            return item, error
        return item, None

    def _retry_direct_deferred(
        self,
        source: ct._DirectIssueSource,
        active_claims: frozenset[_admission.PlanFileClaim],
        *,
        overlap_enabled: bool,
    ) -> tuple[int, bool]:
        """Retry eligible deferred rows in FIFO order before new classification."""
        deferred = source.deferred
        pushed = 0
        for _ in range(len(deferred)):
            record = deferred.popleft()
            item = record.item
            if item.issue is not None and (item.repo, item.issue) in self._live_issue_keys():
                self._progress = True
                continue
            item_claims = item.payload.get(ct._IMPLEMENTATION_FILE_CLAIMS_PAYLOAD, frozenset())
            if overlap_enabled and item_claims.intersection(active_claims):
                deferred.append(record)
                continue
            if not self._push_item(item, item.stage, enter=True, defer_if_full=True):
                if item.issue is not None and (item.repo, item.issue) in self._live_issue_keys():
                    self._progress = True
                    continue
                deferred.appendleft(record)
                return pushed, True
            pushed += 1
            self._progress = True
            if record.plan_read_error is not None:
                if not self._claim_selected_implementation_item(item):
                    raise RuntimeError("plan admission retry lost its queue item")
                self._defer_implementation_plan_read(item, record.plan_read_error)
            if overlap_enabled and item.stage is ct.StageName.IMPLEMENTATION:
                return pushed, True
        return pushed, False

    def _drain_direct_issue_source(  # noqa: C901 - source lookahead and overlap share one cursor
        self,
    ) -> int:
        """Admit eligible deferred rows, then run a bounded raw-issue probe."""
        source = self._direct_issue_source
        if source is None:
            return 0
        active_claims = frozenset(self._active_implementation_file_claims())
        overlap_enabled = self._overlap_serialization_enabled()
        pushed, deferred_blocked = self._retry_direct_deferred(
            source, active_claims, overlap_enabled=overlap_enabled
        )
        if overlap_enabled and source.overlap_blocked_claims == active_claims and not pushed:
            return 0
        source.overlap_blocked_claims = None
        scanned = 0
        scan_limit = len(source.issues)
        blocked_by_overlap = False
        work_window = ct._work_window(self.config)
        while (
            source.issues
            and scanned < scan_limit
            and scanned < work_window + 1
            and len(source.deferred) < work_window + 1
            and (not deferred_blocked or self._planning_probe_available(source.deferred))
            and (
                self._direct_issue_queues_can_accept()
                or self._planning_probe_available(source.deferred)
            )
        ):
            below_capacity = self._direct_issue_queues_can_accept()
            at_capacity = self.live_work_count >= work_window
            issue = source.issues.popleft()
            scanned += 1
            item, plan_read_error = self._read_direct_issue_candidate(
                source, issue, overlap_enabled=overlap_enabled
            )
            if item is None:
                continue
            ordinary = self._is_ordinary_main_stage(item.stage)
            if at_capacity and ordinary:
                if item.issue is not None and (item.repo, item.issue) in self._live_issue_keys():
                    self._progress = True
                    continue
                source.deferred.append(ct._DeferredIssue(item, plan_read_error))
                self._progress = True
                continue
            item_claims = item.payload.get(ct._IMPLEMENTATION_FILE_CLAIMS_PAYLOAD, frozenset())
            if below_capacity and overlap_enabled and item_claims.intersection(active_claims):
                source.issues.append(issue)
                blocked_by_overlap = True
                continue
            if self._push_item(item, item.stage, enter=True, defer_if_full=True):
                pushed += 1
                if plan_read_error is not None:
                    if not self._claim_selected_implementation_item(item):
                        raise RuntimeError("plan admission retry lost its queue item")
                    self._defer_implementation_plan_read(item, plan_read_error)
                # Let the implementation drain establish ownership before a
                # later source item is considered, otherwise two overlapping
                # plans can be queued in the same bootstrap tick.
                if overlap_enabled and item.stage is ct.StageName.IMPLEMENTATION:
                    break
                if item.stage is ct.StageName.PLANNING and at_capacity:
                    break
            elif item.issue is not None and (item.repo, item.issue) in self._live_issue_keys():
                self._progress = True
            else:
                source.issues.appendleft(issue)
                break
        if not source.issues and not source.deferred:
            self._direct_issue_source = None
        elif pushed == 0 and blocked_by_overlap and scanned == scan_limit:
            source.overlap_blocked_claims = active_claims
            logger.info(
                "direct issue source blocked by active file claims; candidates=%d",
                scan_limit,
            )
        return pushed

    def _drain_direct_pr_source(self) -> int:
        """Pull explicit PRs into queues without an eager seed-entry spill.

        Explicit PRs retain their historical precedence over explicit issues
        when both flags are supplied.  As a source advances only after the
        prior PR leaves the global live-work window, that precedence cannot
        discard later PRs on a saturated queue.
        """
        source = self._direct_pr_source
        if source is None:
            return 0

        pushed = 0
        while self._direct_issue_queues_can_accept():
            if source.pending_pr is not None:
                pr = source.pending_pr
                source.pending_pr = None
            else:
                try:
                    pr = next(source.prs)
                except StopIteration:
                    self._direct_pr_source = None
                    break

            raw_github = self._ctx_for_repo(source.repo).github
            entry = self._seed_direct_pr_entry(source.repo, pr, github=raw_github)
            if entry.stage is None:
                logger.info("seed excluded: %s", entry.reason)
                continue

            item = self._prepare_direct_item(entry, source.repo, source.base_sha)
            self._restore_learning_intents(item, entry.stage, entry.reason)
            if source.wave_lease is not None:
                item.payload[issue_waves_mod.WAVE_LEASE_PAYLOAD] = source.wave_lease
            if self._push_item(item, item.stage, enter=True, defer_if_full=True):
                pushed += 1
            else:
                source.pending_pr = pr
                break
        return pushed

    def _scope_seed_decision(
        self,
        issue: int,
        stage: ct.StageName | None,
        reason: str,
        scope_stages: frozenset[ct.StageName] | None,
        *,
        repo: str,
    ) -> tuple[ct.StageName | None, str, bool]:
        """Apply explicit plan updates and the selected stage scope.

        A selected plan update routes to planning once per repository and issue.
        Excluded and terminal items keep their existing result. A full pipeline
        otherwise keeps its classification. A partial scope with ``force``
        returns eligible work to its first stage. Without force, work past the
        selected scope finishes, and work before the scope waits.

        Args:
            issue: Issue number.
            stage: Classified entry stage, or None for an excluded item.
            reason: Classification reason.
            scope_stages: Selected stages, or None for the full pipeline.
            repo: Repository key for per-invocation plan-update tracking.

        Returns:
            The stage, reason, and pass status for direct admission.

        """
        if (
            self.config.update_plan
            and issue in self.config.issues
            and (repo, issue) not in self._plan_updates_selected
            and stage not in (None, ct.StageName.REPO, ct.StageName.FINISHED, ct.StageName.LEARNING)
        ):
            return ct.StageName.PLANNING, f"#{issue} plan update ({reason})", True
        if stage is None or scope_stages is None:
            return stage, reason, True

        first_in_scope = next((s for s in ct.PIPELINE_ORDER if s in scope_stages), None)
        if self.config.force:
            # Force re-routes an at-or-past-scope stage back to the scope's
            # entry so the scoped work is redone. A PRE-scope stage (earlier in
            # ct.PIPELINE_ORDER than first_in_scope) is left untouched — force is a
            # redo knob for work already in/past the scope, not a fast-forward
            # that pulls un-started upstream work into the scope. (For the
            # planner planning->plan_review scope direct seeding produces no
            # pre-scope items, but a later scope, e.g. implementation->pr_review,
            # has repo/planning/plan_review upstream.)
            if first_in_scope is not None and stage != first_in_scope:
                first_idx = ct.PIPELINE_ORDER.index(first_in_scope)
                if ct.PIPELINE_ORDER.index(stage) >= first_idx:
                    return first_in_scope, f"#{issue} force re-plan ({reason})", True
            return stage, reason, True

        if stage not in scope_stages:
            if first_in_scope is not None and ct.PIPELINE_ORDER.index(
                stage
            ) < ct.PIPELINE_ORDER.index(first_in_scope):
                return (
                    ct.StageName.FINISHED,
                    f"#{issue} not ready for selected scope ({reason})",
                    False,
                )
            # Classified past the scope: the scoped work is already done.
            return ct.StageName.FINISHED, f"#{issue} already past selected scope ({reason})", True
        return stage, reason, True

    def _seed_direct_pr_entry(
        self, repo: str, pr: int, *, github: StageGitHub
    ) -> _seeding.SeedEntry:
        """Classify one explicit PR through its repository accessor."""
        scope_stages = self.config.scope.stages if self.config.scope is not None else None
        issue_number = github.find_issue_for_pr(pr)
        if issue_number is None:
            return _seeding.SeedEntry(
                kind="pr",
                identifier=pr,
                stage=ct.StageName.FINISHED,
                reason=(
                    f"PR #{pr} has no linked issue; refusing review without requirements context"
                ),
                pr_number=pr,
                passed=False,
            )
        scope_identifier = issue_number if issue_number is not None else pr
        pr_state = github.gh_pr_state(pr)
        pr_state_name = ((pr_state or {}).get("state") or "").upper()
        if pr_state_name == "MERGED":
            return _seeding.SeedEntry(
                kind="pr",
                identifier=pr,
                stage=ct.StageName.FINISHED,
                reason=f"PR #{pr} already merged",
                pr_number=pr,
                issue_number=issue_number,
                passed=True,
            )
        if pr_state_name == "CLOSED":
            return _seeding.SeedEntry(
                kind="pr",
                identifier=pr,
                stage=ct.StageName.FINISHED,
                reason=f"PR #{pr} already closed without merging",
                pr_number=pr,
                issue_number=issue_number,
                passed=False,
            )
        has_go, _has_no_go = github.pr_has_implementation_state_label(pr)
        if has_go:
            reason = f"PR #{pr} carries {STATE_IMPLEMENTATION_GO}"
            stage, reason, passed = self._scope_seed_decision(
                scope_identifier, ct.StageName.MERGE_WAIT, reason, scope_stages, repo=repo
            )
            return _seeding.SeedEntry(
                kind="pr",
                identifier=pr,
                stage=stage,
                reason=reason,
                pr_number=pr,
                issue_number=issue_number,
                passed=passed,
            )
        else:
            issue_facts: _seeding.IssueFacts | None
            review_context: dict[str, str] | None
            try:
                issue_facts = _seeding.seed_issue_from_github(issue_number, github)
                review_context = github.pr_review_context(pr)
            except Exception as exc:
                logger.warning("PR #%d: review context read failed: %s", pr, exc)
                review_context = None
                issue_facts = None
            if issue_facts is None or review_context is None:
                return _seeding.SeedEntry(
                    kind="pr",
                    identifier=pr,
                    stage=ct.StageName.FINISHED,
                    reason=f"PR #{pr} review context could not be read",
                    pr_number=pr,
                    issue_number=issue_number,
                    passed=False,
                )
            stage, reason, passed = self._scope_seed_decision(
                scope_identifier,
                ct.StageName.PR_REVIEW,
                f"PR #{pr} without {STATE_IMPLEMENTATION_GO} — awaiting review",
                scope_stages,
                repo=repo,
            )
            return _seeding.SeedEntry(
                kind="pr",
                identifier=pr,
                stage=stage,
                reason=reason,
                pr_number=pr,
                issue_number=issue_number,
                issue_title=issue_facts.title,
                issue_body=issue_facts.body,
                pr_description=review_context["pr_description"],
                passed=passed,
            )

    @staticmethod
    def _entry_to_item(entry: _seeding.SeedEntry, default_repo: str) -> ct.WorkItem:
        """Turn one :class:`~.seeding.SeedEntry` into a queue-ready ct.WorkItem.

        Args:
            entry: The seed entry (never an exclusion — caller filters).
            default_repo: Repo context for ``--issues`` / ``--prs`` entries
                (the legacy loop scopes an explicit issue list to the first
                resolved repo the same way).

        """
        assert entry.stage is not None  # noqa: S101  # caller filters exclusions
        if entry.kind == "repo":
            item = ct.WorkItem(repo=str(entry.identifier), kind=ItemKind.REPO, stage=entry.stage)
        elif entry.kind == "pr":
            item = ct.WorkItem(
                repo=default_repo,
                kind=ItemKind.PR,
                # Only a resolved, linked issue supplies requirements context.
                # A PR number is not a safe substitute: its author controls
                # the PR body, so an unlinked direct PR must remain orphaned
                # and fail closed before PR review.
                issue=entry.issue_number,
                pr=entry.pr_number or int(entry.identifier),
                stage=entry.stage,
            )
            item.payload["issue_title"] = entry.issue_title
            item.payload["issue_body"] = entry.issue_body
            item.payload["pr_description"] = entry.pr_description
        else:
            item = ct.WorkItem(
                repo=default_repo,
                kind=ItemKind.ISSUE,
                issue=int(entry.identifier),
                pr=entry.pr_number,
                stage=entry.stage,
            )
            item.payload["issue_title"] = entry.issue_title
            item.payload["issue_body"] = entry.issue_body
            # A scoped issue with an open PR enters PR_REVIEW as an issue
            # work item. Preserve that provenance so the stage adopts a
            # dedicated PR checkout rather than falling back to the shared
            # repository root.
            if entry.stage is ct.StageName.PR_REVIEW and entry.pr_number is not None:
                item.payload["existing_pr"] = True
        item.state = "ENTER"
        if item.issue is not None:
            item.payload["dependencies"] = parse_issue_dependencies(entry.issue_body)
        item.payload["entry_reason"] = entry.reason
        return item

    def _has_pending_seed_source(self) -> bool:
        """Return whether this pass still owns an unclassified input cursor.

        A source may have admitted no issue yet, so ``_pass_work_count`` alone
        cannot distinguish a converged pass from one awaiting its first safe
        queue slot.  Sources themselves remain bounded: one direct cursor,
        one repository-entry cursor, and at most C active repo cursors.
        """
        return any(
            (
                self._repo_entry_source is not None,
                bool(self._repo_issue_sources),
                self._direct_issue_source is not None,
                self._direct_pr_source is not None,
                self._direct_scope_bootstrap_pending,
            )
        )

    def _watch_explicit_scope(self) -> bool:
        """Refresh a watched explicit issue scope while its idle window is open.

        Returns:
            ``True`` to continue the run after rebuilding a source or waiting
            one idle poll inside the window. ``False`` to exit when the window
            expires, the watch mode is inactive, or the direct bootstrap never
            finalized.

        """
        watch_seconds = self.config.watch_issues
        if watch_seconds is None or not self.config.issues:
            return False
        if self._direct_scope_repo is None or self._direct_scope_base_sha is None:
            logger.info("watched issue scope cannot refresh without a completed direct bootstrap")
            return False
        now = self._monotonic()
        idle_since = self._idle_since if self._idle_since is not None else now
        # Expiry is checked at sweep start; one sweep completes before the
        # next check.
        if now - idle_since >= watch_seconds:
            logger.info("watched issue scope idle window expired after %ds", watch_seconds)
            return False
        repo = self._direct_scope_repo
        base_sha = self._direct_scope_base_sha
        try:
            github = self._ctx_for_repo(repo).github
            candidates = [
                int(row["number"])
                for row in _repo_manager._iter_open_issue_meta(
                    self.config.org,
                    repo,
                    shutdown=self.shutdown,
                    network_timeout=self.config.network_timeout,
                )
            ]
            open_issues = _admission._filter_open_issues(
                (self.config.org, repo),
                candidates,
                github=github,
                deadline_s=self._monotonic() + self.config.gh_timeout,
                shutdown=self.shutdown,
            )
        except Exception as exc:
            if not self._watch_refresh_failed:
                self._watch_refresh_failed = True
                logger.warning(
                    "watched issue scope refresh failed for %s: %s; check GitHub connectivity "
                    "and retry on the next idle poll",
                    repo,
                    exc,
                )
            open_issues = []
        else:
            self._watch_refresh_failed = False
        excluded = self._terminal_issue_keys | self._live_issue_keys() | self._excluded_issue_keys
        new_issues = [
            number
            for number in dict.fromkeys(open_issues)
            if number not in self.config.issues and (repo, number) not in excluded
        ]
        if new_issues:
            self._direct_issue_source = ct._DirectIssueSource(
                repo=repo,
                issues=deque(new_issues),
                base_sha=base_sha,
                # Direct issue identity does not vary by nonce; the fresh
                # value keeps the source shape identical to bootstrap.
                run_nonce=uuid.uuid4().hex,
                # The watch gate runs only when no wave is active, so the
                # direct wave lease is None here. Pass it for the same source
                # shape as the direct bootstrap.
                wave_lease=self._direct_wave_lease,
            )
            logger.info(
                "watched issue scope refreshed: admitting %d new issue(s) for %s",
                len(new_issues),
                repo,
            )
        # Deliberate watch waiting is not a stalled pipeline. Mark progress so
        # _idle_wait resets its stall counter instead of retrying empty queues.
        # Every idle poll waits one poll interval, including a poll that
        # rebuilt the source.
        self._progress = True
        self._idle_wait()
        return True

    def _reseed_if_converged(self) -> bool:
        """Re-seed repository discovery after full drain; False = stop.

        Mirrors the legacy zero-work early-exit (loop_runner
        ``_CONVERGENCE_PHASES``): when the just-finished pass produced zero
        actionable (non-repo, non-finished) work, the run converged — exit
        even if ``--loops`` remain.

        Explicit ``--issues`` or ``--prs`` selections are a finite operator
        scope, not a discovery source. Their stage queues own all retries and
        fail-backs, so a completed pass must never recreate their cursors.
        A watched explicit ``--issues`` scope refreshes from open repository
        issues while its bounded idle window is open.
        """
        watch_active = self.config.watch_issues is not None and bool(self.config.issues)
        if (self.config.issues or self.config.prs) and not watch_active:
            logger.info("explicit issue/PR selection drained; skipping discovery re-seed")
            return False
        if self._wave_mode_active:
            logger.info("checkpointed issue wave drained; suppressing --loops reseed")
            return False
        if watch_active:
            return self._watch_explicit_scope()
        if self._loops_run >= self.config.loops:
            logger.info("loop budget exhausted (%d/%d)", self._loops_run, self.config.loops)
            return False
        if self._pass_work_count == 0 and not self._has_pending_seed_source():
            logger.info(
                "zero-work convergence: pass %d produced no actionable items; exiting early",
                self._loops_run,
            )
            return False
        self._loops_run += 1
        logger.info("re-seeding: loop %d/%d", self._loops_run, self.config.loops)
        self._seed_pass()
        return self._pass_work_count > 0 or self._has_pending_seed_source()
