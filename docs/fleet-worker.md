# Fleet worker

The Fleet worker owns one Codex app-server from the installed host Codex. It
accepts admitted commands through a private Unix socket. Agamemnon owns task
admission. Keystone supplies the authenticated transport. The worker does not
discover issues, assign tasks, change state labels, or run another task queue.
The worker measures the installed provider version at startup and records it in
its private journal. It does not select a repository-pinned patch version.
The CLI supports contained runtime startup and inspection. The managed `v2`
topology runs the measured host Codex inside one per-agent container and accepts
one configured environment. The shared-provider `v1` topology keeps one host
Codex app-server and maps each configured logical session (up to 24) to its own
supervisor-owned tool container. Each fresh Linux session executes only through
its matching active boundary. Native macOS, Linux without that boundary, cold
resume, dynamic registry updates, and capacity beyond the fixed environment
inventory remain unsupported. The deployment must separately validate the
installed provider's restricted startup and ordinary model/tool route.
The design record [Contained Codex attachment](specs/2026-09-11-contained-attachment-design.md)
preserves an unadopted routing proposal from pull request 3330.

## Start and attachment

1. Provision an isolated Linux worker boundary, then install the pinned
   Hephaestus package in Python 3.13. Native macOS session admission is disabled:
   the pinned process sandbox grants shared scratch access. Use the `automation`
   extra when the deployment also needs the existing issue pipeline. Linux
   container/VM enforcement and cluster mounts still require deployment validation.
2. Select the host Codex configuration and credential material. The `v2`
   topology mounts only the named files read-only into each agent Codex home.
   It does not copy global sessions or history. The legacy `v1` topology keeps
   native Codex authentication in the worker's private `CODEX_HOME`, with
   `cli_auth_credentials_store="file"`.
3. Create a private state directory and the admitted workspace directories.
   Keep state, authentication, and attachment-spool directories outside shared
   temporary trees. State, authentication, and workspace roots must not overlap.
4. Start the worker through the deployment's process supervisor:

   ```sh
   hephaestus-fleet-worker serve \
     --state-dir /srv/fleet/state \
     --workspace-root /srv/fleet/workspaces \
     --codex-home /srv/fleet/codex \
     --worker-id laptop-1 --pool-id laptop --host-id laptop \
     --generation 1 --capacity 1 \
     --contained-config /srv/fleet/control/runtime.json
   ```

5. Attach the authenticated allocation transport to this command:

   ```sh
   hephaestus-fleet-worker attach --state-dir /srv/fleet/state
   ```

`attach` exchanges one JSON request and one JSON response per line. Each request
uses a new local socket connection. The socket is `state-dir/worker.sock`, with
mode `0600`. It is never exposed as a TCP listener. Commands run serially; Codex
turns continue concurrently in their separate conversations.
Use short private state paths: Unix socket addresses have a platform length
limit. The same constraint applies to the supervisor's attachment socket paths.
Use `--codex-bin /absolute/path/to/codex` to select a non-default launcher for
the legacy host-provider path. The default resolves `codex` through the approved
host `PATH`. The resolver passes a Node launcher's interpreter explicitly, so
the provider subprocess's sanitized `PATH` does not hide the host installation.
The `v2` provider command comes from the runtime configuration instead.

`inventory --state-dir PATH` reports worker and session identities. The command
`events --state-dir PATH --after N` returns at most 500 metadata events. Its cursor
is local to one retained worker journal. It is not a global event sequence.

## Contained runtime configuration

Use `serve --contained-config /srv/fleet/control/runtime.json` to construct the
supervisor, fixed environment registry, and attachment servers. Keep the existing
worker arguments. The configuration file must be a private regular file owned
by the worker user. Its parent and all declared private roots must have mode
`0700`; the file must have mode `0600`. Create the directories before startup.

The following `v2` example prepares one agent. Replace the paths, identities,
and zero image digest with the deployment's verified values. Use the engine
socket on the same Linux host as the worker. The attachment program must be the
trusted Python executable in which Hephaestus is installed.
The runtime retains the configured invocation path so a virtual environment
keeps its installed packages. It validates the executable target separately.

```json
{
  "schema": "hi/fleet/contained-runtime/v2",
  "supervisorState": "/srv/fleet/supervisor",
  "engine": {
    "executable": "/usr/bin/podman",
    "socket": "/run/user/1000/podman/podman.sock",
    "home": "/srv/fleet/engine"
  },
  "attachmentProgram": "/opt/fleet/.venv/bin/python",
  "authorityRoots": {
    "controller": "/srv/fleet/control",
    "gateway": "/srv/fleet/gateway",
    "spool": "/srv/fleet/spool"
  },
  "toolchain": {
    "root": "/srv/fleet/toolchain",
    "interpreter": "bin/python3.13"
  },
  "provider": {
    "command": ["/home/fleet/.local/bin/codex"],
    "stateRoot": "/home/fleet/.config/odysseus",
    "configFiles": ["/home/fleet/.codex/config.toml"],
    "credentialFiles": ["/home/fleet/.codex/auth.json"]
  },
  "environments": [
    {
      "environmentId": "environment-1",
      "agentId": "agent-1",
      "spec": {
        "workerId": "laptop-1",
        "sessionId": "session-1",
        "executionId": "execution-1",
        "generation": 1,
        "workspace": "/srv/fleet/workspaces/issue-1",
        "imageDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
        "cpus": 2,
        "memoryBytes": 8589934592,
        "pidsLimit": 256
      }
    }
  ]
}
```

The fixed container environments set `TOKIO_WORKER_THREADS=2` so each runtime
helper does not scale its thread count to the allocation CPU count. The engine
environment also sets `GOMAXPROCS=2` for the same bounded resource reason.

The optional top-level `toolchain` object exposes a host Python toolchain in
both `v1` and `v2` containers. `root` is an absolute directory outside the host
home and all protected roots. The worker user must own this directory, and
group and other users must not have write access. `interpreter` is a path
relative to the root and names an executable final CPython 3.13 release. Put an
executable `uv` beside the interpreter. The same ownership and write-access
restrictions apply to both files. Do not use a colon, comma, newline, or `..`
path component in the root or interpreter path. The root can contain only the
declared interpreter, its adjacent `uv`, and their parent directories. No other
descendant is permitted, including `cache/uv`, `.codex/auth.json`,
`credentials.json`, session, history, confidential, or home content. Every
declared path must resolve inside the root.

At startup, the runtime requires a final numeric `uv X.Y.Z` version and queries
the interpreter in isolated mode for structured implementation and version
information. Both processes use private environments and 10-second limits. The
runtime mounts the root read-only at `/opt/toolchain` and prefixes
the container `PATH` with the interpreter's mapped bin directory. For this
example, the prefix is `/opt/toolchain/bin`. Provider mounts cannot overlap or
shadow `/opt/toolchain`. The container environment does not contain the host
toolchain path. Omit the `toolchain` key to keep the original mounts and
environment.

The `provider.command` entry can be the installed launcher or a native Codex
executable. The runtime resolves the launcher on the host, finds its native
platform executable, measures both, and requires the same version. It mounts
the native installation directory read-only at `/usr/local/lib/codex` and uses
`/usr/local/lib/codex/codex` as the app-server entrypoint. The container does not
need the host Node runtime.

`provider.stateRoot` defaults to `~/.config/odysseus`. Each agent gets
`<stateRoot>/<agentId>` with mode `0700`, mounted read-write at
`/home/agent/.codex`. The `configFiles` and `credentialFiles` entries are
selected host regular files. Each is mounted read-only at
`/home/agent/.codex/<name>`. Files that `config.toml` names explicitly, such as
`model_catalog_json` and a configured authentication helper, are also mounted
read-only at their original absolute paths. Session and history material is
never part of this closure. The runtime rejects a source path or file name that
identifies global sessions, history, logs, or thread state.

The `v2` configuration accepts exactly one environment. One agent owns one
container, and the provider container is retained for the worker session. The
private job-result path accepts either confirmed disposal for a disposable `v1`
tool container or separate provider-retention evidence for `v2`. These lifecycle
records are mutually exclusive. Retention does not claim container disposal.

