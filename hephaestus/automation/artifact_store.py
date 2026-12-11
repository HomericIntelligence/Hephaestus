"""Backend-neutral plan, history, and pull-request review storage.

One configured backend owns artifact content for a run. GitHub remains the
authority for labels, required checks, and merge state.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from hephaestus.automation.review_audit import _redact_control
from hephaestus.automation.review_journal import has_exact_leading_marker

MAX_REPLY_CHARS = 65_536
_MAX_NOTE_BYTES = 1_048_576
_FINDING_METADATA_PREFIX = "<!-- HomericIntelligence:finding:"
_REPLIES_LINE_PREFIX = "<!-- HomericIntelligence:replies:"
_RESOLUTION_RE = re.compile(r"<!-- HomericIntelligence:resolve:([0-9a-f]{64}) -->")


class ArtifactKind(StrEnum):
    """The plan journal artifacts stored for one issue."""

    PLAN = "plan"
    PLAN_REVIEW = "plan-review"
    HISTORY = "history"


@dataclass(frozen=True)
class ArtifactRef:
    """Identify stored content without exposing a backend database ID."""

    backend: str
    artifact_id: str
    version: str
    url: str | None = None
    owned: bool = True
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class StoredArtifact:
    """One stored Markdown artifact."""

    kind: ArtifactKind
    body: str
    ref: ArtifactRef


class ArtifactStore(Protocol):
    """Store current plan documents and append-only issue history."""

    def read_current(self, issue_number: int, kind: ArtifactKind) -> StoredArtifact | None:
        """Return the current artifact of *kind*, when one exists."""

    def read_all(
        self, issue_number: int, kind: ArtifactKind | None = None
    ) -> tuple[StoredArtifact, ...]:
        """Read artifacts in durable journal order."""

    def write_current(self, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        """Create or replace the current artifact of *kind*."""

    def append(
        self,
        issue_number: int,
        body: str,
        kind: ArtifactKind = ArtifactKind.HISTORY,
        *,
        marker: str | None = None,
    ) -> StoredArtifact:
        """Append immutable history, optionally keyed by an exact marker."""

    def write_history(self, issue_number: int, marker: str, body: str) -> StoredArtifact:
        """Create or replace the history record identified by *marker."""


@dataclass(frozen=True)
class Location:
    """Locate a finding independently of a GitHub review thread."""

    path: str = ""
    line: int | None = None
    side: str = "RIGHT"
    placeable: bool = False


@dataclass(frozen=True)
class FindingId:
    """Stable identity derived only from path and normalized redacted body."""

    value: str

    @classmethod
    def from_finding(cls, path: str, normalized_redacted_body: str) -> FindingId:
        """Derive stable identity without the finding's line number."""
        normalized = " ".join(normalized_redacted_body.split())
        digest = hashlib.sha256(f"{path.strip()}\0{normalized}".encode()).hexdigest()
        return cls(digest)


@dataclass(frozen=True)
class ReviewFinding:
    """One backend-neutral review finding."""

    body: str
    location: Location
    severity: str | None = None
    scope_retraction_paths: tuple[str, ...] = ()

    @property
    def finding_id(self) -> FindingId:
        """Return the stable path-and-body identity."""
        return FindingId.from_finding(self.location.path, self.body)

    @classmethod
    def from_payload(
        cls, payload: Mapping[str, object], *, placeable: bool = False
    ) -> ReviewFinding:
        """Parse and normalize one existing review finding dictionary."""
        raw_body = payload.get("body")
        body = _redact_control(raw_body.strip()) if isinstance(raw_body, str) else ""
        raw_path = payload.get("path")
        path = raw_path.strip() if isinstance(raw_path, str) else ""
        raw_line = payload.get("line")
        line = (
            raw_line
            if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0
            else None
        )
        raw_side = payload.get("side")
        side = raw_side if isinstance(raw_side, str) and raw_side else "RIGHT"
        raw_severity = payload.get("severity")
        severity = raw_severity if isinstance(raw_severity, str) and raw_severity else None
        raw_paths = payload.get("scope_retraction_paths")
        paths = (
            tuple(str(path) for path in raw_paths) if isinstance(raw_paths, (list, tuple)) else ()
        )
        return cls(
            body=body,
            location=Location(path=path, line=line, side=side, placeable=placeable),
            severity=severity,
            scope_retraction_paths=paths,
        )

    def to_payload(self) -> dict[str, object]:
        """Return the existing review finding dictionary shape."""
        payload: dict[str, object] = {"body": self.body}
        if self.location.path:
            payload["path"] = self.location.path
        if self.location.line is not None:
            payload["line"] = self.location.line
        if self.location.side != "RIGHT":
            payload["side"] = self.location.side
        if self.severity:
            payload["severity"] = self.severity
        if self.scope_retraction_paths:
            payload["scope_retraction_paths"] = list(self.scope_retraction_paths)
        return payload


