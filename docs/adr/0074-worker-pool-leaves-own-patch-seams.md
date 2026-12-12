# ADR-0074: Worker pool leaves own patch seams and one-way dependencies

- Status: Accepted
- Date: 2026-11-29
- Tracks: #3524
- Refines: ADR-0001

## Context

`worker_pool.py` grew into one god file. It held 109 module-level nodes and the
`WorkerPool` class. Tests patched private names by string path. A parent
re-export kept imports working. It did not keep a patch firing. The call path
resolved the name in another module. A scan found 194 patch sites in 13 test
files.

The plan divides the module-level nodes into 12 contiguous anchor ranges. Each
range becomes one leaf module. Constants stay with the leaf that declares them.
Leaves read some constants from other leaves.

## Decision

1. The 12 `worker_pool_<leaf>.py` modules own the 109 nodes from the D1 table.
   `worker_pool.py` keeps `logger` and the `WorkerPool` class. One helper,
   `_make_operation_deadline`, stays in the parent. It entered the file after
   the plan base in #3778 and has no D1 anchor. This is the only exception.
2. A patch target follows the call path. This is rule R1. A call path that stays
   in `WorkerPool` uses `worker_pool.<name>` and keeps a same-name re-export. A
   call path that moves into a leaf uses `worker_pool_<leaf>.<name>`. For a
   cross-leaf read, the test patches the module that holds the caller.
3. Re-exports use the explicit `as same_name` form. This makes the re-export
   intentional for type checkers and code-quality tools.
4. Dependencies point from a leaf to its declared dependencies only. No leaf
   imports `worker_pool`. The dependency graph has no cycle.
5. Each retargeted patch site carries a behavior assertion. A target change
   alone does not prove that the seam still fires.

## Alternatives considered

Keep one large `worker_pool.py` and tolerate the string-path patches.
Rejected: a moved definition silently stops a patch from firing, and a
test can pass without exercising the seam.

Inject every collaborator through constructor seams. Rejected: it
changes the public construction contract for callers that do not need
the seam.

## Consequences

Tests patch the module that the exercised call path reads. A moved call path
needs a patch retarget and a behavior test. Code-quality tools may report a
same-name re-export or a cross-leaf constant as unused. These reports are
expected. The plan's checks verify node counts, acyclic edges, patch-site
coverage, and verbatim guards. A reviewer confirms each leaf stays within its
size budget.
