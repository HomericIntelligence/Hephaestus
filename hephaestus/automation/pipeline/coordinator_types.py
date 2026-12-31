"""Single-threaded event-loop coordinator for the queue-based pipeline (epic #1809).

## Semantics

The coordinator main thread owns all eight queues, the timer heap, in-flight
jobs, routing, and (through the
:class:`~hephaestus.automation.pipeline_github.PipelineGitHub` accessor) every
GitHub API mutation. The main pool runs agent, test, Git, and network jobs. The
auxiliary pool runs learning and terminal cleanup. Their bounded completion
queues are the only cross-thread channels. An event latch wakes the loop for
accepted completions and signals; callbacks and signal handlers never block on full queues.

Per tick (epic #1809 "Coordinator event loop"):

1. shutdown check (graceful drain, or immediate teardown after the grace
   window / a second signal);
2. wake expired timers (heapq) back into their stage queues;
3. drain ALL ready completions — interrupted results park the item
   RESUMABLE and never advance (``on_job_done`` is never called for them);
4. drain queues DOWNSTREAM-FIRST (finished → learning → merge_wait → pr_review
   → implementation → plan_review → planning → repo; finish work before
   admitting new) with admission control;
5. fully drained: re-seed discovery up to ``--loops``; explicit
   ``--issues``/``--prs`` selections drain once; otherwise block or converge.

``_run_item`` drives ``on_enter``/``step`` until a ``JobRequest`` (park +
submit) or a ``StageOutcome`` (route via ROUTES). Per-item ``try/except``: a
poisoned item routes to finished(fail) and never kills the loop.

Admission control: per-repo in-flight cap (= ``max_workers``), and the
implementation queue is additionally gated by dependency topological order
(:func:`~.admission.order_for_implementation`) and file-overlap serialization
through the coordinator's shared repo-scoped admission pass. Pool size =
``parallel_repos x max_workers``.

### ``--phase-timeout`` queue semantics

This flag bounds each AGENT JOB, not a whole phase subprocess: the coordinator
maps ``phase_timeout_s`` onto ``AgentJob.timeout_s`` at submit time.

### Journal-order invariant

GitHub is the journal: every stage performs its durable mutation immediately
BEFORE returning the outcome that causes a queue push, so restart = re-run
(seeding reconstructs the queues) and interrupts leave every item RESUMABLE
at its stage — never FAILED.

### Rate budget gate

The coordinator submits a quota read to the main worker queue before an
agent job. A low-budget result parks the item on a timer until the reset.
The coordinator does not wait for a quota read. Git and build jobs do not
require a quota probe.

### Dry-run

Stage accessors log-and-skip mutators; when a stage requests a job the
coordinator logs ``[dry-run] would <descr>`` and ADVANCEs the item instead
of submitting. ``_submit`` asserts no job is EVER submitted in dry-run.

### Interrupts and exit codes

SIGINT/SIGTERM/SIGHUP share one shutdown Event: the first signal starts a
graceful drain (grace window, default 30s), the second tears the pool down
immediately and synthesizes interrupted results. Items touched by an
interrupt report ``RESUMABLE at <stage>``, never FAILED. Exit codes: 130
interrupt, 1 any fail/skip/blocked, 0 clean. The summary prints in this
module's ``finally`` — on completion AND interrupt.

When an interrupt overlaps a non-passing ledger entry or fatal coordinator
error, 130 deliberately takes priority because the run did not complete.
"""

from __future__ import annotations

from collections import deque as deque
from collections.abc import Callable as Callable, Iterator as Iterator
from dataclasses import dataclass as dataclass, field as field
from pathlib import Path as Path
from threading import Event
from typing import TYPE_CHECKING, Any as Any
from uuid import uuid4 as uuid4

from jinja2 import TemplateNotFound as TemplateNotFound