@dataclass(frozen=True)
class FindingHandle:
    """Connect stable finding identity to a backend thread reference."""

    finding_id: FindingId
    thread_ref: str
    backend: str


@dataclass(frozen=True)
class ReviewReply:
    """One reply on a stored finding."""

    body: str
    author: str = "automation"


@dataclass(frozen=True)
class StoredFinding:
    """One unresolved finding and its backend-neutral conversation."""

    finding: ReviewFinding
    handle: FindingHandle
    replies: tuple[ReviewReply, ...] = ()


@dataclass(frozen=True)
class StoredReview:
    """The unresolved inline and body-only findings across all review rounds."""

    findings: tuple[StoredFinding, ...] = ()
    body_only: tuple[StoredFinding, ...] = ()
    raw_threads: tuple[dict[str, object], ...] | None = None

    @property
    def unresolved_threads(self) -> tuple[dict[str, object], ...]:
        """Return native snapshots when supplied, or the neutral thread shape."""
        if self.raw_threads is not None:
            return self.raw_threads
        threads: list[dict[str, object]] = []
        for stored in self.findings:
            payload = stored.finding.to_payload()
            first = {
                "body": stored.finding.body,
                "author": "reviewer",
            }
            comments = [first]
            comments.extend(
                {"body": reply.body, "author": reply.author} for reply in stored.replies
            )
            threads.append(
                {
                    **payload,
                    "id": stored.handle.thread_ref,
                    "thread_id": stored.handle.thread_ref,
                    "finding_id": stored.handle.finding_id.value,
                    "path": stored.finding.location.path,
                    "line": stored.finding.location.line,
                    "body": stored.finding.body,
                    "comments": comments,
                    "isResolved": False,
                }
            )
        return tuple(threads)

    @property
    def body_only_findings(self) -> tuple[dict[str, object], ...]:
        """Return body-only findings with the same shape as open inline threads."""
        threads: list[dict[str, object]] = []
        for stored in self.body_only:
            payload = stored.finding.to_payload()
            first = {
                "body": stored.finding.body,
                "author": "reviewer",
            }
            comments = [first]
            comments.extend(
                {"body": reply.body, "author": reply.author} for reply in stored.replies
            )
            threads.append(
                {
                    **payload,
                    "id": stored.handle.thread_ref,
                    "thread_id": stored.handle.thread_ref,
                    "finding_id": stored.handle.finding_id.value,
                    "path": stored.finding.location.path,
                    "line": stored.finding.location.line,
                    "body": stored.finding.body,
                    "comments": comments,
                    "isResolved": False,
                }
            )
        return tuple(threads)


@dataclass(frozen=True)
class FindingDecision:
    """Describe a host-mediated reply, reviewer decision, or both."""

    thread_id: str
    response: str = ""
    resolved: bool = False
    feedback: str = ""


class ReviewDecisionStore(Protocol):
    """Read findings and apply host-mediated review decisions."""

    def read_open(self, pr_number: int) -> StoredReview:
        """Read unresolved findings across all stored review rounds."""

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        """Apply host-mediated replies and resolution decisions."""


