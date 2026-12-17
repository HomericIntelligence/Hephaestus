# Recover a review panel or coverage state

Use this runbook when a review panel round, a publication attempt, a coverage
record, or a merge admission needs operator action.

The review model has one contract: the review panel produces one canonical
mono-review for each completed round, and the host owns publication, labels,
thread decisions, and merge control. The default panel has two independent
reviewer slots and one separate aggregator. A panel has two to four reviewer
slots. The reference composition runs the slots sequentially in v1.0.0. Each
reviewer slot and the aggregator use a separate session. One logical round
produces one completed aggregate and one canonical review. A full round costs
at least three agent calls: two reviewers and one aggregator. A failed reviewer
retries that slot alone; a failed aggregator retries aggregation without a
second reviewer pass. A failed slot cannot reduce the panel to one reviewer.
Reviewer and aggregator output is untrusted data. It cannot apply a label or
resolve a thread. Content coverage is private routing and recovery state. It is
not an attestation, a review proof, or a merge proof.

Operator steps never infer approval. A label, a journal, a recovered receipt,
a partial panel, or a missing coverage record does not grant approval. Approval
exists only when the host publishes the completed aggregate and applies
`state:implementation-go` from the current GitHub thread and coverage state.

## Safety rules

- Stop old coordinators before you change runtime state. Use one owner for one
  state directory.
- Preserve the panel journal, coverage journal, pending publication, writer
  worktree, and local commits for inspection.
- Do not edit a journal to make a round complete, to force a verdict, to
  replace an aggregate body, or to add coverage.
- Do not add `state:implementation-go` by hand to recover a failed round.
- Do not enable auto-merge by hand.
- Read GitHub labels, review threads, and PR state as the durable record. Read
  the private journals only for recovery evidence.
- Use bounded metrics and warnings. Logs and metric labels contain no review
  text, prompts, thread bodies, diff content, tokens, or secrets.

## Inspect the state

Inspect the pull request labels, review threads, and auto-merge state:

```bash
gh pr view <N> --json state,headRefOid,baseRefName,autoMergeRequest,labels
```

Inspect the panel journal below `<repo_state_root>`:

```bash
ls -l <repo_state_root>/review-panels/
```

The journal holds the panel round state, the source digest, the deadline, and
any pending publication. The round scope is `review` or `validation`. The
journal is private and can contain the bounded review inputs. Do not paste its
contents into a public issue or pull request.

When the loop runs with `--metrics-port`, inspect the review metrics:

```bash
curl -fsS http://127.0.0.1:<metrics_port>/metrics | grep hephaestus_review
```

The review metrics are:

- `hephaestus_review_panel_round_start_total{stage,source}`;
- `hephaestus_review_panel_round_complete_total{stage}`;
- `hephaestus_review_panel_round_cancel_total{stage}`;
- `hephaestus_review_panel_participant_success_total{stage,slot}`;
- `hephaestus_review_panel_participant_failure_total{stage,slot,failure_class}`;
- `hephaestus_review_panel_participant_retry_total{stage,slot}`;
- `hephaestus_review_panel_aggregation_success_total{stage}`;
- `hephaestus_review_panel_aggregation_failure_total{stage,failure_class}`;
- `hephaestus_review_panel_deadline_expiry_total{stage}`;
- `hephaestus_review_panel_publication_total{stage,result}`;
- `hephaestus_review_coverage_decision_total{decision,reason}`;
- `hephaestus_review_coverage_full_fallback_total{reason}`;
- `hephaestus_review_coverage_uncovered_total{site,reason}`;
- `hephaestus_review_recovery_total{stage,outcome}`.

The `stage` values are `plan-review` and `pr-review`. The `slot` values are
`slot-0` to `slot-3`. The `failure_class` values are `agent_error`,
`agent_job_failed`, `timeout`, `provider_unavailable`, `empty_output`,
`empty_aggregate`, `invalid_request`, `aggregate_input_exceeded`,
`aggregate_output_too_large`, `invalid_verdict`, `deadline_exceeded`, and
`other`.