The legacy `v1` schema has no `provider` object. It keeps one shared host
app-server and mounts a disposable tool container at `/workspace`. The
`environmentId` and `spec` fields match the `v2` example, but no `agentId` is
present. `v1` is the shared-provider multi-conversation topology (and keeps
the existing job-result and tool-container path); `v2` remains the per-agent
provider-container topology.

The `v1` shared-provider configuration accepts 1–24 entries within the declared
worker capacity and maps each entry to one logical session. The `v2`
provider-container configuration accepts exactly one entry. Each entry needs
separate session, execution, environment, and workspace identities. The worker
and generation must match the CLI arguments. Workspaces must be below the worker
workspace root. No workspace can contain or overlap another workspace or a
protected authority root. The runtime includes authentication, worker and
supervisor state, engine context, and both the attachment invocation path and
its resolved target in this check.
The operator must supply the complete deployed controller, gateway, and spool
root inventory. This configuration is a local resource description. It does
not create an Agamemnon claim or authorize a task.

Startup checks retained worker ownership before preparing containers. It starts
the attachment server loops before the provider. For `v2`, the provider
transport connects through the same private attachment endpoint and the
container starts the measured Codex app-server. The exact remote-only registry
is written before provider startup. Each attachment must still complete its
binding handshake and supervisor checks before it can forward bytes. Neither
listener readiness nor provider initialization qualifies a deployment for
execution.

A complete inventory of unchanged, unstarted leases can be reused with the same
registry. Partial, active, uncertain, or changed inventories require explicit
reconciliation. Startup never repeats an uncertain create, start, or remove.

For a fresh `start` command in the legacy `v1` topology, the worker checks
assignment ownership and the registry's exact retained bytes. It compares the
immutable binding to the supervisor's lease and observes the valid stopped
container in phase `created`. The attachment then activates that lease during
`thread/start`; the worker does not hold the supervisor lock across this RPC.
In `v2`, the private provider transport activates the agent container before the
worker accepts a session command. The same immutable binding and active-boundary
checks apply. The reply's thread identity is journaled before the worker observes
the active container and kernel boundary. Only a confirmed active boundary
permits idle readiness. No model turn starts until a separate admitted `input`
command arrives.

Input, steering, and approval responses each recheck the active boundary before
the provider effect. Checks include the engine, image and container policy,
protected roots, and retained boot, container, and cgroup identities. Missing,
stopped, changed, disposed, or uncertain boundaries fail the command. Receipts
retain the specific cause, such as `environment_binding_mismatch`,
`container_phase_not_ready`, or `container_observation_unavailable`.
An existing session becomes `unknown`; its known thread and reservation remain
durable. Repeating the same command returns its retained receipt. Observation
does not retry thread creation, attachment, or disposal.

These checks retain the restricted filesystem profile, outbound-only container
network, selected credentials, and disabled local fallback. They do not replace
the deployment measurement of ordinary model/tool routing. Cold resume returns
`environment_resume_requires_reconciliation`. A session outside the fixed
environment registry returns `environment_not_owned`; a full worker returns
`worker_capacity`. Cold session resume and dynamic registry updates remain
unsupported.

Shutdown stops the provider, closes attachment connections, and joins serving
threads with one 45-second deadline. Local engine attachment cleanup uses
bounded process waits and attempts each owned attachment. A failed cleanup does
not prevent cleanup of the remaining local resources. A live serving thread or
uncertain engine cleanup keeps the supervisor journal writer owned for a later
close attempt or process termination. Uncertain provider cleanup remains in the
worker journal. Shutdown retains containers, leases, and workspaces. It does
not mean cancellation, disposal, released capacity, or completed issue work.

## Command contract

Every admitted control command has these fields:

```json
{
  "schema": "hi/fleet/v1",
  "commandId": "command-1",
  "idempotencyKey": "assignment-1",
  "workerId": "laptop-1",
  "generation": 1,
  "targetKind": "sessions",
  "targetId": "session-1",
  "operation": "start",
  "workspace": "issue-1",
  "agentId": "agent-1",
  "taskId": "task-1",
  "sessionId": "session-1",
  "executionId": "execution-1",
  "stage": "implementation",
  "issueRefs": ["HomericIntelligence/Hephaestus#1"],
  "payload": {}
}
```

| Operation | Payload | Result |
|---|---|---|
| `start` | Workspace and assignment identity shown above | Creates one durable provider conversation |
| `input` | `text` | Starts a turn, or steers the observed active turn |
| `respond` | `requestId`, `response` | Answers a request owned by this session |
| `interrupt` | Empty object | Requests a turn stop; waits for provider confirmation |
| `cancel` | Empty object | Requests a turn stop with cancellation intent |
| `resume` | Empty object | Reacquires capacity for an interrupted session, or loads a disconnected session |
| `drain` | Empty object | Rejects new sessions and new user input |

An acknowledgment contains `commandId`, `eventId`, `workerId`, `generation`,
`targetKind`, `targetId`, `status`, and `receipt`. The `status` describes the
control command. A successful thread start or input command does not complete
the assigned issue. Interrupt and cancel return `accepted` until an actual
`turn/completed` notification supplies the outcome. An idle cancellation first
reads the provider thread and requires an actual `idle` status. Both stop paths
then clean and inspect background terminals. Only a confirmed empty inventory
permits a noncontained session to release its reservation and emit a correlated
stop fact. A contained cancellation additionally requires matching supervisor
disposal, as described below. An idle cancellation returns `completed` only after
the applicable cleanup is confirmed.

Assignment fields can also appear in `payload` for an attached client. Duplicate
fields must agree with the controller envelope. Conflicts fail before dispatch.

### Worker-owned stage execution

The private attachment accepts `run-stage` with a validated `hi/fleet/stage/v1`
command and two private attachment fields. `promptBody` contains the resolved
prompt. `testCommand` is the configured argument vector for the stage test. Keep
both fields in the same private JSON message as the command. Do not put the prompt
or test argument vector in command-line arguments, journal records, activity
events, or result receipts. The command retains only their references or digests.

Use the CLI with the JSON message on standard input:

```sh
hephaestus-fleet-worker run-stage --state-dir /srv/fleet/state < stage-message.json
```

The command requires one admitted, idle session with a live provider thread, the
current worker generation, and the matching assignment, stage, issue, and
workspace. It checks the current containment lease before the provider turn. The
worker checks the SHA-256 digest of the resolved prompt before any provider,
workspace, test, commit, push, or pull-request action. One command runs at most
one provider turn. If Codex has no rollout for the session start thread yet, the
stage runner creates a fresh provider thread and records its identity in the
session.

The worker creates a missing workspace with `git worktree add --detach` at the
command's `baseRevision`. The trusted workspace root identifies the admitted
source repository. The sidecar
`workspace_root/.stage-receipts/<workspaceKey>.json` uses schema
`hi/fleet/stage/workspace/v1` and records the workspace key, generation, and base
revision. It stays outside the worktree and worker journal. Reattachment requires
this record and the same generation and base revision. A clean worktree must also
remain at the base revision. A dirty worktree keeps every edit. The worker
classifies its paths and never resets or cleans it to make a command succeed.

After the provider turn, the worker runs `testCommand` in the workspace with
`budgets.testTimeoutSeconds`. It bounds captured test output at 64 KiB and
retains only the command digest, exit code, duration, and output digest. Excess
output returns `failed` with `test_output_limit`.

An implementation stage signs a commit when changes exist, runs the configured
Git hooks, publishes the admitted branch with absent-ref force-with-lease
protection, and creates a pull request whose body contains `Closes #<issue>` on
its own line. The worker image MUST configure `user.name`, `user.email`,
`gpg.format`, `user.signingkey`, and `commit.gpgsign` in repository-local Git
configuration. The stage runner uses a sanitized Git signing environment that
ignores global and system Git configuration. The commit helper requires `git
commit -S`; unavailable or invalid signing configuration returns `commit_failed`.

Planning and review stages do not publish. Their terminal records use
`plan_recorded` or `review_recorded` and the private result reference.

