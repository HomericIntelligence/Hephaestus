# ADR-0075: Review panels use versioned contracts across compositions

- Status: Accepted
- Date: 2026-12-04
- Tracks: Epic #3831 and contract issue #3832

## Context

The built-in queue pipeline owns the current review path. Its review jobs use
coordinator objects such as `WorkItem` and `StageContext`. Those objects carry
process-local paths, mutable sets, completion queues, and thread events. An
external composition cannot use them as wire values.

The pipeline also uses one reviewer session for analysis, validation, and
publication preparation. This design does not give independent review work. It
also does not show which parts of a review belong to one model.

ADR-0050 makes the queue pipeline the sole automation owner. That rule protects
the built-in composition from a second queue, journal, or recovery authority.
The rule must not prevent another composition from reusing the same review
policy with its own admission.

GitHub remains the durable issue and review record. A review contract must not
become a second label authority or a merge proof.

## Decision

1. **Use one review-panel model.** A review round has at least two independent
   reviewer sessions and one separate aggregation session. The aggregator
   produces one canonical review from every completed participant result.
   Aggregation reconciles findings and keeps substantive dissent. It does not
   use majority voting, severity voting, or a count of reviewer verdicts.
2. **Keep review work independent.** Each reviewer has one stable slot
   identity and one session identity. Two reviewers can use the same provider
   and model. They must not share a session. Only the aggregation session
   produces the canonical plan review or PR review.
3. **Keep the host authoritative.** Reviewer and aggregator output is untrusted
   data. Only the host publishes a review, applies a label, resolves a review
   thread, or controls merge. The contracts do not call GitHub, Git, an agent,
   the filesystem, or the coordinator.
4. **Use versioned, transport-neutral contracts.** The module
   `hephaestus/automation/review_contracts.py` holds the serializable review
   values and the narrow ports. The contracts use one explicit schema version.
   An incompatible change increments that version. The module stays in the
   `[automation]` product layer.
5. **Keep the queue as the reference composition.** The current coordinator is
   the reference composition and the supported entry point. ADR-0050 sole
   ownership applies to that composition: it continues to own admission,
   routing, permits, journals, and recovery. It does not forbid an external
   composition with its own admission from using the contracts.
6. **Do not add a second authority.** An external composition must not create a
   second GitHub review authority, label authority, queue, or recovery record
   for the same work. GitHub labels and review threads remain the record of
   state.
7. **Do not treat coverage as merge proof.** A `ReviewCoverageDecision` records
   routing and recovery state. It is not an attestation, a review proof, or a
   merge authorization. `CanonicalReview` has no reviewed merge SHA. These
   contracts add no SHA-based merge gate. GitHub branch protection, required
   checks, and the current merge route remain the merge contract.
8. **Preserve the public surface.** Existing public entry points,
   `PipelineConfig` construction, role-selection precedence, prompt fencing,
   and transport size caps stay compatible. This issue adds contracts only.
   A later issue adds panel configuration, which extends the current scalar
   selection model.

The reference composition runs reviewer slots sequentially in the first
version. The contract state machine does not require sequential execution. A
later composition can run the slots in parallel without a new publication
semantic.

## Alternatives considered

- **Keep coordinator objects as the shared model.** This avoids a new module,
  but it exposes mutable process state and prevents a safe external consumer.
- **Use one reviewer and add a second prompt.** This costs less, but it does not
  give independent review sessions and cannot preserve real dissent.
- **Publish every participant review.** This gives full visibility, but it
  creates several review authorities and breaks the one-mono-review rule.
- **Use a reviewed SHA as merge proof.** This adds a second merge authority and
  conflicts with the current GitHub-owned merge contract.
- **Add a separate review orchestrator.** This duplicates admission, journals,
  and recovery. The existing stage composition already owns those functions.

## Consequences

- A completed review round needs at least three agent calls. Sequential slots
  increase latency. Delta review reduces repeated full reviews.
- A failed participant cannot silently reduce the panel to one reviewer. The
  host retries the failed slot or reports an infrastructure failure.
- External compositions can use the same contracts and conformance tests
  without importing coordinator internals.
- Review work remains platform-neutral. GitHub publication and merge control
  stay in the host composition.
- A coverage decision can direct re-review, but it cannot approve a merge.
