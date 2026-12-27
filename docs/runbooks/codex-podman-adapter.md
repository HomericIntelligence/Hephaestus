# Runbook: Install, diagnose, and remove the Linux Podman isolation adapter

Use this runbook when an operator needs to install the Linux x86_64 Podman
isolation adapter, verify its state, or remove it. The adapter package is
harness-neutral; this deployment stages the host Codex executable.

## Before you start

- Read [ADR-0076](../adr/0076-linux-podman-codex-adapter.md),
  [ADR-0075](../adr/0075-podman-codex-isolation-backend.md), and
  [ADR-0086](../adr/0086-mandatory-codex-isolation-enforcement.md) for
  context. ADR-0076 covers the Linux adapter. ADR-0075 covers the macOS
  adapter and is a separate track.
- Confirm that the host is bare-metal Linux `x86_64` with Podman available.
  The installed host `codex` binary is the source of truth. There is no pinned
  Codex version.
- Issue #3062 supplies the accepted real-host lifecycle and clean-install
  evidence. On Linux `x86_64`, Codex implementation jobs require the complete
  adapter selection. Issue closure alone does not activate the gate; ADR-0086
  activates it on the supported set.
- The adapter selection is mandatory on Linux `x86_64`. Other platforms keep
  the native Codex runner when no complete adapter selection is supplied.

## Migration

On a `linux` host with machine `x86_64`, Codex implementation jobs require
the complete adapter selection:

- `codex_isolation_adapter` (`--codex-isolation-adapter`): the installed
  adapter entry point name (`podman-linux` for this adapter).
- `codex_isolation_deployment_lock` (`--codex-isolation-deployment-lock`):
  the absolute path to the deployment lock.
- `codex_isolation_deployment_lock_sha256`
  (`--codex-isolation-deployment-lock-sha256`): the expected lowercase
  SHA-256 of that lock.

A Codex implementation job with no selection or an incomplete selection fails
with `codex_adapter_not_selected`. It does not fall back to the native runner.
To migrate, install the released adapter and set these three values. Re-run
the installer after any change to the adapter wheel or the guest image. Do not
copy a lock from a different host.

On other hosts, including `darwin/arm64`, Codex implementation keeps the
native runner and its configured defaults when no complete adapter selection
is supplied. A complete selection still uses the adapter path. On supported
hosts, the Fleet pipeline validates the same complete selection before it
starts. On unsupported hosts, the Fleet pipeline rejects any configured Codex
adapter selection. Commit-message generation on supported hosts uses the
deterministic commit-message fallback and does not start native Codex. The
macOS adapter track is #3802. The version 1 macOS deployment path and its
admission gate stay unchanged.

## Layout

| Path | Role |
| ---- | ---- |
| `hephaestus/automation/codex_adapter_installer.py` | Installer, diagnostics, and removal. |
| `hephaestus/automation/codex_adapter_release_catalog_linux.json` | Canonical Linux release catalog (sha256-pinned by the installer). |
| `packages/hephaestus_agent_isolation_adapter/` | Self-contained adapter wheel. |
| `~/.config/odysseus/install-state/` (per the confined store) | Install-state records, active/prior records, and journal. |

## Install

```bash
cd packages/hephaestus_agent_isolation_adapter
python3 -m build --wheel --outdir <dir>
```

Then call the installer through its public API. Do not rebuild the wheel
by hand.

```python
from pathlib import Path
from hephaestus.automation.codex_adapter_installer import install_adapter

result = install_adapter(
    wheel_path=Path("<wheel>"),
    install_root=Path("<install-root>"),
    command=("codex",),
)
```

Install refuses an unsupported platform, a missing Podman executable, or a
wheel that does not match the catalog. A failed install leaves no active
record and removes the candidate tree and lock.

### Guest base image

The installer pulls the guest base image and verifies it before it writes the
deployment lock. The reference and digest come from the release catalog
(`base_image_ref` and `base_image_digest`). An unconfigured catalog fails the
install before the lock is written; the failure path leaves no lock and no
active record.

The pull uses the host's Podman authentication. For a private registry, run
`podman login <registry>` before you install. The lock binds the catalog
digest. If the image is removed from the host after install, re-run the
installer to restore it.

### Provider relay and forwarder