The reply uses the common worker acknowledgment envelope. Its receipt is one
validated `hi/fleet/stage-result/v1` record. A retained command ID returns the
original result without another provider turn, test, push, or pull request.
Provider, containment, deadline, or uncertain transport failure returns `blocked`
and retains the intent for reconciliation. A repeated uncertain command returns
`outcome_unknown`. Test failure, test timeout, push rejection, and pull-request
rejection return `failed` with their reason codes. A dirty tree, a failed test,
and a rejected publication never remove existing work.

### Private terminal job results

The private attachment accepts `associate-job` and `job-result` with schema
`hi/fleet/job/v1`. This interface associates one existing admitted session with
one future input. It does not start a session, submit input, or grant a claim.
The association requires the session's current registry lease and containment
supervisor. Interactive sessions without this association keep their existing
completion behavior.

An association request has these fields:

```json
{
  "operation": "associate-job",
  "schema": "hi/fleet/job/v1",
  "jobId": "job-1",
  "targetId": "session-1",
  "generation": 1,
  "bindingDigest": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "inputCommandId": "command-2",
  "inputIdempotencyKey": "input-2",
  "inputSha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
}
```

The digest values above are examples. The trusted caller supplies its upstream
binding digest and the SHA-256 digest of the exact UTF-8 input text. The upstream
digest is a correlation reference. It does not prove admission or source approval.
The worker retains its existing assignment identity, stage, workspace, provider
thread, and immutable containment lease. An identical association can be read
again. Changed ownership or a replacement lease cannot reuse it.
The association reply also returns `lease: {leaseId, bindingDigest}` from that
retained lease. The pipeline compares both values with its admitted references
before it submits input. This private reply does not grant containment authority.

The ordinary admitted `input` command must match all three input fields. The
worker checks the lease again before dispatch. Each association permits one turn;
it cannot steer a running turn or authorize another turn after completion.
These private fields are not additions to the public Keystone control envelope.

A `job-result` request supplies the same schema, job ID, target ID, generation,
and binding digest. It omits the three input fields. The reply has `status` and
`result`. An input acknowledgment leaves the job `pending`, with no result.
Only the matching final provider item can supply the answer. An explicit
`agentMessage` with `phase: final_answer` and null `delivery` is immutable. Host
Codex versions that emit a present null phase use the last such foreground
`agentMessage` before turn completion as the provisional answer. A missing phase,
commentary, deltas, and asynchronous messages cannot supply this answer. See the
pinned [ThreadItem source][fleet-job-thread-item] and
[TurnError source][fleet-job-turn-error].

After a matching completed or failed turn, the worker confirms provider idle
state, clears owned pending requests, and cleans background terminals. For `v1`,
it disposes the bound tool container through the existing supervisor. For `v2`,
it confirms that the provider container remains retained and bound; it does not
report disposal. A successful result needs the final answer and the confirmed
input receipt. A failed result can have a null answer, but must retain the actual
provider error. Missing or invalid output still permits cleanup after confirmed
provider termination. It leaves the job `unknown`, with no readable result and no
permission to retry.

A ready result uses schema `hi/fleet/job-result/v1`. It contains the job and
binding references, existing owner identity, input receipt references, provider
turn ID, actual outcome, private answer or error, lifecycle evidence, and a
SHA-256 digest of the other result fields. A `v1` result has a two-field disposal
reference and no provider-retention field. A `v2` result has null disposal and a
separate `providerRetention` reference with the lease, binding digest, and
`provider-container-retained` kind. Mixed lifecycle evidence is invalid. The
answer limit is 64 KiB of UTF-8.
Error details have a 64 KiB encoded JSON limit. A complete job journal record has
a 768 KiB limit, below the existing 1 MiB journal and private socket frame limits.
Prompts, answers, and native error details do not enter public activity events.

The worker retains the original result through replay. Identical terminal or
final-item replay has no effect. Conflicting evidence withholds the result and
reports `unknown`; it cannot replace the retained result. Provider disconnect
and unfinished journal replay also report `unknown`. A failed journal write can
stop the worker. Restart retains unfinished work for reconciliation. A rejected
change to an immutable result fails before writing its bytes.

Normal job completion keeps the local reservation and workspace ownership.
It emits no stop command ID and does not release Agamemnon's canonical claim.
Explicit interruption and cancellation retain their existing semantics. A
terminal result proves a provider outcome and cleanup, not completion of a
GitHub issue. The optional pipeline connection below consumes this evidence.
Synthetic unit tests for this interface do not establish live provider or
cluster execution.

[fleet-job-thread-item]: https://github.com/openai/codex/blob/3d2ee51ca2d5db578f328aa75e20aa22c0197c9a/codex-rs/app-server-protocol/schema/typescript/v2/ThreadItem.ts
[fleet-job-turn-error]: https://github.com/openai/codex/blob/3d2ee51ca2d5db578f328aa75e20aa22c0197c9a/codex-rs/app-server-protocol/schema/typescript/v2/TurnError.ts

### Run one admitted implementation through the pipeline

[`run_fleet_pipeline`](../hephaestus/automation/pipeline/fleet_pipeline_runner.py)
is an async entry to the existing Coordinator and WorkerPool. A trusted caller
supplies an existing `AgamemnonClient`, a typed `FleetAttempt`, and the private
worker attachment. Hephaestus does not install or construct the controller
client, provision the worker, create admission, or discover another issue.

1. Obtain the current controller assignment, session, execution generation,
   provider thread, containment lease, and exact finalized-plan digest from the
   existing admission path. Construct `FleetAttempt` from those records. The full
   `owner/repo` transport name remains separate from an existing short
   source-manager name. Select one of two forms.

   The local-source form reads the existing implementation source receipt and
   sets `local_source=True`. It keeps the physical workspace, branch, receipt
   generation, and repository identity. It uses the private `associate-job` and
   `job-result` interface.

   The placement form reads a `StagePlacement` from the controller record:
   worker, pool, host, allocation, generation, workspace key, and base revision.
   It sets the branch. It has no local workspace and no source receipt, and it
   uses the controller `run-stage` command. A local path is not admission
   evidence. The placement is.

   The accepted file reservation comes from the admitted plan scope. The
   coordinator parses the source-file scope from the same authenticated
   finalized plan that supplies `planSha256`. It replaces the caller's
   `FleetAttempt.reserved_paths` hint with that scope before dispatch. An empty
   plan scope accepts no changed path.
2. Supply `PipelineConfig` for one repository, one direct issue, one worker,
   and one pass. Select Codex with empty model, fallback, and adapter overrides.
   Disable advice, learning, discovery sources, and the rate guard. Enable the
   configured pre-PR tests. Rebase, forced planning, plan updates, PR intake,
   stage scopes, and dry runs are rejected. Key the repository path maps by the
   same short name used in `config.repos`. The intake revision must equal the
   admitted source revision.
3. Keep the authenticated client open on the calling event loop. Bind the
   existing private attachment and call the entry below with the supplied
   configuration and admitted attempt:

   ```python
   from functools import partial

   from hephaestus.fleet.worker_cli import exchange
   from hephaestus.automation.pipeline.fleet_pipeline_runner import run_fleet_pipeline

   result = await run_fleet_pipeline(
       pipeline_config,
       client=client,
       attempt=admitted_attempt,
       private_spool=private_spool,
       worker_exchange=partial(exchange, worker_state_dir),
   )
   ```

   These objects must come from the caller's current deployment and admission.
   The call does not start a service. The private spool must be owned by the
   worker user, have mode `0700`, and be outside source and shared temporary
   trees. Input files use mode `0600`. Keep the client and attachment available
   until the call returns. Each attachment request has at most 40 seconds within
   the remaining job deadline; a longer model budget does not extend that call.
   Omit `worker_exchange` for the placement form. The entry builds the GitHub
   accessor and reads the plan body from the GitHub record.
4. Inspect the result and retained evidence. Normal Planning authenticates the
   sealed body. Its SHA-256 must equal `planSha256`. The Fleet PlanReview path
   rechecks the same body, editor, digest, and file scope without requiring
   deleted intermediate comments. In the local-source form, discovery checks the
   exact source receipt under its existing lane lock. Dirty, changed, or retained
   publication/rebase work requires reconciliation. The pipeline reuses the
   admitted writer; it creates no replacement workspace, branch reservation, or
   initial-rebase record. In the placement form, discovery uses the placement
   and the worker-owned workspace. The placement records the branch; the local
   item has no worktree path.
