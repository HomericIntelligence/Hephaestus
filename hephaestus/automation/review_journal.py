"""Pure model and rendering helpers for canonical plan-review comments.

The current plan and review supply the active journal. Exclusive ``state:*``
labels control the pipeline state. Retired archives supply no current authority.

A malformed issue comment is quarantined per item. The host warns about it and
keeps the usable comments, so one bad comment does not stop a work item. A
comment that can change pipeline state stays all-or-nothing.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from hephaestus.automation.comment_identity import (
    CommentAliasConflictError,
    validate_planning_comment_identities,
)
from hephaestus.automation.markdown_markers import (
    raw_markdown_lines as _raw_markdown_lines,
    top_level_marker_line_indexes as _top_level_marker_line_indexes,
    top_level_marker_occurrences as top_level_marker_occurrences,
)
from hephaestus.automation.protocol import (
    HOMERIC_INTELLIGENCE_COMMENT_PREFIX,
    PLAN_CANONICAL_MARKER,
    PLAN_CANONICAL_MARKERS,
    PLAN_COMMENT_MARKER,
    PLAN_REVIEW_CANONICAL_MARKER,
    PLAN_REVIEW_CANONICAL_MARKERS,
    PLAN_REVIEW_PREFIX,
)

HISTORY_MARKER: Final[str] = "<!-- hephaestus-plan-history:revision={revision}:kind={kind} -->"
HISTORY_MARKER_PREFIX: Final[str] = "<!-- hephaestus-plan-history:"
HISTORY_RE: Final[re.Pattern[str]] = re.compile(
    r"^<!-- hephaestus-plan-history:revision=(?P<revision>\d+):"
    r"kind=(?P<kind>plan|review) -->(?=\r?\n|\Z)"
)
REVISION_RE: Final[re.Pattern[str]] = re.compile(r"<!-- revision: (?P<revision>\d+) -->")
PLAN_FINGERPRINTS_RE: Final[re.Pattern[str]] = re.compile(
    r"<!-- prior-plan-fingerprints: (?P<fingerprints>[0-9a-f,]*) -->"
)
FORCED_PLANNING_EPOCH_MARKER: Final[str] = "<!-- hephaestus-forced-planning-epoch -->"
RECOVERY_SOURCE_EPOCH_RE: Final[re.Pattern[str]] = re.compile(
    r"<!-- hephaestus-recovery-source-epoch: (?P<source>[0-9a-f]{64}) -->"
)
CONSOLIDATION_PROVENANCE_PREFIX: Final[str] = (
    f"{HOMERIC_INTELLIGENCE_COMMENT_PREFIX}plan-consolidation:"
)
"""Prefix of the consolidation provenance header line inside a plan comment."""

CONSOLIDATION_PROVENANCE_RE: Final[re.Pattern[str]] = re.compile(
    r"<!-- HomericIntelligence:plan-consolidation:v=(?P<version>\d+)"
    r":issue=(?P<issue>[^#:\s]+)#(?P<number>[1-9][0-9]*)"
    r":requirements=(?P<requirements>[0-9a-f]{64})"
    r":epoch=(?P<epoch>[1-9][0-9]*)"
    r":sources=(?P<sources>[^:]+?) -->"
)
"""Exact shape of the consolidation provenance header line."""

_CONSOLIDATION_SOURCE_RE: Final[re.Pattern[str]] = re.compile(
    r"(?P<role>plan|review)\|(?P<comment_id>[1-9][0-9]*)\|(?P<login>[^|]+)"
    r"\|(?P<alias_tag>shared|hephaestus|athena)\|(?P<digest>[0-9a-f]{64})"
)
"""Exact shape of one bound source record inside the provenance line."""

ARCHIVE_SOURCE_RE: Final[re.Pattern[str]] = re.compile(
    r"Superseded (?P<role>plan|review) source: (?P<spec>[^.\n]+)\."
)
"""Prose shape that binds one consolidation archive to its superseded source."""
RAW_PATCH_RE: Final[re.Pattern[str]] = re.compile(
    r"(?m)^\s*```diff\s*$|^\s*diff --git\s+|^\s*@@\s+-\d+(?:,\d+)?\s+\+\d+"
)
MAX_PRIOR_PLAN_FINGERPRINTS: Final[int] = 16
PLAN_REVIEW_STATES: Final[frozenset[str]] = frozenset({"state:plan-go", "state:plan-no-go"})

#: Schema-constrained final plan-review verdict field (#3823). The reviewer
#: ends its response with one JSON object that names ``GO`` or ``NOGO``.
PLAN_REVIEW_VERDICT_JSON_RE: Final[re.Pattern[str]] = re.compile(
    r'\{\s*"verdict"\s*:\s*"(?P<verdict>GO|NOGO)"\s*\}'
)
_PLAN_REVIEW_VERDICT_STATES: Final[Mapping[str, str]] = {
    "GO": "state:plan-go",
    "NOGO": "state:plan-no-go",
}

#: Planning/review prompts receive the current plan and/or latest review in
#: dedicated fields. Keep the restart-only current-revision context bounded
#: so legacy superseded artifacts cannot compete with active feedback.
MAX_CURRENT_REVISION_CONTEXT_CHARS: Final[int] = 12_000

_TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})

#: An accepted plan older than this age gets one plan_review recheck round
#: against the current tree. A GO keeps the plan; a NO-GO re-plans it.
STALE_PLAN_RECHECK_AGE_DAYS: Final[float] = 7.0

#: Durable marker of one completed stale-plan recheck for one plan identity.
STALE_PLAN_RECHECK_MARKER: Final[str] = "<!-- hephaestus-stale-plan-recheck -->"


#: A comment that names any automation marker family can change the current
#: plan, the current review, or a recovery claim. The host cannot quarantine
#: such a comment, because a dropped artifact looks the same as no artifact.
_STATE_BEARING_COMMENT_MARKERS: Final[tuple[str, ...]] = (
    HOMERIC_INTELLIGENCE_COMMENT_PREFIX,
    HISTORY_MARKER_PREFIX,
    "<!-- hephaestus-recovered-requirements",
    "<!-- hephaestus-obsolete-explanation:",
)
logger = logging.getLogger(__name__)

_QUARANTINE_RECOVERY = (
    "Delete or repair the malformed issue comment, then re-run the round so the "
    "host reads the complete journal again."
)


class CommentJournalReadError(RuntimeError):
    """A complete, ownership-verifiable GitHub comment read failed."""


@dataclass(frozen=True)
class IssueComment:
    """Issue comment metadata required for ownership and feedback decisions."""

    body: str
    author_login: str = ""
    author_association: str = ""
    created_at: str = ""
    updated_at: str = ""
    viewer_did_author: bool = False
    database_id: int | None = None
    url: str = ""

    @property
    def is_trusted_human(self) -> bool:
        """Return whether this is maintainer feedback rather than bot output."""
        login = self.author_login.lower()
        return (
            bool(self.body.strip())
            and self.author_association.upper() in _TRUSTED_ASSOCIATIONS
            and not login.endswith("[bot]")
        )


class PlanDiscoveryStatus(StrEnum):
    """Outcome of discovering an actor-owned canonical plan."""

    FOUND = "found"
    ABSENT = "absent"
    READ_ERROR = "read_error"
    IDENTITY_CONFLICT = "identity_conflict"


@dataclass(frozen=True, slots=True)
class PlanDiscoveryResult:
    """Plan-discovery outcome and its optional payload or diagnostic."""

    status: PlanDiscoveryStatus
    plan_text: str | None = None
    error: str | None = None

    @classmethod
    def found(cls, plan_text: str) -> PlanDiscoveryResult:
        """Create a successful result containing the canonical plan text."""
        return cls(PlanDiscoveryStatus.FOUND, plan_text=plan_text)

    @classmethod
    def absent(cls) -> PlanDiscoveryResult:
        """Create a successful result proving no actor-owned plan exists."""
        return cls(PlanDiscoveryStatus.ABSENT)

    @classmethod
    def read_error(cls, error: object) -> PlanDiscoveryResult:
        """Create a result describing an incomplete or invalid journal read."""
        return cls(PlanDiscoveryStatus.READ_ERROR, error=str(error))

    @classmethod
    def identity_conflict(cls, error: object) -> PlanDiscoveryResult:
        """Create a result describing an unsafe planning-marker identity."""
        return cls(PlanDiscoveryStatus.IDENTITY_CONFLICT, error=str(error))


@dataclass(frozen=True, slots=True)
class ConsolidationSource:
    """One plan/review record bound into a plan-consolidation provenance."""

    role: str
    comment_id: int
    login: str
    alias_tag: str
    digest: str

    @property
    def spec(self) -> str:
        """Return the pipe-delimited wire form of this source record."""
        return f"{self.role}|{self.comment_id}|{self.login}|{self.alias_tag}|{self.digest}"


@dataclass(frozen=True, slots=True)
class ConsolidationProvenance:
    """Parsed ``plan-consolidation`` provenance header of one plan comment."""

    issue_owner: str
    issue_name: str
    issue_number: int
    requirements_digest: str
    epoch: int
    sources: tuple[ConsolidationSource, ...]


def parse_consolidation_source_spec(spec: str) -> ConsolidationSource | None:
    """Parse one pipe-delimited source record, or None when it is malformed."""
    match = _CONSOLIDATION_SOURCE_RE.fullmatch(spec)
    if match is None:
        return None
    return ConsolidationSource(
        role=match.group("role"),
        comment_id=int(match.group("comment_id")),
        login=match.group("login"),
        alias_tag=match.group("alias_tag"),
        digest=match.group("digest"),
    )


def parse_consolidation_provenance(line: str) -> ConsolidationProvenance | None:
    """Parse one consolidation provenance header line.

    Args:
        line: One candidate header line. The parser accepts no leading or
            trailing text around the marker.

    Returns:
        The parsed provenance, or None when *line* is not a well-formed
        provenance header.

    """
    match = CONSOLIDATION_PROVENANCE_RE.fullmatch(line.strip())
    if match is None or match.group("version") != "1":
        return None
    issue = match.group("issue")
    owner, separator, name = issue.partition("/")
    if not separator or not owner or not name or "/" in name:
        return None
    sources: list[ConsolidationSource] = []
    for spec in match.group("sources").split(","):
        source = parse_consolidation_source_spec(spec)
        if source is None:
            return None
        sources.append(source)
    if not sources:
        return None
    return ConsolidationProvenance(
        issue_owner=owner,
        issue_name=name,
        issue_number=int(match.group("number")),
        requirements_digest=match.group("requirements"),
        epoch=int(match.group("epoch")),
        sources=tuple(sources),
    )


def render_consolidation_provenance(
    *,
    issue_owner: str,
    issue_name: str,
    issue_number: int,
    requirements_digest: str,
    epoch: int,
    sources: Sequence[ConsolidationSource],
) -> str:
    """Render the single consolidation provenance header line.

    Raises:
        ValueError: If the rendered line does not parse back to the same
            binding. The header is a sealed identity, so a malformed render
            fails closed instead of publishing an unverifiable record.

    """
    specs = ",".join(source.spec for source in sources)
    line = (
        f"{CONSOLIDATION_PROVENANCE_PREFIX}v=1"
        f":issue={issue_owner}/{issue_name}#{issue_number}"
        f":requirements={requirements_digest}"
        f":epoch={epoch}"
        f":sources={specs} -->"
    )
    parsed = parse_consolidation_provenance(line)
    if parsed is None or parsed.sources != tuple(sources):
        raise ValueError("rendered consolidation provenance header is malformed")
    return line


@dataclass(frozen=True)
class JournalSnapshot:
    """Current canonical comments and their bounded plan metadata."""

    revision: int
    current_plan: str
    current_plan_body: str
    current_review: str
    current_review_body: str
    current_review_revision: int | None
    prior_plan_fingerprints: tuple[str, ...] = ()
    forced_planning_epoch: bool = False
    consolidation_provenance: str | None = None


def is_plan_comment(body: str) -> bool:
    """Recognize a plan comment only by an exact top-level marker line."""
    return bool(top_level_marker_occurrences(body, PLAN_CANONICAL_MARKERS))


def is_plan_review_comment(body: str) -> bool:
    """Recognize a review comment only by an exact top-level marker line."""
    return bool(top_level_marker_occurrences(body, PLAN_REVIEW_CANONICAL_MARKERS))


def has_exact_leading_marker(body: str, marker: str) -> bool:
    """Return whether *marker* occupies the complete first raw line of *body*."""
    return bool(marker) and (
        body == marker or body.startswith(f"{marker}\n") or body.startswith(f"{marker}\r\n")
    )


def _top_level_marker(body: str, markers: Sequence[str]) -> str | None:
    """Return the first semantic marker from one protocol family."""
    matches = top_level_marker_occurrences(body, markers)
    return matches[0] if matches else None


def _without_top_level_marker_line(text: str, marker: str | None) -> str:
    """Remove one recognized marker line while preserving all other raw text."""
    if marker is None:
        return text
    matches = _top_level_marker_line_indexes(text, (marker,))
    if not matches:
        return text
    line_index, _matched_marker = matches[0]
    lines = _raw_markdown_lines(text)
    return "".join((*lines[:line_index], *lines[line_index + 1 :]))


def _normalized_issue_comment(
    raw: object,
    *,
    actor: str,
) -> tuple[IssueComment | None, str]:
    """Validate one raw REST comment payload and derive its ownership.

    Args:
        raw: One raw REST comment payload.
        actor: Login of the authenticated GitHub session.

    Returns:
        The normalized comment, or None and a short failure reason.

    """
    if not isinstance(raw, Mapping):
        return None, "was not an object"

    body = raw.get("body")
    author = raw.get("user") or raw.get("author")
    login = author.get("login") if isinstance(author, Mapping) else None
    if not isinstance(body, str):
        return None, "body was not a string"
    if not isinstance(login, str) or not login.strip():
        return None, "author login was unavailable"

    database_id: int | None = None
    raw_database_id = raw.get("databaseId")
    if raw_database_id is None:
        raw_database_id = raw.get("id")
    if raw_database_id is not None:
        if (
            not isinstance(raw_database_id, int)
            or isinstance(raw_database_id, bool)
            or raw_database_id <= 0
        ):
            return None, "database id was not correct"
        database_id = raw_database_id

    return (
        IssueComment(
            body=body,
            author_login=login,
            author_association=str(
                raw.get("author_association") or raw.get("authorAssociation") or ""
            ),
            created_at=str(raw.get("created_at") or raw.get("createdAt") or ""),
            updated_at=str(raw.get("updated_at") or raw.get("updatedAt") or ""),
            viewer_did_author=login.casefold() == actor.casefold(),
            database_id=database_id,
            url=str(raw.get("html_url") or raw.get("url") or ""),
        ),
        "",
    )


def _comment_can_change_pipeline_state(raw: object) -> bool:
    """Return whether a malformed comment can still be a pipeline artifact."""
    if not isinstance(raw, Mapping):
        return False
    body = raw.get("body")
    if not isinstance(body, str):
        return False
    return any(marker in body for marker in _STATE_BEARING_COMMENT_MARKERS)


def normalize_issue_comments(
    comments: Sequence[object],
    *,
    viewer_login: str,
) -> list[IssueComment]:
    """Validate REST comments and derive ownership from authenticated identity.

    A plan lookup may report ``ABSENT`` only after every comment in the
    complete journal has been read.  In particular, ownership is derived
    from the authenticated viewer login and the comment's author metadata;
    caller-provided ownership flags are intentionally ignored.

    One malformed comment is quarantined. The host warns about it and returns
    the usable remainder.

    These checks stay all-or-nothing. Each one protects the durable state:

    - An unavailable viewer login stays all-or-nothing because the host cannot
      derive ownership for any comment without it.
    - A malformed comment that names an automation marker family stays
      all-or-nothing because a dropped plan, review, history, or recovery
      comment is indistinguishable from a comment that was never written.

    Args:
        comments: Raw REST comment payloads in chronological order.
        viewer_login: Login returned by the authenticated GitHub session.

    Returns:
        Structured comments with derived ownership metadata.

    Raises:
        CommentJournalReadError: If the viewer identity is missing, or if a
            comment that can change pipeline state is malformed.

    """
    actor = viewer_login.strip()
    if not actor:
        raise CommentJournalReadError(
            "cannot verify GitHub comment ownership: viewer login unavailable"
        )

    normalized: list[IssueComment] = []
    for index, raw in enumerate(comments):
        comment, reason = _normalized_issue_comment(raw, actor=actor)
        if comment is not None:
            normalized.append(comment)
            continue
        if _comment_can_change_pipeline_state(raw):
            raise CommentJournalReadError(f"comment {index} {reason}")
        logger.warning(
            "Issue comment %s %s. The host skipped it. %s", index, reason, _QUARANTINE_RECOVERY
        )
    return normalized


def discover_plan_from_comments(
    comments: Sequence[IssueComment],
) -> PlanDiscoveryResult:
    """Select the newest plan from a validated complete journal.

    The newest comment that carries a plan marker is the plan, whatever
    author wrote it. A duplicated marker is not a conflict: the host patches
    the newest one in place.

    A body that cannot carry one clean marker still reports a conflict, so the
    caller does not write over it.
    """
    try:
        validate_planning_comment_identities(
            comments,
            body_of=lambda comment: comment.body,
            owned_of=lambda comment: comment.viewer_did_author,
        )
    except CommentAliasConflictError as exc:
        return PlanDiscoveryResult.identity_conflict(exc)
    for comment in reversed(comments):
        body = comment.body
        if is_plan_review_comment(body):
            continue
        if is_plan_comment(body):
            return PlanDiscoveryResult.found(comment.body)
    return PlanDiscoveryResult.absent()


def newest_plan_comment_identity(
    comments: Sequence[IssueComment],
) -> tuple[str | None, str | None, str | None] | None:
    """Return ``(created_at, updated_at, fingerprint)`` of the newest plan.

    ``None`` names an absent plan. The fingerprint uses the same
    :func:`plan_fingerprint` normalization as every other plan-identity
    check, so one helper keeps the staleness probe and the recheck record
    keyed on one exact plan identity.
    """
    for comment in reversed(comments):
        body = comment.body
        if is_plan_review_comment(body):
            continue
        if is_plan_comment(body):
            return (
                comment.created_at or None,
                comment.updated_at or None,
                plan_fingerprint(body),
            )
    return None


def stale_plan_recheck_record_present(
    comments: Sequence[IssueComment],
    plan_fingerprint_value: str,
) -> bool:
    """Report whether the journal already records a recheck for this plan."""
    prefix = f"{STALE_PLAN_RECHECK_MARKER}"
    needle = f"plan_sha256: {plan_fingerprint_value}"
    for comment in comments:
        body = comment.body
        if not has_exact_leading_marker(body, prefix):
            continue
        return needle in body
    return False


def render_stale_plan_recheck_record(plan_fingerprint_value: str, checked_at: str) -> str:
    """Render the durable one-recheck-per-plan-identity record."""
    return (
        f"{STALE_PLAN_RECHECK_MARKER}\n\n"
        f"plan_sha256: {plan_fingerprint_value}\n"
        f"checked_at: {checked_at}\n"
    )


def is_journal_comment(body: str) -> bool:
    """Return whether the body is an automation-owned plan journal artifact."""
    return (
        is_plan_comment(body) or is_plan_review_comment(body) or HISTORY_RE.match(body) is not None
    )


def _without_leading_line(text: str, prefix: str) -> str:
    stripped = text.lstrip()
    if not stripped.startswith(prefix):
        return stripped
    first, separator, rest = stripped.partition("\n")
    if first.strip() != prefix:
        return stripped
    return rest if separator else ""


def _without_revision_line(text: str) -> str:
    stripped = text.lstrip()
    first, separator, rest = stripped.partition("\n")
    if REVISION_RE.fullmatch(first.strip()):
        return rest if separator else ""
    return stripped


def _without_fingerprint_line(text: str) -> str:
    stripped = text.lstrip()
    first, separator, rest = stripped.partition("\n")
    if PLAN_FINGERPRINTS_RE.fullmatch(first.strip()):
        return rest if separator else ""
    return stripped


def _current_plan_parts(
    body: str,
) -> tuple[str, tuple[str, ...], bool, str | None]:
    """Parse host metadata only from the canonical plan-comment header."""
    stripped = body.lstrip()
    canonical_marker = _top_level_marker(body, PLAN_CANONICAL_MARKERS)
    if canonical_marker is None and not stripped.startswith(PLAN_COMMENT_MARKER):
        return stripped.strip(), (), False, None

    text = (
        _without_top_level_marker_line(body, canonical_marker)
        if canonical_marker is not None
        else stripped
    )
    text = _without_leading_line(text, PLAN_COMMENT_MARKER)
    text = _without_revision_line(text)
    first = text.lstrip().partition("\n")[0].strip()
    fingerprints_match = PLAN_FINGERPRINTS_RE.fullmatch(first)
    fingerprints = (
        tuple(value for value in fingerprints_match.group("fingerprints").split(",") if value)
        if fingerprints_match is not None
        else ()
    )
    if fingerprints_match is not None:
        text = _without_fingerprint_line(text)

    forced = False
    first = text.lstrip().partition("\n")[0].strip()
    if first == FORCED_PLANNING_EPOCH_MARKER:
        forced = True
        text = _without_leading_line(text, FORCED_PLANNING_EPOCH_MARKER)
    first = text.lstrip().partition("\n")[0].strip()
    # Older plan comments carry a recovery-source line. Drop it from the text.
    if RECOVERY_SOURCE_EPOCH_RE.fullmatch(first) is not None:
        text = _without_leading_line(text, first)
    first = text.lstrip().partition("\n")[0].strip()
    consolidation: str | None = None
    if first.startswith(CONSOLIDATION_PROVENANCE_PREFIX):
        if CONSOLIDATION_PROVENANCE_RE.fullmatch(first) is None:
            raise CommentJournalReadError(
                "malformed consolidation provenance header in plan comment; "
                "manual recovery is required"
            )
        consolidation = first
        text = _without_leading_line(text, first)
    return text.strip(), fingerprints, forced, consolidation


def extract_current_plan(body: str) -> str:
    """Return only the plan payload from a current or legacy plan comment."""
    return _current_plan_parts(body)[0]


def extract_current_review(body: str) -> str:
    """Return only reviewer output from a current or legacy review comment."""
    marker = _top_level_marker(body, PLAN_REVIEW_CANONICAL_MARKERS)
    text = _without_top_level_marker_line(body, marker) if marker is not None else body
    text = _without_leading_line(text, PLAN_REVIEW_PREFIX)
    return _without_revision_line(text).strip()


def render_current_plan(
    plan: str,
    *,
    revision: int = 1,
    prior_fingerprints: Sequence[str] = (),
    forced_planning_epoch: bool = False,
    consolidation_provenance: str | None = None,
) -> str:
    """Render the editable current plan with an opaque canonical marker.

    Args:
        plan: Current or legacy plan comment body, or bare plan content.
        revision: Epoch revision to render into the header.
        prior_fingerprints: Bounded hidden fingerprints of superseded plans.
        forced_planning_epoch: Render the forced-epoch marker.
        consolidation_provenance: Optional consolidation provenance header
            line. It is re-emitted verbatim after the other header metadata.

    Raises:
        ValueError: If ``consolidation_provenance`` is not a well-formed
            provenance header line.

    """
    payload = extract_current_plan(plan)
    fingerprints = tuple(dict.fromkeys(prior_fingerprints))[-MAX_PRIOR_PLAN_FINGERPRINTS:]
    metadata = ""
    if fingerprints:
        metadata = f"\n<!-- prior-plan-fingerprints: {','.join(fingerprints)} -->"
    if forced_planning_epoch:
        metadata += f"\n{FORCED_PLANNING_EPOCH_MARKER}"
    if consolidation_provenance is not None:
        if parse_consolidation_provenance(consolidation_provenance) is None:
            raise ValueError("invalid consolidation provenance header line")
        metadata += f"\n{consolidation_provenance}"
    return (
        f"{PLAN_CANONICAL_MARKER}\n{PLAN_COMMENT_MARKER}\n"
        f"<!-- revision: {revision} -->{metadata}\n\n{payload}"
    )


def render_current_review(review: str, *, revision: int) -> str:
    """Render the editable current review with an opaque canonical marker."""
    payload = extract_current_review(review)
    return (
        f"{PLAN_REVIEW_CANONICAL_MARKER}\n{PLAN_REVIEW_PREFIX}\n"
        f"<!-- revision: {revision} -->\n\n{payload}"
    )


def render_pending_review(*, revision: int) -> str:
    """Render the canonical review pointer before revision review completes."""
    return render_current_review(
        f"Review pending for implementation plan revision {revision}.",
        revision=revision,
    )


def is_pending_review(review: str, *, revision: int) -> bool:
    """Return whether canonical review content is the exact pending sentinel."""
    return extract_current_review(review) == (
        f"Review pending for implementation plan revision {revision}."
    )


def _parse_final_json_verdict(review: str) -> str | None:
    """Parse the schema-constrained JSON verdict that must end the review.

    Exactly one verdict object can appear, and only whitespace or a closing
    code fence can follow it. A prose mention of the format is not a verdict.
    """
    matches = list(PLAN_REVIEW_VERDICT_JSON_RE.finditer(review))
    if len(matches) != 1:
        return None
    trailing = review[matches[0].end() :].replace("```", "").strip()
    if trailing:
        return None
    return _PLAN_REVIEW_VERDICT_STATES[matches[0].group("verdict")]


def parse_plan_review_state(review: str) -> str | None:
    """Parse the sole final plan-review decision from a newly produced review.

    The primary contract is one schema-constrained JSON verdict object at the
    end of the response. The historical final state-label line stays accepted
    for reviews that are already on GitHub. This parser intentionally does not
    recognize the older ``Verdict:`` vocabulary.

    Args:
        review: Reviewer response text.

    Returns:
        The matching ``state:plan-*`` token, or ``None`` when the response has
        no unambiguous final decision.

    """
    json_state = _parse_final_json_verdict(review)
    if json_state is not None:
        return json_state
    lines = [line.strip() for line in review.splitlines() if line.strip()]
    matches = [line for line in lines if line in PLAN_REVIEW_STATES]
    if len(matches) != 1 or not lines or lines[-1] != matches[0]:
        return None
    return matches[0]


def comment_revision(body: str) -> int | None:
    """Read a canonical artifact's explicit revision, if present."""
    match = REVISION_RE.search(body)
    return int(match.group("revision")) if match else None