When the release catalog configures the relay (`forwarder_image_ref`,
`forwarder_image_digest`, `relay_endpoint`, `relay_max_body_bytes`), the
installer pulls the digest-pinned forwarder image, verifies the local digest,
extracts the static `relay-forwarder` binary into the install root
(`forwarder/relay-forwarder`, mode 0755), and writes a version-3 deployment
lock. A catalog without a configured forwarder keeps the version-2 lock and
logs one warning.

The host relay is a subprocess the worker spawns (`python -m
agent_isolation_adapter.relay_server`). The worker starts it for each V3
attempt and removes the per-run socket directory on teardown. The worker
creates one owner-only (0700) node-local directory and passes the socket path
and configuration in one JSON document on stdin. The relay binds the
nonce-named unix socket with mode 0600, writes
`ready` on stdout once the socket is bound, and reads the document from
stdin. The provider credential stays in host memory: it travels only on
stdin, is released only for the pinned endpoint and the armed nonce, and is
wiped on every exit path.

The guest container keeps `--network=none`. The adapter bind-mounts the relay
socket and the forwarder binary read-only and sets the forwarder as the
entrypoint with the fixed argv:

```text
relay-forwarder --listen <guest_listener_address> --socket <guest socket> \
    --token <run token> [--bring-up-lo] -- <guest command...>
```

The token on the argv is the per-run token (`token_delivery` =
`forwarder_argv`), never the provider credential. The forwarder listens on
the request's `guest_listener_address` loopback address (default
`127.0.0.1:8080`), replaces every guest `Authorization` header with
`Authorization: Bearer <run token>`, and proxies to the socket. The relay
rejects any other token before it contacts the provider, then sends
`Authorization: Bearer <provider credential>` to the allowlisted endpoint.

With `--bring-up-lo` the forwarder brings the loopback interface up before
it serves. A failed bring-up is fatal: the forwarder exits non-zero and the
guest command never starts. Without the flag the call is skipped; runtimes
that pre-up `lo` (enroot `--net`) need nothing.

Loopback reachability under `podman --network=none` is an open evidence
item. The real-host loopback check is optional evidence and not an install
gate.

## Diagnose

```python
from pathlib import Path
from hephaestus.automation.codex_adapter_installer import diagnose_install

report = diagnose_install(Path("<install-root>"))
```

The report is read-only. It names the active release, its manifest digest,
and the install root.

## Remove

```python
from pathlib import Path
from hephaestus.automation.codex_adapter_installer import remove_install

removed = remove_install(Path("<install-root>"))
```

Removal journals the removal and deletes the prior active record. The
extracted tree, deployment lock, and wheel are preserved as evidence. Do
not remove the extracted tree or the lock manually.

## Troubleshoot

- `ADMISSION refused` — confirm the host is `linux/x86_64` and `podman` is on
  the approved PATH. Confirm the lock was rebuilt after the wheel changed.
- `installer refused the wheel` — confirm the wheel filename and tag set
  exactly match `codex_adapter_release_catalog_linux.json`. Any change to the
  wheel requires a catalog identity change and a rebuild.
- `admission refused the executable` — confirm the measured executable is
  regular, non-symlink, and executable. Confirm the lock records its current
  sha256.
- `container lifecycle unavailable` — Podman is missing or not in the approved
  PATH. Re-verify the host before continuing. Do not bypass the admission
  gate.

## Verify the result

After a successful install, run the installer tests and the admission tests.
Record the release ID, the lock digest, and the installer command output in
the related issue. Do not record credentials, private environment values, or
the contents of the installed-tree manifest.

## Bare-metal Apple Silicon macOS adapter — release evidence lane

This section covers the AppleHV adapter on a clean bare-metal `darwin/arm64`
host. It is separate from the Linux adapter section above. The Linux
supported-set gate does not apply to this macOS track. Make the macOS adapter
mandatory only in a separate reviewed change for #3802.

### Clean-host prerequisites

The repository CI operator owns the host, the base image, and enrollment. Do
not use a shared developer Mac and do not use the operator-managed runner from
`docs/runbooks/local-ci-podman.md`. That runner keeps its own Podman
installation and "hephaestus-ci" machine. It cannot pass the preflight.

The clean base image contains only Python 3.13, `uv`, `git`, the `gh` CLI, and
the GitHub Actions runner service. It must not contain any of these items:

- A `podman` executable on `PATH`.
- A Podman package receipt.
- A Podman configuration file or machine state.
- An adapter wheel, install root, or active deployment.
- A previous adapter session, profile, or temporary credential.