5. After a confirmed implementation result, let the normal stage callbacks run
   the configured tests and controlled Git/PR publication. The commit message
   uses the existing deterministic fallback. No hidden model call is permitted.
   A created PR ends this slice with `new_admission_required` for review. Failed
   tests also require new admission before a repair turn. Compaction, advice,
   planning, review, and any additional model turn cannot run on this admission.

The placement form verifies the external record before it accepts a result. The
stage-result digest must match. The branch must exist on GitHub and its head must
equal `headRevision`. Exactly one open pull request must exist for the branch and
target the recorded base revision. Its body must have a `Closes #<issue>` line on
its own line. Every changed path must stay inside the admitted plan scope. A
missing or incomplete changed-path read, or a path outside that scope, withholds
the result and holds the item for reconciliation.

The executor reads the recorded command at startup before it sends anything. A
`pending` or `accepted` command is polled to its terminal state, and the executor
sends no second `run-stage`. A valid `completed` record continues into the stage
callbacks. A `failed` record stops with `new_admission_required`. An unknown
record, an unreadable record shape, or a stale generation stops with
`reconciliation_required`. A missing record permits one fresh dispatch. That
dispatch reuses the same command ID and idempotency key.

The executor writes immutable input before dispatch. In the local-source form,
under the source lane lock, it confirms a `fleet-attempt:<digest>` obligation
before association and the one controller `input` command. The controller owns
canonical claim validation. The private worker result must match the job, input,
owner, provider turn, and confirmed disposal. An input acknowledgment cannot
complete the stage. Only a validated terminal result permits removal of this
exact source obligation. Uncertain input, provider, storage, publication, or
cancellation outcomes keep work for reconciliation and cannot authorize a retry.

A local hold has a non-passing `ItemResult` and retains the workspace and external
admission. It bypasses the normal retry and finished cleanup routes. The hold can
release local queue capacity; it does not release Agamemnon's canonical claim or
declare the GitHub issue complete. Cancellation signals the owned coordinator
and worker shutdown events and waits for the coordinator thread to exit. It does
not submit a new canonical cancellation command.

The stage receives the private final answer. Generic pipeline events omit that
answer. The existing authenticated output reader remains the log interface.
Synthetic tests cover the normal callbacks and finite holds. They do not prove
live authentication, provider/tool routing, cluster capacity, or deployment
acceptance. Those checks remain separate prerequisites for a live run.

### Other private attachment operations

The private attachment also accepts `inventory`, `events` with `after`, and
`requests` with `targetId`. Request details can contain private command or question
text. Keep them on the authenticated UI attachment. Do not publish them as
Keystone telemetry. The trusted attachment must resolve private input references;
the worker does not treat a reference as prompt text.

The private `requests` reply contains `id`, `method`, `params`, and `sessionId` for
each pending provider request. Preserve the integer or string type of `id`.
Command and file approvals support `response: {decision: "accept" | "decline" |
"cancel"}`. Session-wide and policy-amendment decisions are not supported.
User-input replies use `response: {answers: {QUESTION_ID: {answers: [STRING]}}}`.
The caller must recheck the current worker, generation, session, provider thread,
turn, and pending request before it submits a response. Pending requests are
private in-memory state; they are not restored from the journal after restart.
The worker rejects approvals from finished or different turns and ignores their
late item-activity notifications.
File approval parameters contain the item identity, reason, and optional grant
root, but no diff. A UI must obtain private item evidence before it presents a
file-change approval as a reviewed diff.

## Activity and recovery

Activity events have `eventId`, `workerId`, `generation`, `sourceSequence`, `seq`,
`targetKind`, `targetId`, `kind: activity`, and `event`. The event holds task and
issue references, logical agent/session/execution identity, host/pool/allocation,
stage, provider IDs, `observedAt`, `activity`, and `waitingReason`.

The observed activities are `model_working`, `tool_running`, `waiting_approval`,
`waiting_input`, `idle`, `disconnected`, and `unknown`. An idle turn can have a
`completed`, `failed`, `interrupted`, or `cancelled` outcome. None releases the
canonical issue claim. For the noncontained protocol path, a confirmed interrupt
releases active execution capacity
and retains workspace ownership. Resume reacquires capacity before it loads the
same conversation. It does not submit a prompt or start a turn. A confirmed
cancellation makes that session terminal and releases its local workspace and
capacity reservations. The journal retains the cancelled session identity.
Unknown or disconnected work retains its reservations.
Stop confirmation includes `backgroundCleanup: confirmed_empty`. Cleanup errors,
nonempty inventory, or expiration of its one-second budget leave activity
`unknown`, reason `background_cleanup_unconfirmed`, and reservations intact.
Resume requires reconciliation after this uncertainty. Pending requests from a
stopped turn are removed; an old approval cannot reactivate it.
Resume and each new input invalidate previous cleanup evidence before provider
dispatch. Natural completed/failed turns inspect the current background inventory
without terminating interactive services. Only a fresh empty inventory reports
`confirmed_empty` for that noncontained provider turn; nonempty or unavailable
inventory
reports `unconfirmed` and blocks manual task resolution. These observations do
not themselves release the task claim or conversation reservation.

For a contained session, provider cleanup is insufficient. The worker records
`providerBackgroundCleanup` privately and keeps the shared `backgroundCleanup`
marker unconfirmed until disposal succeeds. This rule applies to natural turn
completion as well as cancellation. Before each new turn, the worker invalidates
both observations. Provider-only cleanup and interruption outcomes do not appear
in activity events.
An explicitly associated terminal job uses the disposal path described above.
Other natural turns retain their interactive container.

Contained cancellation requires an injected `ContainedExecSupervisor` that owns
the registry's exact lease. The worker rechecks configuration, assignment, and
the immutable lease digest before disposal. It then checks the confirmed disposal
document and its digest. The supervisor retains the complete receipt; the worker
records its lease ID and digest before releasing the session. A missing
supervisor, changed binding, or uncertain disposal leaves activity `unknown`,
reason `container_disposal_unconfirmed`, and reservations intact. A later stop
observation reconciles an uncertain removal without issuing another removal.
Duplicate command delivery still returns its retained command receipt.

Contained interruption retains the container and reservation. The worker keeps
the provider's interrupted outcome privately and reports `unknown` with reason
`contained_interrupt_requires_reconciliation`. It does not publish a terminal
interrupted event with incomplete cleanup: the controller would reject that
event and block replay at its cursor. The controller therefore keeps this stop
pending and blocks new controls. Resume and explicit recovery remain deployment
gates. Closing an attachment or worker does not substitute for cancellation or
prove contained disposal. The optional contained configuration constructs the
supervisor and fixed registry. Each fresh Linux session must have its own
matching active supervisor lease; the `v2` provider-container topology remains
one container per logical agent.

Prompt text, model output, shell command text, and credential values are excluded
from activity facts and command receipts.

### Retained command output

The worker stores valid `item/completed` command notifications on private
storage under `state-dir/session-output/`. Capture requires the current worker,
generation, allocation, session, task, execution, agent, provider thread, and
turn. A missing identity makes capture unavailable. A completed item does not
prove that the task passed tests or received independent approval.

The stored output is the exact `aggregatedOutput` supplied by the selected
Codex provider, or its bounded UTF-8 prefix. It combines stdout and stderr. This provider field
does not establish output completeness or provider truncation. A null aggregate
means output is unavailable or empty in the provider record. It does not mean
exit zero. An actual empty string remains distinct from null.

Each immutable item has a digest bound to its retained owner. The capture
manifest records unique valid observed item identities, retained and omitted
items, and limits. Exact repeats do not change the counts. Conflicting content
for the same turn and item blocks export. An incomplete storage update or a
capture failure also blocks export; activity facts can still report progress.
The safe `outputCaptureUnavailable` flag is durable in the worker journal.
Raw commands and output do not enter that journal or shared events.

The limits per retained session and generation are:

- 64 retained items and 1 MiB of encoded item records;
- 64 KiB of UTF-8 output per item, cut only at a scalar boundary;
- 16 KiB of command text, 4 KiB of working-directory text, and 1024 bytes per
  identity string;
- 4096 unique observed item identities; exceeding this count blocks export;
- 2 MiB for the encoded export bundle.

