# ADR-0081: Bounded planning reserve and fair source lookahead

- Status: Accepted
- Date: 2026-12-09
- Tracks: #3867

## Context

[ADR-0006](0006-queue-based-in-process-automation-pipeline.md) established one
coordinator and bounded stage queues. The global live-work window later added a
single permit bound across those queues. A full window of implementation work
could then prevent planning from entering the pipeline. Source admission also
stopped before classification at that bound. A later planning candidate behind
ordinary issues could remain undiscovered while implementation work continued.

Increasing every queue or the worker pool would weaken the execution bound.
Classifying an unbounded source lookahead would replace queue growth with an
unbounded spill buffer. The design must give planning a bounded admission path,
preserve dependency and file-overlap controls, and keep ordinary source order.
It must also retain process-local source work until admission without creating
a durable queue or a second recovery authority.

## Decision

### One planning-only permit

Let `C = max(1, parallel_repos × max_workers)`. Keep every stage queue, the
completion queue, the main worker pool, main in-flight execution, and per-repo
execution bounded by `C`. Permit one additional new main-lane item only when
its target is `planning`. Reject every other new main-lane item at `C` and every
new item at `C + 1`.

The permit stays with the item through queue leases, execution, timers, and
handoffs. Terminal release follows the existing permit contract. Leaving
`planning` does not create another permit or increase execution capacity.

### Persistent stage arbitration

Keep the downstream `_DRAIN_ORDER` from ADR-0006. At the implementation drain
point, arbitrate between `planning` and `implementation`. Prefer the stage
opposite the last actual successful dispatch. Use the other stage when the
preferred stage is empty or cannot dispatch. Update the stored stage only after
a dispatch. Dependency deferral, file-overlap deferral, an empty queue, and
execution admission failure do not consume a turn.

The implementation selector retains dependency topology and file-overlap
authority. Planning uses the normal queue claim, admission, lease, and dispatch
path. Fair arbitration bounds each stage's attempts by its queue depth at entry
to that arbitration. A delay-less retry cannot dispatch again from fair
arbitration or the later planning drain until the next outer tick, so persistent
retries cannot starve later stages or sources. Other immediate fail-back work
remains eligible within the bounded drains. The later planning drain remains
available for planning fail-back work.

```text
ordinary main work <= C ───────────────┐
                                      ├─> bounded queues and C workers
one new PLANNING item above C ────────┘          │
                                                 v
                              last actual dispatch selects next turn
                              PLANNING <────> IMPLEMENTATION
                                                 │
                     empty or blocked stage does not consume a turn

at C: source ──> bounded ordinary deferred FIFO (at most C + 1 per source)
         └────> bounded PLANNING probe ──> the one planning reserve
```

### Bounded source lookahead and deferred FIFO

Direct issue sources and active repository issue sources each own a deferred
FIFO of at most `C + 1` classified ordinary main-lane items. At `C`, a source
can classify at most `C + 1` new rows in one tick when the FIFO and planning
reserve have capacity. It defers ordinary items and stops after one planning
admission. A full FIFO, source blockage, source exhaustion, or budget
exhaustion also stops the probe. At `C + 1`, the source classifies no new rows.

On capacity return, retry eligible deferred ordinary items before new ordinary
classification. Preserve their FIFO order. Keep overlap-blocked items deferred,
and allow later planning work to bypass them. Advance the raw cursor only
after admission, deferral, or confirmed duplicate removal. Discard a confirmed
duplicate deferred record without reclassification and continue the FIFO scan.
Preserve a direct plan-read error with its record and use the existing timer
retry after admission.

Auxiliary and terminal entries keep their existing routing. Explicit PR source
behavior does not change. A source remains active until its raw input and
deferred FIFO are empty. Idle detection and loop reseeding therefore cannot
discard or duplicate deferred work. These records remain in memory; GitHub
remains the recovery source.

### Optional provider warning

Add `--provider-max-concurrency N` as a positive optional CLI setting. After
role resolution and configuration validation, warn once when `C > N`. Include
`C`, `N`, the sorted unique providers selected for active roles, and advice to
lower `--max-workers` or `--parallel-repos`. Apply the same conservative
comparison to mixed providers. The option does not enforce a provider limit
and emits no warning when omitted or when `C <= N`.

## Alternatives considered

- **Use drain-only fairness without the planning reserve.** Rejected because a
  full ordinary work window can leave no planning item for arbitration to
  dispatch. Fair queue draining alone cannot create planning admission
  capacity.
- **Use admission-only fairness without persistent stage arbitration.** Rejected
  because the reserve lets one planner enter but does not prevent
  implementation work from consuming every later execution opportunity.
- **Pair implementation-first dispatches within each tick.** Rejected because a
  fixed implementation-first pair does not retain the last actual dispatch
  across ticks. Persistent alternating turns avoid systematic preference when
  one stage is empty or blocked.
- **Stop at one blocked pending candidate without source lookahead.** Rejected
  because an ordinary item at the capacity bound could hide a later planning
  candidate indefinitely. A bounded deferred FIFO discovers that candidate
  without unbounded source state.
- **Use adaptive provider congestion control.** Rejected for this change because
  provider-specific telemetry and enforcement need a separate contract. The
  optional static bound supplies one conservative warning without changing
  admission or execution capacity.
- **Increase all queue and worker capacities.** Rejected because it increases
  execution concurrency and resource use instead of creating a bounded
  planning admission path.
- **Give planning an unbounded queue or source spill list.** Rejected because
  it moves unbounded growth outside the global work window.
- **Always drain planning before implementation.** Rejected because permanent
  priority can starve implementation and would replace the established drain
  order. Persistent turns after actual dispatch bound starvation in both
  directions.
- **Change the global drain order or bypass implementation admission.**
  Rejected because dependency topology, overlap serialization, queue leases,
  and execution capacity remain necessary safety controls.
- **Persist deferred source records.** Rejected for this change. The records
  are bounded process-local lookahead state. Existing GitHub reconstruction
  remains the recovery contract, so no queue migration is necessary.
- **Enforce the optional provider value as a hard cap.** Rejected because one
  integer cannot safely divide capacity among mixed providers. The warning
  exposes the configuration risk without changing admission.

## Consequences

Planning can enter while ordinary work occupies all `C` execution slots, and
persistent arbitration prevents either planning or implementation from
monopolizing later dispatches. Total live main-lane work can reach `C + 1`, but
execution and each stage queue remain bounded by `C`.

Direct issue and repository sources hold bounded classified state. Deferred
FIFO retry, duplicate removal, and source-retention rules prevent repeated
classification and preserve eligible ordinary order. Operators receive a
conservative warning when the selected work window exceeds their provider
concurrency value.

Focused behavior tests cover reserve admission and release, cross-tick stage
fairness, delay-less retry bounds, empty and blocked peer stages, direct and
repository lookahead, deferred FIFO order with real file-overlap claims,
duplicate removal, plan-read retry, source completion, and provider warning
boundaries.

### Rollback

Stop old and new coordinators before cutover or rollback. Do not run both
owners against the same state directory. Review in-flight effects, local
commits, worktrees, and current journals before replay. Revert the reserve,
arbitration, source-lookahead, and optional provider-warning code and remove
the optional configuration field. Deferred records have no persistent
representation, so rollback needs no data migration. Code restoration alone
does not prove that replay is safe.
