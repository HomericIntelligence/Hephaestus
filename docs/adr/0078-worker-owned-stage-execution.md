# ADR-0078: Worker-Owned Stage Execution

- Status: Proposed
- Date: 2026-12-04
- Tracks: #3852
- Related: #3851, #3853, #3854, #3855, #3856, #3857

## Context

The Fleet route runs one admitted implementation over fleet management. The
controller (Agamemnon) holds admission, ownership, and generation. Keystone
carries role-addressed commands. A private attachment bridge resolves private
bodies and delivers them to one worker over its local Unix socket.

Today the stage owner and the worker are the same host. Four bindings enforce
that fact:

1. `FleetAttempt` requires a local `SOURCE` workspace and a matching
   `SourceWorkspaceReceipt`.
2. The private spool lives inside `attempt.workspace.cwd`.
3. The session inventory and the terminal job result use the local worker
   socket.
4. Dispatch sends `associate-job` over that socket before it submits the
   command.

A run therefore works when the node that creates the work also does the work.
It does not work when those nodes differ. A completed run reported
`host: localhost`, no allocation identifier, and a loopback transport flag.
The answer to "does it work across nodes?" was no, although the code that would
cross the boundary existed.

The owner decided four points:

1. The worker publishes. It commits, pushes, and opens the pull request with a
   scoped credential.
2. Private objects travel on the existing durable stream.
3. The scope is planning, implementation, and PR review.
4. The controller, the queue transport, and the attachment bridge are in scope
   now, not only the Fleet adapter.

The boundary must keep three rules that already hold:

- No prompt body and no result body enters GitHub or Keystone.
- One command identifier is one immutable intent.
- A run that cannot be confirmed is held for reconciliation and is never
  resent.

## Decision

A stage belongs to the worker that runs it. The control node keeps intent,
admission, verification, review, and merge. The worker owns the workspace, the
provider turn, the tests, the commit, the push, and the pull request.

The two nodes exchange two bounded documents, and nothing else:

- `hi/fleet/stage/v1` goes from control to worker. It names the stage, the
  repository, the issue, the base revision, the branch, the workspace key, the
  semantic budgets, the assignment, and a reference and digest for the prompt
  body.
- `hi/fleet/stage-result/v1` goes from worker to control. It names the outcome,
  the head revision, the branch, the pull request, the changed paths, the test
  result, a stable reason code, and an optional reference for extra evidence.

`hephaestus/fleet/stage_contract.py` is the only definition of these two
documents. It supplies one canonical digest, one decoder that rejects duplicate
keys, and one binder that checks a result against the command it answers.

The control node accepts a result only from the GitHub record. It requires the
recorded head revision to be the branch head, the pull request to exist on the
recorded base, the pull request body to carry the closing line for the issue,
the changed paths to stay inside the reservation, and the result digest to
match. The worker's own report is evidence, not authority.

A stage keeps one generation per workspace. A second generation for the same
workspace is refused. A dirty tree is data: the runner classifies it, keeps it,
and does not reset it.

The worker writes its journal intent before the first provider or test action.
When the outcome is uncertain, the worker retains it. The control node reads
the recorded command and does not send a new one.

## Alternatives considered

**Shared filesystem between the nodes.** It removes the transport problem but
adds a new deployment requirement that the Fleet route must not impose. It also
lets two hosts write the same tree, which removes the single-writer property
that the lease and the generation currently protect.

**Control node applies a returned diff.** The worker would return a patch and
the control node would publish it. The patch can be large, it needs its own
bounds and its own integrity check, and it moves the publication authority away
from the host that ran the tests. The owner selected worker publication.

**Inline prompt and result bodies in the command payload.** The controller
persists commands as durable records that are visible to the transport. The
existing contract forbids private content there. Inlining would break the
private-content rule for every stage.

**A new HTTP payload endpoint on each worker.** It adds a listener, a
certificate, an authentication path, and a new attack surface for each worker.
The durable stream already transports acknowledged facts and already has an
identifier rule.

**A different stage contract per stage.** Three schemas would duplicate the
digest, the binder, and the bounds. One document with a `stage` field and one
document with stage-specific optional evidence keeps one validation path.

## Consequences

The control node no longer needs a source worktree, a plan reader on local disk,
or the worker socket. It needs the controller, the queue, the object stream, and
GitHub. A fleet run can then place planning, implementation, and PR review on
different worker nodes.

The worker needs a scoped publication credential. That credential must expire at
the job deadline, must be limited to the one repository, and must never be the
control credential.

Planning and PR review reuse the document but publish nothing. They report
`completed` with a result reference, or `blocked` with a reason code. Only the
control node publishes a review and applies a label.

The PR review stage runs read-only in a detached checkout. It pushes nothing,
commits nothing, and changes no label. A free-form verdict never blocks a label
by itself.

The queue transport and the attachment bridge each need one change: admit and
carry the stage command and its receipt, and resolve and return the stage object.
Those changes are tracked separately, and this ADR does not authorize them.

A workspace that no terminal result claims stays on the worker until its own
time limit expires. The worker never deletes work that is not merged.

Slurm and Nomad allocation stays deferred. A run may report an allocation
identifier or no allocation identifier, and the contract accepts both. It
requires only that a reported allocation identifier is non-empty and belongs to
the reported worker.

The stage contract does not carry a model, a provider, an effort, or a fallback.
Those stay with the worker configuration, as they do today.
