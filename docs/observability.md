# Observability: metrics, alerts, and SLOs

This document defines the monitoring surface for the queue-based automation
pipeline (`hephaestus.automation.pipeline`): the metrics it exports, the alert
rules it evaluates, the Service Level Objectives (SLOs) those metrics measure,
and who owns responding to a fired alert.

It closes the Section 9 audit finding (issue #2153): the pipeline already emits
structured JSONL diagnostic events and serves a local `/metrics` + `/health` endpoint, but
job outcomes and stall state were not exported, and no document defined the
metric catalog, alert ownership, or SLOs.

The metric and alert names below must stay in sync with the code by hand. Every
`hephaestus_*` metric emitted by
`hephaestus/automation/pipeline/coordinator_runtime.py`,
`hephaestus/automation/observability.py`, or
`hephaestus/observability/metrics.py` and every alert rule defined in
`hephaestus/observability/alerts.py` must appear here. The drift guard that once
enforced this catalog was removed with the non-core-library test re-scope, so a
reviewer must compare this catalog with those modules when either changes.

## Enabling monitoring

Observability is **opt-in** and loopback-only. The base `import hephaestus`
surface never pulls the metrics stack; the socket, registry, and alert tracker
are constructed only when a metrics port is configured.

- **Enable it** by passing `--metrics-port PORT` to the automation loop
  (`hephaestus.automation.loop_runner`), or by setting
  `PipelineConfig.metrics_port` directly. `0` (the default) disables it.
- **`/metrics`** serves the Prometheus text exposition of every gauge and
  counter in the catalog below. The server binds a literal loopback address
  only (`hephaestus/observability/server.py`); it rejects any non-loopback
  host, so the unauthenticated diagnostic endpoint is never exposed off-host.
- **`/health`** is the coordinator readiness endpoint. Its snapshot also carries
  `queue_depths`, `queue_capacities`, and `saturated_queues`. A valid response
  always has a top-level `status`: `ok` returns HTTP 200, while `degraded`,
  `stopping`, and `error` return HTTP 503. Missing, non-string, or unknown
  provider statuses and provider failures are normalized to
  `{"status": "error"}` with HTTP 503. Valid provider snapshots retain their
  existing lifecycle fields.
- **Structured event log (JSONL).** When a loop runs, the coordinator can append
  a best-effort JSONL diagnostic log (default:
  `<node-local-runtime-root>/hephaestus-<effective-user-id>/.hephaestus-diagnostics/<projects-root-name>/pipeline-events-<timestamp>-<pid>.jsonl`,
  set via `PipelineConfig.event_log_path`). The node-local runtime root is
  `XDG_RUNTIME_DIR`, then `/run/user/<uid>`, then `/dev/shm` on Linux. On
  macOS it is `os.confstr(65537)`. The code does not read `TMPDIR`.
  Metrics-snapshot records have a
  minimum interval of 30 seconds. Use `--event-log-snapshot-interval-s` or
  `PipelineConfig.snapshot_min_interval_s` to set a different positive interval.
  Changes to `stalled_ticks` do not bypass this interval. After 5 seconds with
  no active pipeline work, the idle gate stops snapshot records. Use
  `--event-log-snapshot-idle-grace-s` or `PipelineConfig.snapshot_idle_grace_s`
  to set the grace period; `0` disables this gate. Gauges and alert evaluation
  continue on every tick during snapshot suppression. Activity resumes snapshot
  recording, subject to the minimum interval. Every alert transition appends an
  `alert_fired` or `alert_resolved` record carrying the alert `name`,
  `severity`, and `message`. Local JSONL and the in-memory event window are
  diagnostic only. The loop rejects a directory below the resolved projects
  root or in a Git worktree. `--diagnostics-dir PATH` replaces the default root
  with one absolute operator directory. If no location is safe or available,
  the loop disables the optional event log. The loop accepts only diagnostic
  directories that the effective user owns with mode `0700`. It opens each
  directory component relative to a held descriptor and does not follow
  symlinks in the managed subtree. It keeps the descriptor for the complete run.
  Event writes and retention use that descriptor. The loop creates event-log
  files with mode `0600`.

  The run claim follows the root posture. A node-local root uses a blocking
  advisory lock on the per-run sidecar. A root that the mount probe cannot prove
  local uses an exclusive create (`O_EXCL`) and takes no advisory lock there.
  A macOS root is therefore treated as shared and takes no lock. The mount probe
  reads `/proc/self/mountinfo` on Linux and matches a known-local filesystem
  set. An unknown filesystem or a failed probe fails closed to the
  exclusive-create posture. `--diagnostics-dir` help text states that a shared
  path is unsupported.

  This policy keeps pre-intake files outside repository clone destinations and
  registered worktrees, and keeps the run lock off shared storage. It does not
  require write access to the projects-root
  parent. A write failure disables further
  JSONL writes without changing routing, and restart always reconstructs from GitHub labels,
  comments, and PR state rather than this file. These are useful lines to cite
  when escalating, not a durable authority.

  The default path does not move diagnostics that already exist in registered
  worktrees or in the old home directory. Archive or reconcile those files with
  the recovery procedure before the next intake run.

  The automation-loop wrapper retains inactive event logs for 30 days and caps
  the recognized set at 100 files by default. Operators can override these
  limits with `--event-log-retention-days` and `--event-log-retention-count`; `0`
  disables the corresponding limit. Age and count passes skip a log whose
  sidecar names a live process, and they remove the stale sidecar with the log.
  A separate pass removes a sidecar-shaped file with no matching log whose
  process identifier is dead; it never removes the current sidecar or the
  retention-lock name. A live claim may temporarily keep the directory above
  the count cap. Clean exit unlinks the run sidecar after lock release.
  `--dry-run` reports prospective removals without deleting them. Cleanup
  failures are warnings and never change pipeline routing or exit status.

## Agent-phase heartbeats

Event-log silence alone is not stall evidence. A provider can do work without
writing a log record. The coordinator writes an `agent_heartbeat` event for
each active main-lane agent job, independently of `implementer_progress`
checkpoints and the existing `pipeline_stalled` alert. Those two existing
signals keep their current meanings.

The first heartbeat is due when agent execution starts. Later heartbeats use a
fixed 60-second interval. Emission is best effort: a busy coordinator can write
a heartbeat late. A delayed observation writes one current heartbeat and
schedules the next interval from that observation. It does not write catch-up
records. Event-log write failures do not change pipeline routing.

Each record contains the item key and a payload with the stage, provider,
elapsed agent-phase seconds, and current process ID. For example:

```json
{"ts": 1786040400.0, "event": "agent_heartbeat", "fields": ["org/repo#3871", {"stage": "implementation", "provider": "claude", "elapsed_s": 60.0, "pid": 4321}]}
```

The `pid` field is `null` before child-process creation and for external Codex
adapter and Fleet execution. For an ordinary provider child,
`hephaestus.utils.subprocess_registry.process_alive(pid)` supplies a separate
process-existence check. It calls `os.kill(pid, 0)`. It returns `True` when the
call succeeds or raises `PermissionError`, and `False` only for
`ProcessLookupError`. It rejects a nonpositive PID before the call and
propagates other `OSError` exceptions.

Use this supervisor procedure when agent output is quiet:

1. Find two or more `agent_heartbeat` records for the same item key across more
   than one 60-second interval. Confirm that `elapsed_s` increases. Allow for
   best-effort scheduling delays.
2. Treat advancing heartbeats as evidence that the coordinator and agent phase
   remain live. Do not treat quiet logs or missing `implementer_progress`
   records as sufficient evidence for a restart or kill.
3. When `pid` is an integer, use `process_alive(pid)` as an additional check.
   When it is `null`, use the current heartbeats and the external executor's
   own health information.
4. If heartbeats stop across the expected intervals, inspect the coordinator,
   worker, and event-log health before intervention. If heartbeats advance but
   the item makes no useful progress, inspect its stage, provider output,
   GitHub state, and pull-request state.

A heartbeat does not prove useful work. A PID can be reused after process exit,
and an unreaped zombie can pass `process_alive`. Use stage, GitHub, and
pull-request evidence to assess progress. Do not use `process_alive` or a
heartbeat as the only restart or termination signal.

  Size rotation keeps the active log and three rotated siblings by default. Use
  `--event-log-max-bytes` to set the active-file rotation threshold and
  `--event-log-keep-rotated` to set the sibling count. Their defaults are 50 MiB
  and 3. A zero threshold disables rotation; a zero count retains no rotated
  siblings. These limits apply to bound and transient event-log handles.

  `--event-log-delete-on-exit` opts in to deletion after a successful run. It
  removes the active JSONL file, its strict rotated siblings, and its sidecar
  lock. A failed or interrupted run preserves the active log. Without this
  option, clean exit preserves the active log and applies normal retention.
  `--dry-run` reports the selected paths without deleting them. Deletion
  failures are warnings and do not change the run result.

The alert queue-depth threshold is configurable via
`PipelineConfig.alert_queue_depth_threshold` (default `100`). It is a percentage
of each stage queue's bounded capacity, not an absolute count, so `100` alerts
only at a full ready backlog and `0` alerts on any non-empty backlog. The stall
threshold defaults to `3`, matching the coordinator's own
`_STALL_TICKS_BEFORE_RETRY`.

### `/health` compatibility and rollout

The HTTP status change is intentionally incompatible with consumers that
assumed `/health` always returned HTTP 200. Before deploying this change,
configure readiness consumers to require both HTTP 200 and `status: ok`.
Liveness consumers must use a successful TCP connection or treat any completed
local HTTP response, including HTTP 503, as proof that the diagnostic server is
live; `/health` HTTP 200 now means ready, not merely live.

Roll out consumer changes before the server change. If a consumer cannot handle
the new HTTP 503 responses, roll back to the preceding Hephaestus release. No
state, payload-field, or configuration migration is required.

## Metrics

All metrics are namespaced `hephaestus_`. Gauges reflect the latest tick's
value; counters accumulate over the coordinator process lifetime. Source column
points at the emission chokepoint in `coordinator_runtime.py`. Review-panel and
review-coverage counters are emitted by `hephaestus/automation/observability.py`
through the same registry when the stage context supplies a metrics accessor.
Their labels carry only bounded stage, slot, decision, reason, outcome, site,
result, and failure-class values. They never carry review text, prompts, thread
bodies, diff content, tokens, or secrets. An invalid label value is ignored with
a warning and does not stop a review round.

| Metric | Type | Labels and allowed values | Series cap | Meaning |
| --- | --- | --- | ---: | --- |
| `hephaestus_pipeline_queue_depth` | gauge | `stage`: `repo`, `planning`, `plan_review`, `implementation`, `pr_review`, `merge_wait`, `learning`, `finished` | 8 | Queued work items waiting in each stage queue. |
| `hephaestus_pipeline_inflight_jobs` | gauge | — | 1 | Jobs currently owned by both worker pools. |
| `hephaestus_pipeline_lane_queue_depth` | gauge | `lane`: `main`, `auxiliary` | 2 | Queued work items partitioned by worker lane. |
| `hephaestus_pipeline_lane_inflight_jobs` | gauge | `lane`: `main`, `auxiliary` | 2 | In-flight jobs partitioned by worker lane. |
| `hephaestus_pipeline_inflight_per_repo` | gauge | `repo`: open repository names | 100 | Main-lane in-flight jobs partitioned by repository. Use the lane gauges for auxiliary work. |
| `hephaestus_pipeline_loops_total` | gauge | — | 1 | Reseed passes run by this coordinator process. |
| `hephaestus_pipeline_stalled_ticks` | gauge | — | 1 | Consecutive drain ticks without pipeline progress. |
| `hephaestus_circuit_breaker_state` | gauge | `name`: open breaker names; `state`: `closed`, `open`, `half_open` | 100 | Circuit-breaker lifecycle state (the active state has value `1`, others `0`). |
| `hephaestus_pipeline_alert_active` | gauge | `name`: `circuit_breaker_open`, `queue_depth_exceeds`, `queue_saturated`, `pipeline_stalled` | 4 | Whether a named alert condition is currently active (`1`) or resolved (`0`). |
| `hephaestus_pipeline_jobs_total` | counter | `stage`: `repo`, `planning`, `plan_review`, `implementation`, `pr_review`, `merge_wait`, `learning`, `finished`; `outcome`: `ok`, `failed`, `interrupted` | 24 | Completed jobs by stage and outcome. |
| `hephaestus_pipeline_agent_job_seconds_total` | counter | — | 1 | Cumulative agent-job wall-clock seconds (negative durations clamped to `0`). |
| `hephaestus_pipeline_auxiliary_job_seconds_total` | counter | — | 1 | Cumulative host-learning and cleanup wall-clock seconds. |
| `hephaestus_review_panel_round_start_total` | counter | `stage`: `plan-review`, `pr-review`; `source`: `fresh`, `resume` | 4 | Review-panel rounds started by stage and source. |
| `hephaestus_review_panel_round_complete_total` | counter | `stage`: `plan-review`, `pr-review` | 2 | Completed review-panel rounds by stage. |
| `hephaestus_review_panel_round_cancel_total` | counter | `stage`: `plan-review`, `pr-review` | 2 | Cancelled review-panel rounds by stage. |
| `hephaestus_review_panel_participant_success_total` | counter | `stage`: `plan-review`, `pr-review`; `slot`: `slot-0`, `slot-1`, `slot-2`, `slot-3` | 8 | Successful reviewer slots by stage. |
| `hephaestus_review_panel_participant_failure_total` | counter | `stage`: `plan-review`, `pr-review`; `slot`: `slot-0`, `slot-1`, `slot-2`, `slot-3`; `failure_class`: 12 bounded classes | 96 | Failed reviewer slots by stage, slot, and failure class. |
| `hephaestus_review_panel_participant_retry_total` | counter | `stage`: `plan-review`, `pr-review`; `slot`: `slot-0`, `slot-1`, `slot-2`, `slot-3` | 8 | Authorized reviewer-slot retries by stage and slot. |
| `hephaestus_review_panel_aggregation_success_total` | counter | `stage`: `plan-review`, `pr-review` | 2 | Successful aggregations by stage. |
| `hephaestus_review_panel_aggregation_failure_total` | counter | `stage`: `plan-review`, `pr-review`; `failure_class`: 12 bounded classes | 24 | Failed aggregations by stage and failure class. |
| `hephaestus_review_panel_deadline_expiry_total` | counter | `stage`: `plan-review`, `pr-review` | 2 | Expired review-panel round deadlines by stage. |
| `hephaestus_review_panel_publication_total` | counter | `stage`: `plan-review`, `pr-review`; `result`: `ok`, `failed` | 4 | Host review publication results by stage. |
| `hephaestus_review_coverage_decision_total` | counter | `decision`: `unchanged`, `delta`, `base_interaction`; `reason`: 4 reachable `(decision, reason)` pairs | 4 | Reuse-capable coverage decisions by kind and reason. |
| `hephaestus_review_coverage_full_fallback_total` | counter | `reason`: 6 full-review reasons | 6 | Conservative full-review fallbacks by reason. |
| `hephaestus_review_coverage_uncovered_total` | counter | `site`: `gate`, `merge_admission`; `reason`: 3 reachable `(site, reason)` pairs (2 gate fail-closed, 1 merge-admission) | 6 | Uncovered-content admission refusals without a coverage decision, or at merge admission, by site and reason. |
| `hephaestus_review_recovery_total` | counter | `stage`: `plan-review`, `pr-review`; `outcome`: `compatible`, `incompatible` | 4 | Review-panel state recoveries by stage and outcome. |
| `hephaestus_metrics_series_overflow_total` | counter | `family`: overflowing registered metric-family name | one per overflowing family | New metric-series updates discarded after a family cap. |

The bounded review `failure_class` values are `agent_error`,
`agent_job_failed`, `timeout`, `provider_unavailable`, `empty_output`,
`empty_aggregate`, `invalid_request`, `aggregate_input_exceeded`,
`aggregate_output_too_large`, `invalid_verdict`, `deadline_exceeded`, and
`other`. The bounded coverage `reason` values are the six full-review reasons
from `review_coverage.py`, its two unchanged reasons, its one base-interaction
reason, its delta reason, the two gate fail-closed reasons, and the merge
admission fallback reason: 13 values in total. An invalid review metric label
is a warning no-op.

Each review event counts once. A coverage decision counts in the decision or
full-fallback family; the matching gate refusal counts as uncovered only when
no decision exists (a missing snapshot or a failed evaluation). A deadline
expiry also records a participant or aggregation failure with
`failure_class="deadline_exceeded"`. A host publication counts one result: `ok`
on success, or `failed` when its retry budget is exhausted. Dedup markers on
the work item limit panel emissions for one round identity: one round start,
one compatible recovery, one incompatible recovery per distinct cause, one
cancellation, and one completion while the markers remain. Repeated resumes,
identical incompatible retries, and re-entered completion or cancel paths do
not increase those counters.

Every metric family has a cap. The registry default is 100 series, while
pipeline families above use the smaller explicit caps shown here. An admitted
label tuple remains updateable; a new tuple after the cap is dropped without
evicting an existing tuple or failing its producer. The overflow counter is
absent until the first rejected update, then exposes one series per overflowing
family. Independently of tuple cardinality, each label value is limited to
1,024 bytes after Prometheus escaping and UTF-8 encoding. Oversized values are
rejected before either a finite allowed-value domain or a metric sample can
retain them. Low-cardinality families retain their existing exposition format.

## Alerts

Alert rules read **only** live coordinator snapshot data — there are no
speculative rules. `hephaestus/observability/alerts.py` evaluates the current
snapshot each tick, and `AlertTracker` emits a diagnostic transition (an
`alert_fired` / `alert_resolved` JSONL event and an update to
`hephaestus_pipeline_alert_active`) only when a condition changes state, so a
persistent degradation never produces repeated event spam.

| Alert | Severity | Condition | Owner | Runbook |
| --- | --- | --- | --- | --- |
| `circuit_breaker_open` | critical | Any circuit breaker in the snapshot reports `state == "open"`. | repository maintainer | [`docs/runbooks/automation-loop-crash.md`](runbooks/automation-loop-crash.md) |
| `queue_depth_exceeds` | warning | Any stage queue's ready backlog reaches `alert_queue_depth_threshold` percent of that queue's bounded capacity (default `100`). Full queues are ordinary backpressure, not a completion fault. | repository maintainer | [`docs/runbooks/queue-saturation.md`](runbooks/queue-saturation.md) |
| `queue_saturated` | critical | Any stage queue holds its full occupancy, or the completion queue latch is set (`saturated_queues` contains `completion`). A completion latch is a fatal internal fault. | repository maintainer | [`docs/runbooks/queue-saturation.md`](runbooks/queue-saturation.md) |
| `pipeline_stalled` | warning | `stalled_ticks` reaches the stall threshold (default `3`) — drain ticks with no progress. | repository maintainer | [`docs/runbooks/ci-driver-stall.md`](runbooks/ci-driver-stall.md) |

## SLOs

Each SLO names the metric that measures it, so compliance is checked against
real exported data rather than intent. Targets are per automation run.

| SLO | Target | Measured by |
| --- | --- | --- |
| Pipeline readiness | `/health` returns HTTP 200 with `status: ok` for ≥ 99% of ticks during a run. | `/health` HTTP status and snapshot `status` field. |
| Stall budget | `hephaestus_pipeline_stalled_ticks` < 3 for ≥ 99% of ticks. | `hephaestus_pipeline_stalled_ticks` gauge. |
| Queue depth | `hephaestus_pipeline_queue_depth` stays below the configured percentage of each queue's capacity for ≥ 99% of ticks. | `hephaestus_pipeline_queue_depth` gauge. |
| Agent job success rate | `hephaestus_pipeline_jobs_total{outcome="ok"}` / total completed jobs ≥ 90% per run. | `hephaestus_pipeline_jobs_total` counter. |
| Breaker budget | `circuit_breaker_open` fires ≤ 1 time per run. | `hephaestus_pipeline_alert_active{name="circuit_breaker_open"}` gauge / `alert_fired` events. |

These are **targets**, not committed measurements. Their ongoing measurement
happens operationally against the scrape endpoint below; this document defines
what "healthy" means, and source review keeps the definitions honest against the
code.

## GitHub read cache

The automation loop can cache GitHub GraphQL read results on local disk. The
cache reduces duplicate reads that consume the shared GitHub API rate budget.

The cache is disabled by default: the time-to-live (TTL) is `0`. Use
`--gh-cache-ttl <seconds>` to enable it. A positive value sets the entry
lifetime. A starting value of `3600` seconds is recommended. Two more options
control the store:

- `--gh-cache-max-entries <count>`: the maximum number of cached entries.
- `--gh-cache-dir <path>`: the store location (default
  `build/.issue_implementer/gh-read-cache/`). The loop creates the directory
  with owner-only permissions (`0700`); entry files use `0600`. All loop
  processes for one repository share the store.

Safety posture:

- The cache serves only the allow-listed read operations. Mutations and label
  writes always go to GitHub.
- Each label write invalidates the entries for its repository.
- Each GraphQL mutation invalidates the entries for the whole token scope. The
  mutation carries no repository variable, so it cannot name one repository.
- The exact-head review binding and the first-publication state reads bypass
  the cache. `reviewedPrState`, `issueComments`, `BatchIssueComments`, and
  `issueCommentIds` always run upstream.
- The cache key includes a hash of the token, so two tokens never share an
  entry.

The coordinator writes one `gh_read_cache_stats` event to the JSONL event log
for each run-loop poll cycle. The event fields are `hits`, `misses`,
`bypasses`, `evictions`, `entries`, and `ttl_seconds`.

To measure the effect on the rate budget, run
`gh api rate_limit --jq '.resources.graphql'` before and after a loop run. The
remaining points decrease more slowly as `hits` grows.

## Ownership and escalation

This is a single-maintainer project. The owner of every alert is the
repository maintainer (`mvillmow`); escalation is a GitHub issue.

**Response expectation by severity:**

- **critical** (`circuit_breaker_open`, `queue_saturated`): investigate within
  the same working session/day. A stuck-open breaker halts progress for the
  affected dependency, and a completion-queue latch stops the run.
- **warning** (`queue_depth_exceeds`, `pipeline_stalled`): review by the next
  automation run; these signal degraded throughput, not a hard stop.

**Escalation path:** file a GitHub issue that references the fired alert `name`
and quotes the corresponding `alert_fired` line from the JSONL event log (see
[Enabling monitoring](#enabling-monitoring)), then follow the runbook linked in
the [Alerts](#alerts) table for that alert.

**Ecosystem collection (Argus).** Argus is the ecosystem's monitoring repo. The
pipeline's `/metrics` endpoint binds loopback only, so an Argus Prometheus
scraper must run on the same host and target `127.0.0.1`:

```yaml
scrape_configs:
  - job_name: hephaestus-automation
    metrics_path: /metrics
    static_configs:
      - targets: ["127.0.0.1:9123"]   # match --metrics-port
```