import hephaestus.automation.pipeline.admission as _admission
from hephaestus.agents.selection import AgentSpec
from hephaestus.automation.event_log_io import EventLogCandidate, EventLogHandle
from hephaestus.automation.issue_waves import WaveLease as WaveLease
from hephaestus.automation.panels import ReviewPanelPolicy
from hephaestus.automation.pipeline.host_verification_pyxis import (
    DEFAULT_HOST_VERIFICATION_PYXIS_IMAGE as DEFAULT_HOST_VERIFICATION_PYXIS_IMAGE,
)
from hephaestus.automation.pipeline.routing import (
    PIPELINE_ORDER as PIPELINE_ORDER,
    ROUTES as ROUTES,
    PipelineScope as PipelineScope,
    StageName as StageName,
    StageOutcome as StageOutcome,
)
from hephaestus.automation.pipeline.stages import (
    Continue as Continue,
    JobRequest as JobRequest,
)
from hephaestus.automation.pipeline.stages.implementation.implementation import (
    PRE_PR_TEST_ARGV as PRE_PR_TEST_ARGV,
)
from hephaestus.automation.pipeline.stages.repo.repo import (
    RepoIssueSource as RepoIssueSource,
)
from hephaestus.automation.pipeline.work_item import (
    ItemResult as ItemResult,
    WorkItem as WorkItem,
)
from hephaestus.cli.localization import text
from hephaestus.constants import (
    AGENT_IMPL_TIMEOUT,
    AGENT_PLAN_REVIEW_CLARIFICATION_TIMEOUT,
    AGENT_REVIEW_TIMEOUT,
    IMPLEMENTER_CHECKPOINT_INTERVAL_S,
)
from hephaestus.prompts import PromptCatalog as PromptCatalog

if TYPE_CHECKING:
    from hephaestus.automation.review_journal import CommentJournalReadError
    from hephaestus.git.source_worktree import SourceWorkspaceManager

#: Warn when any stage.step() call exceeds this duration (seconds) — the
#: stage protocol promises short (<~60s) main-thread steps. 15s proved too
#: tight in practice: routine repo-stage steps (clone + label reads over the
#: network) breached it on nearly every multi-repo run, burying real stalls
#: in noise (#2648).
_STEP_WATCHDOG_S = 60.0

#: Per-item net-stall budget (seconds) enforced by the step watchdog. Every
#: no-progress step result (a Continue or RETRY — never a JobRequest or a
#: forward disposition) adds its elapsed time here, including steps inside the
#: <~60s contract. Deliberate timer parks subtract their delay, so a slow poll
#: followed by a long patient wait never trips the budget. When the net total
#: exceeds this value the item is poisoned instead of spinning forever.
_WATCHDOG_STALL_BUDGET_S = 1800.0

#: WorkItem payload key holding the item's accumulated net stall seconds.
_WATCHDOG_STALL_NET_KEY = "_watchdog_stall_net_s"

#: Grace period for graceful shutdown (drain in-flight jobs up to this long).
_DEFAULT_GRACE_S = 30.0

#: Coordinator idle poll interval while waiting for completions (seconds).
_IDLE_POLL_S = 1.0

#: Number of fully stalled idle ticks before the coordinator retries queue admission.
_STALL_TICKS_BEFORE_RETRY = 3

# Host-owned work-item payload key for the file reservation that admitted a
# queued implementation item. The frozen plan starts the reservation; paths
# from the verified checkout diff extend it through review and merge wait.
_IMPLEMENTATION_FILE_CLAIMS_PAYLOAD = "_implementation_file_claims"

_FILE_CLAIM_STAGES = frozenset(
    {StageName.IMPLEMENTATION, StageName.PR_REVIEW, StageName.MERGE_WAIT}
)

#: WorkItem payload key holding consecutive file-overlap deferrals.
_FILE_OVERLAP_DEFERRALS_KEY = "file_overlap_deferrals"

#: Host-owned snapshot of the active claims that last blocked a queued item.
_FILE_OVERLAP_BLOCKED_CLAIMS_KEY = "_file_overlap_blocked_claims"

#: Deferral counts strictly above this value are logged as warnings.
_FILE_OVERLAP_WARNING_THRESHOLD = 10

#: Upper bound on Continue-transitions per _run_item call (defensive: a stage
#: that never yields a JobRequest/StageOutcome would otherwise spin forever).
_MAX_STEPS_PER_TICK = 100