Before dispatch, confirm the exact supported macOS build from the signed
release manifest. The preflight job checks `uname -m`, `sw_vers`, each absence
listed above, and the install root. The job fails closed. It does not clean a
host and it does not remove an existing installation.

### Install root and resources

Use an absolute, owner-only install root outside any repository worktree. The
release evidence commands use:

```bash
CODEX_ADAPTER_INSTALL_ROOT=/Users/ci-runner/hephaestus-isolation-adapter
RELEASE_ASSETS="$PWD/build/release-assets"
CODEX_ADAPTER_RELEASE_MANIFEST="$RELEASE_ASSETS/release-manifest.json"
```

The base install root and every child install root must be absent before the
clean-host gate. Use `$CODEX_ADAPTER_INSTALL_ROOT/criterion-1` through
`$CODEX_ADAPTER_INSTALL_ROOT/criterion-7` for the seven workflow criteria.
Keep `$RELEASE_ASSETS` outside every install root. Do not move the manifest or
another release asset into an install root. Do not delete an install root to
make a criterion start.

The adapter owns one rootless AppleHV machine named
`hephaestus-isolation-<release-digest>`. The machine uses 4 CPUs, 8192 MiB of
memory, and a 20 GiB disk. It does not mount the operator home. It does not
change the operator default Podman connection. The runtime container uses only
the internal Podman network. The relay container also uses a separate egress
network.

### Build the signed release on a separate macOS build host

Use a macOS build host that is separate from the clean evidence runner. Obtain
the locked Podman installer, the matching AppleHV machine image, and the Linux
ARM64 Codex artifact. Measure the base-image digest and the Podman package
signing identity. Select an explicit signer. Keep each input in `build/` and
do not use a placeholder as a measured value.

Set these variables to the measured values for the candidate release:

```bash
RELEASE_TAG=<vX.Y.Z>
RELEASE_ID=<release-identifier>
SOURCE_SHA="$(git rev-parse HEAD)"
CODEX_BINARY=<absolute-path-to-the-linux-arm64-codex-artifact>
CODEX_RELEASE_TAG=<codex-upstream-release-tag>
CODEX_RELAY_ENDPOINT=<approved-https-relay-endpoint>
BASE_IMAGE_DIGEST=<measured-base-image-digest>
PODMAN_SIGNING_IDENTITY=<measured-package-signing-identity>
RELEASE_SIGNER=<absolute-path-to-the-signer>
```

Build every release asset and save the builder summary:

```bash
uv run --locked python scripts/build_codex_adapter_release.py \
  --repo-root . \
  --output-root build/codex-adapter-release \
  --release-id "$RELEASE_ID" \
  --source-revision "$SOURCE_SHA" \
  --supported-build "$(sw_vers -buildVersion)" \
  --codex-binary "$CODEX_BINARY" \
  --codex-release-tag "$CODEX_RELEASE_TAG" \
  --relay-endpoint "$CODEX_RELAY_ENDPOINT" \
  --base-image-digest "$BASE_IMAGE_DIGEST" \
  --podman-signing-identity "$PODMAN_SIGNING_IDENTITY" \
  --podman-installer build/codex-adapter-inputs/podman-installer-macos-arm64.pkg \
  --machine-image build/codex-adapter-inputs/podman-machine.aarch64.applehv.raw.zst \
  --signer "$RELEASE_SIGNER" \
  | tee build/codex-adapter-release-summary.json

python3 -c 'import json, sys; summary = json.load(sys.stdin); assert summary["signature_status"] == "signed"' \
  < build/codex-adapter-release-summary.json
```

Stop if the summary is not signed. The output directory contains the bound
release catalog, signed manifest, adapter wheel, OCI archive, SBOM,
provenance, checksums, Codex artifact, Podman installer, and machine image.
The manifest and checksum records bind every released asset. Run the focused
release-artifact tests before publication.

### Create, upload, and publish the signed release

Use the manual-tag recovery path in [RELEASING](../RELEASING.md). The tag must
be a signed `vX.Y.Z` tag for `$SOURCE_SHA`. Stop if the tag or release already
exists. Do not retag another commit and do not replace an existing release.

Create and push the signed tag, create a draft with the source-SHA marker, and
upload every adapter asset while the release is still a draft:

