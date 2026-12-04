# ADR-0077: Review-exchange carrier reconciliation is retired

- Status: Accepted
- Date: 2026-12-02
- Tracks: #3827

## Context

`hephaestus-reconcile-implementation-labels` was a standalone operator command.
It read an Athena review-exchange version 1 carrier from a pull-request comment.
It recomputed the state digest, bound the state to the live pull-request head,
and cleared a stale `state:implementation-go` label when the current-head
verdict was `NOGO`.

The agent contract says GitHub is the source of truth. It says not to keep a
second record to validate labels, review threads, check runs, or merge state.
It also says not to use an attestation, provenance, hash, nonce, or exact-head
proof, and not to add a provenance or attestation layer for ordinary inputs.
The carrier is a second record. The command was the only Hephaestus consumer of
the carrier.

The queue never called the command. The `pr_review` stage posts its own review
and applies a label from the open review threads. Athena PR #411 removed the
review-exchange skill that wrote the carrier. A reframe carrier also fails the
version 1 upgrade path. The verifier cannot read the evidence that Athena issue #438
describes.

## Decision

Remove the reconciliation command and its carrier path. Delete the module, its
tests, the carrier fixture, the operator runbook, the console-script entry, the
CLI shim, the README and COMPATIBILITY rows, the runbook index row, and the
bandit baseline entry.

Specify the label and the text verdict together in the `pr_review` prompt. The
reviewer returns `GO` only when no review thread stays open and no finding
remains. The host then applies `state:implementation-go`. In every other case,
the reviewer returns `NOGO` and the host applies
`state:implementation-no-go`. The review body states the same verdict. The host
keeps ownership of the label transition.

An operator who finds a stale `GO` label can clear it with one GitHub command:

```bash
gh pr edit <pr> --remove-label state:implementation-go
```

## Alternatives considered

- Repair the carrier verifier for the reframe event. Rejected because the
  carrier is the second record that the agent contract forbids. Athena PR #411
  also removed its producer, so the repair has no live source.
- Keep a body-only command that reads the `Verdict:` line from the review body.
  Rejected because it duplicates the host review path and makes informational
  review text an authority for a label change.
- Keep only the runbook. Rejected because the runbook described a command that
  no longer exists. The manual label command is sufficient.

## Consequences

Hephaestus no longer reads or verifies review-exchange carriers. A stale label
from a review outside the queue needs the manual command above. The review
prompt now names the verdict-to-label mapping, so a normal review states the
same verdict that its label records. The removed test and fixture no longer
exist, and the coverage gate measures the remaining package.
