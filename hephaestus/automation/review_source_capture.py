"""Capture complete pull-request content snapshots for coverage decisions.

The module has two layers. :func:`build_snapshot` is pure: it turns raw diff
facts into a `ReviewCoverageSnapshot`. :func:`capture_git_snapshot` reads those
facts from one checkout with Git. The snapshot carries the base object, head
object, merge base, head tree, ordered change records, a bounded patch digest,
and the base side of the change set.

Object IDs identify source snapshots only. They are not review validity.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from hephaestus.git import git_utils

from .review_contracts import (
    ReviewChangeSet,
    ReviewCoverageDecision,
    ReviewCoverageRecord,
    ReviewCoverageSnapshot,
    ReviewFileChange,
    ReviewSourceSnapshot,
)
from .review_coverage import (
    base_interaction_digest,
    classify_coverage,
    content_digest_for,
    record_from_snapshot,
)
from .review_coverage_journal import ReviewCoverageJournal

#: Maximum bytes a capture reads for one diff manifest.
_MAX_DIFF_BYTES = 8 * 1024 * 1024

_STATUS_MAP = {
    "A": "added",
    "M": "modified",
    "D": "deleted",
    "T": "type_changed",
    "R": "renamed",
    "C": "copied",
}

_UNSUPPORTED_MODES = frozenset({"120000"})


@dataclass(frozen=True)
class RawDiffEntry:
    """Hold one raw diff record before contract validation."""

    status: str
    path: str
    old_mode: str | None = None
    new_mode: str | None = None
    old_object_id: str | None = None
    new_object_id: str | None = None
    previous_path: str | None = None
    binary: bool = False


def _mode_text(value: str | None) -> str | None:
    """Return a contract file mode, or None for an absent mode."""
    if value is None:
        return None
    if len(value) == 6 and set(value) <= set("01234567") and value != "000000":
        return value
    return None


def _change_from_raw(entry: RawDiffEntry) -> ReviewFileChange:
    """Turn one raw entry into a contract file change."""
    status = _STATUS_MAP.get(entry.status[:1].upper(), "unknown")
    old_mode = _mode_text(entry.old_mode)
    new_mode = _mode_text(entry.new_mode)
    submodule = "160000" in {old_mode, new_mode}
    if old_mode in _UNSUPPORTED_MODES or new_mode in _UNSUPPORTED_MODES:
        status = "type_changed"
    if status == "renamed" and (entry.previous_path is None or entry.old_object_id is None):
        status = "unknown"
    if status == "copied" and entry.previous_path is None:
        status = "unknown"
    if status in {"renamed", "copied"} and (
        entry.old_object_id is None or entry.new_object_id is None
    ):
        status = "unknown"
    previous_path = entry.previous_path if status in {"renamed", "copied"} else None
    return ReviewFileChange(
        path=entry.path,
        status=status,
        old_mode=old_mode,
        new_mode=new_mode,
        old_object_id=entry.old_object_id,
        new_object_id=entry.new_object_id,
        previous_path=previous_path,
        binary=entry.binary,
        submodule=submodule,
    )


def build_snapshot(
    *,
    repository: str,
    pr_number: int,
    base_object_id: str,
    head_object_id: str,
    merge_base_object_id: str | None,
    head_tree_object_id: str,
    entries: Sequence[RawDiffEntry],
    patch_digest: str,
    base_changed_paths: Sequence[str],
    open_threads_digest: str,
    complete: bool = True,
) -> ReviewCoverageSnapshot:
    """Build one coverage snapshot from raw diff facts."""
    changes = ReviewChangeSet(
        changes=tuple(sorted((_change_from_raw(entry) for entry in entries), key=lambda c: c.path)),
        patch_digest=patch_digest,
    )
    ordered_base_paths = tuple(sorted(set(base_changed_paths)))
    base_digest = base_interaction_digest(
        base_object_id=base_object_id,
        base_changed_paths=ordered_base_paths,
    )
    source = ReviewSourceSnapshot(
        source_kind="pull_request",
        snapshot_id=f"{base_object_id[:12]}-{head_object_id[:12]}-{head_tree_object_id[:12]}",
        content_digest=content_digest_for(head_tree_object_id, changes),
        base_object_id=base_object_id,
        head_object_id=head_object_id,
    )
    return ReviewCoverageSnapshot(
        repository=repository,
        pr_number=pr_number,
        source=source,
        merge_base_object_id=merge_base_object_id,
        head_tree_object_id=head_tree_object_id,
        changes=changes,
        base_object_id=base_object_id,
        base_changed_paths=ordered_base_paths,
        base_interaction_digest=base_digest,
        open_threads_digest=open_threads_digest,
        complete=complete,
    )


def _digest_text(text: str) -> str:
    """Return the SHA-256 of bounded diff text."""
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def parse_raw_diff(output: bytes) -> list[RawDiffEntry]:
    """Parse ``git diff --raw -z`` output into raw entries.

    Raises:
        ValueError: If the manifest is truncated or malformed.

    """
    fields = output.split(b"\x00")
    if fields and fields[-1] == b"":
        fields.pop()
    entries: list[RawDiffEntry] = []
    index = 0
    while index < len(fields):
        header = fields[index].decode("utf-8", "surrogateescape")
        index += 1
        if not header.startswith(":"):
            raise ValueError("raw diff header is malformed")
        parts = header[1:].split(" ")
        if len(parts) != 5:
            raise ValueError("raw diff header is malformed")
        old_mode, new_mode, old_oid, new_oid, status = parts
        if not status:
            raise ValueError("raw diff status is empty")
        if status[0] in {"R", "C"}:
            if index + 1 >= len(fields):
                raise ValueError("raw diff rename is truncated")
            previous = fields[index].decode("utf-8", "surrogateescape")
            path = fields[index + 1].decode("utf-8", "surrogateescape")
            index += 2
        else:
            if index >= len(fields):
                raise ValueError("raw diff path is truncated")
            previous = None
            path = fields[index].decode("utf-8", "surrogateescape")
            index += 1
        entries.append(
            RawDiffEntry(
                status=status,
                path=path,
                old_mode=old_mode if set(old_mode) != {"0"} else None,
                new_mode=new_mode if set(new_mode) != {"0"} else None,
                old_object_id=old_oid if set(old_oid) != {"0"} else None,
                new_object_id=new_oid if set(new_oid) != {"0"} else None,
                previous_path=previous,
            )
        )
    return entries


def parse_numstat(output: bytes) -> set[str]:
    """Return the paths that ``git diff --numstat -z`` marks as binary."""
    binary: set[str] = set()
    fields = output.split(b"\x00")
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        added, _, rest = field.partition(b"\t")
        deleted, _, path = rest.partition(b"\t")
        if added == b"-" and deleted == b"-":
            if path:
                binary.add(path.decode("utf-8", "surrogateescape"))
            elif index + 1 < len(fields):
                destination = fields[index + 1]
                binary.add(destination.decode("utf-8", "surrogateescape"))
                index += 2
    return binary


Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class ReviewCoverageService:
    """Bind a private coverage journal to one repository and review backend."""

    journal: ReviewCoverageJournal
    backend: str
    org: str
    repo: str
    run: Runner = git_utils.run
    timeout_s: int = 120

    def capture(
        self,
        *,
        pr_number: int,
        worktree: Path,
        base_object_id: str,
        head_object_id: str,
        base_branch: str,
        open_threads_digest: str,
    ) -> ReviewCoverageSnapshot:
        """Capture the current pull-request snapshot from one checkout."""
        return capture_git_snapshot(
            repository=f"{self.org}/{self.repo}",
            pr_number=pr_number,
            worktree=worktree,
            base_object_id=base_object_id,
            head_object_id=head_object_id,
            base_branch=base_branch,
            open_threads_digest=open_threads_digest,
            run=self.run,
            timeout_s=self.timeout_s,
        )

    def read_record(self, pr_number: int) -> ReviewCoverageRecord | None:
        """Return the usable coverage record for one pull request."""
        return self.journal.read(org=self.org, repo=self.repo, pr_number=pr_number)

    def decide(
        self,
        snapshot: ReviewCoverageSnapshot,
        *,
        canonical_readable: bool,
    ) -> ReviewCoverageDecision:
        """Classify one snapshot against the stored coverage record."""
        record = self.read_record(snapshot.pr_number)
        return classify_coverage(
            snapshot,
            record,
            canonical_readable=canonical_readable and record is not None,
            backend=self.backend,
        )

    def advance(
        self,
        snapshot: ReviewCoverageSnapshot,
        *,
        decision: str,
        reason: str,
        canonical_publication_id: str,
        canonical_round_id: str,
        canonical_source_digest: str,
        open_finding_ids: Sequence[str],
        now_iso: str,
    ) -> ReviewCoverageRecord:
        """Write coverage only after a readable canonical review exists."""
        previous = self.read_record(snapshot.pr_number)
        record = record_from_snapshot(
            snapshot,
            decision=decision,
            reason=reason,
            backend=self.backend,
            canonical_publication_id=canonical_publication_id,
            canonical_round_id=canonical_round_id,
            canonical_source_digest=canonical_source_digest,
            open_finding_ids=open_finding_ids,
            created_at=previous.created_at if previous is not None else now_iso,
            updated_at=now_iso,
        )
        self.journal.write(record)
        return record


def _run_text(run: Runner, args: Sequence[str], cwd: Path, timeout_s: int) -> str:
    """Run one Git command and return its text output."""
    return run(list(args), cwd=cwd, timeout=timeout_s).stdout


def capture_git_snapshot(
    *,
    repository: str,
    pr_number: int,
    worktree: Path,
    base_object_id: str,
    head_object_id: str,
    base_branch: str = "main",
    open_threads_digest: str,
    run: Runner = git_utils.run,
    timeout_s: int = 120,
) -> ReviewCoverageSnapshot:
    """Capture one complete snapshot from a checkout with Git.

    A failed read marks the snapshot ``complete=False``, so the classifier
    selects ``full``.
    """
    complete = True
    merge_base = ""
    head_tree = ""
    base_changed: list[str] = []
    entries: list[RawDiffEntry] = []
    patch_digest = _digest_text("")
    try:
        merge_base = _run_text(
            run, ("git", "merge-base", base_object_id, head_object_id), worktree, timeout_s
        ).strip()
        head_tree = _run_text(
            run, ("git", "rev-parse", f"{head_object_id}^{{tree}}"), worktree, timeout_s
        ).strip()
        base_changed_output = _run_text(
            run,
            (
                "git",
                "diff",
                "--no-ext-diff",
                "--no-renames",
                "--name-only",
                "-z",
                merge_base,
                base_object_id,
                "--",
            ),
            worktree,
            timeout_s,
        )
        base_changed = [item for item in base_changed_output.split("\x00") if item]
    except Exception:
        complete = False

    # The effective PR change set is the merge base to the head. A two-dot
    # base..head diff adds reverse changes for every path the base changed, so
    # the content digest would drift on a base advance. The patch stays
    # three-dot for the same reason.
    diff_base = merge_base or base_object_id
    try:
        raw_output = run(
            [
                "git",
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--find-renames",
                "--raw",
                "-z",
                "--no-abbrev",
                diff_base,
                head_object_id,
                "--",
            ],
            cwd=worktree,
            timeout=timeout_s,
        ).stdout
        entries = parse_raw_diff(raw_output.encode("utf-8", "surrogateescape"))
    except Exception:
        complete = False

    try:
        numstat_output = run(
            [
                "git",
                "diff",
                "--no-ext-diff",
                "--numstat",
                "-z",
                diff_base,
                head_object_id,
                "--",
            ],
            cwd=worktree,
            timeout=timeout_s,
        ).stdout
        binary_paths = parse_numstat(numstat_output.encode("utf-8", "surrogateescape"))
        if binary_paths:
            entries = [
                RawDiffEntry(
                    status=entry.status,
                    path=entry.path,
                    old_mode=entry.old_mode,
                    new_mode=entry.new_mode,
                    old_object_id=entry.old_object_id,
                    new_object_id=entry.new_object_id,
                    previous_path=entry.previous_path,
                    binary=True,
                )
                if entry.path in binary_paths
                else entry
                for entry in entries
            ]
    except Exception:
        complete = False

    try:
        patch_text = run(
            [
                "git",
                "diff",
                "--no-ext-diff",
                "--binary",
                f"{diff_base}...{head_object_id}",
            ],
            cwd=worktree,
            timeout=timeout_s,
        ).stdout
        if len(patch_text.encode("utf-8", "surrogatepass")) > _MAX_DIFF_BYTES:
            complete = False
        patch_digest = _digest_text(patch_text)
    except Exception:
        complete = False

    return build_snapshot(
        repository=repository,
        pr_number=pr_number,
        base_object_id=base_object_id,
        head_object_id=head_object_id,
        merge_base_object_id=merge_base or None,
        head_tree_object_id=head_tree or "0" * 40,
        entries=entries,
        patch_digest=patch_digest,
        base_changed_paths=base_changed,
        open_threads_digest=open_threads_digest,
        complete=complete and bool(merge_base) and bool(head_tree),
    )