```bash
git tag -s "$RELEASE_TAG" "$SOURCE_SHA" -m "Release $RELEASE_TAG"
git push origin "$RELEASE_TAG"
gh release create "$RELEASE_TAG" \
  --draft \
  --title "$RELEASE_TAG" \
  --notes "<!-- hephaestus-source-sha:$SOURCE_SHA -->"
gh release upload "$RELEASE_TAG" build/codex-adapter-release/* --clobber
gh release view "$RELEASE_TAG" --json isDraft,body,assets
```

Confirm that the release is a draft, that its body contains the exact source
marker, and that every builder output asset is present. Dispatch the Release
workflow for the same tag. The workflow publishes the existing draft after its
checks pass:

```bash
gh workflow run release.yml -f tag="$RELEASE_TAG"
gh run list --workflow release.yml --event workflow_dispatch \
  --branch "$RELEASE_TAG" --limit 1
```

Watch the selected run to completion. Confirm publication and the immutable
source marker before evidence dispatch:

```bash
gh release view "$RELEASE_TAG" --json isDraft,isImmutable,body,assets,url
```

Do not add or replace an asset after immutable publication. If an asset is
absent or wrong, stop and make a new release.

### Stage external assets on the clean evidence runner

Reimage and enroll the evidence runner as described below. Configure the
`CODEX_AUTH_JSON` secret with real provider authentication and the
`CODEX_ADAPTER_FIXTURE_GH_TOKEN` secret with release-read access and the
required issue, content, and pull-request access to the fixture repository.
The workflow materializes the Codex authentication only after
`clean-preflight`. It removes that temporary authentication directory after
the evidence steps. It never writes either secret to an evidence artifact.

Download the published assets into a directory outside every install root:

```bash
mkdir -p "$RELEASE_ASSETS"
gh release download "$RELEASE_TAG" --dir "$RELEASE_ASSETS" --clobber
uv run --locked pytest tests/integration/test_codex_adapter_package_artifact.py \
  --require-codex-podman-host \
  --codex-adapter-release-manifest "$CODEX_ADAPTER_RELEASE_MANIFEST" \
  --override-ini="addopts=" -v --strict-markers
```

For a direct installer check, supply the same external asset directory to the
production CLI. Use a fresh child root:

```bash
uv run --locked hephaestus-install-agent-isolation-adapter install \
  --release-manifest "$CODEX_ADAPTER_RELEASE_MANIFEST" \
  --release-assets "$RELEASE_ASSETS" \
  --install-root "$CODEX_ADAPTER_INSTALL_ROOT/criterion-1"
```

The activation output names the release ID, candidate machine, loaded OCI
digest, Podman ownership class, and deployment-lock path. Record the output
unchanged under `build/evidence/codex-adapter-3062/`. If Podman is absent, the
installer verifies the locked official package and asks for explicit operator
consent before privileged installation. If Podman is present, the installer
records it as operator-owned and does not change or remove it.

### Diagnostics

```bash
hephaestus-install-agent-isolation-adapter diagnose \
  --install-root "$CODEX_ADAPTER_INSTALL_ROOT" --json
```

The read-only report names the active release, the machine, the manifest
digest, the lock digest, the resource values, and the ownership class. Keep
the report with the evidence.

### Upgrade, rollback, and removal

Set `NEW_RELEASE_MANIFEST` and `NEW_RELEASE_ASSETS` to the new signed manifest
and its external asset directory before an upgrade.

```bash
hephaestus-install-agent-isolation-adapter upgrade \
  --release-manifest "$NEW_RELEASE_MANIFEST" \
  --release-assets "$NEW_RELEASE_ASSETS" \
  --install-root "$CODEX_ADAPTER_INSTALL_ROOT"
hephaestus-install-agent-isolation-adapter rollback \
  --install-root "$CODEX_ADAPTER_INSTALL_ROOT"
hephaestus-install-agent-isolation-adapter remove \
  --install-root "$CODEX_ADAPTER_INSTALL_ROOT"
```

An upgrade keeps the prior deployment active until every check passes. A
failed first install leaves `active.json` absent and removes the candidate
machine, image, release directory, and temporary authentication. If the
transaction installed Podman, it removes only the exact files in the recorded
bill of materials. If an identity changed or a removal is incomplete, the
state is degraded. Stop and follow the journal entry; do not delete files by
hand. Rollback validates the retained predecessor before it selects it. Remove
deletes only machines and images in the ownership record.

### Operator-owned exclusions

