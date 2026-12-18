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
  agent_isolation_adapter.relay_server`. The worker creates one owner-only
  (0700) node-local directory and passes the socket path and configuration in
  one JSON document on stdin (socket path, endpoint, allowed endpoints, body
  limit, nonce, credential). The server binds the nonce-named unix socket
  with mode 0600, writes `ready` on stdout once the socket is bound, and
  stops on SIGTERM or SIGINT after wiping the credential and unlinking the
  socket. The helper `hephaestus.agents.agent_isolation_relay` starts the
  server for each V3 run, waits for `ready`, sends SIGTERM on teardown, and
  removes the per-run socket directory.
- **Guest forwarder.** The `achaean-relay-forwarder` image
  (AchaeanFleet #850, #854) carries a static Go binary that is the guest
  container entrypoint. It listens on the request's loopback address
  `guest_listener_address` (default `127.0.0.1:8080`), runs the guest command
  after `--`, and forwards each request to the mounted host socket with the
  per-run token in the `Authorization` header.
- **V3 relay contract.** `IsolationRequestV3` carries the guest-side contract:
  `relay_socket_guest_path`, `relay_socket_host_binding` (host socket path,
  run nonce), `forwarder_executable_path`, `forwarder_executable_digest`,
  `forwarder_file_identity`, `guest_listener_address`, `token_delivery`
  (`forwarder_argv`), and `lo_bringup`.

```text
Codex (guest, --network=none)
  |  base_url = http://127.0.0.1:8080/v1
  v
relay-forwarder (guest entrypoint, guest_listener_address)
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
adapter that declares 3. The adapter creates the guest container with the
forwarder as entrypoint, read-only bind mounts for the relay socket and the
forwarder binary, the `ref@digest` image argument, and the fixed argv:

```text
relay-forwarder --listen <guest_listener_address> --socket <guest socket> \
    --token <run token> [--bring-up-lo] -- <guest command...>
```

### 4. Loopback bring-up

The guest listener needs the loopback interface up. Under `podman
--network=none`, `lo` exists but starts down. With `--bring-up-lo` (passed
when `lo_bringup` is true) the forwarder brings `lo` up through an ioctl
call (`SIOCGIFFLAGS`/`SIOCSIFFLAGS`) before it serves. A failed bring-up is
fatal: the forwarder exits non-zero with a stable message and the guest
command never starts. Without the flag the call is skipped; runtimes that
pre-up `lo` (enroot `--net`, verified on the m1p cluster) need nothing.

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

## Alternatives considered

- **Environment proxy or `HTTPS_PROXY`.** Rejected. The guest runs with
  `--http-proxy=false` and `--unsetenv-all`, and Codex has no unix-socket
  transport.
- **Relay inside the guest.** Rejected. The provider credential would enter
  the guest.
- **In-process relay module in the worker.** Rejected. The adapter package is
  optional and the worker must not import it. The subprocess boundary keeps
  the dependency arrow intact.
- **Forwarder as a separate file asset.** Rejected. The catalog pins the OCI
  image digest and the installer stages the binary from the image, matching
  the guest image staging path.

## Consequences

### Positive

- The guest never holds the provider credential. The credential exists only
  in host memory and only for one run.
- The guest keeps `--network=none` and gains no capability. Traffic reaches
  only the pinned allowlisted endpoint.
- The relay contract is part of the digest-bound V3 request and the V3
  deployment lock. V1 and V2 stay frozen.
- The relay server, the adapter V3 path, the installer staging, and the
  forwarder artifact ship independently and each has its own tests.

### Negative

- The relay adds a host subprocess per run and a forwarder process inside
  each guest.
- The per-run token is readable on the forwarder argv by the same-UID guest
  child (`/proc/1/cmdline`, `ps`). It grants only the route the guest
  already has through the injected listener; the provider credential stays
  host-side.
- A catalog without a configured forwarder keeps the version-2 lock, so the
  relay path is opt-in per catalog.

### Neutral

- Loopback reachability under `podman --network=none` stays an open
  evidence item; the real-host check is optional evidence.

## References

- Issue #3923 — harness-agnostic guest contract and host-mounted relay.
- Issue #3966 — host-side relay server.
- Issue #3987 — bridge admission of `IsolationRequestV3` and lock V3.
- Issue #3989 — adapter V3 relay path.
- Issue #3991 — installer forwarder staging and V3 lock build.
- AchaeanFleet #850, #854, #855 — the relay forwarder image and its
  entrypoint argv contract.
- ADR-0076 — Linux x86_64 Podman Codex adapter.
- ADR-0084 — neutral isolation contract module and adapter package identity.
