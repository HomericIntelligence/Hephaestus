# ADR-0075: Podman codex isolation backend

- Status: Accepted
- Date: 2026-11-30
- Tracks: #3062
- Supersedes: ADR-0042 (guest topology and release-acceptance clause, in part)
- Related: ADR-0043, ADR-0072, #2887, #2977, #3019, PR #2888

## Context

ADR-0042 defines a version 1 adapter protocol and a fail-closed deployment
lock. It also defines a custom guest that uses Apple Virtualization.framework.
That guest design needs its own machine lifecycle, image signing, file-system
mounts, and descendant cleanup. The repository has no production adapter that
implements that guest design.

Hephaestus needs one production Codex isolation backend for bare-metal Apple
Silicon macOS. The backend must give the provider network access and deny
network access to commands that the provider starts. It must keep session
authority, Git operations, and publication on the host. It must stay optional.
An operator must select it explicitly. A stock installation must stay closed.

Podman supplies an Apple Hypervisor Framework (`applehv`) machine. Podman
recommends its macOS installer instead of Homebrew. A locked rootless machine
and two containers can carry the existing version 1 protocol. One container
runs Codex on an internal network. One relay container reaches an allowlist of
provider endpoints through a separate egress network. The pinned Linux command
sandbox denies command network access.

The repository already has two Podman seams. `hephaestus/fleet/podman.py`
defines `PodmanEngine` with a private `HOME`, private XDG directories, bounded
commands, and strict identity checks. That module manages same-host Linux
containers only. `hephaestus/automation/podman_machine_supervisor.py` defines
`validate_podman_machine_name` and a named-connection-versus-machine identity
comparison. The supervisor owns no machine create or remove authority. Neither
module creates machines, loads machine images, records ownership, or runs a
transaction.

## Decision

Hephaestus adopts a locked rootless Podman backend for the production Codex
isolation adapter. The adapter stays optional. ADR-0043 stays active. An
operator selects the adapter by explicit configuration. The backend does not
change the version 1 request, prepared result, final result, or the `prepare`,
`invoke`, and `destroy` operations from `hephaestus/agents/codex_isolation.py`.

The supported host is bare-metal `darwin/arm64`. It uses Apple
Virtualization.framework through the `applehv` provider. The release manifest
lists each supported macOS build. The clean-host evidence lane uses a
self-hosted runner group with the label `hephaestus-codex-realhost`. The
repository CI operator owns that group and its reimage procedure. A fail-closed
`clean-preflight` job checks the host before any evidence job runs. The
operator-managed runner with its own Podman installation and its loop-owned
`hephaestus-ci` machine stays outside that lane.

The backend uses one owner-only installation root. Each deployment has one
nonblocking exclusive lock. Install state, journals, and the active record are
canonical JSON files with mode `0600`. The path checks reject symlinks and path
escape. A transaction journal records the prior active deployment, Podman
ownership, package receipt and bill of materials, candidate machine identity,
image digest, release directory, and completed phase. The installer reconciles
the journal before it starts new work. `active.json` is replaced atomically
only after every check passes.

The release catalog locks Podman `v5.8.2`, the macOS ARM64 installer package
`podman-installer-macos-arm64.pkg` and its SHA-256 digest, and the
`containers/podman-machine-os` `v5.8.2` machine image
`podman-machine.aarch64.applehv.raw.zst` and its SHA-256 digest. The signed
manifest binds the Hephaestus source, adapter wheel, installed-tree format,
Podman package, machine image, OCI image, base image, Codex artifact, relay
allowlist, supported host tuple, and protocol versions. The installation
verifies the downloaded machine image against both its digest and its machine
OS release identity. A strict parser rejects unknown fields, wrong types,
out-of-range values, and missing identity or digest bindings. Values that the
approved plan does not pin carry placeholders. The release builder binds them
before it signs a release.

Ownership follows one rule. When the exact locked Podman installation exists
and the adapter did not create it, the adapter records it as operator-owned and
does not modify or remove it. An incompatible operator-owned installation stops
the transaction before any machine or image change. Only a release-owned Podman
package may be upgraded or removed by the adapter. Removal deletes only machines
and images in the ownership record. It preserves all unrecorded machines and
all operator-owned Podman installations.

