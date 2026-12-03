# ADR-0076: Linux x86_64 Podman Codex adapter

- Status: Accepted
- Date: 2026-12-03
- Tracks: #3062
- Related: ADR-0042, ADR-0043, ADR-0072, ADR-0075, #2887, #2977, #3019, PR #2888, PR #3826, #3059, #3796

## Context

ADR-0042 defines the version 1 Codex isolation adapter protocol: a locked,
self-contained guest that stages a verified Codex executable, runs one
implementation command, and proves that no descendants remain. ADR-0075
places that design on bare-metal `darwin/arm64` with Apple
Virtualization.framework through Podman `applehv`. That backend cannot run
on this Linux host.

The Linux host that runs the Hephaestus loop has Podman available but needs
a backend that uses the installed host Codex instead of a downloaded release
artifact. No version pin may be imposed on the host binary. The adapter must
stay optional. A stock installation must stay closed. Real-host evidence is
still required before any mandatory enforcement change.

## Decision

Hephaestus gains a Linux x86_64 Podman Codex adapter. The adapter stays
optional. An operator selects it by explicit configuration. The supported host
is bare-metal Linux `x86_64` with Podman available. No Apple Virtualization
framework is required.

The adapter package is the self-contained wheel under
`packages/hephaestus_codex_podman_adapter/`. It imports only the standard
library, its own root, and `hephaestus.agents.codex_isolation`. It is the only
adapter implementation for Linux.

The adapter has no downloaded release artifact and no pinned Codex version.
The installed host executable is the source of truth. The installer measures
it at install time. The version output, executable size, and executable
digest are recorded in the deployment lock, never in a version-range gate.
No version pin exists in protocol code, in admission, or in the installer.
Re-pinning a Codex version needs a separate reviewed change.

Admission stays in `hephaestus/agents/codex_adapter_admission.py`. It gains a
version 2 deployment lock. A version 2 lock binds the adapter distribution,
entry point, host Codex identity (version output, size, executable path and
sha256), guest image digest and platform, `x86_64-unknown-linux-musl` target,
and protocol versions. It carries no Codex release tag, archive, or Sigstore
artifact. The version 2 lock is the only admission contract for the Linux
Podman adapter. The lesser-known macOS version 1 lock stays the sole
contract for complete existing version 1 deployments.

The hard gate for a version 2 lock is `linux` host, `x86_64` host machine,
and a resolvable `podman` executable. Any failure under either lock stops
admission before any adapter import.

The installer is `hephaestus/automation/codex_adapter_installer.py`. It loads
the canonical Linux release catalog
(`hephaestus/automation/codex_adapter_release_catalog_linux.json`), verifies
the adapter wheel against the catalog, builds the owner-only installed tree,
computes the consensus tree manifest and digest, writes the canonical
deployment lock, and records the deployment through the confined install-state
store at `~/.config/odysseus`. Removal is conservative: it journals the
removal, unlinks the prior active record, and preserves the tree, the lock,
and the wheel as evidence. Diagnostics read the store without modifying
anything.

Real container lifecycle — guest image load, container create, start,
attach, and destroy — stays untested on hosts without Podman. The adapter
cannot be validated against a local host without Podman and must not be
advertised as real-host verified. Slice D real-host evidence is pending.
The adapter stays optional. Mandatory enforcement needs a separate reviewed
change.

## Alternatives considered

- Extend ADR-0075 by making its Apple HV design reusable on Linux. Rejected.
  Different host class, different lifecycle and different threat boundary.
- Keep the version 1 lock with a downloaded aarch64 artifact on Linux.
  Rejected. The host binary is the source of truth; a downloaded artifact
  contradicts that.
- Pin a Codex version range. Rejected. The adapter must use whatever the host
  machine has installed.
- Distribute the base image through OCI. Rejected for now. No distribution
  requirement is approved for the Linux base image. The install-time
  installer binds the host binary; the catalog carries a placeholder base
  image reference. A complete image distribution path is not claimed.
- Inline the installer in `codex_adapter_distribution.py`. Rejected. The
  distribution module already serves the macOS backend and stays focused on
  strict release-manifest and lock models. The Linux installer adds a
  parallel, host-specific catalog and installer.

## Consequences

The adapter stays optional. An operator selects it by explicit configuration.
A missing executable, a pinned version, or a lock that fails validation
stops admission before adapter import. A failed install leaves no active
record and preserves the tree for evidence. A failed removal preserves the
tree and the lock and is journaled.

The version 1 lock stays the sole adapter-admission contract for complete
existing version 1 deployments. The version 2 lock is the only contract for
the Linux Podman adapter. ADR-0042 stays active as the protocol definition.
ADR-0075 stays active for the macOS branch. Admission identity and
artifact-verification identity from ADR-0043 and ADR-0072 stay in force.

The macOS path is reserved in #3802 and is not superseded by this ADR. The
real-host container lifecycle remains the last untested stage. Slice D must
land before mandatory enforcement is considered.
