"""Order implementation candidates and read their repository-specific plan files.

The coordinator owns overlap reservations and per-repository worker limits.
This module orders dependencies and filters closed explicit issues.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import CancelledError
from subprocess import SubprocessError
from typing import TYPE_CHECKING, Protocol

from hephaestus.automation.comment_identity import CommentAliasConflictError
from hephaestus.automation.current_plan import read_current_plan
from hephaestus.automation.dependency_parser import (
    MAX_DEPENDENCY_FACTS,
    DependencyFact,
    canonical_dependency_numbers,
    parse_issue_dependencies,
)
from hephaestus.automation.dependency_resolver import CyclicDependencyError, DependencyResolver
from hephaestus.automation.models import IssueInfo
from hephaestus.automation.pipeline.scope_retraction import is_safe_scope_retraction_path
from hephaestus.automation.review_journal import (
    CommentJournalReadError,
    PlanDiscoveryStatus,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from threading import Event

    from hephaestus.automation.artifact_journal import ArtifactJournal

    from .stages import StageGitHub

LOG = logging.getLogger(__name__)

# Backticked repo-relative path inside a plan's Files sections, e.g.
# `hephaestus/automation/pipeline/stages/pr_review/pr_review.py`. Requires a slash so bare tokens
# like `pyproject.toml` or symbol refs like `os.replace` are not treated as
# in-tree paths (over-match → needless deferral; the slash requirement keeps
# the key tight to actual source paths).
# NOTE: Bare top-level file paths without a directory prefix (e.g., `errors.py`)
# are intentionally NOT captured — overlap goes undetected and both plans dispatch
# concurrently, falling back to pre-#1623 behavior (acceptable tradeoff for regex tightness).
_PLAN_FILE_RE = re.compile(r"`([A-Za-z0-9_][A-Za-z0-9_./-]*/[A-Za-z0-9_./-]+\.[A-Za-z0-9_]+)`")
_PLAN_FILE_SECTION_RE = re.compile(r"^#{2,}\s+Files to (Modify|Create)\b", re.IGNORECASE)

# A source path only conflicts with work in the same repository.  The
# implementation queue is shared across repositories, so a bare path string
# would incorrectly serialize independent ``repo-a`` and ``repo-b`` changes.
type PlanFileClaim = tuple[tuple[str, str] | None, str]


class DependencyFactsReader(Protocol):
    """Read one complete repository-scoped dependency batch."""

    def batch_dependency_facts(
        self,
        issue_numbers: tuple[int, ...],
        *,
        deadline_s: float,
        shutdown: Event | None = None,
    ) -> tuple[DependencyFact, ...]:
        """Return strict facts in the requested canonical order."""
        ...


def _parse_planned_files(plan_body: str) -> set[str]:
    """Return the repo-relative paths a plan intends to touch.

    Scans the ``## Files to Modify`` and ``## Files to Create`` sections of an
    ``# Implementation Plan`` comment (either or both may be present) and
    collects every backticked in-tree path until the next top-level ``## ``
    heading. Empty set when neither section exists.

    Args:
        plan_body: The full body of the plan comment.

    Returns:
        The set of backticked repo-relative paths found in the Files sections.

    """
    files: set[str] = set()
    in_section = False
    for line in plan_body.splitlines():
        if _PLAN_FILE_SECTION_RE.match(line):
            in_section = True
            continue
        # A new top-level ``## `` heading (not a ``### `` sub-header inside the
        # section) ends the scan region.
        if line.startswith("## "):
            in_section = False
        if in_section:
            files.update(_PLAN_FILE_RE.findall(line))
    return files


def parse_publication_scope_files(plan_body: str) -> set[str]:
    """Return the complete file declarations from exact plan file sections.

    Read backticked paths at the start of list entries, table rows, and file
    subheadings. Ignore prose references, fenced examples, and a declaration
    that names a path the host cannot use. Keep this parser separate from the
    file-overlap parser because publication needs each declared path.
    """
    files: set[str] = set()
    in_section = False
    fence = ""
    for line in plan_body.split("\n"):
        stripped = line.strip()
        fence_match = re.match(r"^(`{3,}|~{3,})", stripped)
        if fence:
            if stripped.startswith(fence) and not stripped[len(fence) :].strip(fence[0]):
                fence = ""
            continue
        if fence_match:
            fence = fence_match[1]
            continue
        if re.match(r"^#{1,2}(?:[ \t]|$)", line):
            in_section = bool(
                re.fullmatch(
                    r"##[ \t]+(?:Files to (?:Modify|Create)|File Changes)[ \t]*",
                    line,
                    re.IGNORECASE,
                )
            )
            continue
        if not in_section:
            continue
        declaration = re.sub(
            r"^(?:(?:[-*+]|[0-9]+[.)]|#{3,6})[ \t]+|\|[ \t]*)", "", stripped
        ).lstrip()
        if not declaration.startswith("`"):
            continue
        token = re.match(r"`([^`]*)`", declaration)
        if token is None:
            continue
        if not is_safe_scope_retraction_path(token[1]):
            LOG.warning("plan declares an unusable source path %r; ignoring it", token[1])
            continue
        files.add(token[1])
    return files


def _fetch_planned_files(
    issue: int,
    *,
    github: StageGitHub,
    journal: ArtifactJournal | StageGitHub | None = None,
    deadline_s: float,
    shutdown: Event,
) -> set[str] | None:
    """Read one authenticated plan within its deadline and cancellation scope.

    Return None only after a complete journal proves that no plan exists.
    Keep identity conflicts separate from temporary read failures.
    """
    try:
        with github.operation_deadline(deadline_s, shutdown=shutdown):
            current = read_current_plan(issue, journal if journal is not None else github)
    except CommentAliasConflictError:
        raise
    except (CancelledError, SubprocessError, OSError, RuntimeError) as error:
        raise CommentJournalReadError(str(error)) from error
    discovered = current.plan
    if discovered.status is PlanDiscoveryStatus.IDENTITY_CONFLICT:
        raise CommentAliasConflictError(f"plan marker identity conflict: {discovered.error}")
    if discovered.status is PlanDiscoveryStatus.READ_ERROR:
        raise CommentJournalReadError(discovered.error or "plan admission read failed")
    if discovered.status is PlanDiscoveryStatus.ABSENT:
        return None
    if discovered.plan_text is None:
        raise CommentJournalReadError("plan admission returned no plan text")
    if current.finalized_body:
        paths = parse_publication_scope_files(discovered.plan_text)
        if not paths:
            LOG.warning(
                "issue #%s finalized plan declares no usable source path; "
                "the agent decides the files and the review judges the diff",
                issue,
            )
        return paths
    return _parse_planned_files(discovered.plan_text)


def order_for_implementation(issue_infos: Sequence[IssueInfo]) -> list[int]:
    """Order implementation-queue issues so dependencies come first.

    Topological-order gating via ``DependencyResolver.topological_sort``:
    builds a graph over exactly the given issues, keeping only dependency
    edges whose target is ALSO in the set — an edge to an issue outside the
    implementation queue cannot be ordered here and is dropped (fail-open;
    that dependency's own classification decides when it runs). Kahn's
    algorithm preserves the input order among issues at equal depth, so the
    result is deterministic.

    On a dependency cycle the original order is returned unchanged with a
    warning (fail-open: never wedge the queue over bad metadata).

    Args:
        issue_infos: Issue metadata (``number`` + ``dependencies``) for every
            issue currently admitted to the implementation queue.

    Returns:
        The issue numbers reordered so every in-set dependency precedes its
        dependents.

    """
    in_set = {info.number for info in issue_infos}
    queued_infos = [
        IssueInfo(
            number=info.number,
            title=info.title,
            dependencies=[dep for dep in info.dependencies if dep in in_set],
        )
        for info in issue_infos
    ]
    resolver = DependencyResolver(skip_closed=False)
    for info in queued_infos:
        resolver.add_issue(info)
    for info in queued_infos:
        for dep in info.dependencies:
            resolver.add_dependency(info.number, dep)
    try:
        return resolver.topological_sort()
    except CyclicDependencyError:
        LOG.warning(
            "dependency cycle among implementation-queue issues %s — keeping input order",
            sorted(in_set),
        )
        return [info.number for info in issue_infos]


#: Seconds a validated dependency-facts batch stays cached. Dependency state
#: changes far slower than the polling loop; caching bounds GitHub traffic for
#: a chronically blocked item without altering gate semantics.
DEPENDENCY_FACTS_CACHE_TTL_S: float = 60.0

_dependency_facts_cache: dict[tuple[int, ...], tuple[float, tuple[object, ...]]] = {}
_dependency_facts_cache_lock = threading.Lock()


def _dependency_facts_batch(
    github: DependencyFactsReader,
    canonical: tuple[int, ...],
    *,
    deadline_s: float,
    shutdown: Event | None,
    clock: Callable[[], float] = time.monotonic,
) -> object:
    """Return the dependency facts batch, reusing a fresh cache entry if any.

    Facts that fail validation are not cached. A cache hit is capped by
    DEPENDENCY_FACTS_CACHE_TTL_S measured against ``clock``.
    """
    current = clock()
    with _dependency_facts_cache_lock:
        entry = _dependency_facts_cache.get(canonical)
        if entry is not None and entry[0] > current:
            return entry[1]
    fresh = github.batch_dependency_facts(
        canonical,
        deadline_s=deadline_s,
        shutdown=shutdown,
    )
    if isinstance(fresh, tuple) and len(fresh) == len(canonical):
        with _dependency_facts_cache_lock:
            _dependency_facts_cache[canonical] = (current + DEPENDENCY_FACTS_CACHE_TTL_S, fresh)
    return fresh


def dependency_block_reason(
    dependencies: Sequence[int],
    github: DependencyFactsReader,
    *,
    deadline_s: float,
    shutdown: Event | None = None,
) -> str | None:
    """Return a safe hold reason when one live dependency is incomplete.

    Read every dependency through one coordinator-owned repository batch. Reject
    incomplete or contradictory facts instead of allowing an agent turn.
    """
    canonical: tuple[int, ...] = ()
    try:
        canonical = canonical_dependency_numbers(dependencies)
        if not canonical:
            return None
        raw_facts = _dependency_facts_batch(
            github,
            canonical,
            deadline_s=deadline_s,
            shutdown=shutdown,
        )
        if not isinstance(raw_facts, tuple) or len(raw_facts) != len(canonical):
            raise ValueError("dependency facts are incomplete")
        facts: list[DependencyFact] = []
        for dependency, raw_fact in zip(canonical, raw_facts, strict=True):
            try:
                fact = DependencyFact(
                    number=raw_fact.number,
                    typename=raw_fact.typename,
                    state=raw_fact.state,
                    merged=raw_fact.merged,
                )
            except (AttributeError, TypeError, ValueError) as error:
                raise ValueError(f"dependency #{dependency} fact is invalid") from error
            if fact.number != dependency:
                raise ValueError(f"dependency #{dependency} fact identity is invalid")
            facts.append(fact)
    except Exception as error:
        LOG.warning("dependency facts could not be read: %s", type(error).__name__)
        if canonical:
            return "; ".join(
                f"dependency #{dependency} state could not be verified" for dependency in canonical
            )
        return "dependencies could not be verified"

    pending = [_dependency_pending_reason(fact) for fact in facts if not fact.satisfied]
    return "; ".join(pending) if pending else None


def _dependency_pending_reason(fact: DependencyFact) -> str:
    """Return one stable action reason for an unsatisfied dependency fact."""
    if fact.typename == "Issue":
        return f"dependency #{fact.number} is still open"
    if fact.state == "OPEN":
        return f"dependency #{fact.number} has an open pull request"
    return f"dependency #{fact.number} has a closed unmerged pull request"


def _filter_open_issues(
    repo: tuple[str, str],
    issue_numbers: list[int],
    *,
    github: StageGitHub,
    deadline_s: float,
    shutdown: Event,
) -> list[int]:
    """Exclude only confirmed closed issues through the bounded repository accessor.

    Keep a row when its state read fails or returns an unknown identity.
    Later classification must obtain complete issue facts before dispatch.
    """
    slug = f"{repo[0]}/{repo[1]}"
    kept: list[int] = []
    for num in issue_numbers:
        try:
            with github.operation_deadline(deadline_s, shutdown=shutdown):
                snapshot = github.gh_issue_json(num)
        except CancelledError:
            LOG.warning(
                "[%s] GitHub read was cancelled during coordinator shutdown; "
                "retaining issue #%s for the next run",
                slug,
                num,
            )
            kept.append(num)
            continue
        except Exception as error:
            LOG.warning("[%s] issue #%s state is unknown: %s", slug, num, error)
            kept.append(num)
            continue
        if snapshot.get("number") == num and snapshot.get("state") == "CLOSED":
            LOG.info("[%s] issue #%s is closed; exclude it from this run", slug, num)
            continue
        kept.append(num)
    return kept


__all__ = [
    "MAX_DEPENDENCY_FACTS",
    "DependencyFact",
    "PlanFileClaim",
    "_fetch_planned_files",
    "_filter_open_issues",
    "_parse_planned_files",
    "canonical_dependency_numbers",
    "dependency_block_reason",
    "order_for_implementation",
    "parse_issue_dependencies",
]
