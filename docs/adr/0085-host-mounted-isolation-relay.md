# ADR-0085: Host-mounted isolation relay for the Linux Podman guest

- Status: Accepted
- Date: 2026-12-18
- Tracks: #3923
- Related: ADR-0076, ADR-0084, AchaeanFleet #850, AchaeanFleet #854

## Context

The Linux Podman isolation guest runs the Codex CLI with `--network=none`,
`--http-proxy=false`, and `--unsetenv-all`. Codex cannot dial a unix socket,
and the guest must not hold the provider credential. Provider traffic still
needs a bounded route to the provider from a host-held credential that one
run owns.

## Decision

### 1. Topology

- **Host relay server.** `agent_isolation_adapter.relay_server` (issue #3966)
  is a subprocess the worker spawns with `python -m
  agent_isolation_adapter.relay_server`. It reads one JSON configuration
  document from stdin (socket path, endpoint, allowed endpoints, body limit,
  nonce, credential), writes `ready` on stdout once the socket is bound, and
  stops on SIGTERM or SIGINT after wiping the credential and unlinking the
  socket.
- **Guest forwarder.** The `achaean-relay-forwarder` image
  (AchaeanFleet #850, #854) carries a static Go binary that is the guest
  container entrypoint. It listens on the fixed loopback address
  `127.0.0.1:8080`, runs the guest command after `--`, and forwards each
  request to the mounted host socket with the per-run token in the
  `Authorization` header.
- **V3 relay contract.** `IsolationRequestV3` carries the guest-side contract:
  `relay_socket_guest_path`, `relay_socket_host_binding` (host socket path,
  run nonce), `forwarder_executable_path`, `forwarder_executable_digest`,
  `forwarder_file_identity`, `guest_listener_address`, `token_delivery`
  (`forwarder_argv`), and `lo_bringup`.

```text
Codex (guest, --network=none)
  |  base_url = http://127.0.0.1:8080/v1
  v
relay-forwarder (guest entrypoint, 127.0.0.1:8080)
  |  Authorization: Bearer <run token>   (replaces the guest header)
  |  unix socket bind mount: /run/relay/relay.sock
  v
relay_server.py (host subprocess, unix socket 0600)
  |  Authorization: Bearer <provider credential>
  |  HTTPS to the allowlisted endpoint only
  v
Provider API
```

### 2. Token and credential split

The provider credential stays in host memory only. It reaches the relay
subprocess on stdin, never argv, the environment, stdout, or logs. The relay
releases it only through `ProviderRelay.token_for` for the pinned allowlisted
endpoint, and injects it at the provider edge.

The guest receives one run-scoped token: a fresh relay nonce, delivered as
`relay_socket_host_binding[1]` on the forwarder argv (`token_delivery` is
`forwarder_argv`). The forwarder replaces every guest-supplied
`Authorization` header with that token. The relay rejects every other token
before it contacts the provider.

### 3. Deployment lock V3 and the catalog

The strict Linux release catalog pins the forwarder as an OCI image digest
(`forwarder_image_ref`, `forwarder_image_digest`), the relay endpoint
(`relay_endpoint`, one bounded `https://` URL), and the body cap
(`relay_max_body_bytes`, 1..1 MiB).

The installer pulls the digest-pinned forwarder image, verifies the local
digest, extracts the static binary into the install root
(`forwarder/relay-forwarder`, mode 0755), and measures its sha256 and size.
When the catalog configures the forwarder and relay, the installer writes a
version-3 deployment lock (`CodexAdapterDeploymentLockV3`, schema, lock, and
request version 3) that binds the guest image reference, the relay endpoint
and body cap, and the forwarder path, digest, and size. A catalog without a
configured forwarder keeps the version-2 lock.

Admission validates the forwarder artifact (digest, positive size,
executable mode) and the V3 fixed identity (canonical guest image reference,
exactly one `https://` endpoint, body cap in range). The adapter declares
`ACCEPTED_REQUEST_SCHEMA_VERSIONS = (1, 3)`; a V3 request reaches only an
adapter that declares 3.

### 4. Loopback bring-up

The guest listener needs the loopback interface up. Under `podman
--network=none`, `lo` exists but starts down. With `--bring-up-lo` (passed
when `lo_bringup` is true) the forwarder brings `lo` up through a
`NETLINK_ROUTE`/ioctl call before it serves. A failed bring-up is fatal: the
forwarder exits non-zero with a stable message and the guest command never
starts. Without the flag the call is skipped; runtimes that pre-up `lo`
(enroot `--net`, verified on the m1p cluster) need nothing.

The real-host loopback check under `podman --network=none` is optional
evidence, not a gate.

### 5. Harness neutrality

`_KNOWN_HARNESSES` stays `{"codex"}`. The V3 request is harness-agnostic: the
adapter receives a probe argv, an output pattern, and the relay contract
without a harness-specific field. The Codex binding validates the harness
identity, the release asset for the executable target, the release version,
the role, the exact version probe, and the exact version output pattern.
Adding a harness adds a binding module and one allowlist entry; the neutral
request does not change.

### 6. Rejected alternatives

- **Environment proxy or `HTTPS_PROXY`.** The guest runs with
  `--http-proxy=false` and `--unsetenv-all`, and Codex has no unix-socket
  transport.
- **Relay inside the guest.** The provider credential would enter the guest.
- **In-process relay module in the worker.** The adapter package is optional
  and the worker must not import it. The subprocess boundary keeps the
  dependency arrow intact.
- **Forwarder as a separate file asset.** The catalog pins the OCI image
  digest and the installer stages the binary from the image, matching the
  guest image staging path.