class ReviewStore(ReviewDecisionStore, Protocol):
    """Publish findings and apply host-mediated review decisions."""

    def publish(
        self,
        pr_number: int,
        findings: Sequence[ReviewFinding],
        body_only: Sequence[ReviewFinding],
        *,
        summary: str = "",
    ) -> StoredReview:
        """Publish one review round and return every unresolved finding."""


def collapse_findings(
    findings: Sequence[Mapping[str, object] | ReviewFinding],
    body_only: Sequence[Mapping[str, object] | ReviewFinding],
) -> tuple[tuple[ReviewFinding, ...], tuple[ReviewFinding, ...]]:
    """Collapse stable identities separately in each placement bucket."""

    def collapse(
        values: Sequence[Mapping[str, object] | ReviewFinding], *, placeable: bool
    ) -> tuple[ReviewFinding, ...]:
        unique: dict[str, ReviewFinding] = {}
        for value in values:
            finding = (
                value
                if isinstance(value, ReviewFinding)
                else ReviewFinding.from_payload(value, placeable=placeable)
            )
            unique.setdefault(finding.finding_id.value, finding)
        return tuple(unique.values())

    return collapse(findings, placeable=True), collapse(body_only, placeable=False)


def resolution_marker(finding_id: str) -> str:
    """Return the host-owned marker that closes one stable finding."""
    return f"<!-- HomericIntelligence:resolve:{finding_id} -->"


def exact_resolution_record(reply_body: str, finding_id: str) -> bool:
    """Return True only when the whole reply is the host-owned exact marker."""
    if len(reply_body) > MAX_REPLY_CHARS:
        return False
    return reply_body == resolution_marker(finding_id)


def resolution_marker_id(reply_body: str) -> str | None:
    """Return the ID from a whole-body exact resolution marker, or None."""
    if len(reply_body) > MAX_REPLY_CHARS:
        return None
    match = _RESOLUTION_RE.fullmatch(reply_body)
    return match.group(1) if match else None


def parse_review_decisions(
    raw: object, allowed_finding_ids: set[str]
) -> tuple[FindingDecision, ...]:
    """Parse bounded remediation decisions without contacting a backend."""
    payload: object = raw
    if isinstance(raw, str):
        blocks = re.findall(r"```(?:json)?\s*(.*?)```", raw, flags=re.DOTALL)
        candidate = blocks[-1] if blocks else raw
        try:
            payload = json.loads(candidate.strip())
        except (json.JSONDecodeError, ValueError):
            return ()
    if not isinstance(payload, Mapping):
        return ()
    result = payload.get("result")
    if isinstance(result, (str, Mapping)) and result is not payload:
        return parse_review_decisions(result, allowed_finding_ids)
    entries = payload.get("review_decisions")
    if not isinstance(entries, list) or len(entries) > 256:
        return ()
    decisions: dict[str, FindingDecision] = {}
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        finding_id = entry.get("finding_id")
        reply = entry.get("reply")
        resolved = entry.get("resolved")
        if (
            not isinstance(finding_id, str)
            or finding_id not in allowed_finding_ids
            or _RESOLUTION_RE.fullmatch(resolution_marker(finding_id)) is None
            or not isinstance(reply, str)
            or not reply.strip()
            or len(reply) > 4000
            or not isinstance(resolved, bool)
            or finding_id in decisions
        ):
            continue
        decisions[finding_id] = FindingDecision(
            thread_id=finding_id,
            response=f"[Response] {reply.strip()}",
            resolved=resolved,
        )
    return tuple(decisions.values())