Oversized command or working-directory metadata is omitted, not shortened.
The manifest preserves the omission count. A missing or malformed provider
notification is outside these counts. Capture always reports `complete: false`.
It is a partial set of completed command records, not a complete terminal log.

To export already retained output:

1. Wait for worker facts to be acknowledged and for contained execution disposal.
   Stop the worker with the normal shutdown procedure. Export requires the
   existing journal writer lock to be free and holds that lock until export ends.
   A live worker causes an immediate refusal without a capture-state change.
2. Select the exact worker state directory, session ID, and generation from
   retained execution records. Keep the state directory outside agent-writeable
   workspaces. Do not delete it when the worker is disposed.
3. Select a new absolute file path in an existing owner-only directory. Keep
   this export outside all agent-writeable workspaces. Do not reuse an old file.
4. Run the existing registered CLI. This operation does not start a provider or
   connect to a worker socket:

   ```bash
   just --command uv run --locked hephaestus-fleet-worker export-output \
     --state-dir /private/fleet/state --session-id session-1 \
     --generation 1 --output /private/fleet/exports/session-1.json
   ```

5. Retain the emitted receipt and exported file. The receipt contains the exact
   file SHA-256 as `receiptDigest`, its byte count, and the complete owner.
   The file uses `hi/fleet/session-output/v1`. A storage or validation failure
   returns a nonzero status and `session_output_unavailable`.
6. Use an already admitted transport to collect the private file and receipt.
   Register those exact bytes and expected owner with Odysseus. Collection is
   a separate operation; this CLI does not establish a transport or authority.

Export remains available after worker disposal. Capture and export files have
mode `0600` and their directories have mode `0700`. Reads reject symbolic links, multiple file
links, nonprivate ownership, oversized files, and changed bytes or metadata.
The complete file digest also binds the capture counts and limits. Each export
is an immutable snapshot. A later snapshot requires a new file and explicit
dashboard registration. The dashboard's live metadata stream remains separate.

The versioned bundle has exactly five top-level fields: `schema`, `identity`,
`provider`, `capture`, and `items`. The identity contains `workerId`, positive
integer `generation`, `allocationId`, `sessionId`, `executionId`, `taskId`,
`agentId`, and `providerThreadId`. The provider is exactly
`{"name":"codex","version":"<measured version>"}` from the worker startup
receipt. Export never starts the provider to discover the version. It refuses
export when the receipt is absent or malformed. The capture object contains
`profile: "completed_command_items"`, `complete: false`,
`observedCompletedItems`, `retainedItems`, `omittedItems`, and `retentionLimited`.
Observed items equal retained plus omitted items. The limit flag is true if
an item was omitted or retained text was shortened by the collector.

Each item contains `turnId`, `itemId`, `completedAtMs`, `command`, `cwd`,
`status`, `exitCode`, `durationMs`, `output`, and `recordDigest`. The terminal
status is `completed`, `failed`, or `declined`. Completion time and duration
are provider-reported milliseconds. Exit code and duration can be null. The
output object contains `kind: "provider_aggregate"`, `text`, `byteCount`,
`sha256`, `providerTruncated: null`, and Boolean `captureTruncated`.
Null output has null text, byte count, and digest. Otherwise the byte count and
digest apply to the retained UTF-8 bytes.

The item digest is SHA-256 of `{"identity": identity, "item": item}` with the
`recordDigest` field removed from the item. Use sorted keys, compact JSON,
UTF-8 without ASCII substitution, no nonfinite numbers, and no final newline.
Consumers must reject extra fields, duplicate JSON keys, duplicate item
identities, invalid scalar types, digest mismatches, and exceeded resource limits.
The detached `receiptDigest` applies to the complete exported file bytes.

Recognized text, reasoning, tool-output, and usage notifications refresh active
observations at most once per five seconds per session. The thread and turn IDs
must match. Waiting or idle sessions cannot become active from an old delta.
The provider reader first coalesces these frames into bounded metadata entries,
so these raw stream frames cannot fill the separate lifecycle queue. Text and token values
are discarded. Without another actual observation, the timestamp does not move.
A consumer must show an old observation as stale.

The worker flushes command digests before provider dispatch and receipts before
acknowledgment. Repeated keys return the retained result. Changed content with the
same key fails. An intent without a receipt reports `outcome_unknown`; it is never
replayed automatically. The local JSONL journal has one writer, a 64 MiB default
limit, and a 1 MiB record limit. A full or incomplete journal stops admission and
requires explicit recovery. The worker does not trim unresolved history.

A retained provider PID blocks restart while that process might still exist.
The worker also stops the retained provider process group, because a killed
worker can leave tool descendants in that group after the leader exits. The
worker records the provider start time with the PID. When the recorded start
time and the current start time are both present and disagree, the restart stops
with `prior_provider_pid_reused`. A separate check blocks the restart while the
recorded PID might still exist. The worker cannot compare start times when a
journal predates this field or the host has no procfs, so on those hosts the
fence is best effort. A signal that access denies leaves the group unconfirmed
and stops the restart. The fence assumes that the provider leader keeps a process
group whose ID is its PID. A stop attempt can add two grace intervals, 2 s each
by default, to a restart.
An authentication-owner lock also covers the provider process. A different
generation or an uncertain process-group cleanup requires explicit reconciliation.
Before it starts the provider, the worker records an unresolved runtime attempt.
A recorded provider PID or confirmed cleanup resolves this startup marker.
If initialization or PID recording fails, uncertain cleanup keeps the marker and
blocks restart. A rejected startup preflight does not replace retained runtime
evidence.
The journal stores execution facts;
it is not another orchestration database.

### Local stage-object spool

`hephaestus/fleet/object_channel.py` supplies `LocalStageObjectChannel` for
single-host deployments. It uses the same synchronous `StageObjectChannel`
interface as the durable NATS channel. The interface has these methods:

- `write(*, reference, body, sha256, request_id, timeout=None) -> None`
- `read(*, reference, sha256, consumer) -> bytes`

The local channel uses the stage contract for the 32-character lowercase
reference and the separate 64-character SHA-256 digest. The reference is the
first 32 hexadecimal characters of the body SHA-256 digest. The channel reuses
`StageChannelError`, `StageChannelEmptyError`, `StageChannelTooLargeError`,
`StageChannelDigestError`, and `StageChannelTimeoutError` from
`hephaestus/nats/stage_channel.py`. It also reuses `MAX_OBJECT_BYTES` (128 KiB).
The channel writes no log entry that contains body bytes.

The caller supplies one dedicated owner-only spool root. The channel validates
that the root is an absolute canonical directory, owned by the current
effective user, with mode `0700`. It opens every directory with no-follow
descriptors and checks the directory identity before and after each operation.
Local writer authorization is the owner-only spool and the current effective
user ID. Conflicting content under one reference is a digest error.
The local layout is:

```text
<spool>/stage-objects/<32-hex-reference>/
├── chunks/
│   ├── 000
│   └── ... up to 007
└── complete
```

The spool directories have mode `0700`. Chunk files and the empty `complete`
marker have mode `0600`. `MAX_CHUNK_BYTES` is 16,384 bytes and `MAX_CHUNKS` is
8. The local channel splits a body into contiguous chunk names `000` through
`00N-1`.

`write` validates the reference, digest, request ID, and body before it changes
the spool. It requires `reference == sha256[:32]` and verifies the body SHA-256
digest. It creates each chunk with an exclusive no-follow descriptor open. An
existing chunk is reused only when its bytes equal the expected chunk. A
different existing chunk raises `StageChannelDigestError`. After all chunks
exist, the channel reads them through the safe read path, assembles them, and
verifies the complete digest. It then creates the empty `complete` marker with
one exclusive no-follow open. A failure before marker creation leaves no
published reference. Verified chunks can remain for a retry. A repeated write
of a completed object returns without changes to chunks or the marker. The
channel applies a supplied deadline between filesystem steps. It starts no
thread and opens no listener.

