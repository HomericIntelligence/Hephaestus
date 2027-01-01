# Factory mesh worker

`hephaestus-mesh-worker` runs one long-lived worker for one Agamemnon factory
role queue. Agamemnon owns task state, admission, label projection, and
dispatch. The worker claims an admitted generation, keeps the lease alive, runs
one fresh agent context for the stage, runs a second fresh agent context for
the independent review, and records the artifact and verdict through the
Agamemnon factory API. The worker does not publish to another role queue.

The worker implements the contract in Odysseus ADR-027. It accepts dispatch
messages with schema `hi/agamemnon/factory-dispatch/v1` on the subject
`hi.myrmidon.pipeline.<role>.task.<taskId>` in the `homeric-myrmidon` stream.
One role value selects the queue: `research`, `plan`, `implementation`, or
`drive-green`.

## Start the worker

1. Create private directories for the worker workspaces. The workspace root
   must be a directory owned by the worker user with mode `0700` or less.
2. Put the Agamemnon bearer token in a private regular file. The file must be
   owned by the worker user, must not be a symlink, and must have no group or
   other access. The token must also be non-empty and no more than 4096 bytes.
3. Confirm that `gh` and `git` authenticate to GitHub for the worker user.
4. Start one process for each role:

   ```sh
   hephaestus-mesh-worker serve \
     --role implementation \
     --worker-id worker-1 \
     --workspace-root /srv/fleet/workspaces \
     --agamemnon-url https://agamemnon.example \
     --agamemnon-token-file /srv/fleet/secrets/agamemnon-token \
     --nats-url tls://nats.example:4222 \
     --nats-ca-file /srv/fleet/certs/ca.pem \
     --nats-cert-file /srv/fleet/certs/worker-cert.pem \
     --nats-key-file /srv/fleet/certs/worker-key.pem
   ```

Use `--nats-plaintext` only for local development. Use `--agent`, `--model`,
and `--timeout` to select the agent provider, the model reference, and the
per-turn timeout in seconds. Use `--lease-seconds` and `--heartbeat-interval`
to select the claim lease duration and the renewal interval. Use
`--protected-path` more than once to add repository paths that deny autonomous
merge. Use `--durable-name` to select the NATS durable consumer name. The
default name is `mesh-worker-<role>-<workerId>`.

The worker reads no ambient environment configuration. It takes operator
configuration from command-line options and the token file.

## Lease and dispatch rules

- The worker claims the dispatch generation and role before any agent context
  starts. It sends the claimed worker identity, session identity, and lease
  duration.
- A background heartbeat renews the lease while the agent context runs. A
  stale generation, an expired lease, or a changed owner stops the attempt
  without a verdict.
- The worker records the stage artifact before the independent review starts.
  The review uses a new session key and a read-only tool scope.
- A successful review records one verdict with a stable `verdictId`, generation,
  lease identity, reviewer identity, and author identity. The author and
  reviewer identities differ. Agamemnon stores the verdict identity and
  replays an identical retry without admitting the stage attempt twice. A no-go
  verdict consumes the stage remediation budget; when the budget is exhausted,
  Agamemnon routes the task to `state:needs-human` and stops dispatching it.
- A no-go finding with an upstream scope (`plan` or `requirements`) becomes a
  WorkRequest of type `rework`. The request carries the active claim `leaseId`,
  requester role, session, worker, requested role and stage, finding scope,
  requested budget, and causation/correlation IDs. Agamemnon validates the
  active claim and lease, requester identity, role authority, budget, and
  equivalent active requests, then routes the rework.
- A clarification request pauses the task through the factory clarification
  API. The worker first checks the question length, option count, and scope
  revision.
- The worker releases the claim when an attempt fails before a durable result.
  It acknowledges the NATS delivery only after the terminal result is durable.
- The supervisor skips duplicate deliveries when another worker owns the lease
  or the task moved to a new generation.

## Agent result contract

Each agent turn must return one JSON object as its final output. The runner
accepts no other result shape. The prompt fences all task data, issue text, and
comment text with a fresh nonce.

A stage turn either returns a clarification object or writes its artifact:

- `research` writes `research-brief.md` in the task workspace. The runner
  posts the file as an issue comment and records the sha256 digest of the
  posted comment body as the `research-digest` artifact.
- `plan` writes `plan.md` in the task workspace. The runner posts the file as
  an issue comment and records the sha256 digest of the posted comment body as
  the `plan-digest` artifact.
- `implementation` commits and pushes the change, then opens or updates the
  pull request. The turn returns `{"prNumber": <number>}`. The runner reads the
  pull request from GitHub and requires an open pull request whose head SHA
  equals the local `HEAD`. It records that head SHA as the `pr-head` artifact
  and binds the pull request number so external head changes can invalidate
  implementation approval.

A review turn returns `{"verdict": "<kind>", "findings": {...}}` or a
clarification object. A no-go verdict must include findings or a findings
reference. When the turn has findings and no reference, the runner posts the
findings as an issue comment and uses the comment URL as the reference. The
review turn can set `scope` to `implementation`, `plan`, or `requirements`.
The runner checks that the stage artifact is published on GitHub before it
starts a research or plan review.

A drive-green turn returns `{"mergedSha": "<full sha>"}` after it merges the
pull request. The runner reads the pull request again and requires state
`MERGED` and a merge commit equal to the reported SHA. The supervisor records
the merge receipt with the pull request number, head SHA, merged SHA, changed
paths, model escalation, and human approval flags. When validation fails, the
turn returns findings, which the runner records as an `implementation-no-go`
verdict or an upstream rework request.

## Autonomous merge policy

The drive-green runner denies autonomous merge when the pull request changes
any of these paths:

- `docs/adr/`
- `.github/workflows/`
- `configs/nats/` or `configs/nomad/`
- `.gitmodules` or a path listed in the workspace `.gitmodules` file
- a configured `--protected-path`
- a credential or secret path, such as `.env`, `secrets/`, `credentials.*`,
  `*.pem`, or `*.key`

The policy also denies merge when the task sets `mergePolicy.modelEscalated`
to true, when the pull request has no changed path, or when a path is invalid.
A model can escalate a change. It cannot downgrade a deterministic denial.

When the policy denies autonomous merge, the worker asks a clarification
question instead of merging. The task pauses until a human merges the pull
request and answers the question. On resume, the runner reads the merged state
from GitHub and records the receipt. When the pull request is already merged,
the runner records the verified merge commit without a new merge action.

Agamemnon does not accept the receipt on changed paths alone. It reads back
the current pull request head, required checks from branch rules and classic
protection, unresolved review threads, approving reviews, signature
verification, merge queue use, and auto-merge ownership. Any missing,
unverifiable, or failing gate rejects the receipt. A merge queue rule requires
queue admission and removal evidence. If auto-merge is enabled, its actor must
match the configured `AGAMEMNON_FACTORY_MERGE_IDENTITY`; otherwise Agamemnon
denies the receipt.

## Boundaries and limits

The worker library modules are `hephaestus.fleet.factory_contract`,
`factory_client`, `factory_supervisor`, `factory_runner`, and
`factory_worker_cli`. The contract module validates payloads without transport
or process effects. The client uses a bounded JSON HTTP transport with bearer
authentication and rejects redirects. The supervisor owns lease lifetimes and
claim outcomes. The runner owns agent processes and GitHub readback.

The worker does not supply a sandbox for the agent process. The deployment must
supply the container or host boundary, the tool allowlist, and the credentials.
The worker does not replace Agamemnon admission. It does not publish directly
to any mesh subject. It does not treat a heartbeat as proof of progress.
