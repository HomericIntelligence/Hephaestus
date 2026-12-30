# Service-Owned Temporary Files

Hephaestus services create temporary files, temporary directories, and
execution scratch. The helper in
[`scoped_files.py`](../hephaestus/io/scoped_files.py) gives these resources one
owner and one cleanup lifetime.

## Ownership rule

A service owns a temporary path only when the service creates that path through
an `OwnedFileScope`. The scope records the parent directory descriptor, the
relative name, the file type, the owner ID, and the device and inode identity at
creation.

Do not add a pre-existing path to a scope. Do not infer ownership from an
untracked file, a directory scan, or a filesystem watcher. The scope does not
accept an arbitrary path for deletion.

## Lifetime and cleanup

Use `OwnedFileScope` as a context manager. Create files with `temp_file` and
directories with `temp_dir`. `temp_file` always creates a private `0o600` file.
Use `open` to write an owned file after identity verification. After the write
finishes, use `chmod` to apply the file's final permissions before publishing
it. `chmod` verifies identity and a single hard link through the bound parent
descriptor, then updates the open file descriptor. On exit, the scope closes
tracked handles and removes active resources in reverse creation order.

Cleanup removes a regular file only when the device, inode, type, and owner ID
still match and the file has one hard link. Cleanup removes an owned directory
tree through no-follow directory descriptors. It does not follow symbolic links.
A missing path is ignored. A path that was replaced, linked, or is otherwise
foreign is preserved, and cleanup records the reason in a `RetainedPath`.

`publish(source, destination)` is the atomic handoff for an owned file.
`publish` verifies the source identity, renames it to the destination, and
removes the source from automatic cleanup only after the rename succeeds. If the
rename fails, cleanup never deletes the destination.

Use `retain(path)` for a deliberate handoff that must remain in place. Explicitly
retained paths are skipped without a `RetainedPath` record or cleanup error. A
retained child also keeps its owned parent directory; that parent remains
without a report or error. `RetainedPath` and `OwnedFileCleanupError` report
cleanup failures only. On normal exit, paths that fail ownership verification
or removal raise `OwnedFileCleanupError`. When another exception is active,
cleanup adds diagnostic notes to that exception and does not replace the primary
exception. Repeated `close()` calls are no-ops.

## Resources outside this lifecycle

These paths do not belong to the scope:

- files that an agent creates in its workspace;
- final artifacts, journals, snapshots, and recovery evidence;
- transactional files with an uncertain owner or outcome;
- paths that existed before the service started its work.

Fleet snapshot publication uses its own specialized identity and publication
protocol in [`snapshot_files.py`](../hephaestus/fleet/snapshot_files.py). Fleet
worker inventories and transactions, retained workspaces, and session output
keep their current owners. Odysseus only projects component interfaces and
observations. Agamemnon does not need a temporary-file tracker. Telemachy owns
its workflow state. Athena cannot reliably observe arbitrary agent files.

## Current service call sites

The scope owns temporary files in these service boundaries:

- `safe_write` and `write_secure` in [`utils.py`](../hephaestus/io/utils.py);
- issue body files in [`issues.py`](../hephaestus/automation/github_api/issues.py);
- review payload directories in
  [`reviews.py`](../hephaestus/automation/github_api/reviews.py);
- atomic note writes in
  [`artifact_store.py`](../hephaestus/automation/artifact_store.py);
- the Pi prompt file and private runtime directory in
  [`runtime.py`](../hephaestus/agents/runtime.py).

`write_secure` writes its temporary file privately at `0o600`, applies the
requested final permissions only after the write completes, and then publishes
the file atomically.
