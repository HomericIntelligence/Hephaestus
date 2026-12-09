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
and a 128 KiB limit. The first write uses compare-and-set on the last subject
sequence. A request identifier supports idempotent replay. Readers use bounded
pull consumption and acknowledge only after digest verification. Object bodies
do not enter logs.

Keep `hi/fleet/stage/v1` and `hi/fleet/stage-result/v1` as the command and
result documents. GitHub and Keystone carry references and digests, not private
bodies. A completed implementation result names its head, branch, and pull
request. A completed planning or PR-review result names its private result
reference instead.

The control node admits work, selects a worker placement, dispatches `run-stage`
through fleet management, and reconciles terminal records after a restart. It
does not use the worker's local associate-job socket. It verifies implementation
publication against GitHub and owns review labels and merge admission.

The worker owns the leased workspace, one contained provider turn, configured
tests, and publication. It preserves a dirty tree and rejects an older or
mismatched generation before a write. A repeated command identifier returns the
recorded outcome without another provider turn.

Before a commit, the worker checks its effective isolated signing environment.
It creates a signed commit with `git commit -s -S` and verifies it with `git
verify-commit HEAD` before a push through the scoped repository credential. A
push or pull-request failure retains the `committed-but-unpushed` recovery state
and fence. Recovery does not start another provider turn. The worker never arms
auto-merge.

Planning returns a digest-verified plan reference. PR review runs in a detached
read-only checkout of the reviewed head and returns digest-bound findings. Only
the control node publishes the review and applies the implementation label.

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