#: Global safety cap on FAIL_BACK regressions per item: the sum of every
#: budget in ROUTES. Stages enforce the real per-key budgets themselves (the
#: house on_job_done pattern); this cap only guarantees cross-stage regression
#: cycles terminate even if a stage's own bookkeeping has a bug.
_FAIL_BACK_CAP = sum(sum(route.budgets.values()) for route in ROUTES.values())

_PROMPT_PREFLIGHT_TEMPLATE = "shared/untrusted_notice.j2"
_PROMPT_PREFLIGHT_ERROR = "ERROR: Prompt templates missing or unreadable — reinstall: `uv sync`."


class PromptCatalogPreflightError(SystemExit):
    """Carry separate human and machine forms of a prompt preflight failure."""

    def __init__(self, error: Exception) -> None:
        """Preserve the loader cause and keep JSON text untranslated."""
        self.json_message = f"{_PROMPT_PREFLIGHT_ERROR}\nCause: {error}"
        super().__init__(
            text(
                "%(message)s\nCause: %(error)s",
                message=text(_PROMPT_PREFLIGHT_ERROR),
                error=error,
            )
        )


# JSONL is diagnostic only. GitHub facts, learning journals, arming state, and issue-wave
# checkpoints are the restart authorities for their owned state.
_DEFAULT_EVENT_LOG_CAPACITY = 1_024
_DEFAULT_TERMINAL_DETAIL_CAPACITY = 128
_SOURCE_REGISTRY_RETRY_DELAY_S = 0.05

#: Downstream-first drain order generated from the authoritative pipeline
#: order; the finished sink drains first so results are recorded promptly.
_DRAIN_ORDER: tuple[StageName, ...] = tuple(reversed(PIPELINE_ORDER))

# An explicit issue can classify into any of these queues. Below ordinary
# capacity, every possible destination must accept one item before classification.
# At capacity, bounded deferred records and the planning reserve replace that
# precondition without creating an unbounded spill buffer.
_DIRECT_ISSUE_ENTRY_STAGES: frozenset[StageName] = frozenset(
    {
        StageName.PLANNING,
        StageName.PLAN_REVIEW,
        StageName.IMPLEMENTATION,
        StageName.PR_REVIEW,
        StageName.MERGE_WAIT,
        StageName.FINISHED,
    }
)

StageStepResult = Continue | JobRequest | StageOutcome


def _budget_lookup(name: str) -> int:
    """Look up a budget across all ROUTES rows (conservative default 1)."""
    for route in ROUTES.values():
        if name in route.budgets:
            return route.budgets[name]
    return 1


def _preflight_prompt_catalog() -> None:
    """Fail before pipeline startup when packaged prompts cannot be loaded."""
    try:
        PromptCatalog.current().render(_PROMPT_PREFLIGHT_TEMPLATE)
    except (OSError, TemplateNotFound, ValueError) as exc:
        raise PromptCatalogPreflightError(exc) from exc


def _json_safe(value: Any) -> Any:
    """Return a JSON-serializable representation for event-log fields."""
    if isinstance(value, StageName):
        return value.value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, tuple):
        return [_json_safe(item) for item in value]
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


