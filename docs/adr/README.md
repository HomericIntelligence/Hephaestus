# Architecture Decision Records

This directory records significant architectural decisions for Hephaestus
using the [Nygard ADR format](https://github.com/joelparkerhenderson/architecture-decision-record).
Each ADR is immutable once Accepted; supersede rather than edit.

To add an ADR: take the next zero-padded number, copy the section skeleton from
any existing ADR (`# ADR-NNNN: …`, `- Status:`, `- Date:`, `- Tracks:`,
`## Context`, `## Decision`, `## Alternatives considered`, `## Consequences`),
and add a row to the table below. The `check-doc-maintenance` pre-commit hook
scans this index for unowned dated-state claims. No executable guard checks the
numbering, the section skeleton, or the index entries, so a reviewer must
confirm all three.

| ADR | Title | Status |
|-----|-------|--------|
| [0001](0001-automation-library-boundary.md) | hephaestus.automation is an opt-in product layer | Accepted |
| [0002](0002-pep562-lazy-imports.md) | PEP 562 lazy imports back the library/product boundary | Accepted |
| [0003](0003-dependabot-renovate-split.md) | Dependabot owns pip+actions; Renovate owns pixi/conda | Accepted (historical; superseded by 0008) |
| [0004](0004-single-aggregator-required-checks.md) | Single aggregated required-checks gate | Accepted (historical; superseded in part by 0007 and 0034) |
| [0005](0005-multi-agent-runtime-abstraction.md) | Multi-agent (Claude/Codex/Pi) runtime abstraction | Accepted (direct-import prohibition superseded by 0017) |
| [0006](0006-queue-based-in-process-automation-pipeline.md) | Queue-based in-process automation pipeline | Accepted |
| [0007](0007-dual-surface-required-checks.md) | Dual-surface required checks | Accepted |
| [0008](0008-uv-only-development-environment.md) | uv is the sole development environment manager | Accepted |
| [0009](0009-head-bound-strict-review-merge-gate.md) | Head-bound strict review controls queue-owned merge eligibility | Accepted (historical; superseded by 0012) |
| [0010](0010-trusted-strict-review-proof.md) | Trusted strict-review proof context | Superseded by 0012 (historical) |
| [0011](0011-mcp-integration-posture.md) | MCP is optional project-scoped agent tooling | Accepted |
| [0012](0012-loop-owned-pr-review-approval.md) | Loop-owned Athena PR-review approval | Accepted (historical; superseded by 0014) |
| [0013](0013-backup-and-disaster-recovery-policy.md) | Tiered backup and disaster-recovery policy | Accepted |
| [0014](0014-conditional-normal-merge.md) | Conditional normal merge after loop-owned review | Accepted (historical; superseded by 0015) |
| [0015](0015-bounded-conditional-merge-retries.md) | Bounded conditional merge retries | Accepted (historical; superseded by 0016) |
| [0016](0016-bounded-operational-merge-readiness.md) | Bounded operational merge-readiness wait | Accepted (merge-authorization boundary superseded by 0024; branch-identity clause superseded by 0052) |
| [0017](0017-frozen-legacy-agent-import-exceptions.md) | Frozen legacy agent-import exceptions | Superseded by 0050 (historical) |
| [0018](0018-reviewer-owned-thread-reconciliation.md) | Reviewer-owned PR review-thread reconciliation | Accepted |
| [0019](0019-pi-provider-parity-contract.md) | Provider-neutral Pi parity contract | Accepted |
| [0020](0020-pi-runtime-and-console-inventory.md) | Exhaustive Pi runtime and console inventory | Partly superseded by ADR-0025, ADR-0035, ADR-0036, and ADR-0050 (retired commands and direct-provider surfaces) |
| [0021](0021-durable-issue-wave-checkpoints.md) | Durable merge-checkpointed issue waves | Accepted |
| [0022](0022-canonical-issue-timeline.md) | Canonical two-comment issue timeline | Superseded by ADR-0031 |
| [0023](0023-pi-package-bootstrap-and-preflight.md) | Pi package bootstrap and preflight | Accepted (capability sourceInfo provenance binding superseded by 0060) |
| [0024](0024-explicit-operator-merge-authorization.md) | Explicit operator authorization before queue merge | Accepted (historical; superseded by 0038) |
| [0025](0025-athena-mnemosyne-pi-semantics.md) | Provider-neutral Athena and Mnemosyne semantics | Accepted |
| [0026](0026-auxiliary-host-learning-lane.md) | Auxiliary host-learning lane | Accepted |
| [0027](0027-durable-plan-review-conversations.md) | Durable plan-review conversations | Partly superseded by ADR-0050 where legacy reconstruction conflicts with current-record policy |
| [0028](0028-source-reading-agent-workspace-isolation.md) | Deterministic source-reading agent workspace isolation | Accepted (planning assignment superseded in part by 0040) |
| [0029](0029-explicit-pi-isolation-adapter-bootstrap.md) | Explicit Pi isolation-adapter bootstrap | Accepted |
| [0030](0030-autonomous-issue-requirements-recovery.md) | Autonomous issue requirements recovery precedes planning | Accepted |
| [0031](0031-bounded-recovery-artifact-roles.md) | Bounded recovery artifact roles on issue timelines | Partly superseded by ADR-0050 where legacy session interpretation conflicts with current-record policy |
| [0032](0032-host-owned-learning-preparation.md) | Host-owned learning preparation | Accepted |
| [0033](0033-graphql-response-error-contract.md) | GraphQL response-error and mutation-proof contract | Accepted |
| [0034](0034-event-aware-required-check-results.md) | Event-aware required-check results | Accepted |
| [0035](0035-provider-aware-ifm-model-selection.md) | Provider-aware IFM model selection | Partly superseded by ADR-0036 |
| [0036](0036-free-form-model-effort-selection.md) | Free-form model effort selection | Accepted |
| [0037](0037-version-bound-mnemosyne-checkout.md) | Version-bound Mnemosyne checkout | Accepted |
| [0038](0038-reviewed-head-ci-merge-gate.md) | Reviewed-head CI gate authorizes queue merge | Accepted (historical; superseded by 0039) |
| [0039](0039-policy-selected-server-merge-route.md) | Policy-selected server merge route | Accepted |
| [0040](0040-detached-default-branch-planning-source.md) | Detached default-branch source for planning | Accepted |
| [0041](0041-versioned-recovery-comment-identity.md) | Versioned recovery-comment identity | Accepted |
| [0042](0042-codex-implementation-process-boundary.md) | Fail-closed Codex implementation adapter | Mandatory selection superseded by 0043 and restored on linux x86_64 by 0086; guest topology and release-acceptance clause superseded in part by 0075 |
| [0043](0043-optional-codex-adapter-until-production-ready.md) | Optional Codex adapter until production readiness | Superseded by 0086 |
| [0044](0044-independent-tool-model-selection.md) | Independent tool and model selection | Accepted |
| [0045](0045-one-use-dirty-direct-writer-continuation.md) | One-use dirty direct-writer continuation | Draft |
| [0046](0046-review-host-verification-bootstrap.md) | Target-specific source-review bootstrap | Superseded by 0050 (historical) |
| [0047](0047-ci-owned-full-pytest-suites.md) | CI owns full pytest suite execution | Partly superseded by 0049; manual evidence defined by 0053 |
| [0048](0048-automation-rebase-triggers.md) | Automation rebase triggers | Accepted |
| [0049](0049-fast-pr-nightly-tests.md) | Fast PR tests and nightly full validation | Accepted; manual evidence defined by 0053 |
| [0050](0050-queue-owned-automation-cutover.md) | Queue-owned automation cutover | Accepted |
| [0051](0051-manual-final-rebase-verification.md) | Manual final-rebase verification | Superseded by 0053 |
| [0052](0052-verified-default-branch-merge-admission.md) | Verified default branch for merge admission | Accepted |
| [0053](0053-focused-local-ci-full-validation.md) | Focused local checks and CI-owned full validation | Manual rebase trigger superseded by 0055 |
| [0054](0054-queue-only-durable-learning-admission.md) | Queue-only durable learning admission | Accepted (refines ADR-0026 and ADR-0032) |
| [0055](0055-conditional-manual-rebases.md) | Conditional manual rebases | Accepted |
| [0056](0056-explicit-host-capabilities-and-operation-recovery.md) | Explicit host capabilities and durable operation recovery | Draft; unconfigured-host blocking superseded by 0057 |
| [0057](0057-operator-direct-host-verification.md) | Operator-direct host verification without a configured Linux backend | Accepted |
| [0058](0058-durable-nats-failure-delivery.md) | Durable NATS failure delivery and replay | Accepted |
| [0059](0059-standalone-pr-merge-cli-stays-retired.md) | Standalone PR-merge CLI stays retired | Accepted |
| [0060](0060-pi-capability-sourceinfo-provenance-binding-removed.md) | Pi capability admission drops the sourceInfo provenance binding | Accepted |
| [0061](0061-filesystem-mode-and-ownership-are-host-policy.md) | Filesystem mode and ownership are host policy | Accepted |
| [0062](0062-git-library-subpackage.md) | hephaestus.git is the Git-family library subpackage | Proposed |
| [0063](0063-harness-model-transport-catalog.md) | Harness and model-transport catalog | Proposed |
| [0064](0064-documentation-path-reference-maintenance.md) | Living documents follow the paths they name | Proposed |
| [0065](0065-fleet-git-are-library-members.md) | hephaestus.fleet and hephaestus.git are library members | Accepted |
| [0066](0066-duplicate-plan-consolidation.md) | Operator-authorized consolidation of duplicate canonical plan records | Proposed |
| [0067](0067-pr-bound-repair-publication.md) | PR-bound repair publication uses receipts, namespaces, and exact leases | Accepted |
| [0068](0068-plan-decomposition.md) | Plan decomposition into single-PR epics | Proposed |
| [0069](0069-ephemeral-launch-intake.md) | The repository intake is one ephemeral worktree per launch | Proposed |
| [0070](0070-operational-failure-diagnostics-and-recovery.md) | Operational failures retain their causes and do not invent review verdicts | Proposed |
| [0071](0071-github-throttle-is-node-local.md) | The GitHub throttle is node local | Accepted |
| [0072](0072-codex-admission-artifact-identity.md) | Codex admission keeps one reviewed artifact manifest and one unsigned-tree digest | Accepted |
| [0073](0073-github-throttle-waits-on-the-reported-budget.md) | The GitHub throttle waits on the reported budget | Accepted |
| [0074](0074-worker-pool-leaves-own-patch-seams.md) | Worker pool leaves own patch seams and one-way dependencies | Accepted |
| [0075](0075-podman-codex-isolation-backend.md) | Podman codex isolation backend | Accepted (runner-label clause superseded by 0087) |
| [0076](0076-linux-podman-codex-adapter.md) | Linux x86_64 Podman Codex adapter | Accepted (optional-by-default stance superseded by 0086) |
| [0077](0077-review-exchange-carrier-reconciliation-retired.md) | Review-exchange carrier reconciliation is retired | Accepted |
| [0078](0078-worker-owned-stage-execution.md) | A Fleet stage belongs to the worker that runs it | Proposed |
| [0079](0079-review-panel-contracts-and-reference-composition.md) | Review panels use versioned contracts across compositions | Accepted |
| [0080](0080-selectable-artifact-storage-backends.md) | Selectable plan and review artifact storage | Accepted |
| [0081](0081-bounded-planning-reserve-and-fair-lookahead.md) | Bounded planning reserve and fair source lookahead | Accepted |
| [0082](0082-event-log-diagnostics-are-node-local.md) | Event-log diagnostics and run claims are node local | Proposed |
| [0083](0083-durable-two-host-stage-transport.md) | Durable private transport connects control and worker stage owners | Proposed |
| [0084](0084-neutral-isolation-adapter-package.md) | Neutral isolation contract module and adapter package identity | Accepted (optional stance superseded on linux x86_64 by 0086) |
| [0085](0085-host-mounted-isolation-relay.md) | Host-mounted isolation relay for the Linux Podman guest | Accepted |
| [0086](0086-mandatory-codex-isolation-enforcement.md) | Mandatory Codex isolation enforcement on linux x86_64 | Accepted |
| [0087](0087-macos-real-host-runner-label.md) | macOS real-host runner label | Accepted (runner-label clause of 0075 superseded) |