The release uses a uniquely named candidate machine. The name binds the release
digest. Machine creation uses `--provider applehv`, `--rootful=false`,
`--update-connection=false`, 4 CPUs, 8192 MiB memory, and a 20 GiB disk. The
machine does not mount the operator home. It does not change the operator's
default Podman connection. A bounded worktree snapshot and the required Git,
plugin, profile, and executable snapshots move into a nonce-bound guest
directory. Only that directory is mounted into the runtime container.

The threat model has four boundaries. The host is trusted for session
authority and publication. The machine and OCI image are trusted only after
digest and identity checks. The provider and its transport are untrusted input.
Repository content, issue text, review text, tool results, and agent output are
untrusted data. Protected assets are temporary authentication, provider
credentials, worktree content, Git signing material, and operator state. The
relay keeps temporary authentication in memory and removes it after every
success, failure, cancellation, timeout, and `destroy` call. The runtime
container receives no real provider credentials. The command sandbox has a
separate network namespace with no network interfaces. Podman, the machine, the
relay, and the Linux command sandbox together deny direct Internet, relay
bypass, DNS, UDP, and IPv6 access from commands. No single container boundary
makes that claim alone.

Deployment-lock V2 extends the version 1 lock. It binds the release manifest,
Podman executable and receipt, install-state record, machine identity, machine
image, OCI archive and loaded digest, relay policy, supported host, and
resources. The version 1 lock stays the sole admission contract for complete
existing version 1 deployments. The production Podman entry point requires V2.
Verification happens before adapter import. One admission owner remains in
`hephaestus/agents/codex_adapter_admission.py`.

The new module reuses the two existing Podman seams. It reuses the
private-environment and strict identity-validation patterns of
`hephaestus/fleet/podman.py`. It reuses `validate_podman_machine_name` and the
named-connection-versus-machine comparison from
`hephaestus/automation/podman_machine_supervisor.py`. It builds new code for
machine creation, machine images, ownership, install state, and transactions.

The #2977 signed host-control service is the single host-control-service
owner. This adapter adds no second host control service. It does not supersede
the accepted #2977 design. It implements no ADR-0061 protocol operation. The
ADR-0061 service implements no adapter `prepare`, `invoke`, or `destroy`
operation. The plan-GO record for #2977 is the authority until the signed
host-control record lands. ADR-0072 stays accepted and relevant to admission
identity. Session, private-profile, and contamination requirements from #2887
and the strict admission from #3019 and PR #2888 stay in force.

## Alternatives considered

- Extend the custom Virtualization.framework guest from ADR-0042. Rejected.
  It keeps a second machine lifecycle and a second image-signing path.
- Use Homebrew to install Podman. Rejected. Podman recommends the signed macOS
  installer on the supported host.
- Mount the operator home into the machine. Rejected. It exposes unrelated
  conversations, configuration, sessions, and credentials.
- Give the runtime container the provider relay route. Rejected. Commands then
  share the provider network path.
- Keep the version 1 lock for the production Podman entry point. Rejected. It
  cannot bind a Podman installer, machine image, machine identity, OCI image,
  relay policy, or install-state record.
- Add a second host control service. Rejected. #2977 already owns that role.

## Consequences

The adapter stays optional. An operator must give explicit selection and
complete locked evidence before the adapter can run. A missing artifact, a
changed digest, an unknown field, or an incomplete ownership record stops the
transaction. A failed first installation leaves `active.json` absent and
removes the candidate state. A failed upgrade keeps the prior deployment active.
`rollback` and `remove` record their effects and preserve operator-owned state.

The ADR-0042 version 1 deployment lock stays the sole adapter-admission
contract for complete existing deployments. The ADR-0042 custom guest topology
is superseded in part by this decision. The ADR-0042 release-acceptance clause
at `docs/adr/0042-codex-implementation-process-boundary.md:152-157` is
superseded in part. Its named gate test
`tests/integration/test_codex_macos_vm_boundary.py::test_real_vm_uses_bound_linux_codex_identity`
does not exist at the pinned base and is referenced only by that ADR. Its
intent is re-mapped to
`tests/integration/test_codex_podman_adapter_real_host.py::test_start_and_resume_require_exact_bound_identity`
and the `-m codex_podman_host` suite. Those tests fail closed under
`--require-codex-podman-host` and never skip. ADR-0043 and #3059 keep their
behavior. Mandatory enforcement needs a separate reviewed change.