def _digest(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()


def _atomic_write(path: Path, body: str) -> None:
    """Replace one note atomically without exposing a partial document."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as stream:
            temporary = stream.name
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None and os.path.exists(temporary):
            os.unlink(temporary)


def _read_note(path: Path) -> str:
    if not path.is_file():
        return ""
    if path.stat().st_size > _MAX_NOTE_BYTES:
        raise ValueError(f"artifact note exceeds {_MAX_NOTE_BYTES} bytes: {path}")
    return path.read_text(encoding="utf-8")


def _filesystem_artifact(path: Path, root: Path, kind: ArtifactKind, body: str) -> StoredArtifact:
    timestamp = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC).isoformat()
    return StoredArtifact(
        kind,
        body,
        ArtifactRef(
            "filesystem",
            str(path.relative_to(root)),
            _digest(body),
            created_at=timestamp,
            updated_at=timestamp,
        ),
    )


class CompositeReviewStore:
    """Keep automated findings in one backend and retain native human threads."""

    def __init__(self, primary: ReviewStore, native: ReviewDecisionStore) -> None:
        """Initialize the backend with its dependencies."""
        self.primary = primary
        self.native = native

    @staticmethod
    def _ids(review: StoredReview) -> set[str]:
        identifiers: set[str] = set()
        for thread in (*review.unresolved_threads, *review.body_only_findings):
            for key in ("finding_id", "thread_id", "id"):
                value = thread.get(key)
                if isinstance(value, str) and value:
                    identifiers.add(value)
        return identifiers

    def read_open(self, pr_number: int) -> StoredReview:
        """Read unresolved findings from the selected backend."""
        primary = self.primary.read_open(pr_number)
        native = self.native.read_open(pr_number)
        return StoredReview(
            findings=primary.findings,
            body_only=primary.body_only,
            raw_threads=(*native.unresolved_threads, *primary.unresolved_threads),
        )

    def publish(
        self,
        pr_number: int,
        findings: Sequence[ReviewFinding],
        body_only: Sequence[ReviewFinding],
        *,
        summary: str = "",
    ) -> StoredReview:
        """Publish findings and return the unresolved review state."""
        self.primary.publish(pr_number, findings, body_only, summary=summary)
        return self.read_open(pr_number)

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        """Apply host-mediated replies and resolution decisions."""
        primary_ids = self._ids(self.primary.read_open(pr_number))
        native_ids = self._ids(self.native.read_open(pr_number))
        primary_decisions = [
            decision for decision in decisions if decision.thread_id in primary_ids
        ]
        native_decisions = [decision for decision in decisions if decision.thread_id in native_ids]
        if primary_decisions:
            self.primary.apply_decisions(pr_number, primary_decisions)
        if native_decisions:
            self.native.apply_decisions(pr_number, native_decisions)
        return self.read_open(pr_number)


class FilesystemArtifactStore:
    """Store human-readable Markdown notes beneath one automation state root."""

    backend = "filesystem"

    def __init__(self, root: Path) -> None:
        """Initialize the backend with its dependencies."""
        self.root = Path(root)

    def _current_path(self, issue_number: int, kind: ArtifactKind) -> Path:
        if kind is ArtifactKind.HISTORY:
            raise ValueError("history is append-only and has no current document")
        return self.root / "issues" / str(issue_number) / f"{kind.value}.md"

    def read_current(self, issue_number: int, kind: ArtifactKind) -> StoredArtifact | None:
        """Read the current artifact of the requested kind."""
        if kind is ArtifactKind.HISTORY:
            return None
        path = self._current_path(issue_number, kind)
        if not path.is_file():
            return None
        body = _read_note(path)
        return _filesystem_artifact(path, self.root, kind, body)

    def read_all(
        self, issue_number: int, kind: ArtifactKind | None = None
    ) -> tuple[StoredArtifact, ...]:
        """Read stored artifacts in durable journal order."""
        kinds = (kind,) if kind is not None else tuple(ArtifactKind)
        artifacts: list[StoredArtifact] = []
        for selected in kinds:
            if selected is ArtifactKind.HISTORY:
                issue_root = self.root / "issues" / str(issue_number)

                # Plain append-only history stays chronological (oldest first).
                plain_paths = sorted(
                    (issue_root / "history").glob("*.md"),
                    key=lambda path: (path.stat().st_mtime_ns, path.name),
                )
                # Marker-keyed history replaces one record per marker while keeping
                # a stable order: a replacement rewrites the marker digest file, so
                # newest keyed revision sorts first within the keyed slice. This keeps
                # a keyed record from jumping the position of later appended entries.
                keyed_paths = sorted(
                    (issue_root / "records").glob("*.md"),
                    key=lambda path: path.name,
                )
                for path in (*plain_paths, *keyed_paths):
                    body = _read_note(path)
                    if body:
                        artifacts.append(_filesystem_artifact(path, self.root, selected, body))
                continue
            current = self.read_current(issue_number, selected)
            if current is not None:
                artifacts.append(current)
        return tuple(artifacts)

    def write_current(self, issue_number: int, kind: ArtifactKind, body: str) -> StoredArtifact:
        """Replace the current artifact with an atomic write."""
        path = self._current_path(issue_number, kind)
        _atomic_write(path, body)
        return _filesystem_artifact(path, self.root, kind, body)

    def append(
        self,
        issue_number: int,
        body: str,
        kind: ArtifactKind = ArtifactKind.HISTORY,
        *,
        marker: str | None = None,
    ) -> StoredArtifact:
        """Append one immutable Markdown history note."""
        if marker is not None and not has_exact_leading_marker(body, marker):
            raise ValueError(f"immutable artifact body must start with leading marker {marker!r}")
        digest = _digest(marker if marker is not None else body)
        directory = "records" if marker is not None else kind.value
        path = self.root / "issues" / str(issue_number) / directory / f"{digest}.md"
        if marker is not None and path.is_file():
            existing = _read_note(path)
            if existing != body:
                raise RuntimeError(f"immutable journal conflict for marker {marker!r}")
            return _filesystem_artifact(path, self.root, kind, existing)
        _atomic_write(path, body)
        return _filesystem_artifact(path, self.root, kind, body)

    def write_history(self, issue_number: int, marker: str, body: str) -> StoredArtifact:
        """Replace one marker-keyed Markdown history note."""
        if not has_exact_leading_marker(body, marker):
            raise ValueError(f"artifact body must start with leading marker {marker!r}")
        key = _digest(marker)
        path = self.root / "issues" / str(issue_number) / "records" / f"{key}.md"
        _atomic_write(path, body)
        return _filesystem_artifact(path, self.root, ArtifactKind.HISTORY, body)


@dataclass(frozen=True)
class _FilesystemFinding:
    path: Path
    finding: ReviewFinding
    replies: tuple[ReviewReply, ...]
    resolved: bool


class FilesystemReviewStore:
    """Store one Markdown note per finding and one note per review round."""

    backend = "filesystem"

    def __init__(self, root: Path) -> None:
        """Initialize the backend with its dependencies."""
        self.root = Path(root)

    def _pr_root(self, pr_number: int) -> Path:
        return self.root / "prs" / str(pr_number)

    @staticmethod
    def _metadata(finding: ReviewFinding, bucket: str) -> str:
        payload = {
            "id": finding.finding_id.value,
            "bucket": bucket,
            "location": {
                "path": finding.location.path,
                "line": finding.location.line,
                "side": finding.location.side,
                "placeable": finding.location.placeable,
            },
            "severity": finding.severity,
            "scope_retraction_paths": list(finding.scope_retraction_paths),
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return f"{_FINDING_METADATA_PREFIX}{encoded} -->"

    @staticmethod
    def _finding_path(root: Path, finding: ReviewFinding, bucket: str) -> Path:
        return root / "findings" / f"{bucket}-{finding.finding_id.value}.md"

    def _render_finding(
        self,
        finding: ReviewFinding,
        bucket: str,
        replies: tuple[ReviewReply, ...] = (),
    ) -> str:
        location = finding.location.path or "(body only)"
        if finding.location.line is not None:
            location = f"{location}:{finding.location.line}"
        document = (
            f"{self._metadata(finding, bucket)}\n\n"
            f"# Review finding {finding.finding_id.value}\n\n"
            f"Location: `{location}`\n\n"
            f"{finding.body.rstrip()}\n"
        )
        if replies:
            document += f"\n{self._replies_line(replies)}\n"
        return document

    @staticmethod
    def _replies_line(replies: tuple[ReviewReply, ...]) -> str:
        """Encode replies as one unbreakable structured record line.

        Review bodies and replies may contain Markdown horizontal rules. A JSON
        record keeps the body and replies unambiguous.
        """
        payload = json.dumps(
            [{"body": reply.body, "author": reply.author} for reply in replies],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return f"{_REPLIES_LINE_PREFIX}{payload} -->"

    @staticmethod
    def _parse_replies_line(path: Path, line: str) -> tuple[ReviewReply, ...]:
        raw = line[len(_REPLIES_LINE_PREFIX) : -4]
        try:
            decoded = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as error:
            raise ValueError(f"invalid finding note replies: {path}") from error
        if not isinstance(decoded, list):
            raise ValueError(f"invalid finding note replies: {path}")
        replies: list[ReviewReply] = []
        for item in decoded:
            if not isinstance(item, dict):
                raise ValueError(f"invalid finding note replies: {path}")
            body = item.get("body")
            author = item.get("author")
            if not isinstance(body, str) or not isinstance(author, str) or not body:
                raise ValueError(f"invalid finding note replies: {path}")
            replies.append(ReviewReply(body, author))
        return tuple(replies)

    @staticmethod
    def _revision_changed(finding: ReviewFinding, stored: _FilesystemFinding) -> bool:
        previous = stored.finding.location
        current = finding.location
        return (
            previous.path != current.path
            or previous.line != current.line
            or previous.side != current.side
            or previous.placeable != current.placeable
        )

    def publish(
        self,
        pr_number: int,
        findings: Sequence[ReviewFinding],
        body_only: Sequence[ReviewFinding],
        *,
        summary: str = "",
    ) -> StoredReview:
        """Publish findings and return the unresolved review state."""
        root = self._pr_root(pr_number)
        round_records: list[dict[str, str]] = []
        for bucket, values in (("inline", findings), ("body", body_only)):
            for finding in values:
                path = self._finding_path(root, finding, bucket)
                previous = self._read_finding(path) if path.exists() else None
                replies: tuple[ReviewReply, ...] = ()
                if previous is not None:
                    if self._revision_changed(finding, previous):
                        # A new revision is not the old revision's finding. Drop
                        # resolution markers so an old marker cannot self-close,
                        # and stale markers bound to an older finding ID can
                        # never close the new revision.
                        replies = tuple(
                            reply
                            for reply in previous.replies
                            if resolution_marker_id(reply.body) is None
                        )
                    else:
                        replies = previous.replies
                _atomic_write(path, self._render_finding(finding, bucket, replies))
                round_records.append({"bucket": bucket, "id": finding.finding_id.value})
        round_body = summary.rstrip() + "\n"
        round_digest = _digest(json.dumps(round_records, sort_keys=True) + "\n" + round_body)
        round_path = root / "reviews" / f"{round_digest}.md"
        metadata = json.dumps(round_records, sort_keys=True, separators=(",", ":"))
        _atomic_write(
            round_path,
            f"<!-- HomericIntelligence:review:{metadata} -->\n\n"
            f"# Pull request review\n\n{round_body}",
        )
        return self.read_open(pr_number)

    def _read_finding(self, path: Path) -> _FilesystemFinding:
        body = _read_note(path)
        first_line = body.splitlines()[0] if body.splitlines() else ""
        if not first_line.startswith(_FINDING_METADATA_PREFIX) or not first_line.endswith(" -->"):
            raise ValueError(f"invalid finding note metadata: {path}")
        encoded = first_line[len(_FINDING_METADATA_PREFIX) : -4]
        try:
            metadata = json.loads(encoded)
        except (json.JSONDecodeError, ValueError) as error:
            raise ValueError(f"invalid finding note metadata: {path}") from error
        location = metadata.get("location") if isinstance(metadata, dict) else None
        if not isinstance(metadata, dict) or not isinstance(location, dict):
            raise ValueError(f"invalid finding note location: {path}")
        finding_id = metadata.get("id")
        bucket = metadata.get("bucket")
        if not isinstance(finding_id, str) or bucket not in {"inline", "body"}:
            raise ValueError(f"invalid finding note identity: {path}")
        # The visible body starts after the generated Location line. Metadata
        # remains authoritative for identity; the note stays human editable.
        visible = body.split("\n\n", 3)
        text = visible[3].strip() if len(visible) == 4 else ""
        replies: tuple[ReviewReply, ...] = ()
        lines = text.splitlines()
        if lines and lines[-1].startswith(_REPLIES_LINE_PREFIX) and lines[-1].endswith(" -->"):
            replies = self._parse_replies_line(path, lines[-1])
            text = "\n".join(lines[:-1]).strip()
        finding_text = text
        finding = ReviewFinding(
            body=finding_text,
            location=Location(
                path=str(location.get("path") or ""),
                line=location.get("line") if isinstance(location.get("line"), int) else None,
                side=str(location.get("side") or "RIGHT"),
                placeable=bool(location.get("placeable")),
            ),
            severity=metadata.get("severity")
            if isinstance(metadata.get("severity"), str)
            else None,
            scope_retraction_paths=tuple(
                str(value) for value in metadata.get("scope_retraction_paths", [])
            ),
        )
        if finding.finding_id.value != finding_id:
            # Metadata and visible content must describe the same finding.
            raise ValueError(f"finding note identity does not match its body: {path}")
        resolved = any(exact_resolution_record(reply.body, finding_id) for reply in replies)
        return _FilesystemFinding(path, finding, replies, resolved)

    def _all_findings(self, pr_number: int) -> tuple[_FilesystemFinding, ...]:
        findings: list[_FilesystemFinding] = []
        for path in sorted((self._pr_root(pr_number) / "findings").glob("*.md")):
            stored = self._read_finding(path)
            if stored is not None:
                findings.append(stored)
        return tuple(findings)

    def read_open(self, pr_number: int) -> StoredReview:
        """Read unresolved findings from the selected backend."""
        inline: list[StoredFinding] = []
        body: list[StoredFinding] = []
        for stored in self._all_findings(pr_number):
            if stored.resolved:
                continue
            finding_id = stored.finding.finding_id
            bucket = "inline" if stored.path.name.startswith("inline-") else "body"
            item = StoredFinding(
                stored.finding,
                FindingHandle(finding_id, finding_id.value, self.backend),
                stored.replies,
            )
            (inline if bucket == "inline" else body).append(item)
        return StoredReview(tuple(inline), tuple(body))

    def apply_decisions(self, pr_number: int, decisions: Sequence[FindingDecision]) -> StoredReview:
        """Apply host-mediated replies and resolution decisions."""
        by_id = {decision.thread_id: decision for decision in decisions}
        stored_findings = self._all_findings(pr_number)
        known_ids = {stored.finding.finding_id.value for stored in stored_findings}
        unknown_ids = set(by_id) - known_ids
        if unknown_ids:
            raise ValueError(f"decision references unknown finding: {sorted(unknown_ids)[0]}")
        for stored in stored_findings:
            finding_id = stored.finding.finding_id.value
            decision = by_id.get(finding_id)
            if decision is None:
                continue
            replies = list(stored.replies)
            if decision.response.strip():
                response = decision.response.strip()
                if not response.startswith("[Response] "):
                    response = f"[Response] {response}"
                replies.append(ReviewReply(response))
            if decision.feedback.strip():
                replies.append(
                    ReviewReply(f"[Review] Still unresolved: {decision.feedback.strip()}")
                )
            if decision.resolved:
                replies.append(ReviewReply(resolution_marker(finding_id)))
            bucket = "inline" if stored.path.name.startswith("inline-") else "body"
            _atomic_write(
                stored.path,
                self._render_finding(stored.finding, bucket, tuple(replies)),
            )
        return self.read_open(pr_number)