The metrics are opt-in. Without `--metrics-port`, use the coordinator log. Its
review warnings contain bounded classes and reasons only.

## Recovery cases

### A partially completed panel

A compatible journal can hold completed reviewer slots and a pending next slot.
Run the same queue command for the same repository and item:

```bash
uv run hephaestus-automation-loop --prs <N> \
  --stages pr_review,merge_wait --loops 1 --max-workers 1
```

The host resumes the compatible round and keeps completed slots. Completed
reviewer slots do not run again. The first resume of the round in the process
emits `hephaestus_review_recovery_total{stage,outcome="compatible"}` and a
resume round start; repeated resumes of the same round emit nothing. It does
not infer approval. Wait for the aggregate and the host publication.

If the journal is missing, unreadable, expired, or bound to a different source
or policy, the host starts a fresh panel. Do not reconstruct the missing slots
by hand.

### A failed reviewer slot

The controller retries the failed reviewer slot alone within the panel retry
bound. The default policy allows one reviewer retry. The round emits
`participant_failure_total` and `participant_retry_total` for that slot and
failure class. Other completed reviewer slots stay complete.

If the slot fails again, the round becomes `failed`. The host reports a review
failure and applies no GO label. Check the failure class:

- `timeout`, `provider_unavailable`, or `agent_error`: wait for provider
  recovery, then run the queue again.
- `empty_output`: inspect the provider output path and workspace, then run the
  queue again.
- `invalid_request`: inspect the host capability and request bounds before the
  next attempt.

A failed reviewer cannot reduce the panel to one reviewer. Do not add a second
label or edit the journal to skip the slot.

### A failed or malformed aggregate

A failed or empty aggregate retries aggregation without a second reviewer pass.
The round emits `aggregation_failure_total` with the failure class. A failed
aggregator keeps every completed participant result.

In plan review, a malformed aggregate verdict can request a bounded
clarification from the aggregator. If the aggregate remains empty, oversized,
or malformed after the retry bound, the round fails closed. The host applies no
plan or implementation approval label.

In PR review, a malformed aggregate is not a canonical review. The publication
path does not run. Inspect `aggregation_failure_total` and the coordinator log.
Repair the provider, model, or request-size cause, then run the queue again. Do
not write a replacement aggregate into the journal.

### A pending publication after an uncertain transport result

The journal can hold a pending publication after the aggregate completes. A
publication retry reuses the saved request and does not rerun the reviewers.
The host publishes exactly one canonical review per completed round.

Inspect the GitHub review and the open threads. Check
`publication_total{stage,result="failed"}` and `result="ok"`. If the transport
result is uncertain, preserve the journal and do not post a second review by
hand. Let the queue reconcile the publication. A restart with a compatible
journal keeps the pending publication and resumes it.

If the host starts a fresh round after a source digest mismatch, it drops the
old pending publication. Inspect the pull request for a missing or partial
review, then let the fresh round complete.

### A restart with compatible panel state

On restart, the host loads the journal for the current round identity. When the
source digest, policy, and deadline are compatible, the host resumes the round
and emits `hephaestus_review_recovery_total{stage,outcome="compatible"}`. It
continues from the recorded phase and keeps completed slots.

Compatible recovery is not approval. Wait for the aggregate and the host
publication. Do not copy a journal from another repository, worktree, or round.

### A restart with missing or incompatible state

A missing journal, a changed source digest, an unsupported schema, a changed
policy, an unreadable record, or an expired deadline makes the round
incompatible. The host emits
`hephaestus_review_recovery_total{stage,outcome="incompatible"}` and starts a
fresh panel. A fresh round emits `round_start_total{stage,source="fresh"}` when
that round identity has not already been reported in this process. A
same-identity fresh restart after a compatible round does not add another
start.

Plan review can also reject a round when the canonical plan changes during the
panel. It records the incompatible recovery and returns to planning. A changed
provider or model does not resume an earlier session; the fresh round uses a
new session.

A fresh round never infers approval. Check why the state changed, then let the
fresh round finish.