@dataclass(frozen=True)
class PipelineConfig:
    """Configuration shared by the coordinator and every pipeline stage."""

    org: str
    repos: list[str]
    # An org-wide invocation supplies a fresh paged source per pass instead
    # of materializing every repository in ``repos``.  The callable keeps
    # source state out of the durable configuration and makes reseeds restart
    # discovery from GitHub, which remains the sole routing authority.
    repo_source_factory: Callable[[Event], Iterator[str]] | None = None
    # Optional control-side worker-route setup factory. The production
    # placement route builds a fresh stage executor on demand through this
    # seam; legacy routes leave it unset.
    stage_setup_factory: Callable[[Any, Any], Any] | None = None
    package_version: str = "unknown"
    source_revision: str | None = None
    issues: list[int] = field(default_factory=list)
    prs: list[int] = field(default_factory=list)
    rebase: bool = False
    update_plan: bool = False
    loops: int = 1
    max_workers: int = 1
    parallel_repos: int = 1
    learning_workers: int = 1
    learning_queue_capacity: int = 1
    dry_run: bool = False
    grace_s: float = _DEFAULT_GRACE_S
    phase_timeout_s: float | None = None
    agent: str = "claude"
    disable_pi_automation: bool = False
    auth_status_timeout: int = 10
    pi_isolation_adapter: str | None = None
    pi_dir: Path | None = None
    codex_isolation_adapter: str | None = None
    codex_isolation_deployment_lock: Path | None = None
    codex_isolation_deployment_lock_sha256: str | None = None
    gh_extra_path_root: Path | None = None
    rate_guard_enabled: bool = True
    rate_guard_threshold: int = 200
    # Obsolete compatibility option; review prompts use self-contained rubrics.
    plugin_skills_dir: Path | None = None
    planner_timeout: int = 1800
    # Programmatic configs own an explicit planner budget (the legacy default).
    # ``build_config`` clears this when the raw ``--planner-timeout`` flag was
    # omitted, so ``stage_timeout`` can resolve the provider default or the
    # supplied adaptive ladder instead of treating the stored default as
    # explicit. An explicit flag always wins and never falls back.
    planner_timeout_explicit: bool = True
    reviewer_timeout: int = AGENT_REVIEW_TIMEOUT
    # Small bounded budget for one plan-review verdict clarification re-ask.
    # It never inherits the primary reviewer timeout (#3823).
    clarification_timeout: int = AGENT_PLAN_REVIEW_CLARIFICATION_TIMEOUT
    implementer_timeout: int = AGENT_IMPL_TIMEOUT
    # Zero disables periodic snapshots and events. Dispatch and timeout
    # checkpoints still apply (issue #3435).
    implementer_checkpoint_interval: int = IMPLEMENTER_CHECKPOINT_INTERVAL_S
    address_review_timeout: int = 7200
    git_message_timeout: int = 1200
    poll_max_wait: int = 1200
    clone_timeout: int = 120
    network_timeout: int = 120
    gh_timeout: int = 120
    metadata_timeout: int = 10
    rebase_timeout: int = 2400
    diff_collect_timeout: int = 60
    pre_pr_test_timeout: int | None = None
    no_advise: bool = False
    nitpick: bool = False
    # Per-budget overrides applied on top of the ROUTES defaults.
    budget_overrides: dict[str, int] = field(default_factory=dict)
    pre_pr_test_argv: tuple[str, ...] = PRE_PR_TEST_ARGV
    run_pre_pr_tests: bool = False
    serialize_file_overlap: bool = True
    # Zero disables the optional local observability server.
    metrics_port: int = 0
    # Alerts are emitted only from measured queue data and breaker snapshots.
    # This is a percentage of each stage queue's bounded capacity, valid 0-100.
    # The default 100 alerts only at a full ready backlog.
    alert_queue_depth_threshold: int = 100
    # Product-layer breaker snapshot reader; keeps this module zero-I/O.
    circuit_breaker_snapshot_provider: Callable[[], dict[str, dict[str, Any]]] | None = None
    event_log_path: Path | None = None
    evidence_receipt_dir: Path | None = None
    # Recent local diagnostic retention.  These limits intentionally do not
    # alter the GitHub journal or restart behavior.
    event_log_capacity: int = _DEFAULT_EVENT_LOG_CAPACITY
    terminal_detail_capacity: int = _DEFAULT_TERMINAL_DETAIL_CAPACITY
    projects_dir: Path = field(default_factory=lambda: Path.home() / "Projects")
    # Explicit exceptions to the normal ``projects_dir / repo`` checkout layout.
    repo_roots: dict[str, Path] = field(default_factory=dict)
    json_out: bool = False
    # Optional contiguous stage subset. When set, the coordinator routes items
    # through ``scope.trimmed_routes()`` instead of the full ``ROUTES`` table,
    # so a caller (e.g. ``hephaestus-plan-issues``) can run a partial pipeline
    # (planning -> plan_review) with every out-of-scope target rewritten to
    # FINISHED. ``None`` runs the full pipeline.
    scope: PipelineScope | None = None
    # Re-seed override for scoped re-runs (``--force`` on the planner CLI):
    # when True, issues already at-or-past ``state:plan-go`` are re-routed to
    # PLANNING instead of being classified past the scope (and thus skipped).
    force: bool = False
    # Appended so positional construction keeps ``repo_source_factory`` third.
    issue_limit: int | None = None
    enable_learn: bool = True
    reset_plan_review_sessions: frozenset[int] = frozenset()
    # Set only by the standalone PR-review wrapper. Marks direct requests so
    # stale implementation labels do not route a retry into remediation first.
    explicit_pr_review: bool = False
    # This selector is not grant authority. Keep new fields at the end.
    host_verification_pyxis_image: Path = field(
        default_factory=lambda: DEFAULT_HOST_VERIFICATION_PYXIS_IMAGE
    )
    host_verification_pyxis_quota_root: Path | None = None
    podman_machine: str | None = None
    podman_machine_preflight_failed: bool = False
    host_verification_bootstrap_comment_id: int | None = None
    # Durable pipeline state must not live in the replaceable intake
    # worktree.  The coordinator fills this map from the intake receipt;
    # keeping it appended preserves positional construction compatibility.
    repo_state_roots: dict[str, Path] = field(default_factory=dict)
    # Preserve the checkout that supplied repository identity. Reseeding uses
    # this root to prepare the same intake after ``repo_roots`` selects it.
    repo_caller_roots: dict[str, Path] = field(default_factory=dict)
    # Re-adoption is idempotent only for the exact verified receipt. Retain its
    # closed representation so a later discovery pass cannot change identity.
    repo_intake_receipts: dict[str, dict[str, object]] = field(default_factory=dict)
    # Keep new fields appended so positional callers remain compatible.
    repository_lock_wait_timeout: int = 120
    repository_contention_timeout: int = 600
    run_identity: str = field(default_factory=lambda: uuid4().hex)
    # Passive ordinary Git-job waits do not reduce subprocess timeouts.
    git_lock_timeout: int = 7200
    # The CLI retains all eligible locations so the lifecycle can recover if
    # a selected location changes before dispatch.
    event_log_candidates: tuple[EventLogCandidate, ...] = ()
    # The CLI owns this handle for the complete coordinator invocation.
    event_log_handle: EventLogHandle | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    # Stage-scoped and loop-category agent selections. The global spec is the
    # single per-flag fallback selected by ``--agent``; every other spec is
    # the stage-specific or category-level selection with the global spec
    # beneath it. Empty specs mean "inherit from lower slot" and let the
    # stage fall back to the auto-detected provider. Keep new fields appended.
    global_spec: AgentSpec = field(default_factory=AgentSpec)
    planner_spec: AgentSpec = field(default_factory=AgentSpec)
    plan_reviewer_spec: AgentSpec = field(default_factory=AgentSpec)
    implementer_spec: AgentSpec = field(default_factory=AgentSpec)
    implementation_reviewer_spec: AgentSpec = field(default_factory=AgentSpec)
    merge_wait_spec: AgentSpec = field(default_factory=AgentSpec)
    drive_green_spec: AgentSpec = field(default_factory=AgentSpec)
    # One backend owns plan and review content for a run. GitHub remains the
    # authority for labels, checks, and merge state.
    artifact_backend: str = "github-issue-comment"
    artifact_discussion_category: str = ""
    # Snapshot and durable event-log bounds. Keep these fields appended so
    # positional construction remains compatible.
    snapshot_min_interval_s: float = 30.0
    snapshot_idle_grace_s: float = 5.0
    event_log_max_bytes: int = 50 * 1024 * 1024
    event_log_keep_rotated: int = 3
    event_log_delete_on_exit: bool = False
    provider_max_concurrency: int | None = None
    # Review panels are inert data until the review stages consume them.
    # They are appended so positional construction keeps every existing field.
    plan_review_panel: ReviewPanelPolicy | None = None
    pr_review_panel: ReviewPanelPolicy | None = None
    # Optional bounded idle window for an explicit --issues scope. When set,
    # a drained direct issue scope refreshes from open repository issues
    # instead of exiting until the idle window expires. Appended so
    # positional construction keeps every existing field.
    watch_issues: int | None = None

    @property
    def enable_advise(self) -> bool:
        """Return the positive stage-facing form of ``no_advise``."""
        return not self.no_advise