`read` validates the reference, digest, and consumer before it accesses a
path. It requires the `complete` marker, one through eight contiguous chunk
names, and no other chunk entries. Every chunk except the last must contain
exactly 16,384 bytes. The last chunk must contain at least one byte. The total
size must not exceed 128 KiB. Descriptor-based reads reject a directory, a leaf
or ancestor symbolic link, path traversal, a non-regular file, a hard link, a
foreign owner, a public mode, and changed metadata or bytes during the read.
The channel verifies the complete SHA-256 digest against the supplied digest
and reference prefix. Storage `ValueError` and `OSError` failures become
`StageChannelError` with the cause preserved. Digest failures remain
`StageChannelDigestError`. A read creates no file and changes no spool entry.

In `hephaestus/fleet/worker_cli.py`, `_dispatch_run_stage` passes a
`LocalStageObjectChannel` directly to `worker.run_stage`. An existing
`AsyncStageChannelAdapter` also passes through unchanged. The worker still
wraps a raw asynchronous NATS channel in `AsyncStageChannelAdapter`. This
change adds no CLI option and no deployment selector. A single-host caller
injects the local channel explicitly.

The control-node spool in
`hephaestus/automation/pipeline/fleet_execution.py` is a separate mechanism in
the automation product layer. The library layer does not import it, and this
module does not reuse it. The dependency arrow remains automation to library.

The durable NATS contract does not change. `HEPHAESTUS_NATS_STAGE` keeps one
stored record per reference, its CAS first-write rule, and the
`Nats-Msg-Id` value derived from
`sha256_hex(canonical_json(["hephaestus-stage-msg-v1", subject, request_id]))`.
The local spool publishes no NATS message and needs no message identifier. It
adds no stream, subject, protocol, or reference format.

## Permission and deployment gates

The adapter checks the exact CLI version. It disables both Codex multi-agent
features and `agents.enabled`. Per-session configuration selects a generated
named permission profile with `":minimal" = "read"` in its filesystem table.
`:minimal` is a filesystem selector, not a supported profile parent.
The profile grants workspace writes
and denies access to the authentication and receipt directories. Commands cannot
supply arbitrary provider configuration. The configuration fields follow the
[pinned Codex schema](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/core/config.schema.json).

Protocol tests use a real deterministic fixture subprocess. They do not establish
native authentication, actual sandbox enforcement, cluster connectivity, provider
capacity, or 108-agent performance. Those remain
deployment gates. The fixture cannot serve as infrastructure acceptance evidence.

The pinned macOS process sandbox adds shared temporary-directory access when
`:minimal` is selected; its filesystem helper does not add those process defaults.
The worker therefore rejects native macOS session admission with
`native_macos_requires_isolated_linux_worker`. A laptop Linux VM or container
boundary must separately demonstrate its filesystem and resource isolation.
Linux without an owned contained registry also rejects admission with
`linux_execution_requires_verified_boundary`. The contained path checks each
session's actual boundary before startup and again before each execution effect.
The platform name and a test report cannot enable execution. A shared container
around 24 conversations does not establish separate tool boundaries.
The worker does not expose a CLI bypass. See the pinned
[process policy builder](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/sandboxing/src/seatbelt.rs)
and [shell environment defaults](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/protocol/src/config_types.rs).

Provider `HOME`, XDG roots, and scratch live under its private
`CODEX_HOME/fleet-runtime`. Tools inherit no provider environment: each session
uses workspace-local `.fleet-runtime` directories, fixed tool paths, and disabled
shell profiles and snapshots. Exclude `.fleet-runtime` from source delivery and
build snapshots. These paths contain tool scratch, not provider credentials.
Existing non-Fleet environment builders are unchanged.

Codex turn interruption can leave background terminals running. The worker now
uses `thread/backgroundTerminals/clean` followed by a bounded inventory check
through `thread/backgroundTerminals/list`. A cleanup acknowledgment alone is
insufficient. This checks Codex's tracked terminal inventory; independently
detached processes and container/allocation cleanup remain deployment gates.

The Linux image must retain the complete pinned Codex platform payload, including
the adjacent `codex-resources/bwrap` helper. With that packaging corrected, the
September 11 no-auth container probe reached bubblewrap but reported a denied
`devpts` mount. The container remained non-root, read-only, without network access
or added capabilities. This result does not establish Linux profile enforcement.

## Contained tool environment contract

One external tool container per logical session can preserve five authenticated
app-server runtimes. Each container needs its own workspace, home, scratch, and
process boundary. Runtime credentials and container-control sockets must remain
outside those containers. The current selection adapter does not create these
containers or claim that their process boundaries are enforced.

`EnvironmentLease` binds worker, session, execution, generation, environment ID,
complete container ID, image digest, host workspace, and an absolute Python
attachment program. It also binds the private supervisor socket, lease ID, and
immutable lease digest. `EnvironmentLease.from_endpoint` derives these fields
from the live `AttachmentEndpoint` and the installed Python interpreter.
The immutable canonical lease document accompanies the registration. Before
writing configuration, the registry recomputes its endpoint digest and compares
every declared worker, session, execution, generation, workspace, image,
container, and lease identity against that document. Reusing one endpoint's
digest with another assignment fails with `environment_binding_mismatch`.
`EnvironmentRegistry` rejects overlapping workspaces and repeated container or
environment IDs. It writes private `environments.toml` once and checks a digest
of all lease fields on reconstruction. An existing configuration change requires
reconciliation. A missing supervisor binding fails with
`supervised_attachment_required`; the registry does not launch the engine.

The program transport invokes `python -m hephaestus.fleet.attachment`
with `--socket`, `--lease-id`, and `--binding-digest`. The endpoint validates the
current assignment and completes supervisor engine and kernel checks before
exposing streams. A connection cannot supply an engine command. Stream content
is not recorded. Closing the connection does not dispose its container or
release the reservation.
Handshake reads use one monotonic deadline on each side. Endpoint close
interrupts its owned accepted socket, including an incomplete handshake. Relay
cleanup restores descriptor flags before closing an owned writer and does not
touch its released descriptor number afterward.
When the remote stream ends, the client drains received output and exits even
if the provider keeps its input pipe open. On the server side, client input EOF
still permits the remaining process output to drain. Stream completion does not
prove container disposal.

The host workspace maps to `/workspace`. Thread cwd, roots, filesystem grants,
and tool HOME/XDG values use that contained path; the worker's journal keeps the
canonical host path. The host prepares the workspace directories before thread
startup. The registry checks every attachment socket directory against all
configured workspaces. Before creating leases, the supervisor owner must supply
all private runtime, authentication, and spool roots in `protected_roots`.
The supervisor persists those exclusions, checks every new workspace and every
unresolved lease at restart, and retains exclusions omitted from later
configuration. Engine home and socket separation remain the engine adapter's
responsibility.

The registry sets `include_local=false` and `default="none"`. The worker sends an
explicit singleton `environments` array on every `thread/start` and `turn/start`.
It validates the retained binding before a turn steer. The installed provider
can select every registered environment when a request omits its selection, so
a default alone is insufficient. See the pinned
[environment selector](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/exec-server/src/environment.rs).

The pinned `thread/resume` schema has no environment override. Remote resume
therefore fails with `environment_resume_requires_reconciliation` before a
provider request. The current runtime must establish and verify the original
binding before that capability can be enabled. The default CLI exposes no
environment registry or isolation bypass.

The standalone `tests/integration/fleet_exec_server_probe.py` uses fixed
`initialize`, filesystem, process, termination, and stdio-shutdown requests in
an externally contained endpoint. It records actual process exit and detached
child survival separately. Its direct requests omit the platform sandbox to
measure the container boundary alone; this does not change the worker profile.
The wrapper must prove that forbidden synthetic markers exist in the separate
source container, bound the whole run, and remove only its owned test containers.
The result cannot authorize admission or prove a normal model tool route.

The September 11 paired container run passed both direct exec-server probes with
the pinned binary. Each endpoint read its own marker, denied the peer and private
authority markers, and observed tracked process exit and stdio shutdown. Each
still had one synthetic detached child after stdio shutdown. The probe then
stopped its own synthetic child. The external wrapper separately removed both
exact, still-running containers and observed their cgroups absent. This proves
those separate observations; it does not prove that container removal killed a
still-live detached child. The run used one CPU and one GiB per endpoint, no
network, private PID
namespaces, read-only roots, dropped capabilities, and no new privileges.

