# ADR-0082: Event-log diagnostics and run claims are node local

- Status: Proposed
- Date: 2026-12-12
- Tracks: #3824, #3849, ADR-0071

## Context

The pipeline event log is a per-run JSONL diagnostic file. The old default root
was `$HOME/.hephaestus-diagnostics/<projects-root-name>/`. A deployment can keep
`$HOME` on shared storage, such as a Weka mount. The run sidecar used
`fcntl.flock` in that directory. A file lock on shared storage can wait without
a limit inside the storage client. The host rule forbids a file lock on a shared
directory. The same directory accumulated stale sidecars: 232 at the time of
report. The old default had no relocation flag, so every run wrote to the
shared home.

ADR-0071 records the same rule for the GitHub throttle. This ADR applies that
rule to the event-log lifecycle.

## Decision

1. The default event-log root is a node-local runtime directory. On Linux the
   order is `XDG_RUNTIME_DIR`, `/run/user/<uid>`, then `/dev/shm`. On macOS the
   root is `os.confstr(65537)`. The code does not read `TMPDIR`, `TMP`, or
   `TEMP`.
2. Each default root gets a per-user `hephaestus-<uid>` namespace. The event-log
   directory is `.hephaestus-diagnostics/<projects-root-name>` below it.
3. `--diagnostics-dir PATH` sets one absolute operator root. It replaces the
   default roots. The help text states that a shared path is unsupported. The
   code rejects a root below the resolved projects root or in a Git worktree.
4. The run claim follows the root posture:
   - A node-local root keeps the advisory `flock` posture on the per-run
     sidecar.
   - A root that the mount probe cannot prove local claims the run with an
     exclusive create (`O_EXCL`) and takes no advisory lock there. A second
     claimant fails closed.
   - The retention lock is not created for a shared root.
5. The mount probe reads `/proc/self/mountinfo` on Linux, decodes the octal path
   escapes, and matches the longest mount prefix against a known-local
   filesystem set. An unknown filesystem, a failed probe, and macOS fail closed
   to the exclusive-create posture.
6. Clean exit unlinks the per-run sidecar after claim release. A crashed run
   leaves it for the reclaim sweep.
7. Retention keeps the age and count limits. An age or count pass skips a log
   whose sidecar names a live process, and it removes a stale sidecar with its
   log. A separate pass removes a sidecar-shaped file whose log is absent and
   whose process identifier is dead. It never removes the current sidecar or
   the retention-lock name. Both zero limits disable retention and the sweep.
8. The old home-rooted logs and sidecars stay on disk. The new lifecycle never
   scans or adopts them, because it binds one directory.

## Alternatives considered

- Keep the home default and a non-blocking lock. A lock call can still wait
  inside the storage client. The lock stays on shared storage.
- Use only `os.replace` publication and no claim. The report asks for a claim
  that detects an existing run. A claim file gives that detection.
- Detect network filesystems by a blocklist. A blocklist is incomplete. The
  operating-system runtime directories give the locality contract with less
  code.
- Keep the retention advisory lock on every root. The plan forbids a lock on a
  shared root. The cleanup path is best effort and idempotent without it.

## Consequences

- Diagnostics and the run claim leave shared storage. The old home directory no
  longer accumulates files.
- macOS keeps the confstr root but treats it as shared, so it takes no lock.
  Node-local proof is Linux-only.
- An operator can still select a shared path with `--diagnostics-dir`. The help
  text and this ADR state that this use is unsupported. The run then uses the
  exclusive-create posture and no lock.
- A log with a reused live process identifier stays until that process exits.
  This fails closed and can delay a prune pass.
- The coverage omit list and the module floors do not change.

## Rollback

Revert the change. The code reads the home default again and takes the old
advisory lock path. Old diagnostic files remain on disk. If the revert occurs
after this ADR is accepted, mark the ADR superseded. Do not rewrite its history.