def _work_window(config: PipelineConfig) -> int:
    """Return the global bound for all nonterminal pipeline work."""
    return max(1, config.parallel_repos * config.max_workers)


@dataclass
class _Paths:
    repo_root: Path
    worktree: Path
    projects_dir: Path
    source_workspaces: SourceWorkspaceManager | Callable[[], SourceWorkspaceManager]


@dataclass(frozen=True)
class _PendingHandoff:
    """A completed route retained by a source lease or bounded handoff slot.

    ``StageQueueLease`` keeps the source slot occupied until the destination
    accepts the item.  The coordinator records only the next intent here; it
    deliberately does not mutate ``WorkItem.stage``, ``state``, history, or a
    terminal result until that destination-first admission succeeds.  There
    can be at most one pending handoff per active lease, so this is bounded by
    fixed stage-queue capacity rather than acting as a spill buffer.
    """

    item: WorkItem
    target: StageName
    enter: bool
    result: ItemResult | None = None


@dataclass
class _DeferredIssue:
    """One classified ordinary issue retained by its bounded source cursor."""

    item: WorkItem
    plan_read_error: CommentJournalReadError | None = None


@dataclass
class _DirectIssueSource:
    """One bounded cursor and deferred FIFO for explicit issue scope."""

    repo: str
    issues: deque[int]
    base_sha: str
    wave_lease: WaveLease | None = None
    overlap_blocked_claims: frozenset[_admission.PlanFileClaim] | None = None
    deferred: deque[_DeferredIssue] = field(default_factory=deque)


