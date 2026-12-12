# ADR-0082: Neutral isolation contract module and adapter package identity

- Status: Accepted
- Date: 2026-12-11
- Tracks: #3919, #3062
- Supersedes in part: ADR-0076 (the adapter package path and entry-point identity it names)
- Related: ADR-0042, ADR-0043, ADR-0072, ADR-0075, AchaeanFleet #839 and #840

## Context

The shared lifeboat guest root merged into AchaeanFleet as `achaean-lifeboat`
(AchaeanFleet #840). Every fleet base builds on that root, so a bounded,
one-shot guest can run any fleet image.

The Hephaestus side of the isolation lane still carried Codex-only naming. The
protocol module was `hephaestus/agents/codex_isolation.py`. The adapter wheel
was `packages/hephaestus_codex_podman_adapter/`, with distribution
`hephaestus-codex-podman-adapter`, package `codex_podman_adapter`, and entry
points `codex-podman` and `codex-podman-applehv` under the group
`hephaestus.codex_isolation_adapters`.

The guest contract must become harness-agnostic. Later slices stage the guest
image from the lifeboat digest, mount the relay from the host, and bind more
than one harness. A package identity that names one harness works against
that direction.

## Decision

### 1. A neutral contract module holds the harness-agnostic primitives

`hephaestus/agents/agent_isolation.py` holds the pieces of the isolation
contract that do not depend on one harness: the canonical value encoding, the
run nonce, the field validators, the file identity types, the guest target
constants, and the neutral entry-point group
`hephaestus.agent_isolation_adapters`.

`hephaestus/agents/codex_isolation.py` becomes the Codex protocol layer on
top of it. It holds the Codex release parsing, the version 1 and version 2
request, prepared, and result schemas, the stable error taxonomy, and the
guest executable staging. It imports the neutral primitives and re-exports
every public name it exported before this change. Existing import sites and
tests do not change.

The isolated-adapter sandbox serves the neutral module as host-owned source,
next to the protocol module. Its imports bypass the capability wrapper for
the same reason the protocol's imports do, and it receives the protocol
builtins with only `__import__` guarded. The locked adapter tree keeps the
restricted safe builtins and the closed import audit. The neutral module is
standard-library-only host source in the same trust class as the protocol
module; the closed finder and the audit rules do not change.

### 2. The adapter package carries a neutral identity

- Directory: `packages/hephaestus_agent_isolation_adapter/`
- Distribution: `hephaestus-agent-isolation-adapter`
- Package module: `agent_isolation_adapter`
- Entry-point group: `hephaestus.agent_isolation_adapters`
- Entry-point names: `podman-linux` and `podman-applehv`
- Console script: `hephaestus-install-agent-isolation-adapter`
- Install extra: `agent-isolation-adapter`
- Runtime guest container prefix: `isolation-adapter-`
- Runtime image user and group: `isolation`

The release catalog, release build script, installer constants, admission
group resolution, runbook, README, and COMPATIBILITY references moved to the
new identity in the same change.

### 3. Contract values do not change

The stable error code values keep their historical `codex_adapter_*` names.
They are operator-visible contract values. The request, prepared, and result
schema versions and field sets do not change. The adapter API version stays
at 1, and the deployment lock schemas do not change.

The Codex protocol layer stays Codex-named. A harness-agnostic protocol
schema arrives with the lifeboat image swap, where it has a concrete consumer.

## Alternatives considered

- **Rename every symbol in the Codex layer.** Rejected for this change. The
  version 1 and version 2 schemas validate Codex release and host identity
  fields. Renaming them implies a protocol migration that has not been
  designed. The error codes and schema values are wire contract.
- **Keep the Codex package identity and add a neutral alias.** Rejected. Two
  identities for one wheel double the release catalog, installer, and lock
  surface, and the alias would outlive the rename.
- **Move the adapter package to another repository.** Rejected. The adapter
  is the Hephaestus loop's isolation implementation. The ecosystem owns the
  guest root, not the loop's admission and installer.

## Consequences

### Positive

- One neutral home owns the contract primitives. The Codex layer builds on
  it, and later harness bindings can build on it too.
- The package identity no longer presumes one harness.
- One deployment identity migration covers the whole rename.

### Negative

- Existing deployments must be re-deployed with the installer. The deployment
  lock binds the distribution name, the entry-point identity, and the
  installed tree manifest. The adapter stays optional, and a stock
  installation stays closed.
- Generated resource names use the new `hephaestus-isolation-` and
  `isolation-adapter-` prefixes. Resources under the old prefixes are not
  discovered by the new code and need manual removal.

### Neutral

- Evidence artifacts keep their historical names: the real-host workflow, the
  real-host test file name, and the #3062 evidence directory names. They
  record the Codex deployment evidence lineage, not the package identity.
- ADR-0075 and ADR-0076 stay immutable. Their package path statements are
  superseded in part by this ADR.

## References

- Issue #3919 — neutral agent isolation contract and adapter package.
- Issue #3062 — Codex isolation adapter umbrella.
- ADR-0075 — Podman codex isolation backend (macOS).
- ADR-0076 — Linux x86_64 Podman Codex adapter.
- AchaeanFleet #839 and #840 — the shared lifeboat root image.