A separate focused disposal run then verified a live detached child by its
synthetic nonce, process start time, session, and cgroup. The wrapper removed
that exact container without first signaling the child. The child and parent
PIDs, container cgroup, and enclosing scope were absent before the child's
45-second self-limit. This demonstrates causal disposal in the tested engine.
That run predates the production supervisor below. The supervisor requires its
own execution evidence; the earlier wrapper result cannot substitute for it.

Raw results and wrapper observations are retained in the private artifact
directory `image-build-20260911/exec-server-pair-01`. Its source manifest states
that the frozen worker wheel predates the Linux admission gate. The focused
disposal output is under `image-build-20260911/live-child-disposal-01`. Do not use
that older image for Fleet issue execution. The later `refresh-01` arm64 and
amd64 images include the Linux admission gate and lease module. Both passed
worker startup, inventory, and private-socket admission rejection with no auth
file and zero sessions. Those captures bind the frozen source manifest
`fce37a88e8ccd150dacdfccb01e571c80811a0e88d51238d55f169e725b78e45`.
Later source edits require another explicit freeze before image validation.
Fleet execution acceptance still requires the enforced adapter.

Before admission, validate this attachment through restricted provider thread
startup and normal tool routing. The supervisor creates and inspects each
immutable boundary and observes its complete cgroup after disposal. Missing or
uncertain disposal evidence must retain the
workspace and execution reservation. Codex's tracked-terminal list is not this
evidence. Normal model tool calls can also require bubblewrap inside the tool
container; the direct exec-server probe cannot establish that compatibility.