@dataclass
class _DirectPrSource:
    """One bounded cursor over the caller-provided explicit PR scope.

    As with direct issues, a PR is classified only at a safe admission point;
    this avoids retaining large review-context payloads while queues saturate.
    """

    repo: str
    prs: Iterator[int]
    base_sha: str
    wave_lease: WaveLease | None = None
    pending_pr: int | None = None


@dataclass
class _ActiveRepoIssueSource:
    """One detached, bounded repository issue cursor owned by the coordinator.

    Repository setup is a normal REPO-stage work item.  Once it has produced
    this cursor, retaining that item would monopolize a REPO queue lease and
    let one repository starve its peers.  The cursor registry keeps only this
    minimal state and is capped by the global work window.
    """

    repo: str
    source: RepoIssueSource
    deferred: deque[_DeferredIssue] = field(default_factory=deque)
    exhausted: bool = False


@dataclass
class _RepoEntrySource:
    """One bounded FIFO cursor over repository discovery entries.

    A REPO-stage lease remains with the active repository through its issue
    cursor, so this source advances only when both the global permit and the
    REPO queue admit the next repository. ``pending`` is a defensive single
    retry slot; it never becomes a repository spill list.
    """

    repos: Iterator[str]
    pending: str | None = None


def _effective_repo_root(config: PipelineConfig, repo: str) -> Path:
    """Resolve *repo* to its explicit checkout or conventional projects path."""
    return Path(config.repo_roots.get(repo, Path(config.projects_dir) / repo))


def _effective_repo_state_root(config: PipelineConfig, repo: str) -> Path:
    """Resolve durable state to its receipt-owned root when available."""
    state_roots = getattr(config, "repo_state_roots", {})
    return Path(state_roots.get(repo, _effective_repo_root(config, repo)))


def _effective_repo_caller_root(config: PipelineConfig, repo: str) -> Path:
    """Return the checkout that supplied the repository intake identity."""
    caller_roots = getattr(config, "repo_caller_roots", {})
    return Path(caller_roots.get(repo, _effective_repo_root(config, repo)))