### A missing coverage record

The coverage record is private routing state for one pull request. A missing,
unreadable, foreign, or backend-mismatched record returns the `full` coverage
decision with a bounded reason. The host emits
`hephaestus_review_coverage_full_fallback_total{reason}`.

At the GO gate, the decision is uncovered. The host applies no GO label and
returns the item to review. At merge admission, `merge_wait` makes no
auto-merge enablement call and returns the item to review. The first full
review creates a new coverage record only after the canonical review is
published and read back.

Do not create a coverage journal by hand. Do not copy a record from another
pull request, head, or backend. Run the queue so the review panel produces a
canonical review for the current content.

### An uncovered content state at GO or merge admission

Before GO, PR review captures the current base, head, tree, change set, and
base-side change set. It compares that snapshot with the coverage record. The
decisions are `unchanged`, `delta`, `base_interaction`, and `full`.

Only `unchanged` approves without a new review. A `delta`, `base_interaction`,
or `full` decision is uncovered at the GO gate, and the host returns the item
to review without a GO label. The decision counts once:
`hephaestus_review_coverage_decision_total{decision,reason}` for
`unchanged`, `delta`, or `base_interaction`, or
`hephaestus_review_coverage_full_fallback_total{reason}` for `full`. The host
emits `hephaestus_review_coverage_uncovered_total{site="gate",reason}` only
when no decision exists: a missing snapshot or a failed evaluation.

At merge admission, the closed worker repeats the content and coverage check.
Uncovered content emits
`hephaestus_review_coverage_uncovered_total{site="merge_admission",reason}`.
It makes zero enablement calls and returns the item to review. There is no
exact-head merge gate. Do not add GO or arm auto-merge for uncovered content.
Run the queue so the panel reviews the changed content.

### A disabled auto-merge after uncovered content

When merge admission finds uncovered content, it disarms a host-armed
auto-merge request when the host can still do so. A successful disarm returns
the item to review with no enablement call. A failed disarm stays retryable and
fail-closed; the next cycle retries the check.

Verify the live state:

```bash
gh pr view <N> --json autoMergeRequest,labels,state
```

An `autoMergeRequest` value of `null` means the request is disarmed. If the
host cannot disarm an armed request, stop the run and inspect the GitHub token
permissions and transport state. Use the containment command only to disarm an
existing request; it does not approve a merge:

```bash
gh pr merge <N> --disable-auto
```

Do not re-arm auto-merge by hand. Wait for the review panel to cover the
current content and for the host to apply `state:implementation-go`.

## Contract and compatibility

The current coordinator is the reference composition. External compositions
use the versioned contracts in
`hephaestus/automation/review_contracts.py` and the narrow ports there. The
port boundary keeps coordinator internals out of the contract. They do not
import coordinator internals.

Existing public constructors and scalar stage flags remain valid. Panel flags
are `--plan-review-panel`, `--pr-review-panel`, `--plan-review-aggregator`, and
`--pr-review-aggregator`. The resolved values live in
`PipelineConfig.plan_review_panel` and `PipelineConfig.pr_review_panel`; each
policy holds its reviewer slots and aggregator. The
`<agent>[:<model>[:<thinking>]]` grammar is unchanged. A session with a
different provider or model does not resume. The `[automation]` extra still
gates the product layer.

## Escalation

Collect these facts before you escalate:

- repository, issue, and pull request;
- current labels, open review-thread count, and auto-merge state;
- panel journal round identity, phase, and completion state;
- bounded metric values and failure classes;
- the last host recovery event and its outcome.

Do not include review text, prompts, thread bodies, diff content, tokens, or
secrets in the escalation.

Related procedures:

- [Automation runtime recovery](automation-runtime-recovery.md) for a fixed
  installed runtime;
- [Queue merge stall](ci-driver-stall.md) for merge-wait admission and checks;
- [Queue architecture](../architecture.md) for the stage contracts;
- [ADR-0079](../adr/0079-review-panel-contracts-and-reference-composition.md)
  for panel contracts and the reference composition.