The installed provider has a possible next adapter contract:
`turn/start` accepts `sandboxPolicy: {type: "externalSandbox", networkAccess:
"restricted"}`. This is a thread/turn policy, not an environment registration
field. It can leave shell and patch containment to an external executor instead
of starting another platform sandbox. See the pinned
[permission profile](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/protocol/src/models.rs)
and [turn parameters](https://github.com/openai/codex/blob/rust-v0.179.0/codex-rs/app-server-protocol/src/protocol/v2/turn.rs).
This policy is not enabled here. A later adapter must verify the complete
container boundary and singleton remote selection before it can use that policy.
The external policy's restricted-network value relies on that boundary for
enforcement. A managed-network requirement can still need a platform sandbox.
It must also prove that no local tool route remains available and that engine
credentials/configuration stay outside tool containers. Keep the current native
and shared-runtime profiles unchanged.
The installed Codex 0.153.4 parser/status canary independently recognized both
generated environment IDs as pending, with local and missing IDs unknown. It
used an empty private home and passive `environment/status` requests; no engine,
thread, tool, authentication, or model operation ran. Actual selection and use
of the contained endpoints remain separate gates from this parser check and the
fixture protocol tests.

The separate installed-binary metadata canary verifies the effective profile,
workspace roots, and approval policy with a new empty private `CODEX_HOME`.
It permits only `initialize` and `thread/start`; it cannot submit a model turn.
Codex 0.153.4 accepted an equivalent generated profile in that host canary.
This separate native metadata-canary example uses `/private/fleet` paths.

```toml
[permissions.fleet.filesystem]
":minimal" = "read"
"/private/fleet/workspaces/issue-1" = "write"
"/private/fleet/codex" = "deny"
"/private/fleet/state" = "deny"

[permissions.fleet.network]
enabled = false
```

The worker generates the profile for each assigned workspace. It does not require
an operator to write this file. The native canary suite uses a fresh empty home
under the private `FLEET_NATIVE_PROBE_ROOT` directory, outside shared temporary
trees. Set `FLEET_CODEX_METADATA_CANARY=1` and optionally
`FLEET_CODEX_NATIVE_BIN=/absolute/path/to/the/pinned/native/executable`, then run
`uv run pytest tests/integration/test_fleet_codex_metadata_canary.py
--override-ini=addopts= --no-cov -s`.
An outer process sandbox can reject Codex's nested `sandbox-exec` setup on macOS.
In that case, the same no-auth canary command needs host execution approval; do
not weaken the Fleet profile. The process test uses one fixed `command/exec`
request with generated markers only. Independent execution observed workspace
access, denied sibling/authority reads, private tool home, and no inherited
`CODEX_HOME`; it also confirmed shared scratch reads/writes, supporting the native
admission rejection. It performs no model turn, login, or refresh operation.

The opt-in cross-component test consumes an artifact generated by Agamemnon's
`just fleet-export PATH` recipe. Set `FLEET_CONTROLLER_CONTRACT=PATH` and run
`uv run pytest tests/integration/test_fleet_controller_contract.py
--override-ini=addopts= --no-cov` in this repository. The fixture uses real
controller serialization and a deterministic provider process. It maps only the
physical workspace root and resolves the fixture's private input reference.

### Cross-node route canary (opt-in)

The two-host canary checks facts that an operator records from a real deployment.
It does not open a socket, discover a worker, read live Fleet state, or prove that
a live route exists. Do not fabricate the descriptor. A generated sample checks
only the canary mechanics. Host A runs the control pipeline. Host B runs the
contained worker. The hosts use Fleet management and GitHub, not a shared
filesystem.

Set `FLEET_CROSS_NODE_CANARY=1` and
`FLEET_CROSS_NODE_CANARY_CONFIG=PATH`, then run:

```bash
uv run pytest tests/integration/fleet/test_two_host_canary.py \
  --override-ini="addopts=" --no-cov -v
```

The default `precommit` selection deselects this integration test. An unset
opt-in variable skips it. Identical host names also skip it. A missing,
unreadable, malformed, or top-level-invalid descriptor fails before the test
writes an artifact.

The descriptor schema is `hi/fleet/cross-node-canary/v1`. It requires different
non-empty `hosts.a` and `hosts.b` values, `issue: 3857`, an ISO 8601
`recorded_at`, a non-empty `recorder`, and non-empty `sources.fleet_management`
and `sources.github` values. Its `assertions` object uses this shape:

```json
{
  "1_host_a_no_workspace": {"verified": true, "note": "inventory observation"},
  "2_host_a_egress": {"observed": ["fleet command"], "worktree_operations": 0},
  "3_worker_identity": {"hostId": "worker-b"},
  "4_allocation_id": {"allocationId": "allocation-1"},
  "5_transport": {"address": "nats://192.0.2.20:4222"},
  "6_pull_request": {
    "exists": true,
    "url": "https://github.com/OWNER/REPO/pull/1",
    "head_sha": "0000000000000000000000000000000000000000",
    "base_sha": "0000000000000000000000000000000000000000",
    "body_has_closes_line": true,
    "changed_paths": ["hephaestus/fleet/worker.py"],
    "result_changed_paths": ["hephaestus/fleet/worker.py"],
    "signature_verified": true,
    "push_authenticated": true,
    "credential_scope": "repository"
  },
  "7_control_node_pr_review": {
    "ran": true,
    "workspace_on_host_a": false,
    "reviewed_head_sha": "0000000000000000000000000000000000000000",
    "fresh_pr_head_sha": "0000000000000000000000000000000000000000",
    "pr_diff_nonempty": true,
    "write_denied": true
  },
  "8_kill_mid_turn": {
    "hold": "reconciliation_required",
    "duplicate_pr_count": 0,
    "restart_read_record": true,
    "restart_reran_turn": false,
    "recovered_publication_states": ["committed", "pushed", "published"]
  },
  "9_restart_reattach": {
    "command_id_before_kill": "command-1",
    "command_id_after_restart": "command-1"
  },
  "10_duplicate_worker": {
    "rejected": true,
    "generation_rejection": "stale generation",
    "lease_rejection": "lease held"
  }
}
```

The ten ordered checks require: no Host A workspace and a non-empty observation;
zero Host A worktree operations; worker host identity equal to Host B; a
non-empty allocation ID; a non-loopback transport; an existing GitHub PR URL,
40-character head and base revisions, its closing line, equal GitHub and worker
changed-path lists, verified signing, authenticated push, and repository-scoped
credentials; control review without a Host A workspace, equal reviewed and fresh
PR heads, a non-empty diff, and denied worker writes; `reconciliation_required`,
no duplicate PR, record recovery, no second turn, and committed, pushed, and
published recovery states; equal non-empty command IDs across control restart;
and generation plus lease rejection of a second worker. Assertion 2 records the
observed entries but cannot check their membership in a closed command
vocabulary.

The test writes `build/cross-node-canary/results.json` before it reports an
assertion failure. The artifact has schema
`hi/fleet/cross-node-canary-result/v1`, descriptor provenance including the
Fleet-management and GitHub source locators, ten entries with `id`, `expected`,
`observed`, `status`, and `checked`, and an `overall` result.
A missing or malformed per-assertion object records `FAIL` and still writes the
artifact. The build directory is temporary; do not commit its descriptors or
results.

The optional pipeline entry connects one admitted implementation to the existing
issue-stage callbacks. Heavy-build MCP recipes and cross-component history
delivery remain separate integrations. Validate their owning interfaces before
claiming the full Fleet workflows are complete.
Keep existing `exec` integrations and label/publication rules in effect.

## Private approval evidence

The private worker socket accepts
`{"operation":"request-evidence","targetId":"SESSION","requestId":"REQUEST"}`.
Keep the request ID's integer or string type. The reply binds the current worker,
generation, session, provider thread, turn, item, and request fingerprint. For a
current file-change approval, `evidence.changes` contains only bounded paths,
change kinds, and diffs from that item. The helper reads the current provider
thread and checks ownership and the pending request again after the read.

Missing or incomplete evidence returns `evidence_unavailable`. Changed ownership
rejects the request. Neither result grants approval. The web backend must compare
the complete binding and fingerprint before it displays an acceptance action.
Keep these details on the private attachment. Do not add them to GitHub records,
Keystone observations, or dashboard snapshots. Approval responses still use the
admitted command path and a private immutable response reference.

## Contained exec-server supervisor

`fleet_containment.ContainedExecSupervisor` owns a private single-writer journal.
It records creation and removal intent before it calls the engine. Each lease
binds a worker, session, execution, generation, immutable image ID, workspace, and
resource budget. A `v2` lease also binds the agent identity, writable Codex
state, read-only service files, and the native Codex installation directory.
Restart reconciliation observes retained state; it does not repeat creation,
attachment, or removal automatically.

`fleet_podman.PodmanEngine` requires an absolute executable, an explicit owned
Unix socket, and private engine configuration. It suppresses image environment
inheritance and proxy injection. A container has one workspace bind, 64 MiB of
private scratch, outbound `slirp4netns` networking, no published ports, no added
capabilities, a read-only root, and fixed CPU, memory, and process limits.
Rootless `keep-id` maps the launching user's UID/GID without changing source
ownership. Inspection must confirm the requested settings before attachment.
Podman can report `keep-id` as a private user namespace plus its exact
annotation and UID/GID maps. A created or running container can lack effective
capability data in that response. Missing data validates only the declared
capability-drop policy; it does not prove enforcement. Active attachment always
requires kernel capability and namespace checks before the supervisor returns
the endpoint to its caller. An engine home or control socket must not overlap
the workspace, agent state, installation, or selected provider files.
The `v2` container mounts the agent state read-write at `/home/agent/.codex`,
the installation read-only at `/usr/local/lib/codex`, each selected file read-only
under the agent home, and any configuration closure read-only at its original
absolute path. Mount inspection rejects an unexpected writable provider file,
an extra mount, or a missing read-only file.
The hostname and its environment variable are fixed explicitly because Podman
can add the variable when a container starts. The exclusive workspace bind uses
private SELinux relabeling; SELinux enforcement remains enabled. The supervisor
does not relabel its authority directories or another session's workspace.

On an enforcing SELinux host, the engine selects the maintained
`container_userns_t` process domain for Codex's nested filesystem sandbox. It
records that choice in the existing engine identity. Hosts without the SELinux
enforcement interface retain the existing non-SELinux path. A present interface
must report enforcement; permissive, unreadable, or malformed state fails closed.
An unavailable process domain fails container creation without a fallback.

Container inspection must show exactly the selected security options and a
`system_u:system_r:container_userns_t` process label. Its private two-category MCS
level must match the `system_u:object_r:container_file_t` mount label. Shared
`s0`, fixed-level overrides, malformed labels, extra security options, and another
domain are rejected. The kernel observer checks every observed process context
and the workspace's actual `security.selinux` attribute against those labels.
It rechecks global enforcement before returning its private observation. Labels
alone do not authorize admission or replace the other containment checks. An old
SELinux lease without the selected-domain identity requires reconciliation.

The maintained domain permits more SELinux operations than `container_t`,
including namespace filesystem mounts and generic PTY access. Its capability
rules permit checks; they do not assign Linux capabilities. Child user namespaces
can acquire namespace-local capabilities. The existing capability drop,
no-new-privileges, private namespaces, read-only root, outbound-only network
with no inbound ports, resource limits, and private workspace remain required.
The domain retains MCS constraints; private workspace categories do not
establish isolation of generic PTY objects.
See the [pinned domain policy](https://github.com/containers/container-selinux/blob/9715eb09108e9fabb0fbaeee9044636b349370eb/container.te#L1286)
and [label initialization](https://github.com/podman-container-tools/podman/blob/8303f2e25b675ea7f82099d615c60969aec15870/vendor/github.com/opencontainers/selinux/go-selinux/label/label_linux.go#L22).
No custom host policy or policy installation belongs to the worker.

`LinuxKernel` must run on the engine's Linux host. It checks cgroup budgets,
process identities, namespace separation, capabilities, and `NoNewPrivs`.
Disposal retains the original and current process identities. A receipt requires
an explicit absent-container result, the same host boot, a missing owned cgroup,
and absence of every recorded process identity. A stopped stream, a missing
observation, or an engine error cannot release ownership. If an endpoint no
longer exposes a complete inventory, disposal stays uncertain for reconciliation.

The bounded no-auth probe uses the production supervisor and direct exec-server
RPCs. It creates synthetic workspace, sibling, and authority markers, observes
a live detached child, and requests disposal of that exact container:

```sh
just fleet-supervisor-probe /private/new-probe-root /usr/bin/podman \
  /run/user/506/podman/podman.sock sha256:IMMUTABLE_IMAGE_ID
```

Run this command through the designated engine operator on the Linux guest.
The parent of the new probe root must exist and be private. The wrapper must
limit the whole run and retain actual output and any unresolved lease. It may
remove only containers that the probe created. This command does not start a
Fleet conversation, authenticate a provider, or call a model.

An independent Linux run on September 11, 2026 used the production supervisor,
Podman 6.1.1, the pinned exec-server image, and one CPU with 1 GiB of memory.
The endpoint read its workspace marker and could not read existing sibling and
authority markers. The supervisor observed a live detached child, removed the
exact container, and confirmed absence of the retained process identities and
owned cgroup. Its journal reached `disposed` with a causal receipt. The outer
operator did not remove a container to obtain this result. The run used a frozen
source manifest and retained raw output outside the repository. It measured
direct exec-server operations; it did not measure normal provider tool routing
or enable session admission.

The private attachment connects provider program transport to the supervisor;
it does not connect or authorize Fleet admission. Socket and scripted-provider
tests do not replace a measured provider startup or model-tool route. Pinned
Codex thread startup can require a nested platform sandbox when it reads
`AGENTS.md` under the restricted profile, before the external turn policy is
available. The next no-model startup probe must use a fresh empty authority home,
permit only initialization, environment status, and restricted thread startup,
and observe the exact active lease and causal disposal. It must reject account,
turn, and direct tool RPCs and retain a failed or uncertain result.
The SELinux domain selection needs this fresh qualification on the actual host;
unit fixtures do not prove startup compatibility. Keep a finite outer deadline,
retain actual output and cleanup receipts, and verify that the VM stops afterward.
New denials do not authorize additional permissions or sandbox changes.

Restricted startup, normal model-tool routing, and complete deployment private-root
configuration still need evidence from the actual deployment. The default CLI
does not provision contained environments; use the fixed contained configuration
for fresh Linux sessions up to its declared environment inventory. Cold resume,
dynamic registry updates, and capacity beyond the fixed inventory remain
unsupported. Retain the measured installed Codex version, the existing sandbox
policy, disabled nested subagents, and disabled local fallback.
