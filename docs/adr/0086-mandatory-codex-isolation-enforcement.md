# ADR-0086: Mandatory Codex isolation enforcement on linux x86_64

- Status: Accepted
- Date: 2026-12-21
- Tracks: #3850
- Supersedes: ADR-0043
- Related: ADR-0042, ADR-0075, ADR-0076, ADR-0084, ADR-0085, #3062, #3802

## Context

ADR-0042 required an external isolation adapter for Codex implementation
jobs. ADR-0043 relaxed that requirement to optional selection until #3062
supplied a working production adapter and real-host evidence. ADR-0076 added
the Linux `x86_64` Podman adapter. ADR-0084 moved the adapter package to the
neutral harness contract, and ADR-0085 added the host-mounted relay.

Issue #3062 supplied the release catalog identities and the accepted real-host
evidence. The real-host run on a Linux `x86_64` host with enroot passed 16 of
16 checks in srun job 2410575. The project accepted that evidence and the
assumption that a Podman-enabled Linux `x86_64` host supports the same
lifecycle. The catalog now holds the real guest base-image reference and
digest, the digest-pinned forwarder image, and the relay settings.

Issue #3062 closed on 2026-12-21. Its closure does not activate the gate.
Issue #3850 is the separate reviewed change that activates the gate.

## Decision

### 1. Supported host set

`host_requires_codex_isolation()` in
`hephaestus/agents/codex_adapter_admission.py` defines the supported set. It
returns true only when the host platform is `linux` and the host machine is
`x86_64`. The function accepts the `host_platform` and `host_machine` seams
and defaults to `sys.platform` and `platform.machine()`.

### 2. Dispatch fail-closed rule

On a supported host, a Codex implementation job (`execution_request.role` is
`AgentRole.IMPLEMENTER`) requires a complete adapter selection. The selection
has the adapter entry-point name, the deployment-lock path, and the expected
SHA-256. The dispatch layer in `worker_pool._invoke_agent` checks the job
before it resolves the provider. A job with no selection or a partial
selection raises `CodexIsolationError("codex_adapter_not_selected")`, and the
worker returns one `JobResult` with that error code. The worker does not call
the native runner.

A job with a complete selection keeps the existing adapter path and its
fail-closed admission, execution, and cleanup checks. A Codex job without an
execution request and a Codex job in a non-implementation role keep their
current behavior. On every host outside the supported set, a Codex
implementation job without a complete adapter selection keeps the native
runner. A complete selection still uses the adapter path.

Commit-message text generation has no adapter operation. On a supported host,
the commit-message path does not start native Codex. The commit helper logs the
failure and uses its deterministic fallback message.

### 3. Fleet configuration rule

On a supported host, `validate_fleet_config` requires the complete adapter
selection in the pipeline configuration: `codex_isolation_adapter`, a
deployment-lock path, and a deployment-lock SHA-256. A missing or partial
selection fails with `fleet_pipeline_provider_configuration_invalid`. On an
unsupported host, `validate_fleet_config` rejects every configured Codex
adapter selection field, including a partial selection. The
`fleet_job_requires_new_admission` check is unchanged. A Fleet job passes to
its admitted executor before the local dispatch guard.

### 4. Preserved contracts

The platform-independent predicate
`requires_codex_implementation_isolation()` stays unchanged. Publication-scope
capture continues to use that predicate, including for native Codex without a
complete adapter selection on an unsupported host. The version 1 macOS
deployment path and its admission gate stay unchanged. The macOS adapter track
remains #3802. The native-fallback statement in ADR-0044 now applies only to
hosts outside the supported set.

### 5. Migration path

An operator on a supported host must install the released adapter and set the
three selection values. The
[Codex Podman adapter runbook](../runbooks/codex-podman-adapter.md) contains the
migration steps. Unsupported platforms need no change. The
failure code `codex_adapter_not_selected` names the recovery step.

## Alternatives considered

- Keep optional selection. Rejected because the supported set now has accepted
  evidence and needs the reviewed isolation boundary.
- Enforce in `requires_codex_implementation_isolation()`. Rejected because
  publication-scope capture uses that predicate and must stay
  platform-independent.
- Fall back to the native runner when admission fails. Rejected because it
  weakens an explicit isolation boundary.
- Enforce on all platforms. Rejected because the macOS slice needs its own
  reviewed change in #3802.

## Consequences

On `linux/x86_64`, a stock Codex implementation job without adapter selection
fails with `codex_adapter_not_selected`. Operators must complete the adapter
selection. Commit-message generation uses the deterministic fallback on
supported hosts. Fleet runs on supported hosts must supply the complete
selection in their configuration. Unsupported platforms keep the native Codex
runner only when no complete adapter selection is supplied, and Fleet rejects
any configured adapter selection there. Non-implementation Codex roles keep
their current behavior.

Rollback reverts the dispatch guard and the Fleet validation change. It does
not change stored data.