def normalized_plan(plan: str) -> str:
    """Normalize a plan for deterministic no-progress comparisons."""
    return "\n".join(line.rstrip() for line in extract_current_plan(plan).strip().splitlines())


def contains_raw_patch(plan: str) -> bool:
    """Return whether a proposed public plan embeds unified-diff material."""
    return RAW_PATCH_RE.search(extract_current_plan(plan)) is not None


def plan_fingerprint(plan: str) -> str:
    """Return a stable short fingerprint for a normalized plan."""
    return hashlib.sha256(normalized_plan(plan).encode("utf-8")).hexdigest()


def journal_snapshot(comments: Sequence[IssueComment]) -> JournalSnapshot:
    """Read current canonical comments with explicit ownership metadata.

    The ownership type check and the identity checks stay all-or-nothing. A
    comment without verified ownership, or a comment that claims the same
    automation role twice, leaves the host unable to name the current artifact.
    """
    if any(not isinstance(comment, IssueComment) for comment in comments):
        raise TypeError("journal comments require explicit ownership metadata")
    validate_planning_comment_identities(
        comments,
        body_of=lambda comment: comment.body,
        owned_of=lambda comment: comment.viewer_did_author,
    )
    current_plan_body = ""
    current_review_body = ""
    for comment in comments:
        if not comment.viewer_did_author:
            continue
        if is_plan_comment(comment.body):
            current_plan_body = comment.body
        elif is_plan_review_comment(comment.body):
            current_review_body = comment.body
    revision = comment_revision(current_plan_body) if current_plan_body else None
    review_revision = comment_revision(current_review_body) if current_review_body else None
    current_plan, prior_fingerprints, forced_epoch, consolidation_line = _current_plan_parts(
        current_plan_body
    )
    if (
        consolidation_line is not None
        and parse_consolidation_provenance(consolidation_line) is None
    ):
        raise CommentJournalReadError(
            "malformed consolidation provenance header in plan comment; manual recovery is required"
        )
    return JournalSnapshot(
        revision=revision or 1,
        current_plan=current_plan if current_plan_body else "",
        current_plan_body=current_plan_body,
        current_review=(extract_current_review(current_review_body) if current_review_body else ""),
        current_review_body=current_review_body,
        current_review_revision=review_revision,
        prior_plan_fingerprints=prior_fingerprints,
        forced_planning_epoch=forced_epoch,
        consolidation_provenance=consolidation_line,
    )


