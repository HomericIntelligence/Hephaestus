# ADR-0080: Selectable plan and review artifact storage

- Status: Accepted
- Date: 2026-12-07
- Tracks: #3873

## Context

The automation pipeline stored current plans and plan reviews in GitHub issue
comments, and it published automated review findings as native GitHub pull
request reviews. These records shared their storage with the GitHub labels,
required checks, and pull request state that authorize later work. The pipeline
needs local Markdown and GitHub Discussions storage options without creating a
second source of merge authority.

Review remediation also depended on native thread identifiers and direct thread
replies. A storage-neutral implementation agent needs a stable finding identity
that survives a line move. The host must keep ownership of replies and
resolutions. The default must preserve the existing native GitHub behavior.

## Decision

### One active content backend

Select one artifact backend for each run with
`--artifact-backend {github-issue-comment,filesystem,github-discussion}`. The
default is `github-issue-comment`. It preserves native GitHub issue-comment
plans, plan reviews, history artifacts, and native pull request review
publication. The `github-discussion` selection requires a nonempty
`--artifact-discussion-category NAME`.

Only the selected backend stores automated plan and review content. The pipeline
does not mirror that content to another backend. GitHub remains authoritative
for issue bodies, issue labels, native human review threads, pull request state,
required checks, and merges. A valid finalized plan in an issue body keeps its
existing authority. Otherwise, the current-plan reader uses the selected
artifact store.

The internal `ArtifactStore` contract separates current plans, current plan
reviews, immutable history, and marker-keyed history records. Current artifacts
replace their prior current version. Immutable appends retain history and reject
a conflicting body for an existing immutable key. Keyed history supports
replacement of the record for that key. `ArtifactJournal` adapts these records
to the existing planning journal without moving label or issue-body operations
away from GitHub.

The internal `ReviewStore` contract stores findings, host-owned replies, and
resolution decisions. With an alternate backend, a composite review store reads
open automated findings from that backend and unresolved native GitHub review
threads. Native human threads therefore remain review-gate inputs together with
any other unresolved native threads. This read composition is not content
mirroring.

### Filesystem backend

The filesystem backend writes human-readable Markdown below the repository
state root at `build/.automation-state/artifacts`. Current issue artifacts use
`issues/<issue-number>/plan.md` and
`issues/<issue-number>/plan-review.md`. Immutable history and keyed history use
separate `history` and `records` directories. Pull request findings and review
rounds use the `prs/<pr-number>` subtree.

A temporary file, flush, filesystem sync, and atomic replace prevent a partial
Markdown document from replacing the prior document. An artifact reference uses
the SHA-256 digest of its stored body as its version. Review publication retains
unresolved findings from earlier rounds. Replies and exact resolution markers
remain in the finding documents.

### GitHub Discussions backend

The Discussions backend uses the configured repository category. It creates or
reuses one automation-owned Discussion for each issue artifact journal and one
for each pull request review. Automation-owned comments in those Discussions
hold current artifacts, history, review findings, replies, and resolution
markers.

Exact hidden identity markers bind each Discussion and artifact role. Discovery
requires an automation-owned Discussion with the exact top-level issue or pull
request identity marker. Marker-keyed comments hold the current plan, current
plan review, immutable history, keyed history, review rounds, and findings. A
current-artifact write replaces its keyed comment. An immutable keyed append is
idempotent for the same body and rejects a conflicting body.

Discussion reads and bodies are bounded. GraphQL values remain parameters rather
than text interpolated into a query document. These limits are implementation
constraints, not a GitHub service availability or consistency guarantee.

### Stable findings and host-mediated decisions

A finding ID is the SHA-256 digest of the trimmed path, a NUL separator, and the
whitespace-normalized redacted finding body. The line, side, and placement do
not contribute to identity. A line move therefore preserves the finding ID. In
alternate backends, findings with the same path and normalized redacted body
collapse separately within the inline bucket and within the body-only bucket.
The same identity can occur once in each bucket. Alternate backends retain the
cross-round union of unresolved findings. Native GitHub publication keeps its
existing duplicate and publication behavior.

After remediation, the implementation agent returns backend-neutral
`review_decisions`. Each decision identifies a finding, supplies a reply, and
states whether it is resolved. The agent does not call GitHub, a Discussion, or
another storage API. The host validates the decisions, writes `[Response]`
replies, and applies reviewer and implementation resolution decisions through
the selected review store.

The exact resolution marker is:

```text
<!-- HomericIntelligence:resolve:<64-lowercase-hex> -->
```

The marker must be the entire bounded reply body whose digest matches the
finding ID. A wrong or malformed ID, an oversized marker or reply, a quoted or
fenced marker, an inline marker, or trailing text does not close a finding.
A marker closes a finding; it never reopens one. Publishing the same finding in
a later round at the same revision does not remove that resolution. Publishing
at a new revision drops the old revision's markers, so stale evidence cannot
close the new revision. The stable finding ID is unchanged across line and
location revision; only the revision evidence changes.
Native GitHub review storage closes a thread only through native `isResolved`.
The filesystem and Discussions backends use exact whole-body markers only,
bound to the current finding ID and thread reference; a marker for another
finding's ID never closes this one.

The review gate requires no open finding in the selected backend and no
unresolved native GitHub review thread, including a human thread, before it can
apply `state:implementation-go`. Labels, required checks, and merge operations
retain their existing GitHub authority in every backend configuration.

### Dry-run

Dry-run wrappers retain selected-backend reads but suppress filesystem and
Discussion artifact and review mutations. They return preview or current read
results instead of durable alternate-backend writes. Native GitHub dry-run
guards keep their existing behavior.

## Alternatives considered

- **Keep GitHub issue comments and native reviews as the only storage.** This
  preserves the default but does not provide the required filesystem or
  Discussions backends.
- **Mirror every artifact to all backends.** Rejected because mirrors create
  duplicate content, unclear recovery authority, and more failure cases. One
  selected content backend avoids that second authority.
- **Use a source line or native thread ID as finding identity.** Rejected
  because a line move would create a new finding and a native thread ID does not
  exist in every backend.
- **Let implementation agents reply and resolve through each backend.** Rejected
  because provider output would gain storage authority. Backend-neutral
  decisions keep publication and resolution with the host.
- **Remove native human threads when an alternate backend is active.** Rejected
  because the review gate must continue to include unresolved human review
  threads held by GitHub.

## Consequences

Operators can retain native GitHub storage, select local Markdown, or select
GitHub Discussions without changing label, check, or merge authority. A backend
change does not migrate or mirror existing artifacts. Work that continues from
existing artifacts must use the backend that contains those artifacts.

Filesystem artifacts are local to the repository state root. Discussion
artifacts require the configured category and automation-owned Discussion
records. Both alternate backends use stable finding IDs and exact markers to
retain review state across rounds and line moves. Native GitHub behavior remains
available and is the default.

The implementation agent contract changes from direct thread operations to
structured decisions. The host owns the resulting replies and resolutions for
native threads and alternate findings.

### Testing notes

Unit tests cover filesystem storage with temporary directories and Discussions
storage with an in-memory GraphQL transport. They also cover finding identity,
cross-round retention, exact resolution markers, native resolution behavior,
and filesystem dry-run suppression. There is no live GitHub Discussions
integration test for this backend.
