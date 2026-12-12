# Two-host Fleet stage execution

- Status: Approved implementation design
- Date: 2026-12-08
- Issue: #3851
- Architecture: ADR-0078 and ADR-0083

## Scope

The control node owns admission, planning intent, GitHub verification, review
publication, labels, and merge admission. A worker owns its workspace, one
contained provider turn, tests, signed publication, and the stage result. The
implementation covers planning, implementation, and PR review.

The legacy Fleet job wire contracts remain intact. In particular,
`hi/fleet/job/v1`, `hi/fleet/job-result/v1`, and `validate_fleet_config` keep
their existing behavior. Golden fixtures pin the legacy selector, association,
owner, and terminal records. `FleetAttempt` uses controller reads for the
two-host stage route. Its single-host local-source form remains available
behind one explicit compatibility flag.

## Documents and private objects

`hephaestus/fleet/stage_contract.py` defines the canonical
`hi/fleet/stage/v1` command and `hi/fleet/stage-result/v1` result. A command
contains its immutable identity, generation, repository, issue, stage, base
revision, branch, workspace key, budgets, assignment, prompt reference, and
prompt digest. A result binds to that command and generation.

A completed implementation result contains a head revision, branch, and pull
request. A completed planning or PR-review result contains `resultRef`. It does
not invent publication evidence. Failed results contain a stable reason code.

`hephaestus/nats/stage_channel.py` owns private bodies in the durable
`HEPHAESTUS_NATS_STAGE` stream. The stream uses one subject per 32-character
lowercase hexadecimal reference. Bodies are non-empty UTF-8 or binary records
up to 131072 bytes. Mandatory headers have a separate 4096-byte budget, and the
stream message limit is 135168 bytes. The writer checks the complete SHA-256
digest before publication.

The first write uses `Nats-Expected-Last-Subject-Sequence: 0` and a bounded
`Nats-Msg-Id`. Read-before-write and compare-and-set conflict recovery read the
last committed stream message for the reference subject. They authenticate its
complete digest and return its stored stream and sequence identity. They never
use a durable consumer backlog as proof that an object is absent. A replay of
the same reference and body returns that stored acknowledgement without another
publish. A conflict with different content fails.

A reader uses one bounded durable explicit-ack pull consumer for one caller and
reference. Its exact-subject filter prevents stream-wide cold reads. Ordinary
success and failure paths unsubscribe and delete the durable. A hard-killed
reader can leave that one exact-reference durable until its replay; repeated
reads cannot accumulate consumers. One total deadline covers setup, fetch,
acknowledgement, history fallback, and cleanup. The read verifies the whole body
before acknowledgement. Foreign or unverifiable records cannot satisfy the read.
After the bounded consumer operation, stream history supplies the same
authenticated fallback, so a pending acknowledgement cannot hide a committed
object. Prompt reads use the complete `promptSha256`. Result reads hash the
whole body and bind its digest prefix to `resultRef`. Logs contain references,
digests, and error classes, never bodies.

`StageObjectTransport` owns one background asyncio loop. Connect, stream
preparation, synchronous-adapter reads and writes, reconnect, and close all run
on that loop. The production worker does not call `asyncio.run` for each
operation or use a NATS connection after its loop closes.

GitHub and Keystone receive references and digests only. Prompts, plans, test
logs, review findings, credential material, and signing configuration do not
enter those records.

## Control path

`hephaestus/automation/pipeline/stage_executor.py` builds and dispatches stage
commands. A placement binds the worker, pool, host, allocation, generation,
workspace key, and base revision. The production coordinator routes planning,
implementation, and PR review through fresh executors for the same placement;
it does not fall back to local agent jobs or a local worktree. The controller
sends `run-stage` through fleet management and NATS. It never uses a local
associate-job socket for a remote worker.

Before dispatch, the runner establishes or verifies a real session through the
legacy `hi/fleet/v1` start and session registry. The admitted `pipeline` scope
lets that one worker lease serve all three stage commands without fabricating a
new session identity. A supplied session identifier is accepted only after the
same registry and placement checks.

One command identifier identifies one immutable intent. Restart reconciliation
reads the recorded command, placement, and terminal result. It does not resend
a command whose outcome is uncertain.

For planning, the control node reads the referenced plan and verifies its
digest before it records planning intent. For implementation, it checks the
GitHub branch head, base revision, pull request, closing line, changed paths,
and result digest. The worker report is evidence; GitHub is the publication
record.

For PR review, the worker returns findings whose digest binds them to the
reviewed pull-request head. The control node verifies that binding, publishes
the review, and applies the appropriate implementation label. No worker result
or free-form verdict applies a label or admits a merge by itself.

### Plan-review gate decision

A worker-sealed plan is admitted by reference. The planning route records the
plan and advances; it never applies a plan label. The plan-review stage owns
`state:plan-go` and applies it after it verifies the sealed result reference,
digest, and admitted binding.

This deliberately bypasses the reviewer turn for a worker-sealed plan. The
private stage transport carries only a reference and digest, so plan-review
cannot read the raw plan body without breaking the reference-only boundary.
The planning command already ran under the admitted planner scope, and the
controller verifies the sealed body digest before recording the intent. The
bypass is an explicit decision for this scope, not a general removal of the
plan-review gate. It applies only when the admitted worker binding and sealed
result evidence are present.