Do not change, stop, or remove an operator-owned Podman installation. Do not
enroll the operator-managed "hephaestus-ci" runner in the evidence lane. Do not
reuse its machine or its Podman configuration. If the preflight finds any
Podman state, stop the dispatch and reimage the host. The preflight never
cleans state for the operator.

### Reimage and runner-group enrollment

The repository CI operator performs these prerequisite actions before the
first evidence dispatch:

1. Reimage the host with the clean base image described above.
2. Confirm no Podman executable, receipt, configuration, machine, or adapter
   state remains.
3. Enroll the runner in the Apple Silicon runner group owned by the operator.
4. Add the labels `self-hosted`, `macOS`, `ARM64`, and
   "hephaestus-isolation-realhost" to that runner.
5. Confirm the runner is online, then dispatch
   `.github/workflows/codex-adapter-real-host.yml` by hand after the signed
   release.

The "hephaestus-isolation-realhost" label procedure: add the label only to a runner
whose reimage and enrollment are complete. Remove the label before any manual
maintenance. Do not add the label to a hosted runner. The workflow cannot run
on public Ubuntu runners.

### Dispatch the real-host workflow

Set the fixture repository to the absolute path of a linked Git worktree on
the evidence runner. Its `origin` remote must name the fixture GitHub
repository. Set the fixture issue to the approved plan-implement-review
fixture. Dispatch only after the signed release is published and the runner is
online with the sole custom label "hephaestus-isolation-realhost":

```bash
RELEASE_MANIFEST=release-manifest.json
FIXTURE_REPOSITORY=<absolute-path-to-the-fixture-worktree>
FIXTURE_ISSUE=<approved-fixture-issue-number>

gh workflow run codex-adapter-real-host.yml --ref "$RELEASE_TAG" \
  -f release_tag="$RELEASE_TAG" \
  -f release_manifest="$RELEASE_MANIFEST" \
  -f install_root="$CODEX_ADAPTER_INSTALL_ROOT" \
  -f fixture_repository="$FIXTURE_REPOSITORY" \
  -f fixture_issue="$FIXTURE_ISSUE"
RUN_ID="$(gh run list --workflow codex-adapter-real-host.yml \
  --event workflow_dispatch --branch "$RELEASE_TAG" --limit 1 \
  --json databaseId --jq '.[0].databaseId')"
gh run watch "$RUN_ID" --exit-status
```

The workflow downloads the release assets to `build/release-assets`. Each
criterion uses a different child of the supplied base install root. The
production installer receives `--release-assets` from the integration test or
end-to-end driver. Between criteria, the installer `remove` command removes
only release-owned resources from the completed criterion. No workflow step
deletes an install root.

### Download artifacts and record observed evidence

Download the immutable artifacts and the complete run log without changing
their contents:

```bash
EVIDENCE_ROOT="build/evidence/codex-adapter-3062/workflow-$RUN_ID"
gh run download "$RUN_ID" --dir "$EVIDENCE_ROOT"
gh run view "$RUN_ID" --log > "$EVIDENCE_ROOT/workflow.log"
gh run view "$RUN_ID" --json url,databaseId,headSha,conclusion
shasum -a 256 "$CODEX_ADAPTER_RELEASE_MANIFEST"
```

Record only values that these sources and the release metadata contain:

- Release tag, source SHA, signed-manifest digest, and release URL.
- Workflow URL, run ID, source SHA, and conclusion.
- Runner name and the "hephaestus-isolation-realhost" label.
- macOS product version and build from the preflight `sw_vers` output.
- Each criterion command and its observed test outcome.
- Deployment-lock path and digest, artifact identities, and session identities
  from the end-to-end records.
- Plan, implementation, review, accepted-remediation resume, and publication
  receipts from the end-to-end records. Publication evidence includes the
  observed pull-request URL and head identity.
- Every failure, skip, or incomplete criterion. A missing required receipt is
  a failed evidence run, not a successful result with omitted evidence.

The `clean-preflight` job uploads the host identity attestation. It records the
runner name, hostname, architecture, and a digest of the hardware serial. It
does not record the raw serial. The `real-host-evidence` job uploads the
unmodified command output and end-to-end records from
`build/evidence/codex-adapter-3062/`. Keep the downloaded artifacts unchanged.
Do not create or commit a synthetic evidence log. Do not claim a real-host run,
a signed release, a session identity, or a publication link until the matching
observed record exists.
