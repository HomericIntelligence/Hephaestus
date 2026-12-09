# Two-host Fleet stage execution

- Status: Approved implementation design
- Date: 2026-12-08
- Issue: #3851
- Architecture: ADR-0078 and ADR-0082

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
up to 131072 bytes. The writer checks the complete SHA-256 digest before
publication.

The first write uses `Nats-Expected-Last-Subject-Sequence: 0` and a bounded
`Nats-Msg-Id`. A replay of the same reference and body returns the stored
acknowledgement without another publish. A conflict with different content
fails. A reader uses its own durable explicit-ack pull consumer, a bounded
fetch, and whole-body digest verification. It acknowledges only a verified
body. Prompt reads use the complete `promptSha256`. Result reads hash the whole
body and bind its digest prefix to `resultRef`. Logs contain references,
digests, and error classes, never bodies.

GitHub and Keystone receive references and digests only. Prompts, plans, test
logs, review findings, credential material, and signing configuration do not
enter those records.

## Control path

`hephaestus/automation/pipeline/stage_executor.py` builds and dispatches stage
commands. A placement binds the worker, pool, host, allocation, generation,
workspace key, and base revision. The controller sends `run-stage` through
fleet management and NATS. It never uses a local associate-job socket for a
remote worker.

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

## Worker path

`hephaestus/fleet/pipeline_stage_runner.py` accepts a validated command and its resolved
prompt. It verifies `promptSha256` before provider invocation. The worker CLI
and worker dispatch admit `run-stage` without changing the legacy job schema.

The runner keys the workspace by `workspaceKey` and `baseRevision`. It requires
the claimed session, current allocation, generation, and lease. A repeated
command returns its journaled result. An older generation or changed assignment
fails before a workspace or provider write. A dirty worktree is classified and
preserved; reset, clean, and history-rewrite recovery are forbidden.

The runner journals intent before provider, test, or publication effects. It
runs at most one contained provider turn for a command and then the configured
tests. Provider unavailability produces `blocked`. Test or publication failure
produces `failed` with a stable reason code.

### Signed publication and recovery

Implementation publication uses the worker's isolated HOME and effective Git
configuration. Preflight checks `gpg.format`, `user.signingkey`, and the key
file. SSH signing also checks the allowed-signers file and a stable
`SSH_AUTH_SOCK`. Missing or inconsistent configuration fails before commit.

The worker stages only its edited paths, runs `git commit -s -S`, and runs
`git verify-commit HEAD` before push. The scoped credential is limited to the
target repository and is not the control credential. The pull-request body
contains `Closes #<issue>`. The worker never enables auto-merge.

A signed commit followed by a failed push or pull-request creation enters the
`committed-but-unpushed` recovery state. The journal and result fence retain
the command, commit, and failure evidence. Recovery verifies and publishes that
commit without another provider turn.

Planning and PR review do not commit, push, open a pull request, or apply a
label. PR review uses a detached read-only checkout of the exact head under
review.

## Timeout resolution

The parser represents an omitted planner timeout as `None`. After role provider
selection, the planning boundary applies this order:

1. Use an explicit `--planner-timeout` value.
2. For OpenCode or OpenCode 2, use 7200 seconds.
3. For another provider, use the existing fixed or adaptive fallback.

The non-OpenCode ladder remains 1800, 2700, and 3600 seconds, with 3600 seconds
as the ceiling. Provider selection does not replace an explicit value.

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