## Worker path

`hephaestus/fleet/pipeline_stage_runner.py` accepts a validated command and its resolved
prompt. It verifies `promptSha256` before provider invocation. The worker CLI
and worker dispatch admit `run-stage` without changing the legacy job schema.

The runner keys the workspace by `workspaceKey` and `baseRevision`. For a
contained worker, the `run-stage` message supplies the real admitted session as
`targetId`. The runner resolves that session through the legacy session registry
and requires its bound lease, matching workspace and worker identity. The
session scope is either the command's own stage or `pipeline`; no other stage
scope is accepted. A missing or released session, an unbound lease, or a
mismatch fails before an effect. A plain worker retains its per-workspace
generation lease. No stage-session or execution identifier is fabricated.

The implementation envelope also carries a nonblank `testsCommand`; there is no
default test command. The runner journals intent before provider, test, or
publication effects. It runs at most one contained provider turn for a command,
with the admitted environment selection, and then runs that configured command.
A repeated command returns its journaled result. An older generation or changed
assignment fails before a workspace or provider write. A dirty worktree is
classified and preserved; reset, clean, and history-rewrite recovery are
forbidden. Provider unavailability produces `blocked`. Test or publication
failure produces `failed` with a stable reason code.

### Signed publication and recovery

Implementation publication uses the worker's isolated HOME and effective Git
configuration. Preflight checks `gpg.format`, `user.signingkey`, and the key
file. SSH signing also checks the allowed-signers file and a stable
`SSH_AUTH_SOCK`. Missing or inconsistent configuration fails before commit.

The worker stages only its edited paths, runs `git commit -s -S`, and runs
`git verify-commit HEAD` before push. The scoped credential is limited to the
target repository and is not the control credential. The pull-request body
contains `Closes #<issue>`. The worker never enables auto-merge.

The durable publication receipt records committed, pushed, and published
states. A signed commit followed by a failed push or pull-request creation
retains that receipt and the command fence. Recovery first proves that this
command created the recorded workspace head. It verifies the signature, retries
a push only when the receipt has not proved it, and reuses an existing pull
request or creates one idempotently. Recovery does not start another provider
turn or run the tests again. A foreign command identifier or head mismatch
produces a terminal failure instead of adopting another intent.

Planning and PR review do not commit, push, open a pull request, or apply a
label. PR review uses a detached read-only checkout of the exact head under
review. Its command `baseRevision` and result `headRevision` bind that head;
control verifies the pull-request base separately.

## Timeout resolution

The CLI records whether the planner timeout was explicit separately from its
stored value. After role provider selection, the planning boundary applies this
order:

1. Use an explicit CLI or programmatic planner budget.
2. For an omitted OpenCode or OpenCode 2 budget, use 7200 seconds.
3. For another omitted provider budget, use the existing fixed or adaptive
   fallback.

The non-OpenCode ladder remains 1800, 2700, and 3600 seconds, with 3600 seconds
as the ceiling. Plan review retains its fixed 1800-second fallback. Provider
selection does not replace an explicit value.

## Failure and recovery rules

- Invalid references, oversized bodies, digest mismatches, and write conflicts
  fail before an unverified object is returned.
- A stale generation or lost lease cannot write in the workspace.
- A repeated command cannot invoke the provider again.
- A missing provider produces a blocked result, not a test or publication
  attempt.
- An uncertain terminal read is reconciled from durable evidence, not retried
  as new intent.
- A publication failure retains its signed commit and fence.
- A review result cannot publish a review or change merge state on the worker.

## Validation

Unit tests use controlled NATS, worker, provider, Git, and GitHub boundaries.
They cover object replay and digest checks, stale generations, dirty-tree
preservation, one-turn execution, signing preflight, publication recovery,
reference-only planning and review, GitHub verification, and restart
reconciliation. Legacy golden tests pin canonical bytes and digests.

`tests/integration/nats/test_stage_channel_closed_loop.py` uses a real,
file-backed NATS server when `HEPHAESTUS_NATS_SERVER_BIN` names its binary. The
probe uses the production channel adapters and production worker transport for
controller writes, independent worker reads and result writes, control reads,
idempotent replay, repeated dispatch, reconnect, and close. It covers an exact
131072-byte body with headers, over-limit rejection, cold-reference isolation,
per-reference consumer cleanup, and deadlines that include setup,
acknowledgement, and history fallback. This loopback production-transport probe
is not two-host evidence.

`tests/integration/fleet/test_two_host_canary.py` is opt-in. Its two-host run
must prove that the control host has no worker workspace, the transport is not
loopback, and the worker reports its host and allocation identity. It checks
the GitHub head, base, closing line, and changed paths. It restarts the worker
and control node without resending intent and rejects a second worker or older
generation. A local unit or fake-transport run is not evidence that this live
canary passed.

Slurm or Nomad reservation, when configured, is an issue-sourced deployment
constraint. The canary records the actual allocation evidence and does not
claim ADR-0023 as its authority.
