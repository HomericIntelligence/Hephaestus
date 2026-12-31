# Hephaestus Architecture Reference

This document is the canonical, source-grounded architecture reference for
the Hephaestus automation pipeline and supporting subsystems. Every
operational claim links to the module that backs it.
The [`docs/adr/`](adr/) records remain the bind-points for individual
architectural decisions (`0006-queue-based-in-process-automation-pipeline`,
…) — this document is the unified reference; ADRs are the historical record.
This file is source-grounded: every operational claim links to the module
that backs it. Source citations use the forms
`module/file.py` and `§module/Class.func`, each paired with a relative link.
Per the project convention
(`"Code References": 'DO'` in [`AGENTS.md`](../AGENTS.md) §"Claude Code
Optimization"), file paths are repo-relative.

> **Maintenance:** Ownership follows
> [CODEOWNERS](../.github/CODEOWNERS). Changes to a cited pipeline module,
> route, stage, template, or workflow trigger review of the corresponding
> section. Local source targets and selected semantic source symbols are checked
> by `hephaestus.validation.doc_maintenance`.

---

## Table of contents

1. [Goals, non-goals and design principles](#1-goals-non-goals-and-design-principles)
2. [System overview: one coordinator, eight queues, two worker pools](#2-system-overview)
3. [Cross-cutting invariants](#3-cross-cutting-invariants)
4. [WorkItem and the durable journal](#4-workitem-and-the-durable-journal)
5. [The eight queue stages](#5-the-eight-queue-stages)

- [5.1 Repo intake](#51-repo-intake)
- [5.2 Planning](#52-planning)
- [5.3 Plan review](#53-plan-review)
- [5.4 Implementation](#54-implementation)
- [5.5 PR review](#55-pr-review)
- [5.6 Merge wait](#56-merge-wait)
- [5.7 Learning](#57-learning)
- [5.8 Finished](#58-finished)

1. [The ROUTES table — single source of truth](#6-the-routes-table)
2. [Seeding and restart reconstruction](#7-seeding-and-restart-reconstruction)
3. [The worker pool and job contract](#8-the-worker-pool-and-job-contract)
4. [Thin CLI scope wrappers and rollout controls](#9-thin-cli-scope-wrappers)
5. [Observability, dry-run and rate-budget gate](#10-observability-dry-run-and-rate-budget-gate)
6. [Automation ownership and architecture budgets](#11-automation-ownership-and-architecture-budgets)
7. [Interrupt semantics and exit codes](#12-interrupt-semantics-and-exit-codes)
8. [Glossary](#13-glossary)
9. [Fleet execution boundary](#14-fleet-execution-boundary)

---

## 1. Goals, non-goals and design principles

### Goals

[ADR-0050](adr/0050-queue-owned-automation-cutover.md) defines the current
queue-only cutover. Historical ADRs retain their original text. Current
runtime ownership and recovery follow this document and the live source.

- **Durable journals.** GitHub labels, issue bodies, and PR state remain the
 crash-resistant GitHub authority. Current plans, plan reviews, history, and
 automated review findings use the selected artifact backend. The default keeps
 native issue comments and pull request reviews; alternate backends do not
 mirror that content. `LearningJournalStore` records auxiliary intent claims and
 terminal results. Source ownership and publication records retain
 exact workspaces and uncertain external effects. The repository-scoped issue-wave checkpoint
 records only immutable selected issue identifiers, pending or retired
 reviewed non-code intents, terminal outcomes, merge receipts, and verified
 main revisions. Restart reconstruction reads only the current supported
 records; it does not convert historical formats. Bounded source cursors in
[`coordinator_sources`](../hephaestus/automation/pipeline/coordinator_sources.py)
restore work through the shared
[`issue classifier`](../hephaestus/automation/pipeline/seeding.py).
Repository and direct intake use the same row boundary. Intake does not write
`state:skip`.
- **Interrupt = resumable, never failed.** A SIGINT/SIGTERM/SIGHUP during a
 run parks the touched item with `ItemResult(passed=False,
 reason="resumable at <stage>", …)`. A subsequent restart seeds it back
 into the same queue and the loop reconverges
 ([`_park_resumable`](../hephaestus/automation/pipeline/coordinator.py),
 [`_finalize_resumable`](../hephaestus/automation/pipeline/coordinator.py)).
- **Panel review with one host publication.** `pr_review` and the configured
 plan-review panel use the same review-panel model. A panel has two to four
 independent reviewer slots and one separate aggregation session. The default
 panel has two reviewer slots and one aggregator derived from the resolved stage
 selection. The reference composition runs the slots sequentially in v1.0.0.
 Each reviewer slot and the aggregator use a separate session. The aggregator
 starts only after every reviewer slot completes. One logical round produces
 one completed aggregate. A full round costs at least three agent calls: two
 reviewers and one aggregator. A failed reviewer slot retries that slot alone
 within the panel bound. A failed aggregator retries aggregation without a
 second reviewer pass. A failed slot cannot reduce the panel to one reviewer.
 Only the aggregate becomes the canonical mono-review. The host owns
 publication, labels, thread decisions, and merge control. Reviewer and
 aggregator output is untrusted data. It cannot apply a label or resolve a
 thread.

 `pr_review` captures one bounded source snapshot for a logical review round.
 The snapshot contains the base and head object IDs, the diff, the changed
 paths, the open-thread snapshot, and the PR metadata. Participant tools are
 `Read,Glob,Grep`; the prompts exclude publication, thread, label, merge,
 `Skill`, `Agent`, and shell actions. `review_panel_journal.py` stores the
 controller state and a pending publication below
 `<repo_state_root>/review-panels/`. A restart restores compatible completed
 slots and reuses a saved publication request without rerunning the reviewers.
 A changed source, a changed policy, an expired wall-clock deadline, or a
 missing or malformed record starts a fresh panel. A recovery never infers
 approval. The host publishes exactly one review through
 `ReconcilePrReviewRequest` and `post_review`, with the bounded aggregate body
 and every finding. A finding whose inline anchor moved is demoted to the same
 review body; it is not dropped. `_eval` decides GO from the fresh unresolved
 thread snapshot, the body-only findings, and content coverage. It does not
 compare a reviewed head with the current head.
 ([`pr_review_panel.py`](../hephaestus/automation/pipeline/stages/pr_review/pr_review_panel.py),
 [`review_panel_journal.py`](../hephaestus/automation/review_panel_journal.py),
 [`review_panel.py`](../hephaestus/automation/review_panel.py),
 [`panels.py`](../hephaestus/automation/panels.py)).

- **Content coverage, not merge proof.** `pr_review` keeps one private coverage
 record for each pull request. The record holds the covered content digest, the
 covered base-interaction digest, ordered changed paths, the canonical review
 identity, and open finding identities. It holds no review body, prompt, patch
 text, or secret. Before GO, PR review captures the current base, head, merge
 base, head tree, ordered change records, and base-side change set. It
 classifies current content as `unchanged`, `delta`, `base_interaction`, or
 `full`. Only `unchanged` can approve without a new review. A `delta` or
 `base_interaction` decision needs a completed review of the changed content.
 Any missing, corrupt, or incompatible record, unreadable canonical review,
 changed binary or submodule, ambiguous rename, or incomplete capture selects
 the conservative `full` fallback. Uncertain coverage causes more review, never
 approval. Coverage is private routing and recovery state. It is not an
 attestation, a review proof, or a merge proof. There is no exact-head equality
 gate for merge. A later commit does not merge under an earlier approval: an
 uncovered content state returns to review and does not receive GO.
 ([`review_coverage.py`](../hephaestus/automation/review_coverage.py),
 [`review_source_capture.py`](../hephaestus/automation/review_source_capture.py),
 [`pr_review_gate.py`](../hephaestus/automation/pipeline/stages/pr_review/pr_review_gate.py)).
- **Native auto-merge after the host check.** `state:implementation-go` is
 applied only by the host after the canonical review is published, no review
 thread is unresolved, and current content is covered. `merge_wait` checks the
 exclusive GO label and current content coverage on an open pull request, then
 enables GitHub native auto-merge once. Uncovered content makes zero enablement
 calls, disarms a host-armed request when possible, and returns to review. A
 failed disarm stays retryable and fail-closed. GitHub owns branch protection,
 the required CI/CD checks, any merge queue, and conflicts. A residual
 auto-merge race remains after the host coverage check: a later commit is
 subject to GitHub checks and branch protection. `merge_wait` does not compare a
 head with the current head, and no exact-head merge gate exists. The merge
 mutation uses `gh pr merge --squash --auto` only to arm native auto-merge. No
 queue stage uses an administrator bypass. The `--poll-max-wait` option bounds
 the readiness wait; the default is 1,200 seconds (20 minutes). The merge
 budget (default: five) bounds actual requests and safe pre-dispatch retries,
 not readiness polling.
 ([`pr_review_gate.py`](../hephaestus/automation/pipeline/stages/pr_review/pr_review_gate.py),
 [`merge_wait.py`](../hephaestus/automation/pipeline/stages/merge_wait/merge_wait.py),
 [`pipeline_github_jobs.py`](../hephaestus/automation/pipeline_github_jobs.py)).
- **External composition contract.** The current coordinator is the reference
 composition. External compositions use the versioned contracts and narrow ports
 in [`review_contracts.py`](../hephaestus/automation/review_contracts.py). The
 port boundary keeps coordinator internals out of the contract. External
 consumers do not import coordinator internals. Existing public constructors
 and scalar stage flags stay valid. Panel flags are `--plan-review-panel`,
 `--pr-review-panel`, `--plan-review-aggregator`, and
 `--pr-review-aggregator`; the resolved panel values live in
 `plan_review_panel` and `pr_review_panel`. The
 `<agent>[:<model>[:<thinking>]]` grammar is unchanged. A session with a
 different provider or model does not resume. The `[automation]` extra still
 gates the product layer. See
 [ADR-0079](adr/0079-review-panel-contracts-and-reference-composition.md).
- **Globally bounded budgets.** Stages count retries on `_on_job_done` so
 `agent_error` retries consume the same per-item budget as ordinary
 attempts; cross-stage regression cycles terminate in finite steps
 ([`_FAIL_BACK_CAP`](../hephaestus/automation/pipeline/coordinator.py),
 [`ROUTES`](../hephaestus/automation/pipeline/routing.py)).
- **Globally bounded live work.** Let
 `C = max(1, parallel_repos × max_workers)`. The coordinator admits at most
 `C` ordinary nonterminal work items. One additional permit is available only
 to a new item that enters `planning`, so the total bound is `C + 1`. Every
 other new main-lane item stops at `C`. A work permit remains with an item
 while it is queued, leased, running, waiting on a retry timer, or waiting for
 destination capacity. Terminal or resumable parking records the result before
 it releases the in-memory permit. Durable recovery records remain intact
 ([`_work_window`](../hephaestus/automation/pipeline/coordinator.py),
 [`Coordinator._push_item`](../hephaestus/automation/pipeline/coordinator.py),
 [`Coordinator._release_work_permit`](../hephaestus/automation/pipeline/coordinator.py)).

### Non-goals

- **No persisted queue snapshot.** Queues are in-memory; reconstruction
 reads GitHub via [`seeding.py`](../hephaestus/automation/pipeline/seeding.py)
 ([`_all_idle`](../hephaestus/automation/pipeline/coordinator.py) +
 [`_reseed_if_converged`](../hephaestus/automation/pipeline/coordinator.py)).
- **Provider-specific isolation.** Each agent call declares its tool scope
 and workspace binding. Provider admission and host verification apply their
 own process and filesystem boundaries. A tool allowlist alone does not
 provide an OS sandbox. Follow the
  [agent authority and host permissions policy](https://github.com/HomericIntelligence/Athena/blob/main/docs/policies/agent-authority.md)
  for authority, host permissions, security invariants, and stop conditions.
  See [agent policy](../AGENTS.md#agent-runtime).
- **No MCP runtime dependency.** `.mcp.json` is intentionally empty. Plugin
 marketplaces, NATS JetStream and HTTP REST remain the maintained
 integration contracts ([ADR-0011](adr/0011-mcp-integration-posture.md)).

### Design principles

- **KISS / YAGNI.** Each stage owns one responsibility. The deferred
 `AgentProtocol` and `resilience` wiring into the GitHub call path
 (issues #468, #469) are intentionally NOT built yet.
- **DRY / one-way dependency.** `automation → library` only — library
 subpackages may not import from
 [`hephaestus.automation`](../hephaestus/automation/), as defined by
 [`ADR-0001`](adr/0001-automation-library-boundary.md).
- **SOLID / substitutable providers.** [`hephaestus.agents.runtime`](../hephaestus/agents/runtime.py)
 abstracts over Claude Code, Codex, Pi (admission-gated), and OpenCode
 behind a uniform `--agent` flag.
- **POLA. Least privilege, least astonishment.** Per-call
 `--allowedTools`, scoped worktrees, fenced untrusted GitHub content
 via `fence_untrusted` in
 [`prompts/fencing.py`](../hephaestus/prompts/fencing.py) and
 admin-free CI/CD-gated merge.

---

## 2. System overview

### Topology

The default path is **`hephaestus-automation-loop`**, the queue-based
in-process pipeline whose coordinator lives at
[`hephaestus.automation.pipeline.coordinator`](../hephaestus/automation/pipeline/coordinator.py).
The coordinator owns **eight bounded in-memory stage queues**. It dispatches
ordinary agent, build-test, Git, and GitHub jobs to `WorkerPool`. It dispatches
host learning and terminal cleanup to `AuxiliaryWorkerPool`. Each agent
job runs Claude, Codex, admission-gated Pi, or OpenCode, chosen by `--agent`
(default Claude).

#### Main and auxiliary queue block diagram

```mermaid
flowchart LR
    repo["1. Repo"] --> planning["2. Planning"]
    planning --> plan_review["3. Plan review"]
    plan_review --> implementation["4. Implementation"]
    implementation --> pr_review["5. PR review"]
    pr_review --> merge_wait["6. Merge wait"]
    merge_wait -. "post-merge intent" .-> learning["7. Learning"]
    learning --> implementation
    learning --> finished["8. Finished"]

    plan_review -. "nogo (iter 3 / plan_cycles 2)" .-> planning
    implementation -. "agent_error" .-> implementation
    pr_review -. "agent_error / empty_pr_diff / implementation_remediation" .-> implementation
    implementation -. "already_implementation_go_pr" .-> merge_wait
```

Learning requires [implementation evidence and a reviewed candidate](learning-evidence.md).
Plan approval does not publish a skill.

Every back-edge in the diagram is **named** in
[`ROUTES`](../hephaestus/automation/pipeline/routing.py) and is the "fail-route
reason vocabulary" stages must reference verbatim in `StageOutcome.note`.

### Coordinator / worker contract

The main thread (coordinator) OWNS:

- all eight stage queues ([`self.queues`](../hephaestus/automation/pipeline/coordinator.py))
- the timer heap ([`self.timers`](../hephaestus/automation/pipeline/coordinator.py))
- the in-flight registry ([`self.in_flight`](../hephaestus/automation/pipeline/coordinator.py))
- all routing and disposition semantics ([`_route`](../hephaestus/automation/pipeline/coordinator.py))
- coordinator-local GitHub reads and mutations, through
 [`StageGitHub`](../hephaestus/automation/pipeline/stage_github.py)
 (label writes, comment upserts, and PR creation; the queue does not mutate
 auto-merge)
It NEVER launches agents, builds/tests or git/network operations. It never
sleeps — wakeups are the timer's responsibility.
The main worker pool ([`WorkerPool`](../hephaestus/automation/pipeline/worker_pool.py))
executes everything else: agent invocations (Claude, Codex, Pi, or
OpenCode), build/test
subprocesses, git operations, and the closed worker-owned GitHub operations.
`StageContext.github` remains coordinator-thread-owned and never crosses this
boundary. Each [`GitHubJob`](../hephaestus/automation/pipeline/github_jobs.py)
contains one frozen request from a closed seven-operation algebra. The algebra
contains reply-journal recovery and append, reply delivery, PR-review
reconciliation, merge-wait admission, scope-expansion child creation, and
scope-expansion dependency reconciliation. The production
runner creates a fresh [`PipelineGitHub`](../hephaestus/automation/pipeline_github.py)
accessor per job. Same-repository GitHub jobs serialize under `_repo_lock`, while
different repositories may execute concurrently. No arbitrary callable, mutable
kwargs, `WorkItem`, stage callback, or shared service response crosses the worker
boundary. Every Claude agent invocation
routed through the worker pool binds to an explicit least-privilege
`--allowedTools` scope. An explicit [`AgentJob.allowed_tools`](../hephaestus/automation/pipeline/jobs.py)
grant wins (the review-panel jobs use it for read-only participant and
aggregation scopes); absent that,
read-only sandbox jobs use [`DEFAULT_TOOL_SCOPE`](../hephaestus/automation/pipeline/tool_scopes.py),
and all other jobs resolve through
[`tool_scope_for(agent)`](../hephaestus/automation/pipeline/tool_scopes.py) from
[`AGENT_TOOL_SCOPES`](../hephaestus/automation/pipeline/tool_scopes.py). An
unmapped role therefore falls through to the same read-only default rather
than the most permissive scope (#2319). Every git operation crosses
[`_repo_lock`](../hephaestus/automation/pipeline/worker_pool.py) (in-process
thread lock, outer) **and**
[`_interruptible_file_lock`](../hephaestus/automation/pipeline/worker_pool_locks.py)
(cross-process flock, inner). Worktrees share `.git`, so two concurrent
operations on the same checkout would race.
The only cross-thread **payload** channels are the bounded main and auxiliary
[`CompletionQueue`](../hephaestus/automation/pipeline/queues.py) instances
(`queue.Queue[(JobHandle, JobResult)]`). A separate
`threading.Event` latch is control-plane-only: workers set it after a
non-blocking completion publish, and signal handlers set it to wake an idle
coordinator. Neither writes a sentinel into the completion queue or blocks on
queue capacity
([`WorkerPool._on_future_done`](../hephaestus/automation/pipeline/worker_pool.py),
[`Coordinator._wait_for_completion`](../hephaestus/automation/pipeline/coordinator.py),
[`Coordinator._wake_completion_wait`](../hephaestus/automation/pipeline/coordinator.py)).
The idle coordinator may wait on that event for its bounded poll interval
([`_IDLE_POLL_S = 1.0`](../hephaestus/automation/pipeline/coordinator.py)); it
does not make a producer or signal handler wait. Main pool size is
`parallel_repos × max_workers`. The auxiliary pool size is
`learning_workers`. Main queue capacity is
`C = max(1, parallel_repos × max_workers)`. Learning queue and permit capacity
use `learning_queue_capacity`. Auxiliary completion capacity is the larger of
`learning_queue_capacity` and `learning_workers`, so every running worker owns
a completion slot. Lane permits are independent.
([`_work_window`](../hephaestus/automation/pipeline/coordinator.py),
[`WorkerPool(size=…)`](../hephaestus/automation/pipeline/worker_pool.py)).

### Ticks

The per-tick event loop is defined in
[`Coordinator.run`](../hephaestus/automation/pipeline/coordinator.py). One
tick does, in order:

1. **Shutdown check** — graceful drain or immediate teardown after the
 grace window / a second signal
 ([`_grace_exceeded`](../hephaestus/automation/pipeline/coordinator.py),
 [`_immediate`](../hephaestus/automation/pipeline/coordinator.py)).
2. **Wake timers** — pop every expired entry back into its stage queue
 ([`_wake_timers`](../hephaestus/automation/pipeline/coordinator.py)).
3. **Drain completions** — handle ALL ready completions without blocking;
 interrupted results park the item RESUMABLE and never reach
 `on_job_done`
 ([`_drain_completions`](../hephaestus/automation/pipeline/coordinator.py),
 [`_park_resumable`](../hephaestus/automation/pipeline/coordinator.py)).
4. **Emit observability tick** — push queue-depth / in-flight / circuit
 breaker gauges and record alert transitions
 ([`_emit_observability_tick`](../hephaestus/automation/pipeline/coordinator.py)).
5. **Drain queues down-stream first** — `finished → learning → merge_wait →
 pr_review → implementation → plan_review → planning → repo`
 ([`_DRAIN_ORDER`](../hephaestus/automation/pipeline/coordinator.py)).
 Implementation drains separately to enforce dependency topo-order
 and file-overlap serialization. At the implementation drain point, the
 coordinator alternates successful `planning` and `implementation` dispatches.
 It prefers the stage opposite the last successful dispatch and uses the other
 stage when the preferred stage is empty or cannot dispatch. An empty,
 dependency-blocked, or overlap-blocked stage does not consume a turn. Fair
 arbitration bounds each stage's attempts by its queue depth at entry to that
 arbitration. A delay-less retry retains its queue lease but cannot dispatch
 again from fair arbitration or the later planning drain until the next outer
 tick, so it cannot starve later stages or source admission. Other immediate
 fail-back work remains eligible within the bounded drains. The arbitration
 does not change `_DRAIN_ORDER`; the later planning drain still handles planning
 fail-back work. Other queues use the per-repo in-flight cap. Pending
 destination-first handoffs are retried
 before and between drains, and bounded direct/repository sources use the
 admission and deferred-FIFO rules below
 ([`_drain_implementation`](../hephaestus/automation/pipeline/coordinator.py),
 [`_drain_queues`](../hephaestus/automation/pipeline/coordinator.py),
 [`_drain_pending_handoffs`](../hephaestus/automation/pipeline/coordinator.py),
 [`_drain_repo_issue_sources`](../hephaestus/automation/pipeline/coordinator.py),
 [`_admit`](../hephaestus/automation/pipeline/coordinator.py)).
6. **Idle-or-loop check** — if all queues + timers + in-flight are empty,
 re-seed up to `--loops` and either exit on zero work or continue
 ([`_all_idle`](../hephaestus/automation/pipeline/coordinator.py),
 [`_reseed_if_converged`](../hephaestus/automation/pipeline/coordinator.py)).
 A watched explicit `--issues` scope instead re-enumerates open repository
 issues inside its bounded idle window, rebuilds the direct issue source when
 new eligible issues exist, or waits one idle poll and continues. When the
 window expires, the run exits through the normal convergence path.
 Otherwise wait on the completion/signal latch and drain the bounded
 completion queue.
A defensive step watchdog ([`_STEP_WATCHDOG_S = 60.0`](../hephaestus/automation/pipeline/coordinator.py))
warns when any `stage.step()` call exceeds ~60 s. 15 s proved too tight in
practice: routine repo-stage steps (clone + label reads over the network)
breached it on nearly every multi-repo run, burying real stalls in noise
(#2648). The watchdog also keeps a per-item net-stall budget
([`_WATCHDOG_STALL_BUDGET_S = 1800.0`](../hephaestus/automation/pipeline/coordinator_types.py)).
The budget accumulates the elapsed time of every step that yields no
progress, including steps inside the 60 s contract. Timer parks subtract
their delay. When the net budget expires, the item is poisoned through the
normal failure path instead of spinning through park and step forever.

### Library → product layer boundary

[`hephaestus.automation`](../hephaestus/automation/) is the product layer. The
base import surface (`import hephaestus`) MUST NOT pull `curses`, `fcntl`,
`pydantic` or any `hephaestus.automation.*` module. Library subpackages
therefore cannot import `hephaestus.automation`.

[`hephaestus/fleet/`](../hephaestus/fleet/) and [`hephaestus/git/`](../hephaestus/git/)
are library members. `hephaestus/fleet/` holds the contained runtime, the build
controller, and the worker entry points. It does not import
`hephaestus.automation`. Fleet code that needs Git capture or deadline helpers
imports `hephaestus.git`. The Git library also holds the relocated lifecycle
modules: config safety, commit paths and policy, commit runtime, remote Git,
runtime, snapshot, and writer.

---

## 3. Cross-cutting invariants

These invariants apply to **every** stage. Each stage section below cites
back to them.

### Journal-order invariant: durable write BEFORE the queue push

A stage confirms each required durable write before it advances the queue.
Current labels, selected-store artifacts, source records, and publication
receipts let a restart reconcile prior effects. A missing response does not
prove that a write failed. Recovery checks the exact request and live outcome
before it can retry. Recovered evidence supplies a workflow candidate; it
cannot restore process-local review authority.
Implementation: coordinator-local GitHub writes use the single-owner
[`ctx.github`](../hephaestus/automation/pipeline/stage_github.py) accessor.
Plan artifacts use `ctx.artifact_journal`, and review content uses `ctx.reviews`
from [`stage_base.py`](../hephaestus/automation/pipeline/stage_base.py). Reply
journal recovery/append and delivery, PR-review reconciliation, and merge-wait
admission and the policy-selected merge request instead submit a closed
`GitHubJob`. Its receipt
embeds the exact immutable request and is accepted only when it equals the
item's pending request. The coordinator invokes `on_job_done()` while the item
is still in its submitting state, so the receipt is applied before installing
the next mini-state or routing to another queue. The coordinator's
[`_route`](../hephaestus/automation/pipeline/coordinator.py) applies the
disposition to the queue.

### Service-owned temporary paths

Temporary files and directories that Hephaestus services create use
`OwnedFileScope` from
[`hephaestus/io/scoped_files.py`](../hephaestus/io/scoped_files.py). A scope
cleans only paths that it created, checks identity before cleanup, publishes
atomically, and preserves changed or retained paths. The scope does not own
agent workspace files, journals, snapshots, or recovery evidence. See
[Service-Owned Temporary Files](scoped-file-lifecycle.md) for the lifecycle and
boundary rules.

### Global capacity, leases, and source cursors

Let `C = max(1, parallel_repos × max_workers)`. `C` is the ordinary global
live-work window, not a per-stage concurrency target. Every stage queue, the
completion queue, the main worker pool, main in-flight execution, and per-repo
execution retain capacity `C`. The coordinator also permits one new `planning`
item above that window. The total main-lane bound is therefore `C + 1`, and
only a new item whose target is `planning` can use the additional permit. The
reserve does not increase worker or queue capacity. A planning item can wait
for an execution slot while ordinary work finishes.

The auxiliary lane has its own permit bound. Main and auxiliary permits have
separate capacity limits. Eight stage queues do not create eight independent
main work windows. An item keeps its lane permit while it moves within that
lane, including after it leaves `planning`. A cross-lane handoff transfers
permit ownership only after
the destination accepts the item. The auxiliary permit is released after
`finished` records the outcome or resumable parking records its result. A
repeated park does not release a second permit. Durable claims remain intact.

The auxiliary lane carries only semantic learning intent. The Mnemosyne host
rebinds that intent to immutable GitHub facts, prepares one bounded validated
skill artifact, and converts it to the closed delivery request. Repository
binding, allowed paths, signed DCO commit, PR creation/reuse, and head readback
remain host-owned. Preparation or delivery failure is terminal only for the
ancillary learning record; it does not change the primary result, and cleanup
still waits for that terminal state.

The scheduler and the learning journal use the short repository name in the
durable intent key. At the host boundary, `LearningStage` qualifies this name
with the trusted organization and adds the short name as `identity_repo`. It
rejects malformed, foreign, or mismatched identities before host dispatch. An
identity rejection is terminal only for the ancillary learning record.

Queue draining claims an item through a
[`StageQueueLease`](../hephaestus/automation/pipeline/queues.py). The lease keeps
the source queue slot occupied while a stage runs. A transition is
destination-first: the destination must accept the item before the source
lease is released and the item stage/history/result are changed. When the
destination is full, the coordinator retains exactly one pending handoff on
that source lease and retries it after downstream drains. The completed stage
action is therefore not replayed, and a full destination is ordinary
backpressure rather than a spill list, shutdown, or failure
([`StageQueueLease.handoff`](../hephaestus/automation/pipeline/queues.py),
[`Coordinator._handoff_item`](../hephaestus/automation/pipeline/coordinator.py),
[`Coordinator._drain_pending_handoffs`](../hephaestus/automation/pipeline/coordinator.py)).
Leases carry stable FIFO tickets, so multiple ready items can be claimed and
run concurrently up to `C`; a retry restores ahead of later-admitted work
without serializing the whole stage.

Intake is also source-driven rather than an eager list of classified products:

- Explicit `--issues` and `--prs` use one cursor each. Explicit PR admission is
  unchanged: the coordinator classifies the next PR only after every possible
  entry queue and the ordinary live-work window can accept it. An unadmitted PR
  remains in its iterator.
- Below `C`, explicit issue admission keeps the same queue-capacity checks. At
  `C`, a direct issue source can classify at most `C + 1` new rows in one tick
  while its deferred FIFO and the planning reserve have capacity. It appends
  ordinary main-lane items to that FIFO and admits one `planning` item through
  the reserve. It stops after that planning admission, at the classification or
  FIFO bound, or when the source blocks or ends. At `C + 1`, it classifies no
  new rows.
- Each active repository issue source has the same bounded planning probe and
  at most `C + 1` deferred ordinary items. It retains one successful admission
  per source and FIFO round. Its `RepoIssueSource` also retains at most one
  unclassified pending metadata row and one fetched GitHub page. The
  coordinator keeps at most `C` active repository sources, so a large
  repository cannot monopolize discovery.
- Deferred records belong to their source cursor, not to a stage queue. On a
  later pass, each source retries deferred ordinary items before new ordinary
  classification. It preserves FIFO order among eligible items, leaves an
  overlap-blocked item deferred, and lets later `planning` work bypass the
  deferred FIFO. Each ordinary admission frees capacity for more discovery.
  A full FIFO stops new classification. The raw cursor advances only after
  admission, deferral, or confirmed duplicate removal. A duplicate deferred
  record is discarded without another classification, and FIFO retry
  continues.
- A direct plan-read error stays with its deferred record. Admission uses the
  normal implementation claim and timer retry path without another plan read.
  Auxiliary and terminal entries keep their normal routing. A source remains
  active until both its raw input and deferred FIFO are empty, so idle detection
  and loop limits cannot discard or reseed deferred work.
- Organization repositories and linked-issue metadata use REST pages of at
  most 100 rows. Pagination continues until the short terminal page; there is
  no `gh ... --limit 500` discovery cap. An organization invocation passes a
  resettable paged repository iterator directly to the FIFO source; it never
  materializes the organization's names in CLI scope resolution or pipeline
  configuration. Each active repository cursor consumes issue metadata lazily.
  Repository
  discovery does not pre-scan open-PR pages: PR review context enters through
  the linked issue's classification. An orphan PR has no issue requirements
  and remains outside this source; an explicit `--prs` scope can select one
  for fail-closed direct evaluation, but cannot supply missing requirements.
- A checkpointed `--issue-limit` run admits wave selection after synchronized
  checkout and before label setup. It seals the first eligible 1, 2, 4, 8, or
  all issue identifiers and drains that source once; `--loops` cannot reseed it.
  Later waves require fresh facts, loop-owned merge receipts, and read-only Git
  ancestry against the synchronized main revision. A completed rollout is
  audit-only; explicit `--issues`/`--prs` remain identifier-based recovery.

The implementation is in
[`Coordinator._drain_direct_issue_source`](../hephaestus/automation/pipeline/coordinator.py),
[`Coordinator._drain_repo_entry_source`](../hephaestus/automation/pipeline/coordinator.py),
[`Coordinator._drain_repo_issue_sources`](../hephaestus/automation/pipeline/coordinator.py),
[`RepoIssueSource`](../hephaestus/automation/pipeline/stages/repo/repo.py), and
[`loop_repo_manager`](../hephaestus/automation/loop_repo_manager.py). See
[ADR-0081](adr/0081-bounded-planning-reserve-and-fair-lookahead.md) for the
reserve, arbitration, deferred-source, and provider-warning decisions.

### Non-blocking retry / timer-park contract

Stages never sleep — the coordinator's timer heap owns every delay.
When a stage wants to wait (typically on a CI poll), it writes the delay
into `item.payload["retry_delay_s"]` and returns
`StageOutcome(Disposition.RETRY, note)`. The coordinator's
[`_route_retry`](../hephaestus/automation/pipeline/coordinator.py) reads that
key and parks the item on the heap
([`_timer_park`](../hephaestus/automation/pipeline/coordinator.py)).
A missing key means "retry on the next drain tick" (no delay). There is no
shared poll-delay cap.
[`merge_wait.py`](../hephaestus/automation/pipeline/stages/merge_wait/merge_wait.py)
caps the merge-retry delay and the merge poll delay at 60 seconds each, and
[`repo.py`](../hephaestus/automation/pipeline/stages/repo/repo.py) caps the
checkout-contention backoff at 60 seconds. The other RETRY delays are not
capped.
Timer parking releases the source-stage lease but retains the item's global
work permit. On expiry, the timer heap remains the item's owner until its
stage queue accepts it; an occupied stage queue leaves the expired entry at
the heap head for a later tick. That is bounded backpressure, not an overflow
or a reason to repeat the delayed stage action
([`_timer_park`](../hephaestus/automation/pipeline/coordinator.py),
[`_wake_timers`](../hephaestus/automation/pipeline/coordinator.py)).

### Interrupt semantics

`Coordinator.run` installs SIGINT, SIGTERM, SIGHUP handlers
([`_install_signal_handlers`](../hephaestus/automation/pipeline/coordinator.py)).
A first signal sets `shutdown` and starts a graceful drain window
([`_DEFAULT_GRACE_S = 30.0`](../hephaestus/automation/pipeline/coordinator.py)).
The coordinator stops admitting new work, drains in-flight to RESUMABLE and parks touched items at their current stage. A second signal or an
expired grace window, tears the pool down immediately and the coordinator
synthesizes interrupted results for remaining in-flight jobs.
Items touched by an interrupt report
`ItemResult(passed=False, reason="resumable at <stage>", …)` — **never** FAILED. The
end-of-run summary lists them under `RESUMABLE at <stage>`. Resume is
label/PR/worktree reconstruction: rerunning the same scoped command
re-seeds each item into the correct entry queue. There is no persisted
queue snapshot.
The signal handler only sets the shutdown and wake latches; it never writes
to, or waits on, the bounded completion queue. Completion-queue saturation is
an internal invariant violation: the worker callback records a latch without
blocking or spilling, the coordinator fails the run, and still-live work is
finalized resumably. It does not set `shutdown` and does not turn into exit
code 130 ([`WorkerPool._on_future_done`](../hephaestus/automation/pipeline/worker_pool.py),
[`Coordinator._drain_completions`](../hephaestus/automation/pipeline/coordinator.py)).

### Exit codes

- `130` — interrupted by SIGINT, SIGTERM, or SIGHUP.
- `1` — any effective item failed, skipped, blocked; or the coordinator hit a fatal error.
- `0` — clean run.
[`_exit_code`](../hephaestus/automation/pipeline/coordinator.py) deliberately
gives `130` priority over non-passing ledger entries and fatal coordinator
errors: a signal means the run did not complete.

### Effective-item rule

The summary uses `latest_logical_items(self.items)` from
[`summary.py`](../hephaestus/automation/pipeline/summary.py) so a re-seeded
item's superseded attempts are collapsed before per-row / exit-code /
preserved-worktree calculation. The current item's own failed, skipped or blocked result still counts; an old failed attempt that was superseded
by a later passing attempt does not. Pull requests already merged/closed are
terminalized before summary collapse so stale attempts cannot re-enter the queue.

### Rate-budget gate

Before an agent job, the coordinator submits a typed `ReadRateBudgetRequest`
through the main worker pool. The request has an absolute monotonic deadline.
Its `RateBudgetRead` result returns through the completion queue. Sufficient
or unknown quota admits the saved agent request once. Low quota places the
item on a coordinator timer until the reset time plus five seconds. Timer
re-entry can request fresh quota. The coordinator does not perform a blocking
quota read or sleep for the reset. Git and build jobs retain their own bounds.

### Dry-run

When `--dry-run` is set, the coordinator:

- logs would-submit job descriptions and ADVANCEs the item
 ([`_run_item`](../hephaestus/automation/pipeline/coordinator.py));
- asserts no job is EVER submitted
 ([`_submit`](../hephaestus/automation/pipeline/coordinator.py));
- log-and-skip mutators in
 [`StageGitHub`](../hephaestus/automation/pipeline/stage_github.py);
- finishes items instead of parking on RETRY with `retry_delay_s` (the
 preview will never see real-world CI / merge progress)
 ([`_route_retry`](../hephaestus/automation/pipeline/coordinator.py));
- finishes items instead of failing back on FAIL_BACK (a dry-run mutator
 never writes the labels an earlier stage would re-check, so a regression
 would ping-pong until the safety cap)
 ([`_route_fail_back`](../hephaestus/automation/pipeline/coordinator.py)).
The fleet-sync `--dry-run` is also a preview contract (see
[`AGENTS.md`](../AGENTS.md) §"Claude non-interactive permission policy").

### Poisoned-item fail-safety

Every `_run_item` call is wrapped in a per-item `try/except`; an item that
raises an unhandled exception inside a stage accessor is logged and routed
to [`FINISH_FAIL`](../hephaestus/automation/pipeline/routing.py) instead of
terminating the loop, so one bad item never poisons the whole run (#2295).
Equivalently, when a `scope.trimmed_routes()` rewrite or a stage's own
`ROUTES` row has no `next`/`fail` mapping, the item lands at the next valid
mapping or `finished(fail)` rather than raising `KeyError`.

### Closed-schema stage events

Stage-originated JSONL events use the closed schema in
[`events.py`](../hephaestus/automation/pipeline/events.py). The event surface is
intentionally minimal. `encode_stage_event` accepts only
`RepositoryBusyEvent`. This event contains the repository, checkout operation,
elapsed contention time, and cumulative lock-wait time. The encoder rejects all
other event types, so a stage event cannot carry reviewer text, GitHub bodies,
or authorization facts.

### Scope trimming

[`PipelineScope`](../hephaestus/automation/pipeline/routing.py) selects a
contiguous subset of main stages. Planning uses `planning → plan_review`;
implementation uses `implementation → pr_review → merge_wait`; review uses
`pr_review`. Learning and finished remain implicit auxiliary stages.
`trimmed_routes()` sends out-of-scope next and failure targets to `FINISHED`,
so the route table remains closed. Every retained automation command uses the
same coordinator and scope contract.
`--force` on the planner CLI re-routes any at-or-past-scope stage back to
the scope's first stage so the scoped work is redone
([`_scope_seed_decision`](../hephaestus/automation/pipeline/coordinator.py)).

### Cross-stage ping-pong bound

Some regression edges (`pr_review → implementation` for `agent_error`,
`empty_pr_diff`, or `implementation_remediation`)
can ping-pong. The
[`_FAIL_BACK_CAP`](../hephaestus/automation/pipeline/coordinator.py)
constant is the sum of every budget in
[`ROUTES`](../hephaestus/automation/pipeline/routing.py). Stages enforce the
real per-key budgets themselves; the safety cap only guarantees
cross-stage cycles terminate even if a stage has a budget bookkeeping bug
([`_route_fail_back`](../hephaestus/automation/pipeline/coordinator.py)).

---

## 4. WorkItem and the durable journal

### [§`WorkItem`](../hephaestus/automation/pipeline/work_item.py)

The single per-item record moving through the queue. Thread-safety is by
construction: a `WorkItem` and its `StageQueue` are only ever touched by
the coordinator thread; the only cross-thread payload channels are the bounded
main and auxiliary completion queues. Event latches
carry wake/fault signals only, never `WorkItem` or `JobResult` payloads.
Key fields:

- `repo`, `kind` ([`ItemKind`](../hephaestus/automation/pipeline/work_item.py)) —
 repo / issue / PR.
- `issue` (optional), `pr` (optional) — the GitHub identifier.
- `stage` ([`StageName`](../hephaestus/automation/pipeline/routing.py)) —
 current queue.
- `state` — stage-local mini-state string (never a label).
- `attempts` — `dict` keyed by ROUTES budget names. Per-item-lifetime
 counter; never reset when an item re-enters a stage
 ([`_default_attempts`](../hephaestus/automation/pipeline/work_item.py),
 [`routing.py`](../hephaestus/automation/pipeline/routing.py) module
 docstring).
- `history` — `deque[HistoryEvent]` capped at
 [`HISTORY_CAP = 200`](../hephaestus/automation/pipeline/work_item.py).
- `session_ids` — `dict[str, str]`, populated by agent invocations.
- `labels_cache` — last-known diagnostic label set. Planning and plan-review
 transition gates require a fresh GitHub read; cached labels never authorize
 advancement.
- `payload` — `dict[str, Any]`. The stage-local scratchpad for cross-step
 handoff (`retry_delay_s`, base-captured `base_branch`, validated audit facts,
 and host-read implementation-reply receipts). It is not a durable
 authorization channel.
- `result` ([`ItemResult`](../hephaestus/automation/pipeline/work_item.py)) —
 final `passed / reason / final_stage` written by
 [`_finish`](../hephaestus/automation/pipeline/coordinator.py).
- `worktree`, `branch` — populated by [`implementation`](../hephaestus/automation/pipeline/stages/implementation/implementation.py).

### [§`StageName`](../hephaestus/automation/pipeline/routing.py)

`str`-flavored `Enum`:

```
REPO → PLANNING → PLAN_REVIEW → IMPLEMENTATION → PR_REVIEW → MERGE_WAIT
LEARNING → FINISHED
```

[`ROUTES`](../hephaestus/automation/pipeline/routing.py) insertion order
defines `PIPELINE_ORDER`; the coordinator initializes queues in that order and
derives `_DRAIN_ORDER` by reversing it. Lane membership remains explicit:
`MAIN_PIPELINE_ORDER` filters main-lane stages from that derived order, while
`AUXILIARY_PIPELINE_ORDER` filters `LEARNING` and `FINISHED`. `PipelineScope`
uses the derived main-lane order for contiguity and scoped-entry decisions.
`FINISHED` must remain the final `ROUTES` row so downstream-first draining
records terminal work before learning and main-lane work.

### [§`Disposition`](../hephaestus/automation/pipeline/routing.py)

`str`-flavored `Enum` returned in
[`StageOutcome.disposition`](../hephaestus/automation/pipeline/routing.py):

- `ADVANCE` — route to `ROUTES[stage].next`.
- `RETRY` — read `payload["retry_delay_s"]`, timer-park (or re-push if
 missing) to `stage`.
- `FAIL_BACK` — reason-keyed regression via
 `ROUTES[stage].fail_routes.get(note, …)`; failing-back from the
 coordinator's safety cap finishes failed.
- `SKIP` — finish failed with reason `skip:<note>`.
- `EJECT` — remove work that a different live process owns. Record a passed
 terminal summary without cleanup or another delivery attempt.
- `BLOCKED` — finish failed with reason `blocked:<note>`.
- `FINISH_PASS` / `FINISH_FAIL` — terminal; pass with reason `<note>` /
 fail with reason `<note>`.
The disposition funnel is exhaustive: every layer in
[`Disposition`](../hephaestus/automation/pipeline/routing.py) has a branch
in [`_route`](../hephaestus/automation/pipeline/coordinator.py), so a new
value would be a static `TypeError` and a safe routing table edit.

### State-label vocabulary

Defined in [`state_labels.py`](../hephaestus/automation/state_labels.py) and
imported throughout the pipeline. Seven labels: three mutually exclusive
planning states, two mutually exclusive implementation-review states, one
independent blocked state, and one absolute operator state:

| Label | Group | Authoritative stage |
|--------------------------------|--------------|---------------------------------|
| `state:needs-plan` | planner-scope| [`planning.on_enter`](../hephaestus/automation/pipeline/stages/planning/planning.py) |
| `state:plan-no-go` | planner-scope| [`plan_review._eval`](../hephaestus/automation/pipeline/stages/plan_review/plan_review.py) |
| `state:plan-go` | planner-scope| [`plan_review._eval`](../hephaestus/automation/pipeline/stages/plan_review/plan_review.py) |
| `state:implementation-no-go` | review-scope | [`pr_review._eval`](../hephaestus/automation/pipeline/stages/pr_review/pr_review.py) |
| `state:implementation-go` | review-scope | [`pr_review._eval`](../hephaestus/automation/pipeline/stages/pr_review/pr_review.py) — automated implementation eligibility |
| `state:blocked` | independent latch | external dependency or operator action |
| `state:skip` | absolute | operator / confirmed semantic disposition in [`planning`](../hephaestus/automation/pipeline/stages/planning/planning.py) / exhaustion in [`pr_review`](../hephaestus/automation/pipeline/stages/pr_review/pr_review.py) |

Every **stage-issued** `state:skip` write uses the label as its durable
authority and emits the reason to structured run logs. It does not add an
issue comment, except that a confirmed obsolete disposition retains one
bounded actor-owned explanation comment as audit context. Both seeding paths
are read-only for tracker and epic candidates. Only
[`planning`](../hephaestus/automation/pipeline/stages/planning/planning.py) may add the
skip and supplemental semantic labels after two independent model decisions
and exact label readback.

Label colors per [`STATE_LABEL_SPECS`](../hephaestus/automation/state_labels.py).
Provisioning script
([`hephaestus-ensure-state-labels`](../scripts/)) creates them on a repo.

#### Ordered rank (`_LABEL_RANK`)

Used by [`seeding.py`](../hephaestus/automation/pipeline/seeding.py) and
[`planning.on_enter`](../hephaestus/automation/pipeline/stages/planning/planning.py).
**NEVER use equality.** The at-or-past comparison is the only read the
gate trusts:

```
needs-plan : 0
plan-no-go : 1
plan-go : 2
implementation-no-go: 3
implementation-go : 4
state:skip : NO RANK (excluded from rank compare)
```

A label alone never authorizes merge. The host checks the exclusive
`state:implementation-go` label, an open pull request, and current content
coverage before merge admission:

```text
covered current content + exclusive state:implementation-go
                         │
                         ▼
        host enables GitHub native auto-merge once
                         │
                         ▼
   GitHub applies protection, checks, and merge queue
```

`merge_wait` runs for an open PR that carries `state:implementation-go`. It
checks current content coverage, arms GitHub native auto-merge once, and waits
for GitHub to merge. It does not compare a head, read check runs, or evaluate
merge policy. GitHub applies branch protection, the required checks, and any
merge queue to whatever head is current. If the merge reports a real conflict,
the agent rebases and continues. A residual auto-merge race remains after the
host coverage check. While the auto-merge is armed, a cycle that GitHub reports
`BLOCKED` with open review threads routes the item back to `pr_review` and names
the thread count in the run event, so the implementation agent returns a
decision for each thread and the host applies the replies and resolves the
threads instead of the stage waiting for a merge that cannot happen. A cycle
that GitHub reports `BLOCKED` with failing required checks routes the item back
to `implementation` and names those checks, so the implementer agent repairs
the tree and drives the checks green. Uncovered content makes zero enablement
calls, disarms a host-armed request when possible, and returns to review. When `state:implementation-no-go` is applied,
Hephaestus disarms auto-merge with the containment mutation
([`merge_wait.py`](../hephaestus/automation/pipeline/stages/merge_wait/merge_wait.py),
[`pipeline_github_jobs.py`](../hephaestus/automation/pipeline_github_jobs.py)).

The coordinator records the cycle outcome in the durable event journal:

- `merge_admission.outcome` — the cycle outcome, normally `auto_merge_enabled`.
  `merge_blocked_by_unresolved_threads` names an armed pull request GitHub
  reports blocked with open review threads. `merge_blocked_by_failing_checks`
  names an armed pull request GitHub reports blocked with failing required
  checks.
- `merge_admission.attempted` — whether an auto-merge enablement was attempted.

Plan-review labels remain durable routing state. Native review records remain
part of review-thread and scope data. Alternate open findings join all
unresolved native threads, including human threads, as gate inputs, but a second
user and a marked native
`APPROVED` review are not merge prerequisites. Comment markers locate
actor-owned journal artifacts only; foreign marker text is ignored.

Implementation reviewers emit a structural audit, not a textual decision.
The host derives any implementation-state transition from that audit, selected
review-store findings, and current GitHub facts, then confirms the relevant
GitHub `state:*` label. Text such as `Verdict: GO` or `Verdict: NOGO` is
rejected as an implementation review decision and cannot authorize, block, or
backfill a transition. Plan
review instead ends with its explicit `state:plan-*` journal token. On restart,
seeding reads labels and PR state, never reviewer decision prose.

---

## 5. The eight queue stages

The eight stages are architectural responsibilities, not implementation
modules. This section describes boundaries, durable state, and transitions.
Worker types, helper functions, payload fields, and source-code structure are
intentionally omitted.

### Queue block diagram

```mermaid
flowchart LR
    GH["GitHub issue or PR"] --> R["1. Repo intake"]
    R --> P["2. Planning"]
    P --> V["3. Plan review"]
    V --> I["4. Implementation"]
    I --> Q["5. PR review"]
    Q --> M["6. Merge wait"]
    M -. "post-merge intent" .-> L["7. Learning"]
    L --> I
    L --> F["8. Finished"]

    V -. "revision needed" .-> P
    V -. "external intervention needed" .-> H["Operator or dependency"]
    H -. "operator replaces blocked label" .-> P
    Q -. "changes needed" .-> I
    M -. "approval invalidated" .-> Q
```

GitHub facts reconstruct main workflow candidates after restart. Current
learning records and issue-wave checkpoints retain their own obligations.
Source and publication records preserve exact workspace and write identities.
GitHub labels, review threads, and the private coverage record supply restart
inputs. A recovery never infers approval.

### 5.1 Repo intake

Repo intake discovers candidate work through a bounded source, records
exclusions, and routes each eligible issue or pull request to the stage implied
by its durable state.

Before it reads a direct `--issues` / `--prs` scope, performs a label mutation,
or dispatches an agent, repo intake proves a clean isolated control plane at
the fetched remote default-branch head. The caller checkout supplies only
repository identity and the Git common directory. It can be dirty, detached,
or on a non-default branch; its files, index, branch, and status are not
changed. A missing repository is cloned and then subjected to the existing
strict synchronization proof. Any failure is terminal for that scope; it
never falls through to an ambient or stale checkout.

Repo intake has three separate worktree layers:

- The user checkout is the caller-selected repository identity input.
- The per-launch intake worktree is an automation-owned detached checkout
  outside the user checkout. Each launch prepares its own worktree at
  `launches/<launch-identity>/worktree` below the durable intake state root.
  Its receipt records the common directory, exact fetched SHA, default branch,
  launch identity, and ownership generation.
- The per-item implementation and review worktrees are created from the
  verified intake worktree. Their files use `build/.worktrees` below the
  durable intake state root, outside the disposable launch tree. They retain
  their existing strict dirty-state and cleanup checks.

Each launch prepares its intake once. The durable `intake-registration.json`
file records the repository identity, digest, state root, and the active
launch. A second process that prepares the same launch identity contends on
that launch's `owner.lock` and fails closed. Two concurrent launches prepare
distinct intake worktrees under the same metadata-lock order.

Intake preparation is create-only and runs under the separate shared Git
metadata lock. It first runs the abandoned-intake recovery sweep. For each
other `launches` entry, a nonblocking `owner.lock` acquisition proves that no
live launch owns it. A matched receipt, a clean detached checkout, and a
registry without registered descendants let the sweep remove the leftover
worktree and launch tree. A held owner lock or damaged state is preserved.
The sweep also removes the legacy permanent intake only after the same proof.
A foreign pre-existing worktree at the new launch path fails closed and stays
preserved. Each new intake checkout proves three checkout properties before
any write. The properties are the regular no-follow `.git` pointer format,
the clean detached state at the fetched head, and a registry without
registered descendants.

Compatibility-lock discovery skips registered worktrees whose directories no
longer exist. It does not prune their Git registrations. Missing directories
cannot supply an allowed lock path. Other path-resolution errors still stop
intake, and the existing state and symlink checks remain in force.

A failure after `worktree add --detach` and before the atomic registration
and receipt writes rolls back the new launch tree. The rollback re-runs the
proofs, Git removes the worktree, and a lexical no-symlink traversal removes
the launch tree. A rollback failure preserves the launch tree and reports the
retained path. The next launch's sweep recovers it.

The coordinator removes all launch intakes after both worker lanes stop,
completion results drain, resumable records are complete, and the final
summary finishes. A nested finalization path still removes them if final
reporting fails. `WorkerPool.shutdown()` does not remove them. Each removal
re-proves the registered, clean, detached, descendant-free state before Git
removes the worktree. A preserved failure logs the retained path and the
runbook name; it never changes the run exit code. A hard process exit lets
the kernel release the file locks. The next launch's sweep then performs the
cleanup with the same proof set.

#### Boundary diagram

```mermaid
flowchart LR
    Repository --> Discover --> Source["Bounded issue source"]
    Source --> Classify
    Classify -->|"eligible"| WorkItems["One routed work item"]
    Classify -->|"excluded"| DurableSkip["Durable skip state"]
    WorkItems --> Queues["Downstream queues"]
    DurableSkip --> Complete
```

#### State machine

```mermaid
stateDiagram-v2
    [*] --> Prepare
    Prepare --> Discover: repository available
    Prepare --> Prepare: transient failure
    Prepare --> Failed: retry limit reached
    Discover --> Source: source initialized
    Source --> Classify: one candidate admitted
    Discover --> Failed: discovery failed
    Classify --> RecordExclusions: exclusions found
    Classify --> Dispatch: no exclusions
    RecordExclusions --> Dispatch: exclusions durable
    Dispatch --> Source: next candidate
    Source --> Complete: cursor exhausted
    Complete --> [*]
    Failed --> [*]
```

Architectural contract:

- Exclusions become durable before excluded work leaves the queue.
- Label-vocabulary setup and source classification occur only after the
  isolated intake receipt and exact SHA proof succeed. Explicit scopes use the
  same bounded direct cursors after that gate; they do not bypass it or widen
  their selected stage scope.
- Discovery never writes planning, review, implementation, or merge verdicts.
- Failure of the repository item does not fabricate outcomes for its issues.
- Runtime repository discovery does not eagerly build `products` or downstream
  `WorkItem` lists. It fetches one issue page at a time, holds at most one
  pending metadata row per active repository cursor, and drains active cursors
  in FIFO round-robin order.

### 5.2 Planning

Planning first establishes that the issue body contains requirements rather
than a copied canonical plan, review, or history artifact. Exact derived
markers at the start of the body trigger an evidence-bound reconstruction by
the planner model and an independent reviewer-model decision. A successful
recovery writes an actor-owned provenance comment and immediately begins a
fresh plan/review epoch; it never replaces the issue body.
Planning then produces one canonical implementation plan from the issue,
latest canonical plan, and latest canonical review. Superseded revisions are
replaced, not appended. Bounded hidden fingerprints preserve oscillation
detection without exposing old plans or raw patches. A plan that cannot
improve ends the item with a warning; it does not latch a label.

[ADR-0080](adr/0080-selectable-artifact-storage-backends.md) selects one
content backend for each run. The default `github-issue-comment` backend keeps
the native issue-comment journal. The `filesystem` and `github-discussion`
backends store current plans, current plan reviews, immutable history, and
keyed history without mirroring them to issue comments.
[`ArtifactJournal`](../hephaestus/automation/artifact_journal.py) adapts the
selected store to the planning journal. The issue body and labels remain in
GitHub. A valid finalized issue-body plan keeps its authority; otherwise the
current-plan reader uses the selected journal
([`current_plan.py`](../hephaestus/automation/current_plan.py),
[`artifact_backends.py`](../hephaestus/automation/artifact_backends.py)).

#### Boundary diagram

```mermaid
flowchart LR
    Issue["Issue text"] --> RecoveryGate
    RecoveryGate -->|"canonical derived marker"| Recover["Requirements reconstruction"]
    Recover --> IndependentReview["Independent recovery review"]
    IndependentReview -->|"GO + provenance upsert"| Provenance["Recovered requirements artifact"]
    Provenance --> Context
    RecoveryGate -->|"requirements"| Context
    History["Current rejected plan/review"] --> Context
    Context --> SourceWorkspace["Bounded source workspace"]
    SourceWorkspace --> Planner --> Canonical["Current plan artifact"]
    Canonical --> PlanReview["Plan review"]
```

#### State machine

```mermaid
stateDiagram-v2
    [*] --> Eligibility
    Eligibility --> RecoverRequirements: derived body or semantic skip candidate
    RecoverRequirements --> ReviewRecovery: typed proposal
    ReviewRecovery --> RecoverRequirements: NOGO; retry remains
    ReviewRecovery --> Failed: NOGO exhausted; state:plan-no-go retained
    ReviewRecovery --> Failed: unavailable evidence; state:plan-no-go retained
    ReviewRecovery --> Skipped: independently confirmed tracker or obsolete issue
    ReviewRecovery --> BuildContext: requirements GO; digest/readback confirmed
    Eligibility --> Skipped: state:skip
    Eligibility --> Ready: approved plan exists
    Eligibility --> BuildContext: eligible plan-state label
    BuildContext --> SourceWorkspace
    SourceWorkspace --> Draft: exact revision and locks confirmed
    SourceWorkspace --> SourceWorkspace: bounded lock or Git retry
    SourceWorkspace --> Failed: preparation budget exhausted
    Draft --> Verify: candidate produced
    Draft --> Draft: recoverable failure
    Verify --> Publish: candidate complete
    Verify --> Draft: candidate unusable
    Verify --> Failed: retry limit reached
    Publish --> Ready: canonical plan updated; label transition confirmed
    Ready --> [*]
    Skipped --> [*]
    Failed --> [*]
```

Architectural contract:

- The first automation journal role is the canonical implementation plan. Its
  opaque marker must be the exact first raw line of the artifact body. With the
  native backend, only the owning GitHub actor can update the canonical issue
  comment. The human-readable `# Implementation Plan` heading remains display
  text on the next line; heading-only, whitespace-prefixed, and same-line-suffix
  lookalikes are inert audit text.
- If no current plan exists, an upsert creates one in the selected store. The
  native backend creates a new canonical comment beside any historical
  heading-only comment. It never patches, deletes, or migrates that historical
  display record. An alternate backend does not copy its current artifact to
  the issue timeline.
- A restarted rejected plan receives only its bounded current canonical plan
  and paired current review. Superseded revisions are not public comments; the
  latest plan carries bounded prior fingerprints for no-progress detection.
- Journal ingestion is bounded by both comment count and body bytes. If either
  limit is exceeded, automation stops with an explicit manual-recovery error
  instead of silently dropping old plan/review revisions.
- Raw patches (`diff --git`, unified hunks, or fenced `diff` blocks) are
  rejected before publication.
- Requirements recovery is a planning substate, not a separate queue. The
  hidden provenance marker records the source-body, reconstructed-requirements,
  and evidence-binding SHA-256 digests in one artifact. Publication is read back
  by the role upsert. With the native backend, restart accepts the artifact only
  when GitHub proves its ownership and its source digest matches the current
  issue body. GitHub exposes no atomic issue-body compare-and-swap, so automation
  never replaces the body and cannot overwrite a concurrent human edit.
- Duplicate canonical plan/review pairs are reconciled only by the
  operator-authorized consolidation command. No code path selects a winner
  by age, tool name, label, or a historical GO. Pre-delete validation reads
  the journal only through the pure planning-role inventory (foreign claims,
  coverage, digest drift); the duplicate-rejecting validator applies only
  after consolidation deletes, inside the guarded actor-owned upsert. Each
  superseded record survives as a fenced history archive at its own revision
  before any delete, the consolidated epoch forces a fresh independent plan
  review, and a historical GO label is never transferred. Unknown
  `HomericIntelligence:`-namespaced header lines inside a plan or review
  comment are inert metadata.
- Tracker and obsolete dispositions require matching planner and independent
  reviewer decisions. Both apply `state:skip`; tracker confirmation also adds
  `epic`. An obsolete outcome retains exactly one explanation artifact beside
  the label. The native backend uses an actor-owned issue comment. The artifact
  is audit context only, and labels remain the restart-routing authority. The
  issue remains open.
- Ordinary recovery-review or plan-review exhaustion leaves
  `state:plan-no-go`.
- Each durable state transition is published with its corresponding canonical
  artifact, and restart routing reads the label rather than artifact prose.
- Source-workspace preparation runs before each source-reading planning job. It
  uses a 45-second deadline, takes the source-lane lock before the Git metadata
  lock, and uses non-blocking lock acquisition in this bounded path. Lock
  contention and Git timeout return a timer-backed retry; preparation failure
  does not start an agent job.
- Source preparation has a separate retry budget from plan generation. A
  failed bounded attempt leaves the item at its current planning state. It
  writes no source-workspace receipt, and a later attempt can verify and reuse
  a clean partial checkout without weakening ownership or revision checks.
- Planner execution failures use `planner_agent_error_retries`, separately
  from the `plan` discovery and verification budget. Two retries are allowed;
  the third failure stops with the last bounded redacted cause. A successful
  planner job clears this failure state. Missing-plan discovery keeps the
  existing `plan` budget.
- File-overlap admission and publication scope use the shared current-plan
  reader. A finalized issue body must have a valid seal and an authenticated
  editor. A second issue read must confirm the
  same open issue, body, and digest after the editor check. A failed check
  cannot use an older comment plan. Both consumers keep the declared paths of a
  finalized body, including top-level files, and drop a declaration that names
  an unusable path. A finalized body with no usable declaration supplies no
  path; it does not fall back to the older comment plan. The plan scope guides
  the work: an empty scope does not stop implementation, and an edit outside the
  scope produces a warning. An isolated Codex writer is the only boundary that
  needs a nonempty declared scope. Ordinary issues keep the existing
  actor-owned comment lookup and path rules. The reader writes no labels and
  grants no execution admission.

### 5.3 Plan review

Plan review decides whether the canonical plan is ready or can improve through
a bounded revision. The GitHub issue label is the sole durable authority:
`state:plan-go` or `state:plan-no-go`. The reviewer ends its response with one
JSON verdict field (`GO` or `NOGO`). The host parses that field and proposes the
matching label. Routing occurs only after GitHub confirms the label write. The
canonical review remains an audit record and context source, never an
authorization fallback. The default backend stores it as a native issue
comment. An alternate backend stores it through
[`ArtifactStore`](../hephaestus/automation/artifact_store.py) without changing
the GitHub label transition.

When `plan_review_panel` is configured (the console default), plan review uses
the review panel. The default panel has two reviewer slots and one separate
aggregator derived from the resolved scalar selection. A panel has two to four
reviewer slots, runs the slots sequentially in v1.0.0, and produces one
canonical aggregate. The host applies the plan-state label and publishes the
canonical review. A failed reviewer retries that slot alone; a failed
aggregator retries aggregation without a second reviewer pass. A failed panel
never reduces to one reviewer and never approves. A changed canonical plan
rejects the round and starts a fresh panel. Existing public constructors and
scalar stage flags stay valid.

#### Boundary diagram

```mermaid
flowchart LR
    Plan["Canonical plan"] --> Review
    History["Current plan and direct critique"] --> Review
    Review -->|"plan-go / plan-no-go"| CanonicalReview["Current plan-review artifact"]
    CanonicalReview --> Label["Confirmed GitHub plan-state label"]
    Label -->|"plan-go"| Implementation
    Label -->|"plan-no-go"| Planning
```

#### State machine

```mermaid
stateDiagram-v2
    [*] --> ReconcileJournal
    ReconcileJournal --> LoadHistory: current artifacts complete
    ReconcileJournal --> Failed: conflicting owned immutable artifact
    LoadHistory --> Review: context available
    LoadHistory --> Failed: context unavailable
    Review --> RetryReview: invalid reviewer response
    RetryReview --> Review: retry available
    RetryReview --> Failed: reviewer failures exhausted
    Review --> PublishAudit: plan-go or plan-no-go proposal
    PublishAudit --> ApplyLabel: review artifact stored
    ApplyLabel --> ApplyLabel: bounded publication retry; accepted round retained
    ApplyLabel --> Approved: state:plan-go confirmed
    ApplyLabel --> AssessRevision: state:plan-no-go confirmed
    AssessRevision --> Amend: improvement remains possible
    AssessRevision --> Failed: no improvement and planning is stuck
    AssessRevision --> Failed: revision limit reached
    Amend --> PublishRevision: revised plan produced
    PublishRevision --> Review: current artifacts updated
    Approved --> [*]
    Failed --> [*]
```

Architectural contract:

- The second automation journal role is the canonical plan review. Its opaque
  marker must be the exact first raw line of the artifact body. With the native
  backend, only the owning GitHub actor can update the canonical issue comment.
  The human-readable `## 🔍 Plan Review` heading is display text only;
  heading-only history cannot be reconstructed or mutated.
- A consolidated plan/review epoch always runs a fresh independent plan
  review: the consolidated review carries no terminal state token, and the
  consolidation moves a historical `state:plan-go` to `state:plan-no-go`
  before the round.
- With the native backend, marker collisions authored by other actors are inert.
  They cannot become canonical artifacts, establish replay identity, or stop an
  owned write.
- Current plan and review artifacts are replaced in the selected store. The
  native backend replaces their issue comments in place. On restart, a stale or
  missing current review is repaired to the current revision before another
  agent runs. Retired archive comments are inert; there is no migration reader.
  Selecting another backend does not migrate artifacts from the prior backend.
- Review receives the current plan and direct prior critique. An amendment
  receives the bounded current canonical plan and direct critique. Superseded
  revisions are summarized only as cumulative high-level bullets in the
  current plan's `Changes from Review` section.
- No-improvement detection ends the item with a warning instead of spending
  further planning iterations.
- Planning advances only after a fresh current-plan lookup returns `FOUND`.
  Read failures use the bounded lookup retry budget.
- Plan review binds an accepted verdict to its plan revision, fingerprint,
  and charged round. Publication retries reuse that verdict and do not charge
  the logical round again. The stage checks current plan identity before
  publication, after the audit write, and after the label transition.
- A stale-plan recheck runs one out-of-cycle review per armed implementation
  gate. Its verdict adds one charge to the per-lifetime
  `attempts["plan_review_iter"]` audit count. It adds no review round to the
  cycle-relative counter and no plan cycle to `attempts["plan_cycles"]`. A
  recheck NOGO resets the cycle-relative review round to zero before
  amendment, so the amended plan receives the full ordinary three-round
  review cycle. A recheck GO keeps the current cycle counters and the
  handoff marker. Only ordinary review exhaustion produces
  `plan_cycles_exhausted`.
- Before a Codex implementation GO, plan review uses the implementation scope
  parser on the exact canonical plan. The plan must declare at least one safe
  path under `## Files to Modify`, `## Files to Create`, or `## File Changes`.
  A changed canonical plan returns to planning before scope validation. An
  invalid scope turns a GO into a NOGO. The review comment states the accepted
  form, and the plan amends within the normal review budget.
- The stage checks plan identity before it checks Codex scope admission. A
  changed plan returns to planning, including when a Codex implementation GO is
  pending. If this review wrote a proposed label, the stage restores exclusive
  `state:needs-plan` with readback.
- Invalid output and genuine reviewer-session loss share a bounded error
  sequence. Two consecutive retries are allowed; the third failure stops the
  item. Invalid output keeps a bounded redacted tail in its log and terminal
  reason. Session replacement preserves logical review rounds. A configured
  reviewer provider or model change instead reconstructs a fresh cycle from
  the durable plan and direct critique without an error retry or the old
  session identity.

#### Plan decomposition triggers (issue #2982)

Every real NOGO verdict publishes one durable history artifact for the parent
issue, bound to the review identity and the requirements epoch (the SHA-256
digest of the authoritative issue body). The native backend uses an actor-owned
issue comment; an alternate backend uses its selected history store. The record
publish is idempotent: an exact duplicate recovers, a conflicting payload fails
closed, and a foreign or malformed record is ignored by the count. Missing
verdicts,
provider errors, timeouts, and BLOCKED outcomes never persist a record, so
they never increase the count. Only an issue-body change starts a new epoch;
plan-cycle resets and process restarts keep the count.

After the record is durable, two triggers route the item to the
operator-owned blocked path instead of another amendment:

- **Lossless size** — the complete normalized plan cannot fit the
  `MAX_CURRENT_REVISION_CONTEXT_CHARS` amendment budget
  ([`complete_current_plan_context`](../hephaestus/automation/review_journal.py)),
  and at least one real NOGO is confirmed for the epoch. A first review can
  still approve a large plan; the trigger prevents an amendment from a
  truncated excerpt.
- **Convergence** — five confirmed real NOGO records exist for the epoch
  ([`plan_nogo_count`](../hephaestus/automation/pipeline/plan_journal.py)).
  The fifth NOGO replaces the sixth review and any further plan cycle.

The validated work-unit domain
([`plan_decomposition`](../hephaestus/automation/plan_decomposition.py)) and
the durable decomposition record protocol
(intent, draft, seal, bindings, transition) support the full
epic-of-single-PR-issues conversion; see
[ADR-0068](../docs/adr/0068-plan-decomposition.md).

```mermaid
flowchart LR
    NOGO["Confirmed real NOGO"] --> Record["Durable NOGO record"]
    Record --> Trigger{"Trigger?"}
    Trigger -->|"epoch count >= 5, or oversized plan with count >= 1"| Blocked["state:plan-blocked"]
    Trigger -->|"no trigger"| Amend["Amendment"]
```

#### Plan decomposition transaction (issue #2982)

After a trigger holds, the plan-review stage runs one durable
host-supervised transaction. The model output stays untrusted at every
step; only the host validates, publishes, and mutates:

1. **Generation.** One one-shot decomposition session receives the complete
   normalized plan, the requirement and finding manifests, and the writing
   standard, and returns one complete normalized work-unit manifest.
2. **Independent review.** A separate one-shot review session, bound to the
   exact draft digest, must return a `GO` verdict. A changed draft invalidates
   the review. Every non-`GO` verdict blocks the item.
3. **Child creation and readback.** The host creates or recovers every child
   issue by its deterministic recovery marker (repository, parent, epoch,
   generation, node id), verifies one exact readback against the sealed
   specification, and applies the confirmed child labels
   (`state:needs-plan` plus the parent severity).
4. **Parent transition.** The host publishes one parent summary artifact in the
   selected store and applies the exclusive GitHub label transition: `epic` and
   `state:skip` replace `state:needs-plan`, `state:plan-no-go`, and
   `state:plan-go`. The exact
   parent title and body are digest-verified before and after the write.
5. **Admission.** The coordinator re-reads the seal, bindings, and
   transition records, verifies each bound child, and queues ready children
   one topological layer at a time. A child queues only when all of its
   direct prerequisites finished successfully; one failed prerequisite
   finishes every not-yet-queued descendant failed.

Restart reconciliation resumes inside the transaction and fast-forwards
through recovered records. Provider, artifact-store, and GitHub write failures
retry within the bounded budget and then block the item; a partial tree is never
admitted. The same-run recursion guard defers a generated child issue to a
later run, and dry-run publishes no decomposition mutation and queues no
child. See [ADR-0068](adr/0068-plan-decomposition.md).

### 5.4 Implementation

Implementation converts an approved plan into a published pull request. It may
adopt an existing pull request, but it cannot approve its own work or authorize
a merge.

An ordinary implementation result without a commit is terminal `no_commit`
work. After the remediation and dependency gates, the host finishes the item
without another implementation or worktree attempt. The terminal reason keeps
only the available Boolean agent result, integer process return code, and
agent-summary availability. It writes no label and no comment.

The agent can commit, push, and open its PR before the host examines the result.
The host binds that PR only when it is open on `main`, its head branch matches
the work item, its head is writable, and any usable local head matches the PR
head. The host applies the external auto-merge gate and advances the verified PR
to review. An absent or ineligible PR finishes as `no_commit`.

For an unchanged direct writer, the host releases the unused remote branch
reservation once. It verifies the local worktree and ownership receipt without
requiring the deleted remote ref. A real publication still requires matching
local and remote heads. See issue #3068.

Writer-receipt, transition-journal, and evidence validation distinguish a
completed check from an incomplete operation. A completed check that disproves
an identity, authority, reservation, ownership, configuration, adoption, path,
file-type, or evidence-size invariant is deterministic. This includes a symlink
or noncanonical parent, a non-regular evidence file, and initial or accumulated
evidence above the size limit. A deterministic failure stops after one creation
attempt. Its terminal reason contains only producer-owned fields and expected
values with closed safe actual values, bounded to 500 characters. The worktree,
receipt, reservation, and materialization evidence remain available. A validated
recovery keeps its ownership route and manual action.

Unavailable secure-read support, an incomplete path resolution or operating-
system operation, and an identity change during a read leave the state unknown.
These failures are operational. Invalid or incomplete deterministic metadata
also uses operational handling. Operational failures use the initial attempt
and at most two Git retries. They do not use the deterministic terminal route.

#### Boundary diagram

```mermaid
flowchart LR
    Plan["Approved plan"] --> Implement
    ExistingPR["Existing PR"] --> Adopt
    Adopt --> Workspace
    Implement --> Workspace
    Workspace --> Changes --> Publish["Branch and PR"]
    Publish --> PRReview["PR review"]
```

#### State machine

```mermaid
stateDiagram-v2
    [*] --> Admission
    Admission --> Skipped: issue excluded
    Admission --> PlanReview: approval missing or revoked
    Admission --> InspectPR: eligible
    InspectPR --> DirectProbe: no open PR
    DirectProbe --> Prepare: no dirty direct writer
    DirectProbe --> DirtyClaim: owned dirty direct writer
    DirtyClaim --> DirtyTurn: exact approved inputs and consumed claim
    DirtyClaim --> Failed: claim unavailable; preserve writer
    DirtyTurn --> DirtyPublish: one turn and tests succeed
    DirtyTurn --> Failed: turn or tests fail; preserve writer
    DirtyPublish --> DirtyPR: signed commit and exact lease push succeed
    DirtyPublish --> Failed: publication fails; preserve writer
    DirtyPR --> ReviewReady: strict create and created head confirmed
    DirtyPR --> Failed: create is uncertain; preserve writer
    InspectPR --> Adopt: open PR exists
    InspectPR --> Complete: already merged
    InspectPR --> Failed: closed without merge
    Adopt --> RecoverDirty: reused workspace is dirty
    RecoverDirty --> Prepare: exact COMMIT or STASH recovery succeeds
    RecoverDirty --> Failed: identity, recovery, or postflight check fails
    Implement --> ReplyInspection: remediation fails after a writer change
    ReplyInspection --> ReplyRecovery: dirty writer
    ReplyInspection --> Failed: clean or invalid writer
    ReplyRecovery --> Implement: one valid exhaustive reply mapping
    ReplyRecovery --> Failed: invalid, incomplete, or exhausted mapping
    Adopt --> Prepare: clean workspace is safe to continue
    Adopt --> Failed: unsafe adoption
    Prepare --> Implement: workspace ready
    Prepare --> Failed: workspace unavailable
    Implement --> Publish: changes complete
    Implement --> Implement: recoverable failure
    Implement --> Failed: retry limit reached
    Publish --> ReviewReady: branch and PR durable
    Publish --> Publish: transient publication failure
    Publish --> Failed: publication failed
    ReviewReady --> [*]
    PlanReview --> [*]
    Complete --> [*]
    Skipped --> [*]
    Failed --> [*]
```

Architectural contract:

- Before it creates a direct reservation, `WORKTREE_WAIT` submits an ownership
  probe. `DIRTY_DIRECT_CLAIM_WAIT` admits only an owned dirty direct writer
  without an open PR. It retains the original branch and reservation base.
  The closed GitHub read supplies complete PR absence and current actor-owned
  plan and review evidence. Skip and blocked labels stop this route.
- The dirty direct route has one nonretryable provider turn. The host binds
  the frozen plan, review, exact allowed paths, and content snapshot to a
  version 2 claim. It consumes the claim under the source lane lock before
  provider entry. Tests can run after that turn, but failure cannot request
  another implementation or test-fix turn.
- A schema-2 receipt whose nested dirty claim fails identity validation is a
  stale claim record (`dirty_claim_stale`). Only the dirty-claim claim path
  translates the failure; the generic receipt readers are unchanged and still
  raise the original error. Under the lane lock, the host archives the exact
  stale bytes to an owner-only durable `<issue>-impl-stale-claim-<uuid>.json`
  sibling and rewrites the receipt as a plain schema-1 receipt with an advanced
  generation and no `dirty-direct-continuation` obligation. The worktree,
  branch, registration, and content are preserved. A fresh claim is rebuilt
  from current evidence with a new nonce and the current head and digests
  before it arms. A valid receipt is unchanged. Malformed, foreign, unsafe, or
  invalid writes stay terminal. The archive records no stale contents, and the
  recovery warning names only the issue, the typed cause, and the archive path.
- Dirty direct publication holds the repository, Git, and source lane locks
  in that order. It checks current plan and PR evidence before staging and
  push. It publishes only an exact scoped signed DCO commit with the original
  remote SHA as its lease. `PR_CREATE` uses strict creation and cannot adopt
  a concurrent PR. Only confirmed creation with created-head readback clears
  preservation. Failures retain the receipt, reservation, and deterministic
  path for terminal reporting. See [ADR-0045](adr/0045-one-use-dirty-direct-writer-continuation.md).
- One issue maps to one active implementation pull request.
- The queue observes but never mutates auto-merge while review is pending.
- Implementation never writes `state:implementation-go`.
- Missing approval returns to plan review; unsafe or exhausted work terminates
  without approval.
- A reused dirty writer carries its registered path, branch, head, status,
  diff, index identity, tracked-content identity, and untracked-content
  identity to `DIRTY_DECISION_WAIT`. The content identities use NUL-delimited
  Git path lists and length-delimited file bytes. Only an exact final nonempty
  `COMMIT` or `STASH` line can request recovery. The host confirms the open
  unarmed writable PR and branch ownership. The Git worker then checks the
  registered identity, local and remote heads, and dirty snapshot before it
  changes the worktree. `COMMIT` creates one
  signed DCO commit with the captured head as its direct parent and publishes
  it with an exact lease. `STASH` includes untracked files and does not change
  either branch head. A clean-tree and head postflight must succeed before the
  implementation source revision is rebound. All failures preserve the writer
  worktree and any commit or stash evidence for diagnosis.
- A failed remediation event is the only trigger for reply inspection. A
  normal restored writer continues to writable remediation. After a failed
  remediation, the implementation stage asks the Git worker to inspect the
  registered repository path, branch, and expected head without a change. The
  worker rejects executable or path-redirection Git configuration before it
  reads the writer. It binds the linked-worktree metadata with no-follow
  directory descriptors when the host supplies them. On another host, it
  rejects each link, junction, and reparse point and compares file identities.
  Fixed byte, file-count, and snapshot limits bound the inspection. Empty path
  sets do not require secure content traversal. Nonempty path inspection
  requires POSIX no-follow directory-descriptor operations; another host fails
  closed instead of following a reparse point. A clean,
  invalid, or oversized inspection finishes with
  `implementation_reply_failed`. After the tests pass, the commit worker
  compares the captured head, content snapshot, candidate tree, bounded diff,
  and diff SHA-256 digest. It prepares one signed, DCO-signed child commit with
  the captured head as its only parent and the candidate tree as its exact tree.
  Preparation does not publish the commit. The stage then permits one
  receipt-only reply-recovery turn. That fresh, one-shot turn has no tools and
  receives only the canonical format-three review input and its digest. It
  cannot read the writer, edit, run Git, publish, call GitHub, or resolve
  threads. Its reply result must echo the input
  digest and contain one valid reply for each thread. Before publication, the
  worker verifies the complete format-three journal encoding. It then publishes
  only the prepared commit with the original remote-head lease. The worker uses
  private Git metadata and host signing
  configuration for this commit. Thus, a late repository configuration change
  cannot run a filter or select a publication URL. It also requires a clean
  worktree after the commit. An ambiguous or false commit result fails and
  preserves the dirty writer. It cannot prepare a reply handoff for the
  unchanged head. The stage retains the complete preparation receipt and reply
  result across a transient publication failure. A retry can publish only that
  child with the original remote-head lease. The stage does not prepare a
  second commit for this retry. It preserves the writer, snapshots, diagnostic,
  and receipt on every recovery failure.
- Before creating a direct-scope writer worktree, the coordinator atomically
  reserves its absent remote branch at the already-resolved base SHA. That
  metadata-only `git push` uses `--no-verify` so ambient pre-push hooks cannot
  turn worker ownership admission into source verification. This push contains
  no implementation changes and retains the empty `--force-with-lease`
  expectation for collision safety. One other narrow exception applies to the
  inspected dirty-writer recovery above. Its exact commit and lease-protected
  push do not run repository hooks because the repository configuration is
  untrusted input at that boundary. The bounded path manifest, content
  snapshot, exact candidate tree, signed DCO child, clean postflight, literal
  GitHub URL, and remote-head lease replace hook authority for that recovery.
  All ordinary implementation, remediation, rebase, release, and developer
  commits and pushes continue to run their configured hooks. Pre-commit hooks
  are unaffected by branch reservation because it creates no commit.
- When parallel file-overlap serialization is enabled, normal-item dependency
  order remains authoritative while repeated overlap deferrals raise priority.
  Cross-repo same-number items are interleaved with normal items by that age
  through one repo-scoped claim selector; this never lets a normal dependent
  overtake its prerequisite. The selected plan-file snapshot is retained for
  full implementation, PR review, and merge-wait lifecycle. The accepted
  `WorkItem` owns one frozen `_implementation_file_claims` reservation. Verified
  `review_changed_paths` extend that reservation. The coordinator derives
  repository-qualified conflicts from accepted nonterminal items. It does not
  keep a second job-handle claim map. Terminal items release the reservation.

### 5.5 PR review

PR review is the sole authority for implementation approval. The selected
review store records reviews and findings so their history survives local
process or agent-session loss. The default store uses GitHub pull-request
review comments. Filesystem and Discussion stores retain the same finding and
resolution state without changing GitHub label, check, or merge authority.
Native unresolved GitHub review threads, including human threads, remain gate
inputs on every backend. The implementation stage owns each PR branch writer,
including rebase and lease-publish. At entry, and before a new review round, PR
review reads the complete open-finding set. In the automatic queue path,
findings without a current-head implementation response go directly to writer
remediation and do not create another review round. When every open finding has
a current-head response, PR review runs a validation panel against the same
fresh thread snapshot; the host applies validated resolutions or leaves
corrective feedback. An explicit operator broad review is the only exception.
It reconciles dependencies, verifies a detached checkout of the source head,
and runs a broad review panel before it routes all inherited and new open
findings through validation, publication, and implementation remediation. A
finding-free entry also creates and verifies one detached checkout, runs one
review panel round, and removes the checkout before handoff.

#### Review panel

The default panel has two independent reviewer slots and one separate
aggregator session derived from the resolved stage selection. A panel has two
to four reviewer slots. The reference composition runs the reviewer slots
sequentially in v1.0.0. Each reviewer slot and the aggregator use a separate
session with a stable session key. The aggregator starts only after every
reviewer slot completes. The aggregator reconciles findings and keeps
substantive dissent; it does not use majority voting, severity voting, or a
count of reviewer verdicts. Only the aggregate becomes the canonical
mono-review. One logical round produces one completed aggregate and one host
publication. A full round costs at least three agent calls: two reviewers and
one aggregator. A failed reviewer slot retries that slot alone within the panel
bound. A failed aggregator retries aggregation without a second reviewer pass.
A failed slot cannot reduce the panel to one reviewer. A round deadline bounds
the complete panel.

Reviewer and aggregator output is untrusted data. The host owns publication,
labels, thread decisions, and merge control. Reviewer and aggregator text
cannot apply a label or resolve a thread. The host publishes one canonical
mono-review for each completed round and applies labels from the fresh GitHub
unresolved-thread snapshot, body-only findings, and content coverage. A later
branch push does not invalidate that posted review; only the final
`state:implementation-go` transition requires the current content to be
covered. A missing, malformed, failed, or incomplete aggregate never approves.

#### Content coverage

Review coverage is private routing and recovery state. It is not an
attestation, a review proof, or a merge proof. The coordinator keeps one
coverage record for each pull request in its private state area. The record
holds the covered content digest, the covered base-interaction digest, the
ordered changed paths, the canonical review identity, and the open finding
identities. It holds no review body, prompt, patch text, or secret.

Before `state:implementation-go`, PR review captures the current base, head,
merge base, head tree, ordered change records, and base-side change set. It
classifies the content against the record as `unchanged`, `delta`,
`base_interaction`, or `full`. Only `unchanged` can approve without a new
review. A `delta` or `base_interaction` result needs a completed review of the
changed content. Any missing, corrupt, or incompatible record, unreadable
canonical review, changed binary or submodule, ambiguous rename, or incomplete
capture selects `full`. Uncertain coverage causes more review, never approval.
A later commit does not merge under an earlier approval: an uncovered content
state returns to review and does not receive GO. There is no exact-head equality
gate for merge.

#### Artifact stores, finding identity, and resolution

The `github-issue-comment` backend preserves native GitHub pull request review
publication. The `filesystem` and `github-discussion` backends store automated
inline and body-only findings in the selected store. They do not also publish
those findings as native GitHub reviews. A composite store reads their open
findings together with all unresolved native GitHub threads, including human
threads
([`artifact_backends.py`](../hephaestus/automation/artifact_backends.py),
[`artifact_store_github.py`](../hephaestus/automation/artifact_store_github.py)).

A finding ID uses only the path and whitespace-normalized redacted body. It
does not use the line, so a line move preserves identity. In alternate stores,
identical path and body values collapse separately within the inline and
body-only buckets. The alternate stores retain the cross-round union of
unresolved findings. The
filesystem store keeps Markdown finding and review-round documents with atomic
replacement. The Discussions store keeps owned finding comments and review
rounds in the owned pull request Discussion. Both store host-owned replies and
resolutions with the finding
([`artifact_store.py`](../hephaestus/automation/artifact_store.py),
[`artifact_store_discussion.py`](../hephaestus/automation/artifact_store_discussion.py)).

An exact whole-body marker closes the finding with that ID. The marker is a
bounded line whose entire body is
`<!-- HomericIntelligence:resolve:<64-lowercase-hex> -->` for the finding's
own ID. Wrong IDs, oversized markers or replies, quoted or fenced markers,
inline markers, and trailing text do not close it. A later review round
publishes a new revision with the same stable identity: markers written for an
older revision do not close the new revision, while markers for the same
revision still do. Markers never reopen a finding.

Native GitHub storage closes a thread only through its native `isResolved`
state. Alternate backends close a finding only through a host-generated exact
whole-body marker bound to the current finding ID and thread reference; a
marker for another finding's ID never closes this one.

The implementation agent returns backend-neutral `review_decisions` after
remediation. It does not call a storage API. The host validates each finding ID,
writes the `[Response]` reply, and applies the resolution through the selected
store. The review gate reads open backend findings and all unresolved native
GitHub threads, including human threads. No open finding or unresolved native
thread can remain when the host applies `state:implementation-go`
([`implementation.py`](../hephaestus/automation/pipeline/stages/implementation/implementation.py),
[`pipeline_github_jobs.py`](../hephaestus/automation/pipeline_github_jobs.py),
[`pr_review_gate.py`](../hephaestus/automation/pipeline/stages/pr_review/pr_review_gate.py)).

The host validates each finding against the complete immutable diff before it
selects a publication surface. It gives each finding a stable SHA-256 ID.
Validation of one finding is informational. A finding with an anchor that the
reviewed diff cannot place is not discarded and does not fail publication. The
host demotes it from the inline surface to the body-only surface. With the
native backend, the visible review body uses a warning marker and states the
location, finding ID, finding text, and a recovery instruction. GitHub renders
that review-level body as an unanchored general comment, so the feedback stays
on the pull request. The host sends all valid blocking native findings in one
GitHub review request. An alternate backend retains the body-only finding in
its selected store instead. The host never asks the reviewer for a second turn.

A malformed finding is also reported, not skipped. The host keeps every other
finding, emits one warning for the malformed item, and carries its content as
bounded text. Every warning carries a stable machine-readable code, a short
message, and a recovery instruction that states the operator action. The host
never infers a verdict from warning text, and a missing or malformed reviewer
verdict still invalidates the whole audit before any label write.

Before a native GitHub review request, the host writes one actor-owned finding
journal for the reviewed head. This first write marks each inline
finding as pending, not published. After GitHub confirms the native review
request, the host writes the published inline outcomes to the journal. The journal also records
demoted and not-publishable outcomes, the original and final anchors, and the
typed failure reason. Restart seeding keeps these bounded records for a new
review. A final public GO audit includes the retained records. Only a confirmed
public-audit readback permits deletion of the finding journal. A demoted or
reported finding prevents a clean sign-off. It routes the item through the
ordinary non-GO review path with a verified `state:implementation-no-go`
transition. It never raises and it never fails open.

For the registered host-verification plan, macOS uses `sandbox-exec` plus
disposable, quota-backed disk images. Linux uses a local Pyxis/Enroot squashfs
image. A separate host-owned authority binds the expected digest, committed
source revision, Containerfile digest, immutable OCI image ID, and local
content-addressed reference. The image path must be visible at the same absolute
path on each Slurm compute node. The worker verifies the authority and puts the
exact image bytes, immutable source, and Git metadata in one private directory
on that shared filesystem before dispatch. Source and Git metadata are
read-only. The host virtual environment is not mounted.

Scratch and Pi logs are on an owner-private shared filesystem with a maximum
1 GiB capacity. Slurm and inherited OS limits bound CPU, memory, process count,
file size, and wall-clock time. The Pyxis boundary is optional for local
lanes. When the pinned image digest, the trust authority, and the writable
quota root are not all configured — the Linux rule `select_quota_backend`
applies — a Linux worker runs the fixed immutable check directly from a
disposable archive of the proven commit, with a scrubbed environment (no
inherited credentials), bounded wall time, and a bounded writable scratch. The direct path does not deny network access or
host file access: candidate code executes with the operator's reach, which
the operator accepts by not configuring a backend. This covers the rebase
lanes and the repository-validation lane on the operator's own source. Two
lanes execute code from arbitrary pull requests and stay fail closed when the
strict sandbox is not configured: the PR-review host-verification lane, which
also requires a configured Pyxis backend for its durable receipt contract, and
the Comet repository-validation local lane, which on Linux has no sandbox
without Pyxis. A configured rear-end fails closed: a missing image,
authority, bounded filesystem, Pyxis allocation, or Enroot runtime produces a
failed receipt. Other platforms remain fail-closed until a separately
reviewed isolation backend exists.

Capability-dependent Hephaestus execution uses the boundary above. Ordinary
source review does not execute these checks or require their image and quota
filesystem. The completed PR #3006 bootstrap is retired. There is no
target-specific grant, comment selector, or skip-to-pass path.

For a repository with an installed validation profile, the coordinator first
binds the detached source workspace.
A closed `prepare_repository_validation` Git job then builds the exact
source-profile plan on a worker. The worker holds the repository locks and
the current review-lane lease. This read operation does not receive writer
authority. The request binds the complete checkout manifest, both base
identities, head, workspace, generation, and nonce. No bootstrap grant is
necessary. The plan
keeps applicable checks separate from the checks eligible for ordinary PR CI
or offline local execution. Unknown or mixed control versions fail admission.

Hephaestus owns this mechanism and ships no profile. An installed distribution
registers one factory per repository in the
`hephaestus.repository_validation_profiles` entry-point group. The registry and
the profile contract are in
[`repository_validation_profiles.py`](../hephaestus/automation/pipeline/repository_validation_profiles.py).
A profile binds its repository identity, control inventory, fixed command
selection, pull-request workflow, and sealed runtime layout. Profile admission
does not prove that a validation command passed.

The submitted GitHub job collects two agreeing CI observations. The retained
PR identity, reviewed head, target base, immutable merge parents, control bytes,
and command steps must agree. `on_job_done()` consumes the result before the
coordinator assigns `REPOSITORY_VALIDATION_CI_WAIT`. That wait handler evaluates
coverage. Complete CI coverage proceeds without a local runtime lookup.

Otherwise, the coordinator reserves one local invocation. A separate
`BuildTestJob` first admits the fixed runtime on a worker. Its preparation
field is mutually exclusive with execution metadata. Admission returns only
bound runtime metadata, not a validation receipt. The coordinator then submits
the existing execution job with that metadata and the same invocation.
Execution retains source inspection, isolation, runtime admission, and the
immediate pre-launch recheck. The wait handler selects the next uncovered
check or proceeds to review.

Both preparation operations have a maximum 120-second budget. Their absolute
deadlines include queue time, lock waits, and nested work. An expired budget
cannot be renewed. The coordinator checks callback ownership and live identity
before acceptance and again before the next job. A failed runtime admission
creates a terminal gap. A foreign callback cannot replace an active request.

The pure contracts are in
[`repository_validation_preparation.py`](../hephaestus/automation/pipeline/repository_validation_preparation.py).
The effectful runtime adapter is outside the pure pipeline, in
[`repository_validation_runtime.py`](../hephaestus/automation/repository_validation_runtime.py).

Local execution uses the existing isolation backend and a separately
admitted sealed runtime at the fixed host capability path. Unlike the host's
working virtual environment, this runtime is explicitly bound and read-only.
The reviewed source precedes installed packages for the main and nested Python
processes. Permitted output uses bounded scratch storage; review does not
install dependencies or use an unsandboxed fallback.

The coordinator stores pending ownership before submission and consumes each
callback before changing state. Invalid or failed evidence remains a gap.
Restart clears the attempt and preparation state. It starts again with source
admission. CI and local receipts can jointly cover the plan,
but source review remains separate. Both reviewer prompts receive a fenced
summary that preserves the evidence kind. Clean evaluation, audit persistence,
and implementation GO each require complete current coverage. Production
operations and repository merge gates retain their separate requirements.

An unavailable capability produces a diagnostic and a recoverable block. It
does not change source verdicts, consume remediation budget, or start a writer.
For an execution result, a runner failure with the same source head and no
source-head mismatch also preserves verdicts and blocks after checkout cleanup.

Other source-validation or execution-evidence failures retain the existing
NO-GO path. The host publishes their diagnostic only after confirmed NO-GO
readback for the source head. A confirmed test or validation failure can return
to implementation.
Invalid execution evidence retains the failure and checkout cleanup path.

The diagnostic comment uses the reviewed head and fixed verification ID, so
an identical retry updates the same comment. It records the command, affected
path, failure classification, and bounded output tails. The comment is
informational and never grants implementation authorization.

#### Boundary diagram

```mermaid
flowchart LR
    PR["PR diff and requirements"] --> ThreadGate{"Open finding state"}
    PR --> Explicit["Explicit operator broad review"] --> Snapshot
    ThreadGate -->|"no finding"| Snapshot["Immutable source checkout"] --> Review
    ThreadGate -->|"unreplied finding"| Address["Implementation fixes and replies"]
    ThreadGate -->|"all findings replied"| Validate["Reviewer validates reply + diff"]
    Review --> Store["Selected review store"]
    Store --> Gate{"New open finding?"}
    Gate -->|"open finding"| Address
    Address --> Validate
    Validate -->|"resolved"| ThreadGate
    Validate -->|"needs work"| Address
    Gate -->|"none and verdict GO"| Approve["state:implementation-go"]
    Approve --> MergeWait
```

#### State machine

Capability and host-execution states apply only to requested execution. They
are not prerequisites for the ordinary source-review checkout path.

```mermaid
stateDiagram-v2
    [*] --> VerifyUnarmed
    VerifyUnarmed --> ThreadGate: open, complete, and unarmed
    VerifyUnarmed --> OperatorOwned: external arm or incomplete state
    ThreadGate --> Implementation: finding lacks current-head response; durable no-go
    ThreadGate --> Checkout: no open findings; broad audit
    ThreadGate --> Checkout: all findings have current-head responses; comment validation
    ThreadGate --> Checkout: explicit operator broad review; preserve inherited findings
    Checkout --> Review: broad audit entry and clean snapshot matches H
    Checkout --> Validate: comment-validation entry and clean snapshot matches H
    Checkout --> SourcePreparation: bound checkout manifest
    SourcePreparation --> RepositoryValidation: worker admits exact source plan
    RepositoryValidation --> RuntimePreparation: uncovered eligible local check
    RuntimePreparation --> RepositoryValidation: worker admits runtime; separate check execution
    SourcePreparation --> Failed: stale ownership or invalid source plan
    RuntimePreparation --> Failed: unavailable runtime or stale callback
    RepositoryValidation --> Review: complete coverage; broad audit
    RepositoryValidation --> Validate: complete coverage; comment validation
    RepositoryValidation --> Failed: invalid evidence or unavailable required capability
    HostCapability --> HostVerification: available capability; current request and receipt
    HostCapability --> Blocked: unavailable capability; diagnostic; unchanged verdicts and budget
    HostVerification --> Review: immutable snapshot verification passed
    HostVerification --> Blocked: runner fault at unchanged head; diagnostic and checkout cleanup
    HostVerification --> Implementation: confirmed test failure, after durable no-go, diagnostic, and checkout cleanup
    HostVerification --> Failed: invalid execution evidence; durable no-go diagnostic and checkout cleanup
    Checkout --> Review: clean source checkout matches snapshot head
    Checkout --> Failed: checkout or head drift; cleanup then a later loop gets a new snapshot
    Review --> Validate: review produced
    Review --> Implementation: invalid output requires fresh implementation context
    Validate --> Journal: valid findings partitioned; demoted and reported findings carried
    Journal --> Post: finding record has exact readback
    Journal --> Failed: finding record is not durable
    Post --> Implementation: any open finding, after durable no-go and checkout cleanup
    Post --> Evaluate: no open finding
    Evaluate --> Implementation: a late open finding, after durable no-go and checkout cleanup
    Evaluate --> Approve: verdict GO and no unresolved or reported findings; cleanup then implementation-go durable
    Approve --> MergeReady
    MergeReady --> [*]
    Implementation --> [*]
    Failed --> [*]
```

Architectural contract:

- With the default backend, every implementation review is posted to the pull
  request. An alternate backend publishes its automated findings to the selected
  review store without a duplicate native automated review.
- The initial review fetches and verifies one detached checkout of `H`, then
  validates all severities before it selects inline or audit publication. The
  native backend submits all valid blocking inline findings in one GitHub review
  request. An alternate backend writes one selected-store review round. The
  review neither rebases nor pushes the PR branch, and its checkout is removed
  before it exits.
- Validation of one finding is informational. The host keeps every usable
  finding. A malformed finding becomes a warning plus bounded reported text. A
  finding the reviewed diff cannot anchor inline becomes a demoted body-only
  finding. The native review body shows it with a warning marker and a recovery
  instruction; an alternate store retains its body-only record. The host starts
  no second reviewer turn for either case. Only `minor` and `nitpick` findings
  use the audit surface.
- The native demoted-findings section and every per-finding field stay bounded.
  If the section cannot hold every demoted finding, the host omits the later
  blocks and states that it omitted them, so no demoted finding disappears
  silently.
- A demoted or reported finding prevents a clean sign-off. The gate never raises
  and never fails open.
- A durable item that still holds the wait state of the removed anchor-repair
  review round reroutes to a fresh review step. The host records a warning and
  does not fail closed on a state it no longer owns.
- The finding journal for the reviewed head is durable before an inline review
  write. Its first state does not claim that an unconfirmed inline finding is
  published.
  A confirmed review write promotes that finding to the published state. The
  journal keeps a bounded set of full records. It compacts the oldest terminal
  records into bounded identities and exact outcome counts when this set is
  full. A compact identity keeps the first source head, outcome, and blocking
  class. A repeated finding keeps this first-source value. A separate optional
  publication head binds a pending write to the head that owns that write.
  Legacy records use the source head for both values. Before a broad review,
  the host reserves 64 identities, 24,000 bytes
  of new record data, and 39,000 characters in public output for that review. It
  includes the compact envelope in this capacity check. Before another broad
  review, the host uses a publication-only operation to reconcile a
  current-head pending record before it routes existing threads. It promotes a
  visible actor-owned thread or retries the saved exact anchor if the thread is
  absent. This operation does not read or change implementation-response
  receipts. Normal response validation resumes after publication recovery. The
  host removes old-head pending records from the effective history.
  Restart recovery and cleanup reject malformed or ambiguous actor-owned
  journals. Terminal aggregates count all retained and compacted outcomes before
  the coordinator removes old item details. The diagnostic JSONL stream records
  anchors for full records. It records the bounded identity fields for compacted
  records. It does not record the finding body or evidence, and it is not
  restart authority.
- Native actionable findings use durable inline threads. Alternate backends use
  durable inline finding records. Severity describes newly posted findings only;
  it never makes an existing unresolved finding advisory.
- Native prior rounds remain visible in the PR timeline. Alternate stores retain
  their prior unresolved findings across rounds.
- Any open backend finding or unresolved native thread, including a human
  thread, without a current-head implementation response produces
  `state:implementation-no-go`
  and is handed to implementation
  before another broad review in the automatic queue path. An explicit operator
  broad review first uses the dependency, reviewed-head checkout, and complete
  finding-read gates. It then preserves all inherited and new open findings for
  the validation, publication, and implementation-remediation lifecycle. A
  fresh broad audit with no open findings, or a fresh comment-validation pass
  that resolves every current finding, may produce
  `state:implementation-go` only when its typed aggregate verdict is `GO`. The
  parser treats a missing, malformed, `NOGO`, or `BLOCKED` verdict as a failed
  closed audit before any label write. The letter grade is audit metadata only.
- The implementation agent returns backend-neutral `review_decisions` for stable
  finding identifiers. It does not call a storage API. The writer host validates
  the decisions and applies `[Response]` replies and requested resolutions
  through the selected store. The reviewer validator decides whether the
  response settles each finding; the host applies that feedback or resolution
  through the same store.
- After successful adopted-PR remediation, a host Git job stores the exact
  dirty candidate before the first test job. The separate version-one
  `pretest-candidate` record binds the source receipt, candidate bytes, complete
  thread snapshot, reply map, and actual successful job result. A fresh worker
  can restore an exact `ready` record and submit tests again. The record does
  not prove that tests passed and does not authorize publication.
  Before a test-fix job, the host changes the exact record to `invalidated`.
  Only a new successful job in the same process can replace that predecessor
  with the next `ready` sequence. A test-fix job retains the predecessor's
  validated replies; it does not need a new reply format. After a controlled
  signed commit, the host advances the source receipt and changes the record
  to `consumed` before publication. An incomplete transition or failed push
  preserves the local evidence. It does not start a new publication retry.
  Record updates acquire the source lane lock before the record lock. They
  compare the prior digest, archive prior bytes, and use an atomic replacement.
  Old preparation records keep their format and route. Conflicting recovery
  records stop recovery.
  An initial successful reply-only job can continue without a record when
  the same host checks prove the writer is clean and no prior record exists.
  Its process-local clean marker permits normal tests and the existing
  no-change reply path. It cannot restore dirty work or authorize publication.
  The stage clears that marker before a new mutation. A later test-fix job
  needs its own validated source and predecessor record.
- A remediation provider failure stores only a redacted diagnostic of at most
  500 characters. The recovery prompt fences the retained thread snapshots,
  inspection status, diff, and diagnostic. The recovery agent uses a fresh
  one-shot session in an empty host directory. It has no tools and cannot use
  the writer transcript. A missing, invalid, partial, or exhausted mapping
  fails before publication; a pushed branch cannot return to review without
  the valid mapping.
- The automation loop rebases a writer only before the first implementation,
  for a GO PR with a merge conflict, or after an explicit `--rebase`
  request. It always fetches `origin/main` and uses the captured commit. A
  durable host record prevents another initial rebase after a restart. A new
  branch with no commits can need no replay. A dirty initial source waits until
  its worktree is clean. An old writer without valid first-start evidence needs
  an explicit `--rebase` request. A restart can resume a dirty writer when the
  host confirms that its first start is complete. For a new direct issue, the
  host also advances its empty remote reservation to the prepared base with
  an expected-head lease before the implementation agent starts.
- A GO conflict starts a rebase agent. The host checks the current head, GO,
  and conflict state before replay. An agent can edit only the conflict paths;
  the host owns Git, signing, and publication. The host creates a versioned
  conflict-context receipt before it starts the agent. This receipt contains
  complete marker blocks. For a marker-free conflict, it contains the available
  base, ours, and theirs index stages. The host rejects malformed text, binary
  text, text that requires redaction, a block that is too large, or total context
  that is too large. It also rejects an incomplete or old receipt. A bounded
  conflict prompt gives the agent the allowed paths, validated current context,
  and last host diagnosis. A missing receipt starts one read-only host refresh.
  If that refresh cannot create safe context, the stage stops before it starts
  the agent.
  After each agent turn, the host classifies the result as no edit, residual
  markers, an out-of-scope edit, or resolved content. A retryable result resumes
  the same session. The host rejects index changes, remote-head drift, missing
  base ancestry, and invalid replayed commits. The event log keeps only a
  bounded redacted summary. A manual rebase first tries a mechanical replay. On
  a conflict, it aborts, starts the agent, and retries against the same captured
  base. A changed base stops that retry.
- `--rebase` requires explicit `--issues` or `--prs` and the `implementation` stage.
  It applies once to each selected item in one invocation, then normal work
  continues. A linked issue
  and PR share one request. A published head requires a new review unless
  the host proves the same change under ADR-0038. The option does not bypass
  closed-PR, external auto-merge, or writer-ownership checks.
  Selected PRs require a linked issue for implementation-writer ownership.
- A branch that is only behind main waits. Normal PR adoption and review
  corrections do not rebase. Fleet-sync and tidy keep their separate policies.
  See [ADR-0048](adr/0048-automation-rebase-triggers.md).
- A post-push implementation-reply handoff is an exact, bounded host-only
  retry of one immutable response batch. A failed or partial PR-state read,
  including a per-thread read that temporarily lags the just-pushed head,
  preserves that batch for retry; a complete host read is required before it
  can instead prove the batch stale. The scratchpad copy is intentionally not
  a restart journal: before the first replay, the implementation stage writes
  the exact response map, source-snapshot fingerprint, head, and batch nonce
  to an immutable actor-owned GitHub journal record, retrying only that append
  on a transient host failure. A pushed remediation uses the remediation-only
  format-three record. This record contains the compressed canonical 16-field
  review input, its digest, the exhaustive reply result and digest, and reply
  progress. Normal handoffs use armed format 2. Format 1 is retired.
  Remediation recovery accepts only complete format 3 records. A restarted loop can recover only the exact record for
  the current repository, issue, PR, branch, head, and thread snapshot. An old
  record for another head is not a recovery candidate. The journal is a machine
  recovery artifact, not an implementation response. The only human-facing
  `[Response]` remains anchored to the native source review thread or its
  selected-backend finding.
- Before its first push, the Git worker stores the exact prepared commit receipt
  and batch identity in a bounded no-follow host record. A restarted coordinator
  can use this record only if the repository, writer, branch, remote parent,
  complete thread snapshot, signed commit, tree, paths, and diff remain exact.
  Publication then uses the same prepared commit SHA.
- A pushed remediation records its exact commit as a one-use expected review
  head. The next review entry clears prior round and dependency receipts, then
  waits on the timer until GitHub reports that exact open, unarmed PR head.
  It does not create a dependency request for an older or unrelated head. If
  the expected head does not become visible within the bounded wait, the
  stage fails closed.
- The validation panel evaluates each implementation reply against the current
  diff. The host applies validated thread decisions or posts corrective
  feedback and leaves them open through the selected review store.
- Validation stores an immutable fingerprint of every implementation reply
  receipt. If the current receipts differ at validation time, the stage returns
  to validation without reconciling; it never resolves based on a stale
  receipt. An unproven resolution similarly returns through fresh review and
  never attempts an unsafe compensating unresolve mutation.
- Native review-thread pagination and multi-page conversation reads are
  stabilized by two matching complete rereads before they become remediation or
  mutation facts. Each reread binds the exact open PR identity before and after it,
  repeats the full pagination for all resolved and unresolved threads, and
  reads the complete comment history for every open thread. A resolved thread
  keeps a minimal `{id, isResolved}` entry and is not hydrated. A final PR
  identity read must also match. Only then does the host derive the unresolved
  set. A thread state change, an open-thread comment change, or a PR-head change
  makes the read fail closed. A stale list that shows an open thread as resolved
  in both rereads is the accepted exception (see "Resolved-thread state reads").
- Standalone PR review-thread connections follow every `hasNextPage` cursor.
  Full per-thread comment histories are limited to 2,000 comments; exceeding
  that ceiling, malformed pagination, or a cursor cycle fails the read without
  exposing partial review facts. Root-comment-only ownership and dedupe queries
  use `comments(first:1)` because later comments are outside those contracts.
- Transient implementation-reply recovery records use the PR's issue-comment
  channel, never the linked issue. Human-facing implementation responses remain
  attached to their native PR review threads or alternate finding records.
- A review round captures one source snapshot and verifies one clean checkout.
  The host binds the round to that snapshot digest. A GitHub marker can recover
  only a candidate reply after restart; it never substitutes for a fresh review
  round.
- Review agents stay read-only. Panel participants and the aggregator use
  `Read,Glob,Grep`. For an applicable Python change, the review receives the
  host's fixed, repository-owned `uv` validation receipts from the
  checkout-proven head. Comment validation instead evaluates the complete
  current-head implementation-response receipts, thread history, and
  checkout-bound diff; it does not create a second broad audit or demand an
  independent rerun of an implementation claim. Tool/dependency
  configuration changes also select the host validation plan. If the running
  `uv` environment is inside the review checkout, the host first seals a
  verifier-owned copy outside every worktree; the untracked local environment
  is never accepted as evidence. The receipts are evidence only: they are
  cleared on a new head and cannot grant `state:implementation-go` without the
  relevant fresh review and GitHub checks.
- The review-panel journal stores controller state and a pending publication
  below `<repo_state_root>/review-panels/`. A restart restores compatible
  completed slots and reuses a saved publication request without rerunning the
  reviewers. A changed source, changed policy, expired deadline, or missing or
  malformed record starts a fresh panel. One logical round has one completed
  aggregate and one host publication. A recovery never infers approval.
- A finding journal preserves review outcomes as audit history. It does not
  restore review authority. Content coverage decides whether current content
  is `unchanged`, `delta`, `base_interaction`, or `full`.
- PR review owns reviewer compaction only. Implementation owns writer
  compaction, commit, push, and reply delivery. The removed writer wait states
  have no dispatch path in PR review.
- Implementation must settle or classify each actionable reply handoff before
  review. Completed, stale, and blocked settlements clear actionable retry
  state. Exhausted visibility retries retain the durable journal and stop the
  handoff; they do not reset the retry counter indefinitely.
- No queue stage adopts an auto-merge request that it did not arm.
  `merge_wait` arms native auto-merge once after the GO label and coverage
  admission. It disarms a host-armed request when content is uncovered or
  approval is lost, and otherwise observes the pull request.

### 5.6 Merge wait

Merge wait requires the exclusive `state:implementation-go` label and coverage
of the current pull-request content on an open pull request, then enables
GitHub native auto-merge once. Before it enables or observes auto-merge, the
closed GitHub worker captures the current content and checks the private
coverage record again. Uncovered content makes zero enablement calls, disarms a
host-armed request when the host can still do so, and returns to review. A
failed disarm stays retryable and fail-closed. GitHub owns the merge from
there: branch protection, the required CI/CD checks, any merge queue, and a
rebase when the merge reports a real conflict. Merge wait does not compare a
reviewed head with the current head. No exact-head merge gate exists.

A residual auto-merge race remains after the host coverage check. A commit
that arrives after that check is subject to GitHub checks and branch
protection. Coverage is private routing and recovery state; it is not an
attestation, a review proof, or a merge proof. A readiness wait may park for
the `--poll-max-wait` period and observe the pull request without enabling
auto-merge again; the default is 1,200 seconds (20 minutes). The merge budget
(default: five) bounds actual requests and safe pre-dispatch retries, not
readiness polling. The merge mutation uses `gh pr merge --squash --auto` only
to arm native auto-merge. No queue stage uses an administrator bypass.

#### Boundary diagram

```mermaid
flowchart LR
    Approved["Exclusive GO label + covered current content"] --> Verify
    Verify --> Merge["Enable native auto-merge once"]
    Verify --> Review["Uncovered content or lost GO"]
    Merge --> Server["GitHub applies protection, checks, and merge queue"]
    Server --> Merged --> Learn["Optional learning"] --> Finished
```

#### State machine

```mermaid
stateDiagram-v2
    [*] --> Inspect
    Inspect --> Complete: already merged
    Inspect --> Failed: closed or unavailable
    Inspect --> PRReview: exclusive GO missing or link conflict
    Inspect --> Verify: open pull request with exclusive GO label
    Verify --> Merge: current content covered
    Verify --> PRReview: uncovered content
    Verify --> Failed: incomplete or unavailable state
    Verify --> Retry: safe transport retry
    Merge --> Complete: merged lifecycle confirms
    Merge --> PRReview: unresolved review threads block merge
    Merge --> Implementation: failing required checks block merge
    Merge --> Implementation: merge conflict or base behind
    Merge --> Poll: native auto-merge armed
    Poll --> Complete: GitHub reports merged
    Poll --> PRReview: unresolved review threads block merge
    Poll --> Implementation: failing required checks block merge
    Poll --> Implementation: merge conflict or base behind
    Poll --> Retry: timer wait or transport retry
    Retry --> Verify: timer or next cycle
    Learn --> Complete: disabled or recorded
    Learn --> Failed: durable outcome ambiguous
    Complete --> [*]
    PRReview --> [*]
    Implementation --> [*]
    Failed --> [*]
```

Architectural contract:

- The exclusive `state:implementation-go` label and the private coverage record
  are the merge admission inputs. No reviewed-head equality check exists.
- An uncovered content state returns to review with zero auto-merge enablement
  calls. A failed disarm stays retryable and fail-closed.
- A matching eligibility label and covered content arm native auto-merge once.
  GitHub owns the required checks, the merge queue, and conflicts.
- A residual auto-merge race remains after the host coverage check. GitHub
  branch protection and required checks apply to any later commit.
- Read-only readiness polling may wait for the `--poll-max-wait` period. Its
  default is 1,200 seconds (20 minutes). The wait does not authorize a merge.

### 5.7 `learning`

Learning is an implicit auxiliary stage for every main-stage scope. Merge
wait emits an intent only after merge confirmation. Plan approval does not
create an intent. The stage records current intent before dispatch, claims
one deterministic key, and submits a host-owned `AthenaSkillJob`.

The host requires verified implementation evidence and a reviewed candidate.
It validates the merged closing PR and matching corpus evidence, prepares one
bounded skill change in an isolated Mnemosyne worktree, and runs the fixed
offline validator. It then sends the closed `LearnDeliveryRequest` to the
signed PR-delivery service. Missing evidence or a required candidate produces
a durable deferred record. A deferred record requires new evidence before
another attempt. See [learning evidence](learning-evidence.md).

Known execution failures retry within the `learn` budget. An inactive claim
with an unknown outcome becomes terminal `failed`; it is not submitted twice.
Learning failure cannot change a confirmed main result. Restart restores only
incomplete current `LearningJournalStore` records. Historical merges and
retired arming records cannot create missing learning intents.

Dependency preparation runs frozen synchronization and package checks in a
private source export. The final sandbox command runs the prepared
environment's absolute Python interpreter with `scripts/validate_plugins.py`
from the candidate directory. It does not run `uv` or discover parent projects.
Input, artifact, and runtime checks remain mandatory before and after
validation. The sandbox denies network access to the validator and its
children and permits writes only in scratch space.

Learning fetch, publication probes, and pushes use host-owned command-scoped
Git authentication. The host resolves the trusted GitHub executable and checks
login for each remote operation. Only remote Git receives the approved GitHub
token bridges. Local Git and validators retain their existing environments.
Repository credential helpers remain prohibited; global configuration remains
disabled. Authentication and transport failures retain safe error messages.

A live claim held by another process ejects the duplicate item. The owner keeps
the claim, the main result, and the cleanup obligation. A terminal learning
record stays recoverable until `finished` records a bounded cleanup result.

Main and learning permits are separate. Handoffs reserve the bounded
destination before they release the source. Post-merge work continues to
`finished` after all intents have a success, failure, or deferred result.

### 5.8 `finished`

Finished records the final outcome exactly once and applies workspace retention
policy. A post-merge writer worktree remains available while learning runs.
Finished removes it only after all durable learning intents are terminal. The
cleanup job verifies the registered branch or detached head and refuses a
dirty checkout. It never forces removal. Finished does not change issue,
review, or merge verdicts.

States: `ENTER → RECORD → CLEANUP → DONE`.

#### Boundary diagram

```mermaid
flowchart LR
    Outcome --> Record --> Decision{"Passed?"}
    Decision -->|"yes"| Cleanup
    Decision -->|"no"| Preserve
    Cleanup --> Done
    Preserve --> Done
```

#### State machine

```mermaid
stateDiagram-v2
    [*] --> ENTER
    ENTER --> RECORD
    RECORD --> CLEANUP: result recorded
    CLEANUP --> DONE: remove passed workspace
    CLEANUP --> DONE: preserve failed workspace
    CLEANUP --> DONE: non-forced direct no-op cleanup
    CLEANUP --> DONE: no workspace
    DONE --> [*]
```

Architectural contract:

- A terminal result is recorded once.
- Failed workspaces are preserved for diagnosis, except a direct-scope no-op
  whose remote reservation was released: its known-clean worktree and local
  branch receive a non-forced cleanup so a later direct run is not blocked by
  stale deterministic state. A late dirty edit makes that cleanup fail and
  preserves the worktree instead.
- A dirty-recovery failure always preserves its writer worktree. This includes
  a failure after a commit or stash was created, so the immutable recovery
  evidence remains available.
- Successful temporary workspaces are removed when safe.
- Cleanup failure never rewrites the underlying result.

---

## 6. The ROUTES table — single source of truth

[`ROUTES`](../hephaestus/automation/pipeline/routing.py) is the sole executable
authority for pipeline order, success targets, failure targets, and per-item
budgets. Each `StageName` has one `Route`; table insertion order becomes
`PIPELINE_ORDER`, and downstream-first draining reverses that derived order.

Routing tests parameterize structural checks directly from `ROUTES` and
generate every contiguous `PipelineScope` from the derived order. They require
complete `StageName` coverage, closed success/failure targets, terminal
`FINISHED` placement and behavior, preserved main/auxiliary lane partitioning,
and positive budgets. Adding or reordering a route therefore enters validation,
scope handling, queue initialization, and drain ordering without updating
another route list.

`budget_keys()` derives the counter vocabulary from `ROUTES`, and new
`WorkItem` instances initialize those counters through `_default_attempts()`.
The `merge` default is five; `--merge-attempts` sets this budget. Programmatic
callers may override declared budgets through `PipelineConfig.budget_overrides`. Counters remain
per-item-lifetime and are never reset when an item re-enters a stage, so
cross-stage regression cycles (e.g. pr_review → implementation) remain
globally bounded. All counters live in
[`WorkItem.attempts`](../hephaestus/automation/pipeline/work_item.py).
Operational readiness waits use a separate monotonic deadline for the
merge-wait poll window. The `--poll-max-wait` option controls the deadline,
and its default is 1,200 seconds (20 minutes).

---

## 7. Seeding and restart reconstruction

[`seeding.py`](../hephaestus/automation/pipeline/seeding.py) is the pure
classifier the coordinator consults on every restart. It maps
`(issue state, labels, PR existence/state)` to a single entry stage using **ordered
label rank**:

```
needs-plan (0) < plan-no-go (1) < plan-go (2) <
 implementation-no-go (3) < implementation-go (4)
```

The at-or-past comparison is the only read the gates trust; equality
strands issues already past target.

### Tri-state PR fetch

[`seed_issue_from_github`](../hephaestus/automation/pipeline/seeding.py)
(or its CLI counterpart
[`seed_issue`](../hephaestus/automation/pipeline/seeding.py)) runs the
two-lookup PR fetch in a strict order: open first
([`find_pr_for_issue`](../hephaestus/automation/pipeline/seeding.py)),
then merged ([`find_merged_pr_for_issue`](../hephaestus/automation/pipeline/seeding.py)).
A closed PR is invisible to both lookups and is normalized to
`pr_number = None` — the classifier then ONLY ever sees a clean
`{no live PR | open PR | merged PR}` tri-state. Fail-closed: any GitHub
error from the issue fetch OR either PR lookup propagates (so a transient
PR-probe failure cannot misclassify toward IMPLEMENTATION).

### Classification table

| GitHub state | Entry stage |
|-------------------------------------------------------|----------------------------------|
| `state:skip` | excluded (`stage = None`) |
| Closed issue with a merged PR carrying exact `Closes #N` | `FINISHED` (pass, idempotent) |
| Open/reopened issue with a historic merged PR | Treat as no open PR; route by current state label |
| Direct PR already closed | excluded |
| Valid Athena-finalized issue body | `PLANNING` no-model editor authentication, then normal downstream routing without replanning |
| Exact derived marker, explicit tracker label, title-inferred tracker, or narrow obsolete candidate | `PLANNING` independent recovery/semantic review |
| Open PR without exclusive issue-level `state:plan-go` | `PLANNING` |
| Open PR with plan-GO and PR-level `state:implementation-go` | `MERGE_WAIT` |
| Any other open PR with plan-GO | `PR_REVIEW` |
| No PR, at-or-past `state:plan-go` | `IMPLEMENTATION` |
| No PR, `state:plan-no-go` | `PLANNING` (amend path) |
| `state:blocked` | excluded until an external dependency or operator hold is resolved |
| No state label / `state:needs-plan` | `PLANNING` |

Seeding is read-only. Explicit tracker labels are semantic candidates rather
than exclusion authority; only the independently reviewed planning disposition
may add `state:skip`.

### Seeding and re-seed scope

- `--repos` is consumed by a FIFO repository cursor; it creates repo work only
 when both the REPO queue and the global live-work window have capacity.
- `--issues` and `--prs` are direct bounded cursors. Each value is classified
 only when its eventual entry queue is guaranteed to accept it, so a large
 CLI scope is not converted into an eager seed list. `--prs` is the explicit
 route for a PR that is not reached from linked-issue discovery.
- `--org` is a resettable, paged GitHub REST repository source. It filters the
 `archived` and `fork` response fields before each name enters the FIFO source;
 repository names are not materialized up front. Linked-issue discovery uses
 100-row REST pages rather than a 500-item
 CLI limit; it does not bulk-scan every open PR
 ([`loop_repo_manager.py`](../hephaestus/automation/loop_repo_manager.py)).
When `--issues` or `--prs` is set, the resolved `--repos` list is used
ONLY for context — repo discovery is NOT enqueued, so a scoped run
cannot reconstruct every open issue in the repo (deliberate scope
isolation).
Without `--watch-issues`, this explicit scope is finite. The direct issue
cursor drains once, and the run exits after all stage queues, timers, and
in-flight jobs drain.
`--watch-issues [SECONDS]` is one bounded idle-window mode for an explicit
`--issues` scope. It requires `--issues`, rejects `--prs`, defaults to 300
seconds, and accepts at least 1 second. The `--loops` budget keeps its
repository-discovery meaning and does not bound the watch. A checkpointed
issue wave takes precedence: when `_wave_mode_active` is set, the watched
branch does not run and the drain exits.
While the run is idle and the idle window is open, the coordinator re-enumerates
open issues for the scoped repository through
[`_iter_open_issue_meta`](../hephaestus/automation/loop_repo_manager.py). It
applies the same open-issue filter, removes issues that are in the original
`--issues` list, are live, or already reached a terminal result, and rebuilds
the direct issue source when new eligible issues remain. A rebuild does not
call `_seed_pass`, reset terminal totals, or consume a loop pass. Each idle
poll uses the normal idle poll interval (about 1 second) and runs one full
open-issue sweep plus one issue-state read for each candidate. Each sweep page
is bounded by `network_timeout`. The shared page loop has no total page cap,
and expiry is checked only at sweep start, so one sweep can read every
open-issue page and complete after the configured window elapses. The candidate
issue-state reads share one absolute `gh_timeout` deadline for the whole sweep;
candidates checked after that deadline expires are kept without a state read.
A long watch window can therefore run many sweeps. Long windows on busy
repositories increase GitHub API load. All four commands expose
`--watch-issues`, and each run admits new issues only into its configured
stages.
When no new issue exists, the coordinator waits one idle poll before the next
check. If the GitHub context, the open-issue sweep, or the filter raises an
error, the coordinator logs a warning once per failure streak that names the
recovery step, waits one idle poll, and tries again inside the window. The idle window starts at the first idle tick and
resets only after new work makes the run active again. Shutdown and grace
expiry still stop the run before the watched branch.
A newly admitted issue is pinned to the base SHA captured by the direct-scope
bootstrap; the watch does not derive a new base SHA for each sweep. The watch
does not select newly admitted issues for `--update-plan` updates, because
that selection uses the original `--issues` list.
`_terminal_issue_keys` is run-wide and is not reset by `_seed_pass`. A newly
admitted issue that fails early classification reaches
`_record_terminal_result` and enters `_terminal_issue_keys`; interrupted work
parked as resumable enters the same set. The watch treats that mid-window
classification failure as a hard exclusion for the rest of the run, even when
the failure was transient. An issue that classification excludes (for example
`state:skip`, `state:blocked`, or contradictory state labels) enters
`_excluded_issue_keys`, and the watch does not admit it again during the run.
Each idle poll waits one poll interval, including a poll that rebuilt the
direct issue source. If the direct-scope bootstrap
did not complete, the stored repo or base SHA stays `None`, and the watch
fails closed and lets the run exit. In dry-run mode the stored base SHA is an empty
string and the watch remains available for preview. Preview mode still
performs the watch GitHub reads; it suppresses mutations only.
After `coordinator._seed_pass`, if all queues, active leases, source cursors,
timers, and in-flight jobs are empty,
[`_reseed_if_converged`](../hephaestus/automation/pipeline/coordinator.py)
re-seeds up to `--loops` and either exits on a zero-work pass or
continues.

### Merge-wait restart semantics

The queue is in-memory. A restart re-seeds through the ordinary
[`classifier`](../hephaestus/automation/pipeline/seeding.py). The queue reads
the live GitHub labels and review threads. Each merge cycle then rechecks the
open pull request, the exclusive `state:implementation-go` label, and current
content coverage against the private coverage record. An uncovered content
state returns the item to PR review with zero auto-merge enablement calls. A
failed disarm stays retryable and fail-closed.

The implementation-GO label alone does not grant merge authority. A restart
never infers approval. A missing or incompatible coverage record produces the
full-review fallback and returns the item to review. A retained rebase record
is implementation recovery input; it is not a review proof. Every merge cycle
still checks the current content, label, and coverage state. A residual
auto-merge race remains after the host coverage check: a later commit is
subject to GitHub checks and branch protection.

---

## 8. The worker pool and job contract

`WorkerPool` is the main executor. `AuxiliaryWorkerPool` is the closed
host-learning and cleanup executor. Both receive frozen specs and return bounded
[`JobResult`](../hephaestus/automation/pipeline/jobs.py) tuples. Workers never
touch `WorkItem`s or stage queues. GitHub I/O is allowed only through the
closed typed runner; generic worker code does not import the GitHub
implementation.

The neutral `hephaestus/git/commit_runtime.py` module owns commit staging, message validation,
signing, and commit creation. The shared `hephaestus/git/git_utils.py` helpers carry bounded
Git subprocess execution for both library and product callers. `hephaestus/git/repo_intake.py` owns
repository intake and immutable checkout discovery. Pipeline stages put immutable issue title and
body values in each job. The Git worker calls this neutral commit interface;
it does not fetch issue data through an old commit adapter.

### Host capability ownership

[ADR-0056](adr/0056-explicit-host-capabilities-and-operation-recovery.md)
records the capability and operation recovery contracts.

The coordinator supplies quota and signing providers through
`WorkerCapabilities`. The pure contracts in `pipeline/host_capabilities.py`
define requests, receipts, and provider interfaces. Host operations in
`automation/host_capabilities.py` own platform selection, filesystem access,
commands, receipt storage, and the quota cache.

A request binds the repository, issue, optional PR, source workspace, head,
attempt generation, purpose, and request ID. The worker adds the canonical
root, device, backend, execution boundary, and observed source head to the
receipt target. The signing provider calls the existing controlled signing
validator and preserves its failure cause.

Quota receipts are stored under
`build/.issue_implementer/host-capability-receipts/`. Storage uses a private
lock, atomic replacement, and exact readback. The cache key includes the
canonical root, device, capability, backend, execution boundary, and process
ID. A cache hit creates a new receipt for the current request. Stored
receipts do not supply cache authority to a new process.

### Pending rebase records

The host-side `PendingRebaseStore` owns durable recovery records. It stores
them in `hephaestus-source-workspaces/pending-rebases` under the canonical
Git common directory. The store rejects unsafe ownership, permissions,
symlinks, and namespace replacement. Existing protected parent directories
do not need private permissions. The recovery directory must have mode
`0700`; its record lock must have mode `0600`.

Each write compares the complete prior record before it replaces that
record. Creation also checks for another active record for the same issue.
A short file lock protects these checks, the durable write, and its exact
readback. Lock waits use the caller's absolute deadline. The store does not
run Git commands or make network requests while it holds this lock.

Discovery returns recovery data, not execution permission. An unresolved
`intent` or multiple active records require operator recovery. Completed
and aborted records remain stored but do not select active recovery work.
The worker must validate source ownership and the current repository state
before it can use a recovery record to continue an operation.

### First-publication recovery

The existing `commit_push` worker owns first publication. A local no-PR rebase
does not publish a branch. Before an absent-only push, the worker stores and
reads back the intended commit, tree, source ownership, destination, branch,
scope, and operation identity. The
[`FirstPublicationStore`](../hephaestus/automation/first_publication_recovery.py)
uses a separate `first-publications` namespace under the source manager's
protected Git-common state directory. It does not use a rebase record as
publication permission.

Discovery supplies an untrusted candidate. The
[`worker`](../hephaestus/automation/pipeline/worker_pool.py) checks current
source ownership, clean head and tree, signing metadata, approved paths, and
authenticated remote state before recovery. It checks both the current
merge-base diff and the retained-start diff against current approved paths.
It repeats publication validation without another writer, commit, or rebase.

Confirmed remote absence permits a conditional push with normal hooks. The
exact intended remote head permits completion after durable intent is checked.
A competing head or failed observation blocks. Completed records remain
available for a fresh request-bound callback; they do not permit another push.
The existing
[`implementation stage`](../hephaestus/automation/pipeline/stages/implementation/implementation.py)
accepts that callback before it advances to PR creation. An ambiguous crash
before valid intent requires operator recovery. No recovery record grants
source-review approval or merge authority.

### Job kinds

Every job that can read repository source carries a provider-neutral
`WorkspaceBinding`. The binding distinguishes `source`, `session-only`, and
`external` directories. A source binding records repository-qualified
ownership, item number, lane, exact revision, generation, canonical path, and
detached state. The worker validates the frozen request first. It then checks
live ownership, head, branch, and any pretest reservation under one source
lease. That lease remains held through execution. One deadline covers lock
waits, Git inspection, hashing, and provider execution. A raw `cwd` cannot
replace the required source or session-only binding. Dirty inspect, rebase,
and test-fix operations require closed source-operation pins tied to the
existing receipt.

The reusable default-branch checkout is only the Git synchronization and
worktree-management control plane. For each issue or linked PR, planning and
reviewer source reads reuse the detached
`build/.worktrees/auto-<#>-review` source at the captured default-branch
revision. Implementation, remediation, and writer recovery source reads reuse
`build/.worktrees/auto-<#>-impl`. For a verified launch intake checkout, these
paths start at the durable intake state root. An ordinary checkout keeps its
existing local path convention. A missing or invalid intake receipt cannot
select the ordinary path convention. Changed revisions rebind the same path and
increment its receipt generation. Review never creates a review branch. The
stable `auto-<#>-guard` ref is a CAS-protected ownership record only and never
owns a third worktree. Dirty lanes and lanes with durable learning or cleanup
obligations are preserved.
Before a direct implementation request reuses `auto-<#>-impl`, the worker
checks the receipt while it holds the implementation-lane lock. A clean
receipt for the same repository, item, path, revision, and attached branch can
be replaced only when its branch differs from the requested branch and the
worker proves the physical checkout again under the Git metadata lock. The
replacement keeps the old local branch reference. A dirty, drifted, foreign,
missing, or unproven predecessor remains unchanged and returns a typed
recovery record with the exact manual action.
The version 2 dirty direct claim is the narrow exception to dirty-lane
rejection. The host independently validates frozen `AgentJob` plan and review
inputs, issue, and repository before it consumes the exact armed receipt.
`SourceWorkspaceManager.acquire` then checks generation, physical identity,
and the shared bounded content snapshot under the lane lock. It writes and
reads back the consumed receipt before it issues an active process-local
permit. The lease covers provider execution and adapter cleanup. Serialized
claims, changed inputs, expired permits, and replay cannot authorize a turn.
Version 1 jobs keep their existing validation contract. The source manager
has no GitHub dependency. Native Codex retains workspace and approved-plan
scope checks. An explicitly selected adapter must satisfy its admission
contract and cannot fall back to native execution.
See [ADR-0045](adr/0045-one-use-dirty-direct-writer-continuation.md).

The exhaustive classification is maintained in the
[source-agent workspace inventory](source-agent-workspace-inventory.md).

- [`AgentJob`](../hephaestus/automation/pipeline/jobs.py) — Claude, Codex,
 admission-gated Pi, or OpenCode (`agent = resolve_agent(job.agent)`) with
 `prompt_builder(**prompt_kwargs)` composed in-worker.
 `resume_session_id`, when set for a direct runner, selects its persisted
 session instead of creating a fresh one; its returned id is carried in the
 `JobResult` and persisted by the coordinator under the job's logical role.
 `sandbox = "workspace-write"` (default) or `"read-only"` (including PR
 review). Its workspace binding carries source identity. The checkout barrier
 runs first as a `verify_pr_review_checkout` Git job, and the worker rechecks
 the bound source under its lease before agent execution.
 `sandbox = "read-only"` activates `allowed_tools = "Read,Glob,Grep"`
 and `permission_mode = "dontAsk"` on the Claude call site.
- [`BuildTestJob`](../hephaestus/automation/pipeline/jobs.py) — subprocess
 argv. Security: argv MUST NOT carry untrusted strings; only the
 coordinator constructs them from vetted templates
 (`HEPHAESTUS_REQUIRED_CHECK_ARGV` for Hephaestus's automatic required-check
 gate, `PRE_PR_TEST_ARGV` for other repositories' opt-in fallback, and the
 fixed host-review verification registry). A non-null
 `verified_runner_source_revision` keeps launcher construction in the closed
 worker boundary.
- [`GitJob`](../hephaestus/automation/pipeline/jobs.py) — `op` is one operation
 in the canonical [`GIT_OPS`](../hephaestus/automation/pipeline/git_jobs.py)
 inventory. `__post_init__` validates the operation. `prepare_intake` creates
 the detached per-launch intake worktree once per launch and returns its
 typed exact-SHA launch receipt. A repeated request in the same launch
 returns the identical retained receipt. Before a PR-review
 agent job, `verify_pr_review_checkout` receives the worktree path, branch,
 expected snapshot SHA, and PR number. The worker rejects a dirty checkout,
 synchronizes the branch, requires `git rev-parse HEAD` to equal that SHA, and
 checks cleanliness again ([`_git_verify_pr_review_checkout`](../hephaestus/automation/pipeline/worker_pool.py)).
 The pretest persistence job also requires a successful completion retained by
 the same worker pool. A frozen `RemediationPretestInput` supplies source,
 thread, scope, and batch pins before provider execution. Mutable prompt data
 cannot supply those pins. The pool bounds retained completions by its capacity
 and removes them on exact owner-permit release or shutdown. Fresh PR reads use
 a closed host request while the source lane lock is held; the worker rechecks
 local bytes after the read. A recovered ready sequence does not invent its
 historical predecessor digest. Live test-fix jobs must provide the exact
 invalidated predecessor before the provider can run.
 For `create_worktree`, Git admission replaces `repo_root` with its selected
 checkout only when the job has no source binding. A source-bound job keeps
 its validated reusable repository root.
- [`GitHubJob`](../hephaestus/automation/pipeline/github_jobs.py) — one frozen
 typed request. The request can recover a normal reply journal, recover a
 remediation-only format-three journal, append a prepared journal, deliver an
 exact reply handoff, reconcile one PR review, run one complete
 merge-wait cycle, create scope-expansion children, or reconcile their
 dependencies. Nested service data uses canonical JSON snapshots;
 each receipt contains its request and fresh decodes, so stage and worker never
 share mutable GitHub responses. These jobs and their wait-state names are
 process-local. Normal reply records use armed format 2. Remediation recovery
 uses format 3 with its separate marker and parser. Format 1 is rejected.
- [`CompactJob`](../hephaestus/automation/pipeline/jobs.py) — a bounded
 compaction turn for a persisted session. The requesting stage owns that
 session. PR review does not compact the implementation writer.
- [`AthenaSkillJob(kind="learn")`](../hephaestus/automation/athena_jobs.py)
 is the only learning job accepted by the auxiliary pool. That pool also
 accepts only `remove_worktree` and `release_branch_reservation` Git cleanup.
 It has no generic agent-dispatch path. The Mnemosyne adapter lives in
`hephaestus/automation/mnemosyne/`; its self-contained node validator lives in
`hephaestus/automation/node_validator/`.

After a confirmed merge, the coordinator creates a compact
`PostProcessingRecord`. It retains the primary result, intent keys, resume
stage, and cleanup receipts. It removes PR diffs, review audits, prompt text,
and other stage-local payloads before the auxiliary queue accepts the item.

### Result semantics

[`JobResult`](../hephaestus/automation/pipeline/jobs.py) reports success or
failure with bounded output and error text. A failure can retain a typed
recovery value. Consumers must inspect that value before they select a retry.
An unsuccessful result does not prove that no external effect occurred.

Before a dirty direct claim is armed, a plan-evidence failure returns a
successful `dirty_direct_not_applicable` result. A plan-evidence failure
includes a closed issue, `state:skip` or `state:blocked`, an issue whose plan
labels are not exactly `state:plan-go`, an unavailable or invalid journal, and
a failed plan identity. The result includes the exact `preserved_worktree`
path. The preserved lane continues through the normal writer preparation path,
and the worker does not arm or change the claim.

Other claim preparation failures return a failed result. These include
transport failures, incomplete PR-absence evidence, claim identity failures,
scope failures, and snapshot failures. A stale dirty-claim receipt is archived
before the claim continues. A moved remote lane head logs a warning and
continues from the local lane head. Publication still fails closed on plan or
remote-head drift.

A dirty direct claim preparation error with cause `GIT_TIMEOUT` produces
`timeout` and `value=None`. Other caught claim failures return
`dirty_direct_claim_failed`. Their value includes `preserved_worktree` when
its path exists or is a symlink. The implementation stage retries completed,
non-interrupted failed claims with one shared two-retry budget in
`_dirty_direct_claim_timeouts`. On exhaustion, a timeout returns
`dirty_direct_claim_timeout`, and another failure returns
`dirty_direct_claim_failed`. Interrupted and malformed results are not
retried. The result keys `dirty_direct_not_applicable` and
`preserved_worktree`, and the `_dirty_direct_claim_timeouts` payload key,
stay as the compatibility contract.

Dirty direct publication uses `timeout` for the same cause. Its value retains
`phase`, `reason`, `committed`, `pushed`, and `local_head`, as with other
caught publication failures. Both operations propagate `InterruptedError` to
[`_run_git`](../hephaestus/automation/pipeline/worker_pool.py),
which returns `interrupted` with `interrupted=True` and `value=None`.

During forced shutdown, a failed typed learning result remains interrupted
after host execution starts. The coordinator retains the uncertain claim;
restart must not repeat an unconfirmed delivery. A successful typed host
result with a validated delivery receipt survives shutdown and a later
workspace-cleanup error. The learning stage still validates its delivery
receipt before it records success.
Without forced shutdown, a typed host rejection retains the existing bounded
retry policy.

Learning uses its prepared review-lane source lease until the host returns.
The worker then removes that exact workspace. A later request must prepare
a new binding before it can use the lane.

### Completion contract

Each submitted operation has one coordinator result, including cancellation.
The shared `worker_completion` resolver converts escaped failures to bounded
results. A main-pool future cancelled before execution is completed by the
coordinator's interruption path. The auxiliary pool returns an explicit
interrupted-before-start result. Neither path runs the cancelled operation.
Shutdown also cancels the main pool's host skill executor.

Completion queues are bounded. Workers use a nonblocking completion write.
A separate event wakes the coordinator. If the channel is unexpectedly full,
the worker sets a fatal saturation latch. It does not block or create an
overflow buffer. The coordinator preserves remaining work as resumable. This
internal failure is distinct from an OS signal and does not select exit code
130 by itself.

### Per-repo lock layering

[`_run_git`](../hephaestus/automation/pipeline/worker_pool.py) wraps each Git
operation in these lock layers. `_run_github` uses only the in-process
repository lock:

1. **In-process**: One `threading.Lock` for each repository in
   [`RepositoryOperationLock`](../hephaestus/automation/pipeline/repository_lock.py).
   This lock prevents file-lock ambiguity between threads in one process.
2. **Compatibility primary**: One cross-process
   [`file_lock`](../hephaestus/utils/file_lock.py) at
   `<repo_root>/<DEFAULT_STATE_DIR>/locks/git-<repo>.lock`.
3. **Compatibility owner sentinel**: One cross-process `file_lock` with
   `.owner.lock` appended to the compatibility primary path. Its record has
   `.owner.json` appended to the primary path.
4. **Git common-directory primary**: One cross-process `file_lock` at
   `<git-common-dir>/.hephaestus-git-metadata.lock` when an existing checkout
   supplies a verified Git common directory.
5. **Git common-directory owner sentinel**: The owner sentinel and record for
   the Git common-directory primary.

Git operations hold the compatibility lock pair for the complete operation.
An operation for an existing checkout then holds the Git common-directory
lock pair. Thus, different repository aliases and linked worktrees use the
same stable lock. A clone cannot use this lock until its Git common directory
exists. It continues to use the compatibility lock pair.
`--git-lock-timeout` controls only passive lock wait. The Git command timeout
starts after the applicable locks are held. The acquisition steps use one
monotonic deadline and interruptible polling.

An explicit absolute Git deadline bounds both admission and execution. Before
lock admission, a Git job whose deadline has expired returns `timeout`. A
GitHub job whose deadline has expired returns `github_timeout`. These jobs do
not create lock records or start work. An already-set shutdown signal takes
priority and returns `interrupted`.

The owner record has mode `0600`. It contains only the version, repository,
operation, process ID, acquisition token, and UTC acquisition time. A waiter
reports `lock_timeout` only when it verifies an active owner. Missing,
malformed, unsafe, or mismatched data produces `lock_metadata_error` and stops
dispatch. A durable event contains the waiting operation and process, the
holder operation and process, the holder acquisition time and source, and the
measured wait duration. It does not contain lock paths, tokens, or raw record
data.

The compatibility record uses the requested repository identity. The Git
common-directory record uses a digest of the canonical common-directory path.
Thus, two valid repository aliases can verify the same holder. The failure
diagnostic continues to identify the repository that the waiting job
requested.

Release removes the matching record, releases the owner sentinel, releases the
primary lock, and then clears and releases the in-process lock. A cleanup
failure produces a bounded warning. It does not replace a completed Git result.
The next holder removes a stale regular record before it publishes a new one.

An old ordinary worker uses only the compatibility primary lock in its current
worktree. A current `prepare_intake` job gets the compatibility primary path
for each registered worktree root. It removes duplicate paths, sorts the paths
by path bytes, and acquires each path before the Git common-directory lock.
Thus, the intake job cannot race an old `fetch_main` job in the primary
worktree or a linked worktree. An old metadata-lock user uses the exact Git
common-directory primary. A current waiter that cannot verify its owner data
returns `lock_metadata_error`. These compatibility paths keep shared Git
metadata safe during rollback.

Before common-lock creation, a source job validates its workspace shape,
repository relation, canonical reusable root, canonical worktree common
directory, and ownership key. A checkout job validates its Git configuration
and expected origin without a write. The job repeats checkout validation after
lock admission. Recovery publication parses its durable receipt before lock
admission. It binds the receipt repository root and worktree to one canonical
common directory and validates the expected origin. A foreign valid repository
cannot receive a common-lock file from an invalid job binding.

Each existing-checkout job carries its authoritative checkout and the exact
canonical common-lock path and directory device/inode identity from validation.
Common-lock admission opens this existing directory without following its final
path component. It opens the lock and owner files relative to that bound
directory descriptor and does not create a parent. A missing lock entry uses an
exclusive no-follow create. An existing entry uses a separate no-follow open.
Before locking, the worker requires one mode-`0600`, singly linked regular file
that the effective user owns. It does not change an existing entry's mode. The
exclusive path fails closed when the host does not supply no-follow,
descriptor-relative open, effective-owner, or advisory-lock support. The worker
resolves and checks the common-directory binding again after it takes the
compatibility lock and while it holds the selected common lock. A changed,
replaced, or unavailable Git directory stops the job before the operation
context, intake lease, or dispatch. Intake passes the admitted lock path into
preparation. Thus, preparation cannot take a nested lock from a new `commondir`
value.

A GitHub job holds only the in-process lock for its complete fresh-client
operation. Its in-process holder record lets a Git waiter identify the GitHub
operation. This contract does not imply cross-process GitHub serialization.
Exact live-state guards remain authoritative across processes.

`prepare_intake` constructs its manager and validates the caller before lock
admission. Thus, the first validation does not create `DEFAULT_STATE_DIR` in
the caller. The first validation returns the compatibility primary path for
each registered worktree root. After this validation, the worker creates or
opens each compatibility lock directory securely and binds its device and inode
identity. It then acquires each compatibility lock before the Git
common-directory lock. The compatibility lock files are operational state. A
second validation permits only the exact primary, owner sentinel, and owner
record in each registered worktree root. It continues to reject all other
caller state. It recomputes the registered lock set and stops before mutation
if the set changed.

The intake job then takes one nonblocking exclusive launch owner lock at
`launches/<launch-identity>/owner.lock` below the durable intake state root.
The launch identity is the run identity. The pool keeps the owner context for
the whole run. A duplicate process with the same launch identity cannot
acquire the lock. It fails closed and tells the operator to wait for the
active run. If the first preparation fails, the pool releases the owner
context. The coordinator releases each owner context during terminal intake
cleanup after the final run report. The preparation nests the Git-metadata
lock inside the owner lock. It first runs the abandoned-intake recovery sweep
while the metadata lock is held. The sweep removes an earlier launch's intake
only when a nonblocking owner-lock acquisition, the receipt match, and the
clean detached descendant-free proofs all pass.

`prepare_intake` and `sync_checkout` also take the status-safe Git-metadata
lock resolved by
[`WorktreeManager.git_metadata_lock_path`](../hephaestus/git/worktree_manager.py).
For linked worktrees this resolves Git's common directory, so the primary
checkout and every linked worktree serialize synchronization and worktree
metadata mutations without leaving an untracked sentinel in the worktree.
An inner metadata operation reuses the common-directory lock that `_run_git`
already holds. It does not take a nested file lock on the same sentinel.
Before inspecting the origin or worktree status, it also reads the effective
repository and worktree Git configuration with global/system configuration
disabled, rejecting executable, transport-routing, and TLS-affecting settings
from a reusable checkout.

### Resilience wiring

Workers make one provider attempt. They do not replay a whole agent session
after possible source or publication effects. An ordinary implementation
failure returns to the implementation worktree state for host reconciliation.
The coordinator and stage budgets decide whether another attempt is valid.

Provider circuit breakers count availability failures only. Local workspace
ownership, malformed source, and other local policy failures do not count as
provider outages. Queue GitHub operations use one transport attempt within
one deadline. Coordinator timers own later retries. Standalone library utility
defaults remain independent.

### Rate budget + timeout mapping

- `phase_timeout_s` (CLI `--phase-timeout`) bounds each AgentJob at
 [`_submit`](../hephaestus/automation/pipeline/coordinator.py), not the
 whole phase subprocess.
- `agent_default_timeout()` / `planner_claude_timeout()` /
 `implementer_claude_timeout()` / `pr_reviewer_claude_timeout()` /
 [`...`](../hephaestus/automation/agent_config.py) remain fixed library defaults.
 The common parser resolves active agent, GitHub, Git, metadata, network,
 readiness, diff-collection, and pre-PR-test budgets into one configuration.
 Advice and learning are host-owned Mnemosyne operations. The queue does not
 expose model or agent timeout options for them.
- `AGENT_REVIEW_TIMEOUT` (3600 seconds) in
 [`constants.py`](../hephaestus/constants.py) is the single default for
 `--reviewer-timeout`, `PipelineConfig.reviewer_timeout`, and both reviewer
 stages. An explicit `--phase-timeout` still bounds each reviewer job below
 this default.

---

## 9. Thin CLI scope wrappers and rollout controls

Four console scripts share
[`pipeline_cli.py`](../hephaestus/automation/pipeline_cli.py), which owns the
parser and configuration builder.

| Console script | Main stage scope | Entry module |
| --- | --- | --- |
| `hephaestus-automation-loop` | All six main stages | [`loop_runner`](../hephaestus/automation/loop_runner.py) |
| `hephaestus-plan-issues` | `planning → plan_review` | [`planner`](../hephaestus/automation/planner.py) |
| `hephaestus-implement-issues` | `implementation → pr_review → merge_wait` | [`implementer`](../hephaestus/automation/implementer.py) |
| `hephaestus-review-prs` | `pr_review` with explicit operator broad review | [`pr_reviewer`](../hephaestus/automation/pr_reviewer.py) |

Only the full profile accepts `--stages`. Values must name a contiguous,
unique, ordered main-stage slice. `learning` and `finished` are implicit for
every scope. Removed command names, option aliases, and abbreviated options
fail parsing; there is no legacy dispatch path.

Use `--merge-attempts` for the merge request budget, `--max-workers` for main
worker capacity, and `--loops` for discovery passes. The full command defaults
to six workers and five passes. Scoped commands default to three workers and
one pass. The merge budget defaults to five for every profile. `--issues` and
`--prs` accept comma-separated positive identifiers for one repository.

`--provider-max-concurrency N` is an optional positive integer. After role
resolution and configuration validation, the CLI compares it with
`C = max(1, parallel_repos × max_workers)`. If `C > N`, it emits one warning
that contains `C`, `N`, and the sorted unique providers selected for active
roles. The warning advises the operator to lower `--max-workers` or
`--parallel-repos`. Mixed providers use the same conservative comparison; the
option does not divide `N` between providers or change admission. No warning
occurs when the option is absent or `C <= N`.

### Artifact backend configuration

The shared parser accepts
`--artifact-backend {github-issue-comment,filesystem,github-discussion}` and
`--artifact-discussion-category NAME`. `PipelineConfig.artifact_backend` holds
one active content backend for the run.
`PipelineConfig.artifact_discussion_category` holds the category name. The
Discussion backend requires a nonblank category;
the other backends ignore that option
([`pipeline_cli.py`](../hephaestus/automation/pipeline_cli.py),
[`coordinator_types.py`](../hephaestus/automation/pipeline/coordinator_types.py)).

| Backend | Plan and review content |
| --- | --- |
| `github-issue-comment` | Default. Preserve native issue-comment plans, plan reviews, and history, plus native GitHub pull request reviews. |
| `filesystem` | Store human-readable Markdown below `build/.automation-state/artifacts` in the repository state root. |
| `github-discussion` | Store artifacts and automated findings in automation-owned GitHub Discussions and comments in the configured category. |

The filesystem store keeps current plans, current plan reviews, immutable
history, keyed history, findings, replies, resolutions, and review rounds. It
uses atomic replacement and SHA-256 body-digest versions. Its open review state
is the cross-round union of unresolved findings
([`artifact_store.py`](../hephaestus/automation/artifact_store.py)).

Discussion discovery requires an automation-owned Discussion with an exact
hidden top-level identity marker:
`<!-- HomericIntelligence:discussion:issue:<issue-number> -->` for plan
artifacts or `<!-- HomericIntelligence:discussion:pr:<pr-number> -->` for
review findings. Exact marker-keyed comments identify current artifacts,
history, review rounds, and findings. The store writes owned comments and
replies in those Discussions
([`artifact_store_discussion.py`](../hephaestus/automation/artifact_store_discussion.py)).

The run uses only the selected content backend and does not mirror its artifacts
to another backend. GitHub remains authoritative for issue bodies, labels,
native human review threads, pull request state, required checks, and merges.
See [ADR-0080](adr/0080-selectable-artifact-storage-backends.md).

The lazy package surface exposes `PipelineConfig`, `PipelineScope`,
`StageName`, and `run_pipeline`. The base library import does not load the
product runtime.

Hephaestus implementation work always runs
`bash scripts/run_ci_local.sh all --rebuild` through the
[`implementation`](../hephaestus/automation/pipeline/stages/implementation/implementation.py)
test-fix gate before commit, push, and PR creation. The fixed command executes
the repository's locally executable required source checks and cannot be
replaced by issue content or a generic test override. It rebuilds the CI image
from the candidate checkout so an older local dependency environment cannot be
reused. Because CI jobs run in parallel but the local entry point runs
serially, this profile has a two-hour hard timeout. A linked implementation
worktree's shared Git metadata is mounted read-only at its original absolute
path so hatch-vcs, tests, and scanners resolve the candidate commit without
granting container write access to repository metadata.

This automation-loop gate is separate from developer pre-commit. Developer
pre-commit and required PR checks run the shared fast selection. Nightly CI/CD
owns full suites and coverage. Before PR creation, a contributor runs focused
checks for affected behavior and each new or changed test. The result must show
nonempty collection and success. A complete local suite is not required.

The selected `just ci-check-only` and `just ci-lint-check-only` commands support
test-only agents. They use the same PR/static runner resources and the
[`check_only`](../hephaestus/ci/check_only.py) adapter for lint. The adapter reads
canonical pre-commit configuration and pinned cached manifests, preserves file
selection, and runs hooks in a private candidate with its own Git metadata.
Its Git subprocesses use the shared finite environment policy and preserve
only the supplied candidate index, object directory, and alternate object
directories in addition to the approved platform values. The private candidate
clears those input overrides before its own Git operations and hook execution.
Human-facing templates use the localization boundary; hook IDs, error values,
and raw tool output keep their original content.
It includes local private-denylist policy. It uses native check flags or detects
changes to the private copy, and restores the input before each subsequent
hook. Missing prepared tools and unknown execution contracts fail verification.
Policy hooks accept only the default root selector pair with no exclusions.
Any other root selector change fails preparation before hooks run.
It does not install hook dependencies or request the queue's native fallback.
The CI builder prepares hooks with the same pinned Node/npm prefix copied into
the runtime. This keeps the Markdown hook's system Node environment consistent
across image stages. Toolchain changes require a new candidate image build.
These selections disable dependency syncing for every CI-image call and import
the mounted candidate source. They mount the original checkout read-only for
every CI-image call. The full selection runs both Gitleaks scans, requires the
pinned image, and disables pulls. The lint selection does not run these scans. A
simultaneous `--rebuild` request is rejected before engine preparation.
On SELinux hosts, the history scan gives the read-only source tree its private
label.
The next scanner mounts only the candidate tree with `:ro,Z` to apply its own
private label and keep the files read-only. The history scan completes before
the candidate scan starts.
The queue's fixed command and source admission remain unchanged. See
[required checks](ci/required-checks.md#delegated-local-verification) for the
separate focused manual checks and nightly requirements.

The implementation stage submits only the fixed command and the source
revision in a `BuildTestJob`. The closed worker resolves the system
executables and starts the host launcher. The launcher opens the runner and
its sourced shell helper with a no-follow path walk. It limits each read to 1
MiB. It compares the bytes and file modes with the immutable
implementation-source tree. The launcher then executes anonymous snapshots of
those exact bytes and closes all descriptors. A changed or unsafe candidate
runner cannot authorize native fallback.

`--run-pre-pr-tests` remains an opt-in fallback for repositories without an
automatic profile. Its vetted default is
`uv run pytest tests -q --tb=short`; programmatic callers can supply
`PipelineConfig.pre_pr_test_argv` for a different vetted fallback command.
For the Hephaestus profile, the shell reports an approved runner-initialization
failure on each platform. Approved failures are an absent engine, an
unavailable engine, and a failed container-start probe. The shell exits with
code 75 and writes one exact terminal protocol record. The stage validates the
complete protocol. On macOS, the stage changes the runner mode and runs the
fixed native command. On other platforms, the stage stops with
`pre_pr_runner_unavailable`. A native failure still blocks publication. The
test receipt uses the stage-owned runner mode and fallback reason.
GitHub-only checks that need a created PR, especially `pr-policy`, still run
after publication and remain part of the merge contract.

For hosts that cannot install GitHub CLI in the system-owned locations, the
automation loop and its direct plan, implement, and PR-review wrappers accept
the explicit, CLI-only `--gh-extra-path-root ROOT` exception. It admits only
`ROOT/bin/gh`; `ROOT` must be absolute, the executable must be executable, and
its resolved path must remain below `ROOT`. Other automation CLIs do not expose
the exception. No wrapper reads an environment equivalent or discovers this
exception through `PATH`.

The loop passes this admitted executable to its worker Git operations and its
host-owned Mnemosyne binding. Each remote Git command uses an isolated child
environment and a command-scoped `gh auth git-credential` helper. The binding
tries to fast-forward the clean checkout to the trusted default branch. A
missing helper or an update failure does not block an available local release.
The binding reads the release version from committed project metadata and
records the local commit only as provenance. It does not require that commit to
match a remote branch head. If repository resolution is unavailable, an
existing clean checkout with the exact canonical origin remains usable. An
unverified fork does not use this fallback. A missing checkout still requires
a successful clone. See
[ADR-0037](adr/0037-version-bound-mnemosyne-checkout.md).

All model options accept `MODEL[:EFFORT]`. The final nonempty colon segment is
a free-form effort value. The runtime maps it to Codex
`model_reasoning_effort`, OpenCode `--variant`, or Pi `--thinking`. The value
`default` selects the applicable provider default. Claude removes the effort
segment and uses the base model. If Codex returns the exact structured
unsupported-effort error before model output or a work item, the runtime
retries one time without an explicit effort. OpenCode and Pi apply their
native fallback behavior. See [IFM Model Configuration](ifm-models.md) and
[ADR-0036](adr/0036-free-form-model-effort-selection.md).
The parser is [`parse_model_selection()`](../hephaestus/agents/model_selection.py).
Provider argument construction and the bounded Codex retry are in
[`runtime.py`](../hephaestus/agents/runtime.py). The loop option definitions
are in [`pipeline_cli.py`](../hephaestus/automation/pipeline_cli.py).

Tool, model, and thinking selection are independent per step. Every
agent-selectable flag uses the unified format `<agent>[:<model>[:<thinking>]]`.
A step's selection comes from the first non-unset flag in this hierarchy: its
stage-specific flag, then its loop-category flag, then the global `--agent`,
then the selected tool's defaults. The six stage-specific flags name the agent
behind one step: `--planner` (planning), `--plan-reviewer` (plan review),
`--implementer` (implementation), `--implementation-reviewer` (PR review),
`--merge-wait` (post-merge review-rebase conflict path), and `--drive-green`
(test-fix phase). The three category flags assign one selection to a whole
loop: `--plan-agent` (planner + plan-reviewer), `--impl-agent` (implementer +
implementation-reviewer), and `--cicd-agent` (merge-wait + drive-green).
Omitted models use the selected tool's configured default. Model names are
literal strings. Hephaestus has no model catalog, alias translation, or
model-tier assignment. See [ADR-0044](adr/0044-independent-tool-model-selection.md).

The planning budget follows the provider that runs the planning stage. An
explicit `--planner-timeout` always wins. Without one, an OpenCode planner uses
7200 s and every other provider uses 1800 s. OpenCode plans with its configured
default model and a measured plan exceeded the 1800 s budget, including the
1.5x adaptive retry. The shared default is `AGENT_PLAN_TIMEOUT` in
[`constants.py`](../hephaestus/constants.py).

On `linux` hosts with machine `x86_64`, Codex implementation jobs require the
complete isolation adapter selection: the adapter entry point, the absolute
deployment-lock path, and the expected SHA-256. A missing or partial selection
fails closed with `codex_adapter_not_selected`. A selected adapter supplies
omitted model and effort defaults and does not import ambient Codex
configuration. On other hosts, Codex implementation keeps the native runner
and its configured defaults when no complete adapter selection is supplied.
Commit-message generation has no adapter operation; on supported hosts it uses
the deterministic commit-message fallback and does not start native Codex.
Supply model and effort explicitly when both paths must use the same selection.
The Fleet pipeline requires the complete selection on supported hosts and
rejects any configured Codex adapter selection on unsupported hosts. See
[ADR-0042](adr/0042-codex-implementation-process-boundary.md),
[ADR-0043](adr/0043-optional-codex-adapter-until-production-ready.md), and
[ADR-0086](adr/0086-mandatory-codex-isolation-enforcement.md). The
[Codex Podman adapter runbook](runbooks/codex-podman-adapter.md) gives the
migration steps.

The default pipeline accepts `--loops`, `--parallel-repos`, and the staged
`--issue-limit` selector, which advances 1 → 2 → 4 → 8 → all only after the
repository checkpoint verifies the previous wave. It also accepts
`--max-workers`, and the per-step and per-loop-category agent flags
described in this section.

- `--learning-workers N` controls host-learning concurrency (default `1`).
- `--learning-queue-capacity N` bounds auxiliary backlog (default `1`).
- `--no-learn` prevents new learning intents and their execution.

---

### Queue cutover and rollback

Stop old coordinators before deployment. Drain active work or park it with
its recovery records. Preserve unresolved effects, local commits, worktrees,
current learning claims, reply journals, and source ownership. The new runtime
does not translate retired commands, options, or record formats. A historical
merge cannot create a missing learning intent.

Restart one retained queue command with an explicit scope. Inspect current
recovery results before you expand the scope. Do not run old and new owners
against the same state directory. Before rollback, stop the current owner and
review all possible effects produced after cutover. Restoring code alone does
not establish that replay is safe. See the
[queue recovery runbook](runbooks/ci-driver-stall.md).

Developer validation uses the relevant new and changed tests on a supported
native host. Container reproduction is optional for this local development
workflow. This does not alter the product's fixed `BuildTestJob` commands,
source verification, or macOS and Linux isolation requirements. Required PR
checks run the fast selection. Nightly CI runs full suites and the coverage
gate. ADR-0053 defines focused manual contribution evidence. Source review is
separate from test execution and does not require a local review image.

---

## 10. Observability, dry-run and rate-budget gate

Observability is **opt-in**: it is built only when
`PipelineConfig.metrics_port > 0`. The coordinator imports
[`MetricsRegistry`](../hephaestus/observability/metrics.py),
[`MetricsHTTPServer`](../hephaestus/observability/server.py) and
[`AlertTracker`](../hephaestus/observability/alerts.py) lazily inside
the constructor so the default construction path keeps its zero-I/O
import contract
([`Coordinator.__init__`](../hephaestus/automation/pipeline/coordinator.py)).

### Bounded diagnostics and non-authoritative JSONL

The coordinator retains only finite local diagnostic state: the in-memory
event deque defaults to 1,024 records, detailed terminal items/ledger/
preserved-worktree entries default to 128, and the per-repository stage-context
cache is an LRU capped at `C`. A constant-space terminal summary still
aggregates the entire run's pass/fail totals after older details are trimmed
([`PipelineConfig.event_log_capacity`](../hephaestus/automation/pipeline/coordinator.py),
[`PipelineConfig.terminal_detail_capacity`](../hephaestus/automation/pipeline/coordinator.py),
[`Coordinator._record_terminal_result`](../hephaestus/automation/pipeline/coordinator.py)).

When `event_log_path` is configured, the coordinator also appends diagnostic
records to JSONL. A configurable minimum interval bounds `metrics_snapshot`
records even when `stalled_ticks` changes. A configurable idle grace stops
snapshot records after the pipeline stays idle; gauges and alert evaluation
continue. Activity resumes snapshot recording, subject to the minimum interval.
Other diagnostic events do not use these snapshot gates. The JSONL file is
best-effort: an I/O failure logs a warning and disables further JSONL writes
without changing pipeline routing. It is not a queue snapshot or recovery
journal. GitHub labels, comments, and PR state supply restart candidates.
Current learning records, issue-wave checkpoints, source ownership, and
publication records supply the other durable state listed above. They do not
create review authority.

The loop runner owns event-log lifecycle outside the pure coordinator. The
default root is a node-local runtime directory, not the home directory. It
holds the current file's run claim and prunes only recognized inactive
siblings under configurable age/count limits. A node-local root claims the run
with a blocking advisory lock. A root that the mount probe cannot prove local
uses an exclusive create and takes no advisory lock there. Age and count passes
skip a log whose sidecar names a live process and remove a stale sidecar with
its log. A separate pass removes a sidecar-shaped file whose log is absent and
whose process identifier is dead. Configurable active-file size and rotated
sibling limits bound each run's JSONL growth. An explicit clean-exit option can
delete the active log, its strict rotated siblings, and its sidecar lock after
a successful run. Dry-run preserves those files. Claim, cleanup, or deletion
failures emit warnings and do not affect pipeline routing. See
[`observability.md`](observability.md#enabling-monitoring).

### Gauges

[`_emit_observability_tick`](../hephaestus/automation/pipeline/coordinator.py)
publishes the following gauges once per coordinator tick. Each metric producer
declares its label dimensions, finite values where the domain is closed, and a
per-family series cap. Gauges retain admitted series across ticks so a
completed job or state-transition is rendered as zero, not as stale active
work; new tuples beyond a cap are dropped without evicting existing data and
are reported through `hephaestus_metrics_series_overflow_total`.

| Gauge | Type | Labels and allowed values | Cap | Default | Semantics |
|-------------------------------------------|--------|-----------|-----:|---------|-----------|
| `hephaestus_pipeline_queue_depth` | Gauge | `stage`: `repo`, `planning`, `plan_review`, `implementation`, `pr_review`, `merge_wait`, `learning`, `finished` | 8 | `0` | Item count per pipeline stage. Useful for detecting back-pressure. |
| `hephaestus_pipeline_inflight_jobs` | Gauge | (none) | 1 | `0` | Total in-flight jobs across all worker pools. |
| `hephaestus_pipeline_lane_queue_depth` | Gauge | `lane`: `main`, `auxiliary` | 2 | `0` | Queued items partitioned by worker lane. |
| `hephaestus_pipeline_lane_inflight_jobs` | Gauge | `lane`: `main`, `auxiliary` | 2 | `0` | In-flight jobs partitioned by worker lane. |
| `hephaestus_pipeline_inflight_per_repo` | Gauge | `repo`: open repository names | 100 | `0` | Main-lane in-flight jobs by repo, capped by `max_workers`. Auxiliary work is reported by the lane gauges. |
| `hephaestus_circuit_breaker_state` | Gauge | `name`: open breaker names; `state`: `closed`, `open`, `half_open` | 100 | `0` | `1` for the active state, `0` for prior states (only emitted from the optional `circuit_breaker_snapshot_provider`). |
| `hephaestus_pipeline_alert_active` | Gauge | `name`: `circuit_breaker_open`, `queue_depth_exceeds`, `pipeline_stalled` | 3 | `0` | `1` while a fired alert is unresolved, `0` when resolved. |

The `circuit_breaker_snapshot_provider` is **product-layer supplied**;
the coordinator never imports the resilience capability directly
([`PipelineConfig.circuit_breaker_snapshot_provider`](../hephaestus/automation/pipeline/coordinator.py)).
A broken provider is swallowed by a `logger.exception` and treated as
"no breakers known this tick" — observability must NEVER be able to
terminate a production automation loop.

### Review panel and coverage metrics

[`hephaestus/automation/observability.py`](../hephaestus/automation/observability.py)
emits 14 bounded counters through the same `MetricsRegistry`. The stage context
supplies an optional zero-arg `metrics_registry` accessor; the coordinator
wires it to `self._metrics_registry` in `_ctx_for_repo`. When metrics are
disabled, every emission helper is a no-op. Labels carry only bounded stage,
slot, decision, reason, outcome, site, result, and failure-class values. They
never carry review text, prompts, thread bodies, diff content, tokens, or
secrets. An invalid label value is a warning no-op so a malformed item cannot
stop a round. The counters cover panel round start, completion, cancellation,
participant success, failure, and retry, aggregation success and failure,
deadline expiry, host publication result, coverage decision, full fallback,
uncovered admission, and panel recovery. The full catalog and label domains are
in [`observability.md`](observability.md#metrics).

### AlertTracker behavior

[`AlertTracker.observe(snapshot)`](../hephaestus/observability/alerts.py) is
called once per tick with the coordinator's
[`_observability_snapshot`](../hephaestus/automation/pipeline/coordinator.py).
Emitted events drive `hephaestus_pipeline_alert_active` and a best-effort
`alert_<fired|resolved>` diagnostic event-log entry.

- **Default trigger**: queue-depth threshold is read from
 [`PipelineConfig.alert_queue_depth_threshold`](../hephaestus/automation/pipeline/coordinator.py)
 (int, non-negative; the CLI tool validates this in `[tool.coverage]`-style
 pre-flight before it ever reaches the coordinator). The constructor
 fails fast on a negative input.
- **Default value**: 100. Operators tune via `--alert-queue-depth-threshold N`
 on `hephaestus-automation-loop`.
- **Resolution events**: an alert transitions to `resolved` when the depth
 drops below the threshold for a tick; `AlertTracker` is responsible
 for emitting the resolved event (the coordinator records it in the
 event log).
- **Failure-mode safety**: alerts are emitted only from measured queue
 depths and circuit-breaker snapshots, never from worker pool internal
 liveness (so a slow worker never causes an alert).

Queue depth measures ready backlog, not a queue fault: a full stage queue is
normal backpressure while a lease, timer, or source cursor retains ownership.
Completion saturation is instead an invariant-breaking fatal error and is not
represented as ordinary queue-depth pressure.

### Health endpoint

[`_health_snapshot`](../hephaestus/automation/pipeline/coordinator.py)
serves the JSON shape:

```json
{
  "queue_depths": {"repo": 0, "planning": 3},
  "inflight_per_repo": {"Hephaestus": 2},
  "inflight_jobs": 2,
  "circuit_breakers": {},
  "loops_run": 1,
  "stalled_ticks": 0,
  "status": "ok"
}
```

The accepted top-level statuses are `ok`, `degraded`, `stopping`, and `error`.
`ok` returns HTTP 200. Every other accepted status returns HTTP 503.
Missing, non-string, and unknown provider statuses are replaced with the
bounded `{"status": "error"}` HTTP 503 response.

The coordinator reports `stopping` once shutdown is requested, otherwise
`degraded` while any `evaluate_alerts()` condition is active, and otherwise
`ok`. These conditions use only the in-memory coordinator snapshot and the
configured in-memory circuit-breaker snapshot provider. Receiving an HTTP
response proves that the loopback server is live; only HTTP 200 with
`status: ok` declares the pipeline ready.

### Dry-run operator check

The canonical operator check is
`hephaestus-automation-loop --dry-run --loops 1 -v`. Stage accessors
log-and-skip mutators; when a stage requests a job the coordinator
logs `[dry-run] would <descr>` and ADVANCEs the item instead of
submitting ([`_run_item`](../hephaestus/automation/pipeline/coordinator.py)).
`--dry-run --loops 1` validates seed classification and route
reconstruction end-to-end without consuming rate budget. Dry-run wrappers also
suppress filesystem and Discussion artifact and review writes while retaining
selected-backend reads. They return preview or current read results instead of
durable alternate-backend writes. Native GitHub dry-run guards are unchanged
([`artifact_backends.py`](../hephaestus/automation/artifact_backends.py)).
Dry-run also overrides two retry semantics that would otherwise stall:

- **RETRY with `retry_delay_s`**: under dry-run a delayed retry waits on
 real-world progress (CI runs, PR merges) the preview will never make,
 so the item finishes with reason `[dry-run] would wait {delay}s`
 ([`_route_retry`](../hephaestus/automation/pipeline/coordinator.py)).
- **FAIL_BACK**: a dry-run mutator never writes the gate labels the
 earlier stage would re-check, so a regression would ping-pong until
 the safety cap; dry-run finishes with reason `[dry-run] would
 fail_back` instead ([`_route_fail_back`](../hephaestus/automation/pipeline/coordinator.py)).

---

## 11. Automation ownership and architecture budgets

Automation entry modules assemble collaborators with one-way dependencies.
Each collaborator owns an explicit responsibility:

| Facade | Collaborators | Ownership boundary |
|---|---|---|
| [`pipeline/coordinator.py`](../hephaestus/automation/pipeline/coordinator.py) | `coordinator_contract.py`, `coordinator_types.py`, `coordinator_runtime.py`, `coordinator_sources.py`, `coordinator_dispatch.py` | static host contract; configuration/types; event-loop runtime; source cursors; implementation admission |
| [`pipeline_github.py`](../hephaestus/automation/pipeline_github.py) | `pipeline_github_contract.py`, `pipeline_github_transport.py`, `pipeline_github_queries.py`, `pipeline_github_reviews.py`, `pipeline_github_mutations.py` | static host contract; adapter construction; transport; reads; review evidence; non-review mutations |
| [`pipeline/stages/pr_review/pr_review.py`](../hephaestus/automation/pipeline/stages/pr_review/pr_review.py) | `pr_review_threads.py`, `pr_review_round_state.py`, `pr_review_jobs.py`, `pr_review_post.py`, `pr_review_gate.py`, `pr_review_panel.py` | public stage surface; thread parsing; round state; jobs/worktrees; panel capture and execution; review publication; GO/NO-GO gate |
| [`pipeline/stages/durable_request.py`](../hephaestus/automation/pipeline/stages/durable_request.py) | `work_item.py` | shared pending GitHub request payload key and its two read predicates; each stage keeps its own pop timing, receipt keys, and terminal reasons |
| [`pipeline/coordinator.py`](../hephaestus/automation/pipeline/coordinator.py) | `coordinator_observability.py` | event log, timing, gauge emission, and alert transitions; the coordinator owns every field and injects host state as call-time lambdas |
| [`pipeline/stages/implementation/implementation.py`](../hephaestus/automation/pipeline/stages/implementation/implementation.py) | `implementation_diagnostics.py` | bounded Git and publication diagnostic helpers; the stage module keeps same-name re-exports for its private import paths |
| [`pipeline/worker_pool.py`](../hephaestus/automation/pipeline/worker_pool.py) | 12 `worker_pool_*.py` leaves | bounded module-level nodes split by anchor range; constants stay with the declaring leaf; no leaf imports the parent |

The automation entry modules own one-way dependencies. The Git-family
collaborators move into the `hephaestus/git/` library subpackage under
issues #3512, #3514, and #3517. The `pdoc` target list and this section follow
the move in the same change.

Each stage owns one package under `pipeline/stages/`. A stage module is
`stages/<name>/<name>.py`, and the package `__init__` re-exports the stage
names. The flat `stages/<name>.py` modules forward those names for the
historical import paths. `stage_base.py` and `stage_github.py` stay flat beside
the packages. A stage package may import one sibling package only: the plan
review stage reads the planner's prompt builder. Architecture tests enforce the
layout, the flat re-export identity, and the cross-stage edge set.

The per-facade source budgets are no longer executable. The budget tests were
removed with the non-core-library test re-scope. The `ruff-check-complexity`
pre-commit hook still enforces the McCabe limit on every `hephaestus/` module,
including the product layer. No check now enforces a facade line budget, so a
reviewer must confirm that a facade stays within its budget by reading the
collaborators. Collaborators must not import their assembly module. Tests inject
the transport command runner or patch the actual external boundary. Facade symbol
copies and runtime monkeypatch translators are removed.

`review_anchors.py` owns review finding values, bounds, and diff validation.
`review_finding_history.py` validates compacted outcomes and bounded history
collections. Both modules have no transport or logging dependency.
`pr_review_verification_specs.py` owns the common host checks and configuration
paths. `pr_review_verification_paths.py` owns the checks that changed paths
select.
`pr_review_verification_publication_specs.py` owns the fixed publication
diagnostic node data. `pr_review_verification_paths.py` imports these data
through a one-way dependency. The data module has no runtime dependencies.
Architecture tests enforce this boundary and its 150-line source cap.
`github_api.diff` keeps its compatibility exports and emits transport diagnostics.
The review stage reads the reviewer's text and optional JSON block through
`review_audit.py` and places each comment on the diff with `review_anchors.py`.
A comment that cannot be placed goes into the review body. GitHub review threads
decide the outcome, and the grade and severity are informational.

### Worker pool leaf map

Issue #3524 splits the module-level nodes of `worker_pool.py` into 12 leaves.
The parent keeps `logger`, `WorkerPool`, and the exception helper
`_make_operation_deadline`. Constants stay with the leaf that declares them.
The node ranges below are measured at the head of this change.

| Leaf module | Nodes | Node lines |
|---|---:|---|
| `worker_pool_runtime_limits.py` | 10 | 9-38 |
| `worker_pool_diagnostics.py` | 7 | 63-283 |
| `worker_pool_host.py` | 14 | 11-93 |
| `worker_pool_errors.py` | 2 | 13-23 |
| `worker_pool_git_exec.py` | 11 | 25-181 |
| `worker_pool_verification.py` | 12 | 23-231 |
| `worker_pool_sealed_runtime.py` | 7 | 55-356 |
| `worker_pool_environment_a.py` | 5 | 39-247 |
| `worker_pool_environment_b.py` | 9 | 33-128 |
| `worker_pool_auth_a.py` | 8 | 51-303 |
| `worker_pool_auth_b.py` | 10 | 28-190 |
| `worker_pool_locks.py` | 14 | 55-265 |

A patch target follows the exercised call path (ADR-0074). A call that stays in
the parent keeps a `worker_pool.<name>` target and a same-name re-export. A call
that moves into a leaf uses a leaf target. A cross-leaf read patches the module
that holds the caller. No leaf imports the parent.

## 12. Interrupt semantics and exit codes

The coordinator handles SIGINT, SIGTERM, SIGHUP as a two-step shutdown. The
first signal stops new admissions and drains active work into a resumable
state. A second signal, or expiry of the grace window, stops immediately.
Interrupted items record `resumable at <stage>` so durable GitHub state can
reconstruct their queue position on the next run.

Exit-code priority is:

| Priority | Code | Meaning |
|---|---:|---|
| 1 | `130` | SIGINT, SIGTERM, or SIGHUP interrupted the run; this takes priority over other outcomes. |
| 2 | `1` | At least one effective item failed, skipped, or blocked. |
| 3 | `0` | Every effective item completed successfully. |

---

## 13. Glossary

- **Coordinator** — pip line's main thread; owns all queues, the
 timer heap, in-flight registry, routing, signal handlers, GitHub
 APIs. See [`coordinator.py`](../hephaestus/automation/pipeline/coordinator.py).
- **Worker pool** — the executor for agent / build/test / git jobs.
 [`WorkerPool`](../hephaestus/automation/pipeline/worker_pool.py).
- **WorkItem** — single in-memory record moving through the pipeline.
 [`work_item.py`](../hephaestus/automation/pipeline/work_item.py).
- **StageQueue** — FIFO queue for one
 [`StageName`](../hephaestus/automation/pipeline/routing.py), owned only
 by the coordinator. [`queues.py`](../hephaestus/automation/pipeline/queues.py).
- **CompletionQueue** — the bounded main and auxiliary cross-thread payload channels
 (`queue.Queue[(JobHandle, JobResult)]`, capacity `C`). Event latches carry
 wake and saturation signals without queue payloads.
 [`queues.py`](../hephaestus/automation/pipeline/queues.py).
- **Durable journal** — GitHub labels, comments, PR state,
 current `LearningJournalStore` records, source and publication records, and issue-wave
 checkpoints. Restart reconstruction reads these stores.
- **Timer-park** — non-blocking retry/backoff by pushing an item onto
 the coordinator timer heap
 ([`_timer_park`](../hephaestus/automation/pipeline/coordinator.py)).
- **Resumable** — interrupt outcome. `ItemResult.passed = False`,
 `reason = "resumable at <stage>"`.
- **At-or-past** — label-rank comparison that allows an item to
 short-circuit through earlier stages when it carries a later-stage
 label. Never equality.
- **Content coverage** — private routing and recovery state that compares the
  current pull request content with the reviewed content as `unchanged`,
  `delta`, `base_interaction`, or `full`. It is not an attestation, a review
  proof, or a merge proof. There is no exact-head merge gate. `merge_wait`
  checks the exclusive GO label and current coverage before it enables GitHub
  native auto-merge once. GitHub applies branch protection, the required
  checks, any merge queue, and a rebase when the merge reports a real conflict.
  A residual auto-merge race remains after the host coverage check.
- **File-system loader** — the Jinja `FileSystemLoader` resolved from `__file__`-relative paths in [`prompts/catalog.py`](../hephaestus/prompts/catalog.py); deliberately NOT `PackageLoader` to avoid importlib editable-install staleness (#2308).
- **Host advice and learning** — typed `AthenaSkillJob` operations executed
  by the Mnemosyne host boundary. Advice and learning do not invoke an agent
  provider. Current learning records retain intent and delivery ownership.
- **Tool scope** — the explicit tool and permission-mode pair in
  [`AGENT_TOOL_SCOPES`](../hephaestus/automation/pipeline/tool_scopes.py).
  Unmapped roles receive the read-only default. A role may request a narrower
  scope through its frozen job.
- **Reasoning effort** — the free-form final segment in `MODEL[:EFFORT]`, parsed
  by [`parse_model_selection()`](../hephaestus/agents/model_selection.py). The
  runtime passes it through with
  [`_codex_model_args()`](../hephaestus/agents/runtime.py),
  [`_opencode_base_cmd()`](../hephaestus/agents/runtime.py), or
  [`_pi_automation_cmd()`](../hephaestus/agents/runtime.py). `default` selects
  the provider default. Claude uses the base model. Codex uses
  [`_run_codex_session_with_effort_fallback()`](../hephaestus/agents/runtime.py)
  to retry one exact pre-work unsupported-effort rejection without the effort.
  See [ADR-0036](adr/0036-free-form-model-effort-selection.md).
- **Review posture** — the falsification-first rubric prefix [`REVIEW POSTURE`](../hephaestus/prompts/templates/default/review_rubrics/reviewer.j2); combined with anti-inflation grading rules, the max grade is `C` for any dimension the reviewer did not actively attempt to falsify (#2302).
- **Push retry** — The ordinary writer records its local tracking head before
  publication. After a failed push, an authenticated remote probe classifies
  the result. A remote head equal to the local source proves publication
  (`remote_at_source`). An unchanged remote or failed probe permits the existing
  bounded transient retry without using the implementation budget. A first
  confirmed remote change stops publication and preserves the writer. It does
  not cause a rebase. The operator can select the item with `--rebase`. The
  source-lane receipt records controlled local commits under its ownership
  lock, including commits whose publication failed. This record does not prove
  remote publication. Direct-scope reservation publication retains its
  existing ownership pin.

- **Review-thread GO gate** — every unresolved review thread, regardless of
 severity marker, prevents a `pr_review` round from advancing. Severity
 (`critical|major|minor|nitpick`) is retained as annotation on newly posted
 findings, not as a waiver for an existing thread.
- **Resolved-thread state reads** — the complete review-thread snapshot
 hydrates the full node for every open thread and records a minimal
 `{id, isResolved}` entry for each resolved thread. The pull-request-scoped
 review-thread list is the only state authority for a resolved thread. If the
 list is stale and shows an open thread as resolved in both rereads of the
 stability check, the thread leaves the open set without a failure. This risk
 is accepted. Recovery: run a new `pr_review` round after the list reports the
 thread as unresolved. The canonical byte cap still bounds the complete
 traversal: with the 192 KB production cap, about 6,000 short resolved threads
 are necessary to trip it.

- **Scope-expansion dependency gate** — `pr_review` starts with
  `SCOPE_DEPENDENCY_WAIT`. This mini-state reconciles actor-owned lifecycle
  comments before it creates a checkout or spends a review budget. An open
  child parks the source PR. A closed child without a verified merged PR needs
  operator action. A child merge must be on `main` and in the source head.
  When it is missing from the source head, the PR waits for a manual rebase.
  A merged child does not authorize an automatic rebase. When all child merges
  are in the source head, `pr_review` performs one fresh broad review. A stale
  audit cannot write the GO label.
- **Mixed scope-control gate** — before the review worker posts an inline
  thread, it records the scope-expansion lifecycle, applies the NO-GO state,
  and ensures the child issue and blocking review. The lifecycle comment keeps
  a bounded projection of each validated retraction and its reviewed diff.
  After a restart, the worker restores only these retraction threads. Ordinary
  findings and scope-expansion records stay parked until the child dependency
  is complete.

---

### Codex primary-review network policy

The Codex primary PR review selects a per-invocation permission profile that
extends the built-in read-only filesystem policy and enables network access
for normal Athena evidence collection. The host selects this profile only for
the typed PR_REVIEWER role and PR_REVIEW operation with approval never. Each
process attempt uses a new profile name with 128 random bits to avoid a
collision with a fixed ambient profile. This does not claim protection against
a same-user process that changes configuration after it observes the name. Fresh,
resumed, and effort-retry commands use the same policy. Other read-only jobs
keep their existing restrictions. Configuration rejection does not permit a
less restrictive retry.

Network capability does not authorize forge publication or imply domain
filtering. The agent returns its audit; the host retains label and protected
merge authority. Detached-source and head guards remain in force. This repair
does not add the full Git-family boundary proposed in issue #2315.

### Plan update source

The loop's `--update-plan` option requires explicit `--issues` and the `planning`
stage. It starts one plan update per selected issue in each invocation, then
normal work continues. With `--rebase`, manual rebasing completes first.

Each new plan-update epoch fetches `origin/main` before it uses source files.
It captures the commit and uses a detached planning checkout through plan
review. Retries retain that commit. A failed fetch stops source work. The plan
update preserves the implementation branch and its uncommitted changes. A
recovered journal continues its existing epoch. The standalone planner's
`--force` option uses the same source refresh.

## 14. Fleet execution boundary

Fleet adds an opt-in execution adapter to the existing queue pipeline.
Agamemnon retains task admission, assignments, and orchestration decisions.
Keystone transports admitted commands and worker facts. Odysseus owns the web
interface. The Fleet adapter does not discover issues, create another task
queue, or change implementation state labels. The existing pipeline keeps its
label and publication authority. The Fleet modules move to `hephaestus/fleet/`
under #3519.

[`FleetWorker`](../hephaestus/fleet/worker.py) owns one measured Codex
app-server from the installed host Codex through
[`CodexAppServer`](../hephaestus/fleet/provider.py). Each logical
session has its own task, agent, workspace, execution generation, and provider
thread. The target remains five provider runtimes: one with 12 laptop sessions
and two with 24 sessions on each cluster. A provider process does not combine
those task owners. The worker records the measured version before dispatch, and
offline session-output export reads that receipt without starting a provider.
The `v2` contained configuration replaces the shared host provider with one
agent container that runs the same installation and owns a persistent Codex
home below `~/.config/odysseus/<agentId>/`.

[`WorkerJournal`](../hephaestus/fleet/journal.py) records command
intent before provider dispatch and retains uncertain outcomes for recovery.
It also records an unresolved runtime attempt before provider startup. A recorded
PID or confirmed cleanup resolves that marker. Failed initialization or PID
recording with uncertain cleanup keeps restart blocked for reconciliation.
These private receipts cannot authorize a replacement task. Public facts contain
bounded activity metadata. Prompts, tool requests, answers, and credentials stay
on private worker storage and attachments.

[`FleetJobResults`](../hephaestus/fleet/job_results.py) adds an explicit
private association for one admitted session and its next input. It records the
existing assignment, stage, workspace, generation, provider thread, and contained
lease. Its upstream digest is a correlation reference, not admission authority.
The private `associate-job` and `job-result` operations use `hi/fleet/job/v1`;
they add no public dispatch fields or queue. The association reply exposes only
its retained lease ID and binding digest for caller comparison. A matching final
answer, durable input receipt, provider terminal outcome, and causal disposal can produce a
private `hi/fleet/job-result/v1` result. Failed provider outcomes retain their
native error details. Conflicting evidence withholds the original immutable
result. Unfinished replay and uncertain writes require reconciliation.

This path retains local workspace and capacity reservations after normal
completion. It does not release Agamemnon's claim, change labels, or complete the
issue. Synthetic unit tests do not establish live runtime acceptance. See the
[private result contract](fleet-worker.md#private-terminal-job-results).

An attempt has two forms. The local-source form keeps the existing workspace and
source receipt. The placement form records a `StagePlacement` from the controller:
worker, pool, host, allocation, generation, workspace key, and base revision. The
placement form has no local workspace. Its assignment has no `workspace` path.
The form selection and the placement come from the controller record. A local
path is not admission evidence.

The placement form sends one `run-stage` command for the session. It does not
send `associate-job` over the private socket. The command record keeps the command
ID, idempotency key, generation, workspace key, base revision, and input
reference. The executor reads that record to obtain the terminal result. It does
not read a local `job-result` interface.

The `_terminal` step verifies the external record before it accepts a result. The
stage-result digest must match. The branch must exist on GitHub and its head must
equal `headRevision`. Exactly one open pull request must exist for the branch and
target the recorded base revision. Its body must have a `Closes #<issue>` line.
Every changed path must stay inside the accepted reservation. A mismatch withholds
the result and holds the item. A `failed` record requires a new admission.

Startup reconciliation reads the recorded command before it sends anything. A
`pending` or `accepted` command is polled to its terminal state, and the executor
sends no second `run-stage`. A valid `completed` record continues into the stage
callbacks. A `failed` record stops with `new_admission_required`. An unknown
record, an unreadable record shape, or a stale generation stops with
`reconciliation_required`. A missing record permits one fresh dispatch. That
dispatch reuses the same command ID and idempotency key.

[`run_fleet_pipeline`](../hephaestus/automation/pipeline/fleet_pipeline_runner.py)
connects one already-admitted implementation to the normal Coordinator,
WorkerPool, `AgentJob`, and stage callbacks. Its caller owns the controller client
and private worker attachment. The entry validates one direct issue, one worker,
one pass, Codex, configured pre-PR tests, and disabled discovery, advice, learning,
and model overrides. Normal Planning authenticates the sealed plan. Fleet
PlanReview reuses the authenticated plan reader and scope validation. The exact
body and intake revision must match the admitted attempt. The plan body comes
from the GitHub record, and its SHA-256 must equal `planSha256`.

In the local-source form, the existing source receipt and lane lock bind the
physical writer. Read-only discovery rejects dirty, changed, or retained
publication/rebase state. It does not prepare a new workspace, reserve a branch,
or rebase. A durable source obligation fences the single input attempt before its
controller command. Only the matching terminal result and confirmed disposal can
clear that obligation; uncertainty retains it. The controller continues to
validate the canonical task claim. The source obligation cannot replace that
claim or authorize recovery. The placement form keeps the same canonical claim
rule and has no local source obligation to clear.

Confirmed implementation output enters the normal configured test and controlled
publication callbacks. The existing deterministic commit-message fallback avoids
another provider turn. A created PR or required repair ends the local slice with
`new_admission_required`. Uncertain execution, publication, and cancellation end
with `reconciliation_required`. These non-passing local results preserve source
and external admission while releasing local queue capacity. They do not enter
ordinary retry or finished cleanup. Review and other model operations require a
new admission. Generic events omit the private final answer; retained output
continues through the authenticated reader. See the
[single-attempt runbook](fleet-worker.md#run-one-admitted-implementation-through-the-pipeline).

### Worker-owned pipeline stages

[`fleet.stage_contract`](../hephaestus/fleet/stage_contract.py) and
[ADR-0078](adr/0078-worker-owned-stage-execution.md) define
`hi/fleet/stage/v1` commands and `hi/fleet/stage-result/v1` results. One command
ID identifies one immutable intent, generation, workspace, base revision,
prompt reference, and digest. Planning and review results carry private result
references. Completed implementation results also carry the signed head,
branch, and pull request. The legacy job schemas and `validate_fleet_config`
keep their existing behavior. `FleetAttempt` uses controller reads for the
two-host stage route; one explicit compatibility flag retains its single-host
local-source form.

[ADR-0083](adr/0083-durable-two-host-stage-transport.md) adds the durable
`HEPHAESTUS_NATS_STAGE` object channel in
[`nats.stage_channel`](../hephaestus/nats/stage_channel.py). NATS stores bounded
private bodies under content-derived references. Publish uses first-write CAS
and a request ID for replay. Reads use explicit-ack pull consumers and verify the
complete digest before returning a body. Commands, results, GitHub, and Keystone
carry references and digests instead of prompt, plan, or findings bodies.

[`StageExecutor`](../hephaestus/automation/pipeline/stage_executor.py) runs on
the control host. It admits one command, dispatches `run-stage` through fleet
management, reconciles a terminal result by command ID, and verifies GitHub
head, base, closing reference, changed paths, and digests. Control alone records
planning intent, publishes reviews, applies implementation labels, and admits
merges. Its fleet-management path does not call the host-local associate-job
socket.

[`StageRunner`](../hephaestus/fleet/pipeline_stage_runner.py) runs on the worker. It
checks the claimed session, allocation, generation, and lease before workspace
effects. It preserves and classifies a dirty worktree, verifies the prompt
digest, runs one contained provider turn, and runs the configured tests.
Implementation publication preflights isolated-HOME signing, commits with
`git commit -s -S`, verifies the signed head before a scoped-credential push,
and creates the PR. A committed-but-unpushed recovery resumes publication
without another provider turn. It never arms auto-merge. Planning and review
return private result references; the review checkout is detached and read-only
on the worker.

An omitted planner timeout resolves after role-provider selection: 7200 seconds
for OpenCode and OpenCode2, and 1800 seconds for other providers. An explicit
value wins. The existing adaptive ladder remains for non-OpenCode providers.

The [opt-in cross-node canary](fleet-worker.md#cross-node-route-canary-opt-in)
checks recorded Host A/Host B transport, identity, GitHub, review, restart,
generation, and lease facts. It writes
`build/cross-node-canary/results.json`. A skipped or synthetic-record run is not
live two-host acceptance evidence.

[`fleet_session_output`](../hephaestus/fleet/session_output.py)
retains completed Codex command items under the private worker state directory.
The worker checks the session owner and current thread and turn before capture.
Immutable item files and an atomic capture manifest survive worker disposal.
They contain combined provider output, command metadata, and identity digests.
They do not enter the activity journal or Keystone events. The journal carries
only a Boolean failure flag if capture becomes unavailable.

The existing worker CLI has an `export-output` operation. It reads retained
records and writes one new private bundle with a byte digest. It requires a
stopped worker and holds the existing journal writer lock during export. It
does not use a socket or start a provider. The bundle states that capture is
incomplete: the Codex aggregate cannot prove separate stdout/stderr or complete
process output.
Odysseus can display an explicitly registered bundle after it verifies the
bytes and canonical owner. This operation does not grant task admission or
establish a review result. See [retained command output](fleet-worker.md#retained-command-output).

The [private socket CLI](../hephaestus/fleet/worker_cli.py) supplies
inventory, pending requests, and
[current file-change evidence](../hephaestus/fleet/request_evidence.py).
The evidence helper checks the current request, session, thread, turn, and item
before and after the provider read. Odysseus must bind an approval to those
identities and the displayed evidence. A response still requires an admitted
command and an immutable private response reference. The private read interface
does not dispatch a response or grant approval.

[`ContainedExecSupervisor`](../hephaestus/fleet/containment.py) is a
separate, journaled lifecycle boundary for one tool container per session.
[`PodmanEngine` and `LinuxKernel`](../hephaestus/fleet/podman.py) bind
the private engine context, immutable image and container IDs, workspace,
generation, resource limits, namespaces, and process identities. They must run
on the engine's Linux host. The supervisor records removal intent before it
removes the exact container. It confirms disposal only after the engine,
cgroup, and retained process identities show absence. A stopped stream or an
empty provider terminal list is insufficient. Uncertain observations retain the
lease and workspace exclusion.

On enforcing SELinux hosts, the Podman adapter uses the maintained
`container_userns_t` domain for the nested Codex filesystem sandbox. The existing
engine identity binds that selection. Engine inspection and kernel observation
must agree on the process domain and the private MCS relationship between each
observed process and the exclusive workspace. Missing or mismatched evidence
blocks attachment; unsupported domain selection has no fallback. Non-SELinux
hosts retain their existing path. The adapter does not install policy.
This domain permits additional namespace mount and PTY operations at the SELinux
layer. All existing capability, namespace, mount, network, and resource controls
remain required. Domain selection is not a containment-equivalence claim or
runtime qualification. The [worker contract](fleet-worker.md#contained-exec-server-supervisor)
defines the checks and remaining bounded startup gate.

The private [`AttachmentEndpoint`](../hephaestus/fleet/attachment.py)
connects provider program transport to one retained supervisor lease. Its client
sends only the immutable binding, then forwards bounded process streams. The
endpoint completes supervisor engine and kernel checks before exposing the
stream. An operation lock serializes supervisor journal access across attachment
threads. Detachment retains the lease and its workspace reservation.
[`EnvironmentRegistry`](../hephaestus/fleet/environments.py) supplies
immutable remote-only selection and the private attachment command. It rejects
missing supervisor bindings and checks worker, session, execution, and generation
ownership on every selection. It verifies those declared fields against the
canonical lease document and the endpoint's immutable digest before writing
configuration. The worker retains host paths in its journal and
uses `/workspace` for contained cwd, roots, filesystem grants, and tool storage.
The registry checks private socket directories against all configured workspaces;
the supervisor persists declared private roots and checks future mounts and
unresolved leases against them. Metadata alone cannot prove containment.

[`ContainedRuntime`](../hephaestus/fleet/runtime.py) is the local
startup and shutdown owner for this fixed resource set. The CLI selects it
with an optional private `--contained-config` file. It checks retained worker
ownership and the complete assignment inventory, prepares inert leases, and
serves the attachment endpoints before starting the selected provider. A complete
unchanged inventory of unstarted leases retains its identities across restart.
Active, uncertain, partial, or changed inventories require reconciliation.
The configuration has no task or command authority.

The `v2` configuration resolves the installed host launcher to its native Codex
executable, measures both, and requires the same version. It creates a private
`<stateRoot>/<agentId>` home and binds that home, the native installation, and
the named configuration and credential files into one agent container. The
agent home is writable. Selected provider files and the installation are
read-only. The runtime rejects global session, history, and log material and
mounts only the files that `config.toml` names. The container has outbound
`slirp4netns` networking for Comet and GitHub, no published ports, a read-only
root, dropped capabilities, no-new-privileges, and the launcher UID/GID.
One agent owns one container and the worker capacity remains one. The provider
container is retained for the worker session. The private job-result path accepts
two mutually exclusive lifecycle records. A disposable `v1` tool container
supplies confirmed disposal evidence. A retained `v2` provider container supplies
separate provider-retention evidence and a null disposal field. Retention does
not claim container disposal.

One fresh Linux session can pass the local execution check when worker capacity
is one. Before `thread/start`, the worker checks the assignment against the
fixed registry and the supervisor's immutable lease. The supervisor observes
the engine, container policy, protected roots, and stopped `created` boundary.
The attachment owns activation. The startup RPC runs without the supervisor
lock so that activation can acquire it. After the reply, the worker journals
the provider thread identity and checks the active boundary before reporting
readiness. Startup does not start a model turn.

Before input, steering, or an approval response, the worker checks the current
registry and owned active boundary again. The supervisor observes the running
container and current kernel state against the retained boot, container, and
cgroup identities. Observation does not create, attach, or remove a container.
A failed check returns its specific cause and keeps a previously reserved
session non-ready. Known provider identities and reservations remain in the
journal. Command replay returns the retained receipt without another effect.

The runtime closes the provider and attachment streams with finite waits. It
attempts all acquired local cleanup after a partial failure. A live endpoint
thread or failed engine attachment cleanup keeps the supervisor journal writer
owned. Cleanup can be retried for those local resources. This does not retry
container creation, attachment, or removal. Containers and workspaces remain
reserved until the existing causal disposal path confirms their release.

For a worker with a fixed environment registry, cancellation also requires the
matching `ContainedExecSupervisor`. The worker checks the immutable lease before
disposal, verifies the supervisor's causal disposal receipt, and retains a private
receipt reference before releasing its session reservation. An uncertain removal
is reconciled through observation; it is not submitted again. Provider terminal
cleanup alone cannot publish the `backgroundCleanup: confirmed_empty` marker.
The journal, inventory, and activity events use that marker only when complete
contained cleanup is confirmed. Provider-only cleanup and outcomes stay private.
An interrupted contained session retains its lease and reservation and reports
`unknown` until reconciliation. The controller keeps that interruption pending;
this change does not establish an interrupt/resume recovery path. An interactive
completed turn retains its container. An explicitly associated terminal job
instead confirms disposal before producing its private result. Both paths keep
the canonical issue claim; neither completes the issue.

Native macOS and Linux without a verified owned boundary remain disabled by
[`fleet_isolation`](../hephaestus/fleet/isolation.py).
Capacity above one and cold resume remain unsupported. Deployment must still
demonstrate restricted startup and ordinary model/tool routing with the installed
provider, selected authentication, and its actual engine and kernel. Deterministic
protocol tests do not supply that evidence. Keep the existing sandbox policy
and disabled local fallback. The [Fleet worker design and runbook](fleet-worker.md)
records the supported contracts, bounded probes, and remaining gates.

### Factory mesh worker

[`factory_contract`](../hephaestus/fleet/factory_contract.py),
[`factory_client`](../hephaestus/fleet/factory_client.py),
[`factory_supervisor`](../hephaestus/fleet/factory_supervisor.py), and
[`factory_runner`](../hephaestus/fleet/factory_runner.py) supply one long-lived
worker for the Agamemnon factory contract. The worker subscribes to one
role-addressed `hi.myrmidon` subject in the `homeric-myrmidon` stream. It claims
one admitted generation through the Agamemnon HTTP API and renews the lease
during the agent turn.

Each stage attempt and each review round uses a new agent session key. The
runner posts research and plan artifacts as issue comments, verifies pull
request heads and merge commits on GitHub, and applies the deterministic
low-risk merge policy. A high-risk change pauses on a clarification question
for a human merge. The worker acknowledges a delivery only after Agamemnon has
the terminal artifact, verdict, or merge receipt.

The worker has no ambient environment reads. The operator supplies the token
file path and all transport options. The [factory worker runbook](factory-worker.md)
defines the command, payloads, merge policy, and deployment limits. Agamemnon
remains the only scheduling authority.

### Transferable build source

[`snapshot`](../hephaestus/fleet/snapshot.py) supplies optional
Python export, verification, and checked restore for eligible working source.
It uses supported bounded capture bindings from `hephaestus.git.snapshot` and keeps
the existing recovery API and its three-digest contract. Snapshot-specific
policy rejects unsupported files, unsafe Git configuration, and unavailable
capabilities before capture. One deadline covers the complete operation.

The caller retains exclusive source and private construction leases. Export
produces a deterministic manifest and archive with a six-field commitment.
Verification checks actual bytes without creating files. Restore creates only
a new private tree and checks its bytes and modes before returning. Failure
preserves caller data and uncertain cleanup ownership. These operations do not
register work or grant build authority.

The [source snapshot runbook](fleet-snapshots.md) defines the regular-file
profile, explicit policy, format, limits, and caller sequence. Controller
grants, build execution, result publication, and runtime acceptance remain
separate gates. A future optional Fleet MCP adapter is separate consuming
work; snapshot operation has no MCP runtime dependency.

### Private retained build logs

The separate
[`BuildArtifactServer`](../hephaestus/fleet/build_artifact_server.py)
serves terminal build output over authenticated loopback HTTPS. Agamemnon
retains work admission and durable decisions. Odysseus reads logs through
Agamemnon. This service does not change the worker socket, metrics interface,
or execution gates.

[`ArtifactCatalog`](../hephaestus/fleet/build_artifacts.py) loads
explicit private registrations before the listener starts. Each registration
pins the receipt, complete identity, admitted build attempt, worker allocation
and generation, snapshot, and terminal log commitment. The loader checks fixed
member bytes and retains an immutable historical view in memory. HTTP requests
cannot select a file path, add a registration, or change that view.

Pages use the existing `hi/fleet/build-logs/v1` schema and UTF-8 byte cursors.
The service always reports `truncated=true` because the current producer
receipt does not prove complete original capture. `complete` means retained
EOF. A log read does not verify current source, prove cleanup, or set
`collectionVerified`.

The [private build-log runbook](fleet-build-artifacts.md) specifies file
ownership, explicit TLS trust, bearer delivery, bounded operation, and restart.
Producer registration and actual Agamemnon-to-service deployment remain
separate gates. Keep controller log reads disabled until those gates pass.
