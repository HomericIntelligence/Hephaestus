# ADR-0082: Durable Two-Host Stage Transport

- Status: Proposed
- Date: 2026-12-08
- Tracks: #3851
- Related: #3852, #3853, #3854, #3855, #3856, #3857, ADR-0078

## Context

ADR-0078 assigns stage execution to a worker and verification to the control
node. Its stage command and result contracts carry private-object references
and digests. Issue #3851 implements the transport and execution paths for that
decision.

The two nodes cannot rely on a shared filesystem or a host-local Unix socket.
Prompt, plan, test, and review bodies must stay off GitHub and Keystone. A
restart must not repeat a provider turn or publish a changed intent under an
existing command identifier.

The implementation must also preserve the legacy `hi/fleet/job/v1` and
`hi/fleet/job-result/v1` routes and their byte contracts. Existing Fleet
configuration validation must continue to accept the same configurations.

## Decision

Use a dedicated durable JetStream stream named `HEPHAESTUS_NATS_STAGE` for
private stage objects. Each object has one reference subject, a SHA-256 digest,
a 128 KiB body limit, and a 4 KiB header budget. The stream message limit is
135168 bytes, so JetStream can account for the mandatory headers as well as the
body. The first write uses compare-and-set on the last subject sequence. A
request identifier supports idempotent replay. Read-before-write and conflict
recovery authenticate the last committed stream record for the subject and
return its stored stream and sequence identity. A durable consumer backlog is
not an existence record.

Readers use one bounded exact-reference durable explicit-ack consumer per
caller and reference. Ordinary success and failure paths unsubscribe and delete
that consumer. An interrupted read can leave only that exact-reference durable
for its later replay; it cannot create a stream-wide cold scan. One total read
deadline covers consumer setup, fetch, acknowledgement, stream-history fallback,
and cleanup. Both consumer and history reads verify the requested subject and
digest before acknowledgement or return, so a pending acknowledgement cannot
hide a committed object. Object bodies do not enter logs.

The worker transport owns one background asyncio loop for connection setup,
stream preparation, every read and write, reconnect, and close. Synchronous
worker calls submit coroutines to that loop and do not create per-operation
loops.

Keep `hi/fleet/stage/v1` and `hi/fleet/stage-result/v1` as the command and
result documents. GitHub and Keystone carry references and digests, not private
bodies. A completed implementation result names its head, branch, and pull
request. A completed planning or PR-review result names its private result
reference instead.

The control node admits work, selects a worker placement, dispatches `run-stage`
through fleet management, and reconciles terminal records after a restart. A
legacy `hi/fleet/v1` start establishes a real pipeline-scoped session. The
`run-stage` fleet-management message carries the nested stage command, that
admitted session identifier as `targetId`, and the implementation test command
as `testsCommand`. It does not add these fields to `hi/fleet/stage/v1`. The
controller does not use the worker's local associate-job socket. It verifies
implementation publication against GitHub and owns review labels and merge
admission.

The worker owns the admitted session, its real lease and workspace, one
contained provider turn, configured tests, and publication. A contained worker
resolves that session through the legacy session registry. It rejects a missing
or released session, an unbound lease, or a workspace, session-scope, or
worker-identity mismatch before an effect. A pipeline-scoped session admits
planning, implementation, and PR review on the same worker and lease. A
single-stage legacy session remains valid only for its own stage. The worker
preserves a dirty tree and rejects an older or mismatched generation before a
write. A repeated command identifier returns the recorded outcome without
another provider turn.

Before a commit, the worker checks its effective isolated signing environment.
It creates a signed commit with `git commit -s -S` and verifies it with `git
verify-commit HEAD` before a push through the scoped repository credential. The
credential comes from the target repository URL. The worker never logs it or
arms auto-merge.

The durable publication receipt distinguishes committed, pushed, and published
states. A push or pull-request failure retains that receipt and fence. Recovery
verifies that this command created the recorded head, skips a push already
proved by the receipt, and reuses an existing pull request or creates it
idempotently. It does not start another provider turn or run the tests again.
A foreign command or head mismatch stops recovery.

Planning returns a digest-verified plan reference. PR review runs in a detached
read-only checkout of the exact reviewed head and returns digest-bound findings.
Only the control node publishes the review and applies the implementation label.

Resolve an omitted planner timeout after planner provider selection. OpenCode
uses 7200 seconds. Other providers retain the existing 1800-second default and
adaptive retry ladder. An explicit `--planner-timeout` always wins.

An opt-in two-host canary checks worker identity, non-loopback transport,
GitHub verification, restart reconciliation, and lease fencing. Slurm or Nomad
reservation is an issue-sourced deployment constraint. ADR-0023 does not supply
that reservation.

## Alternatives considered

**Inline stage bodies.** This would expose private content to command journals,
GitHub, or Keystone and would duplicate the established reference contract.

**The legacy local worker socket.** A Unix socket remains host-local even when
its path is on shared storage. It cannot dispatch work to a different node.

**A second provider turn during publication recovery.** A new turn can change
an intent that already has a command identifier and a signed commit. Recovery
resumes the recorded publication state instead.

**A provider-independent planner default.** A single parser constant cannot
represent the OpenCode budget and preserve the existing adaptive budgets for
other providers.

**A local-source requirement for every Fleet attempt.** This requirement binds
the control node to a host-local workspace and socket. `FleetAttempt` uses
controller reads for the two-host stage route. Its single-host local-source
form remains available behind one explicit compatibility flag.

## Consequences

The control node needs NATS and GitHub access but no source worktree. The worker
needs its workspace, provider, isolated signing configuration, and a scoped
repository credential. The stage stream needs durable storage and an operator
policy for reader permissions.

A terminal record or an uncertain publication remains available for
reconciliation. Operators must not discard that evidence and resend the command.
A failed signature, digest, lease, or GitHub verification stops the affected
transition and keeps the private fence intact.

Legacy Fleet job schemas, their golden wire records, and
`validate_fleet_config` remain unchanged. The two-host stage route is explicit;
the single-host local-source form requires its compatibility flag.

The design and validation procedure are in
`docs/specs/2026-12-08-two-host-fleet-stages-design.md`.