def _bounded_excerpt(text: str, max_chars: int) -> str:
    """Return a deterministic head/tail excerpt that fits *max_chars*."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    marker = "\n\n_[artifact excerpt truncated]_\n\n"
    if max_chars <= len(marker):
        return marker[:max_chars]
    remaining = max_chars - len(marker)
    head = (remaining + 1) // 2
    tail = remaining - head
    return f"{text[:head]}{marker}{text[-tail:] if tail else ''}"


def current_plan_context(
    comments: Sequence[IssueComment],
    *,
    max_chars: int = MAX_CURRENT_REVISION_CONTEXT_CHARS,
) -> str:
    """Return a bounded canonical-plan excerpt without superseded revisions.

    Bounded fingerprint metadata retains oscillation detection without exposing
    superseded plans. This projection is supplemental context for a resumed
    planner, which receives the latest canonical critique separately.
    """
    if max_chars <= 0:
        return ""
    snapshot = journal_snapshot(comments)
    if not snapshot.current_plan:
        return ""
    plan = render_current_plan(
        snapshot.current_plan,
        revision=snapshot.revision,
        forced_planning_epoch=snapshot.forced_planning_epoch,
        consolidation_provenance=snapshot.consolidation_provenance,
    )
    return _bounded_excerpt(plan, max_chars)


def complete_current_plan_context(comments: Sequence[IssueComment]) -> str:
    """Return the complete normalized current plan without a size budget.

    The decomposition trigger compares the complete plan with the amendment
    context budget, so this renderer applies no truncation. The bounded
    :func:`current_plan_context` renderer stays the amendment-prompt source.
    """
    snapshot = journal_snapshot(comments)
    if not snapshot.current_plan:
        return ""
    return render_current_plan(
        snapshot.current_plan,
        revision=snapshot.revision,
        forced_planning_epoch=snapshot.forced_planning_epoch,
    )


def current_revision_context(
    comments: Sequence[IssueComment],
    *,
    max_chars: int = MAX_CURRENT_REVISION_CONTEXT_CHARS,
) -> str:
    """Return bounded current plan context while preserving its paired review.

    Superseded plan/review artifacts are deliberately excluded because they
    can contain stale critique. Stored archive comments remain unchanged.
    When space is constrained, preserve the current review in full whenever
    possible and spend the remaining budget on a deterministic plan excerpt.
    """
    if max_chars <= 0:
        return ""
    snapshot = journal_snapshot(comments)
    plan = (
        render_current_plan(
            snapshot.current_plan,
            revision=snapshot.revision,
            forced_planning_epoch=snapshot.forced_planning_epoch,
            consolidation_provenance=snapshot.consolidation_provenance,
        )
        if snapshot.current_plan
        else ""
    )
    review = (
        render_current_review(snapshot.current_review, revision=snapshot.revision)
        if snapshot.current_review
        and snapshot.current_review_revision is not None
        and snapshot.current_review_revision >= snapshot.revision
        else ""
    )
    if not plan:
        return _bounded_excerpt(review, max_chars)
    if not review:
        return _bounded_excerpt(plan, max_chars)

    plan_heading = "## Current rejected plan\n\n"
    review_heading = "## Current review\n\n"
    separator = "\n\n---\n\n"
    fixed_size = len(plan_heading) + len(review_heading) + len(separator) + len(review)
    if fixed_size >= max_chars:
        return _bounded_excerpt(
            f"{review_heading}{review}",
            max_chars,
        )
    return (
        f"{plan_heading}{_bounded_excerpt(plan, max_chars - fixed_size)}"
        f"{separator}{review_heading}{review}"
    )
