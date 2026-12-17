"""Durable conversation journal for iterative plan review.

The journal is provider-neutral.  It records the opaque provider session id
before model output is interpreted and keeps review/amendment artifacts in an
append-only transcript with digest checks. The queue owns bounded recovery
when an active record is missing or invalid.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Final, Literal
from uuid import uuid4

from hephaestus.agents.pi_session import AgentSessionBinding, PiSessionBindingError
from hephaestus.agents.runtime import validate_durable_model_selection
from hephaestus.io.utils import write_secure
from hephaestus.utils.file_lock import file_lock

SCHEMA_VERSION = 1
STREAM_SCHEMA_VERSION = 1
type ArtifactKind = Literal["review", "amendment", "feedback-integration"]
type StreamRole = Literal["participant", "aggregate"]

#: One-shot decomposition generation runs under their own session role, so a
#: generation conversation can never resume or replay an iterative review
#: conversation (issue #2982).
DECOMPOSITION_GENERATOR_ROLE: Final[str] = "plan-decomposition-generator"

#: One-shot independent decomposition review runs under its own session role
#: bound to the exact draft digest it approves (issue #2982).
DECOMPOSITION_REVIEWER_ROLE: Final[str] = "plan-decomposition-reviewer"


def decomposition_generation_session_key(requirements_epoch: str) -> str:
    """Return the one-shot generation session identity for one epoch.

    Args:
        requirements_epoch: The requirements epoch that fixes one tree.

    Returns:
        A stable session key that never collides with the iterative
        reviewer conversation keys.

    Raises:
        ValueError: If the epoch is not a bounded 64-character digest.

    """
    if not isinstance(requirements_epoch, str) or len(requirements_epoch) != 64:
        raise ValueError("requirements epoch must be a 64-character digest")
    if any(character not in "0123456789abcdef" for character in requirements_epoch):
        raise ValueError("requirements epoch must be a lowercase hex digest")
    return f"{DECOMPOSITION_GENERATOR_ROLE}:{requirements_epoch}"


def decomposition_review_session_key(requirements_epoch: str, draft_digest: str) -> str:
    """Return the one-shot review session identity for one draft.

    Args:
        requirements_epoch: The requirements epoch that fixes one tree.
        draft_digest: The exact normalized draft digest under review.

    Returns:
        A stable session key bound to the exact draft digest.

    Raises:
        ValueError: If the epoch or digest is not a 64-character hex digest.

    """
    for value in (requirements_epoch, draft_digest):
        if not isinstance(value, str) or len(value) != 64:
            raise ValueError("decomposition session identity requires 64-character digests")
        if any(character not in "0123456789abcdef" for character in value):
            raise ValueError("decomposition session identity requires lowercase hex digests")
    return f"{DECOMPOSITION_REVIEWER_ROLE}:{requirements_epoch}:{draft_digest}"


class PlanReviewSessionError(RuntimeError):
    """Base error for invalid plan-review journal operations."""


class PlanReviewSessionLostError(PlanReviewSessionError):
    """Report that an established review conversation cannot be resumed."""


@dataclass(frozen=True)
class PlanReviewArtifact:
    """One immutable entry in a plan-review transcript."""

    sequence: int
    kind: ArtifactKind
    round_index: int
    plan_revision: int
    plan_fingerprint: str
    path: str
    digest: str


@dataclass(frozen=True)
class PlanReviewSession:
    """Durable identity and latest state of one planning cycle."""

    schema_version: int
    repo: str
    issue: int
    cycle_id: str
    provider: str
    reviewer_model: str
    reviewer_config: dict[str, object]
    reviewer_config_fingerprint: str
    canonical_cwd: str
    session_key: str
    session_id: str | None
    session_binding: str | None
    round_index: int
    plan_revision: int
    plan_fingerprint: str
    state: str
    artifacts: tuple[PlanReviewArtifact, ...]
    created_at: str
    updated_at: str


def stream_session_key(stream_key: str, generation: int) -> str:
    """Return the provider session identity for one stream generation.

    A reset must produce a new provider session. The stream key stays stable
    across plan revisions, so the generation keeps the derived session
    identity distinct. Without it, a create request collides with the previous
    round's transcript (#3948).

    The generation goes into the cycle segment, so the key keeps the shape that
    the agent-identity validator accepts: ``plan-review:<cycle>:participant:
    <slot>`` and ``plan-review:<cycle>:round:<n>:aggregate``
    (``hephaestus/agents/invocation_config.py``).

    Raises:
        ValueError: If ``stream_key`` does not have three colon-separated segments.

    """
    name, _, tail = stream_key.partition(":")
    cycle, _, rest = tail.partition(":")
    if not name or not cycle or not rest:
        raise ValueError(f"plan-review stream key is malformed: {stream_key!r}")
    return f"{name}:{cycle}.g{generation}:{rest}"


@dataclass(frozen=True)
class PlanReviewStream:
    """Durable identity and transcript of one panel participant or aggregate.

    Each review-panel stream has its own record and artifact directory. A
    participant transcript never mix with another participant or with the
    aggregate stream.
    """

    schema_version: int
    stream_key: str
    role: StreamRole
    provider: str
    model: str
    reviewer_config: dict[str, object]
    reviewer_config_fingerprint: str
    session_key: str
    session_generation: int
    session_id: str | None
    session_binding: str | None
    plan_revision: int
    plan_fingerprint: str
    round_index: int
    state: str
    artifacts: tuple[PlanReviewArtifact, ...]
    created_at: str
    updated_at: str

    @property
    def provider_session_key(self) -> str:
        """Return the identity a provider session must use for this stream.

        A record written before #3948 has no generation and the bare stream
        key. An unbound record has no transcript, so it takes the generation
        identity; its stored key stays bare until a later write. A bound record
        keeps its bare key, because its transcript is stored under that
        identity.
        """
        if self.session_id is None and self.session_key == self.stream_key:
            return stream_session_key(self.stream_key, self.session_generation)
        return self.session_key


class PlanReviewSessionStore:
    """Persist strict plan-review identities and append-only artifacts."""

    def __init__(self, state_dir_provider: Callable[[], Path]) -> None:
        """Use ``state_dir_provider`` as the plan-review journal root."""
        self._state_dir_provider = state_dir_provider

    @property
    def root(self) -> Path:
        """Return the current plan-review state directory."""
        return self._state_dir_provider() / "plan-review"

    @staticmethod
    def _identity_digest(repo: str, issue: int) -> str:
        return sha256(f"{repo}\0{issue}".encode()).hexdigest()

    def active_path(self, repo: str, issue: int) -> Path:
        """Return the active-cycle pointer path for an issue."""
        return self.root / f"active-{self._identity_digest(repo, issue)}.json"

    def record_path(self, cycle_id: str) -> Path:
        """Return the durable record path for a cycle."""
        return self.root / f"cycle-{cycle_id}.json"

    def artifact_path(self, cycle_id: str, sequence: int) -> Path:
        """Return the immutable transcript artifact path."""
        return self.root / "artifacts" / cycle_id / f"{sequence:04d}.txt"

    def start_cycle(
        self,
        *,
        repo: str,
        issue: int,
        provider: str,
        model: str,
        reviewer_config: Mapping[str, object],
        cwd: Path,
        plan_revision: int,
        plan_fingerprint: str,
        reset: bool = False,
    ) -> PlanReviewSession:
        """Create or recover the active cycle, optionally resetting it."""
        pointer = self.active_path(repo, issue)
        with file_lock(pointer.with_suffix(".lock"), require_exclusive=True):
            if reset:
                try:
                    current = self.recover_active(repo=repo, issue=issue)
                except PlanReviewSessionLostError:
                    current = None
            else:
                current = self.recover_active(repo=repo, issue=issue)
            if current is not None and not reset:
                if (
                    current.provider != provider
                    or current.reviewer_model != model
                    or current.reviewer_config != dict(reviewer_config)
                    or current.canonical_cwd != str(Path(cwd).resolve())
                ):
                    raise PlanReviewSessionLostError(
                        "review selection changed; reset the plan-review session explicitly"
                    )
                return current
            if current is not None:
                self._update(current, state="reset")
            cycle_id = str(uuid4())
            now = datetime.now(UTC).isoformat()
            config = dict(reviewer_config)
            config_digest = sha256(
                json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            record = PlanReviewSession(
                schema_version=SCHEMA_VERSION,
                repo=repo,
                issue=issue,
                cycle_id=cycle_id,
                provider=provider,
                reviewer_model=model,
                reviewer_config=config,
                reviewer_config_fingerprint=config_digest,
                canonical_cwd=str(Path(cwd).resolve()),
                session_key=f"plan-reviewer-cycle-{cycle_id}",
                session_id=None,
                session_binding=None,
                round_index=0,
                plan_revision=plan_revision,
                plan_fingerprint=plan_fingerprint,
                state="starting",
                artifacts=(),
                created_at=now,
                updated_at=now,
            )
            self._write_record(record)
            write_secure(pointer, json.dumps({"cycle_id": cycle_id}, sort_keys=True) + "\n")
            return record

    def recover_active(self, *, repo: str, issue: int) -> PlanReviewSession | None:
        """Recover an active cycle; fail closed when its pointer is damaged."""
        pointer = self.active_path(repo, issue)
        try:
            raw = json.loads(pointer.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError, TypeError) as exc:
            raise PlanReviewSessionLostError("active review session pointer is unreadable") from exc
        cycle_id = raw.get("cycle_id") if isinstance(raw, dict) else None
        if not isinstance(cycle_id, str) or not cycle_id:
            raise PlanReviewSessionLostError("active review session pointer is invalid")
        try:
            record = self.load(cycle_id)
        except FileNotFoundError as exc:
            raise PlanReviewSessionLostError("active review session record is missing") from exc
        if record.repo != repo or record.issue != issue:
            raise PlanReviewSessionLostError("active review session identity does not match")
        if record.state in {"reset", "completed", "recovery-required"}:
            raise PlanReviewSessionLostError(
                f"active review session is not resumable ({record.state})"
            )
        return record

    def load(self, cycle_id: str) -> PlanReviewSession:
        """Load and validate one cycle record."""
        raw = json.loads(self.record_path(cycle_id).read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
            raise PlanReviewSessionLostError("review session record schema is invalid")
        if raw.get("cycle_id") != cycle_id:
            raise PlanReviewSessionLostError("review session cycle identity does not match")
        try:
            artifacts = tuple(PlanReviewArtifact(**entry) for entry in raw.pop("artifacts"))
            record = PlanReviewSession(artifacts=artifacts, **raw)
        except (KeyError, TypeError, ValueError) as exc:
            raise PlanReviewSessionLostError("review session record is invalid") from exc
        self._validate_identity(record)
        self._validate_provider_state(record)
        self._validate_artifacts(record)
        if tuple(a.sequence for a in artifacts) != tuple(range(len(artifacts))):
            raise PlanReviewSessionLostError("review session artifact sequence is invalid")
        return record

    @staticmethod
    def _validate_identity(record: PlanReviewSession) -> None:
        """Reject malformed cycle identity and progress metadata."""
        required_text = (
            record.repo,
            record.cycle_id,
            record.provider,
            record.reviewer_config_fingerprint,
            record.canonical_cwd,
            record.session_key,
            record.plan_fingerprint,
            record.created_at,
            record.updated_at,
        )
        if not all(isinstance(value, str) and value for value in required_text):
            raise PlanReviewSessionLostError("review session record text fields are invalid")
        if not isinstance(record.reviewer_model, str):
            raise PlanReviewSessionLostError("reviewer model is invalid")
        if not isinstance(record.issue, int) or isinstance(record.issue, bool):
            raise PlanReviewSessionLostError("review session issue identity is invalid")
        if record.state not in {"starting", "active", "reset", "completed", "recovery-required"}:
            raise PlanReviewSessionLostError("review session state is invalid")
        if (
            not isinstance(record.round_index, int)
            or record.round_index < 0
            or not isinstance(record.plan_revision, int)
            or record.plan_revision < 1
        ):
            raise PlanReviewSessionLostError("review session round or revision is invalid")

    @staticmethod
    def _validate_provider_state(record: PlanReviewSession) -> None:
        """Reject malformed reviewer configuration and provider binding."""
        if record.session_id is not None and (
            not isinstance(record.session_id, str) or not record.session_id
        ):
            raise PlanReviewSessionLostError("reviewer session id is invalid")
        if not isinstance(record.reviewer_config, dict):
            raise PlanReviewSessionLostError("reviewer configuration is invalid")
        selection_format = record.reviewer_config.get("model_selection_format")
        if (
            not isinstance(selection_format, int)
            or isinstance(selection_format, bool)
            or selection_format != 1
        ):
            raise PlanReviewSessionLostError("reviewer model selection format is invalid")
        try:
            validate_durable_model_selection(
                record.provider,
                record.reviewer_model,
                selection_format,
            )
        except ValueError as error:
            raise PlanReviewSessionLostError(
                "reviewer provider model selection is invalid"
            ) from error
        if selection_format == 1:
            reasoning_effort = record.reviewer_config.get("reasoning_effort")
            if (
                not isinstance(reasoning_effort, str)
                or reasoning_effort != reasoning_effort.strip()
            ):
                raise PlanReviewSessionLostError("reviewer reasoning effort is invalid")
        config_digest = sha256(
            json.dumps(
                record.reviewer_config,
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        if config_digest != record.reviewer_config_fingerprint:
            raise PlanReviewSessionLostError("reviewer configuration digest mismatch")
        if record.session_binding is not None:
            if not isinstance(record.session_binding, str):
                raise PlanReviewSessionLostError("reviewer session binding is invalid")
            try:
                binding = AgentSessionBinding.from_json(record.session_binding)
            except PiSessionBindingError as exc:
                raise PlanReviewSessionLostError("reviewer session binding is invalid") from exc
            if binding.session_id != record.session_id:
                raise PlanReviewSessionLostError("reviewer session binding identity mismatch")

    def _validate_artifacts(self, record: PlanReviewSession) -> None:
        """Reject malformed or non-canonical transcript references."""
        for artifact in record.artifacts:
            typed_values = (
                isinstance(artifact.sequence, int),
                not isinstance(artifact.sequence, bool),
                isinstance(artifact.round_index, int),
                isinstance(artifact.plan_revision, int),
                isinstance(artifact.plan_fingerprint, str),
                isinstance(artifact.path, str),
                isinstance(artifact.digest, str),
            )
            if not all(typed_values):
                raise PlanReviewSessionLostError("review session artifact metadata is invalid")
            bounded_values = (
                artifact.sequence >= 0,
                artifact.kind in {"review", "amendment", "feedback-integration"},
                artifact.round_index >= 0,
                artifact.plan_revision >= 1,
                bool(artifact.plan_fingerprint),
                len(artifact.digest) == 64,
            )
            if not all(bounded_values):
                raise PlanReviewSessionLostError("review session artifact metadata is invalid")
            expected = str(
                self.artifact_path(record.cycle_id, artifact.sequence).relative_to(self.root)
            )
            if artifact.path != expected:
                raise PlanReviewSessionLostError("review session artifact path is invalid")

    def bind_session(
        self,
        cycle_id: str,
        session_id: str,
        session_binding: AgentSessionBinding | None = None,
    ) -> PlanReviewSession:
        """Checkpoint the provider identity before parsing reviewer output."""
        if not session_id:
            raise ValueError("reviewer session id must be non-empty")
        with file_lock(self.record_path(cycle_id).with_suffix(".lock"), require_exclusive=True):
            record = self.load(cycle_id)
            if record.session_id not in {None, session_id}:
                raise PlanReviewSessionLostError("provider returned a different reviewer session")
            binding_json = session_binding.to_json() if session_binding is not None else None
            if record.session_binding not in {None, binding_json}:
                raise PlanReviewSessionLostError("provider returned a different reviewer binding")
            return self._update(
                record,
                session_id=session_id,
                session_binding=binding_json or record.session_binding,
                state="active",
            )

    def append_artifact(
        self,
        cycle_id: str,
        *,
        kind: ArtifactKind,
        content: str,
        round_index: int,
        plan_revision: int,
        plan_fingerprint: str,
    ) -> PlanReviewSession:
        """Append one digest-checked transcript entry idempotently."""
        record_path = self.record_path(cycle_id)
        with file_lock(record_path.with_suffix(".lock"), require_exclusive=True):
            record = self.load(cycle_id)
            digest = sha256(content.encode("utf-8")).hexdigest()
            if record.artifacts:
                latest = record.artifacts[-1]
                if (
                    latest.kind == kind
                    and latest.round_index == round_index
                    and latest.plan_revision == plan_revision
                    and latest.plan_fingerprint == plan_fingerprint
                    and latest.digest == digest
                ):
                    return record
            sequence = len(record.artifacts)
            path = self.artifact_path(cycle_id, sequence)
            write_secure(path, content)
            artifact = PlanReviewArtifact(
                sequence=sequence,
                kind=kind,
                round_index=round_index,
                plan_revision=plan_revision,
                plan_fingerprint=plan_fingerprint,
                path=str(path.relative_to(self.root)),
                digest=digest,
            )
            return self._update(
                record,
                artifacts=(*record.artifacts, artifact),
                round_index=round_index,
                plan_revision=plan_revision,
                plan_fingerprint=plan_fingerprint,
            )

    def transcript(self, cycle_id: str) -> str:
        """Return the complete verified transcript for a cycle."""
        record = self.load(cycle_id)
        sections: list[str] = []
        for artifact in record.artifacts:
            path = self.root / artifact.path
            try:
                content = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise PlanReviewSessionLostError("review transcript artifact is missing") from exc
            if sha256(content.encode("utf-8")).hexdigest() != artifact.digest:
                raise PlanReviewSessionLostError("review transcript artifact digest mismatch")
            sections.append(
                f"## {artifact.kind} round={artifact.round_index} "
                f"revision={artifact.plan_revision} fingerprint={artifact.plan_fingerprint}\n"
                f"{content}"
            )
        return "\n\n".join(sections)

    def mark_recovery_required(self, cycle_id: str) -> PlanReviewSession:
        """Make provider session loss durable and non-resumable."""
        return self._update(self.load(cycle_id), state="recovery-required")

    def complete(self, cycle_id: str) -> PlanReviewSession:
        """Mark a cycle complete and remove its active pointer."""
        record = self._update(self.load(cycle_id), state="completed")
        pointer = self.active_path(record.repo, record.issue)
        with suppress(FileNotFoundError):
            pointer.unlink()
        return record

    # -- Review-panel streams -------------------------------------------------

    @staticmethod
    def _stream_digest(stream_key: str) -> str:
        """Return the stable file identity for one panel stream key."""
        if not isinstance(stream_key, str) or not stream_key:
            raise ValueError("plan-review stream key must be non-empty")
        return sha256(stream_key.encode("utf-8")).hexdigest()

    def stream_record_path(self, stream_key: str) -> Path:
        """Return the durable record path for one panel stream."""
        return self.root / "streams" / f"stream-{self._stream_digest(stream_key)}.json"

    def stream_artifact_path(self, stream_key: str, sequence: int) -> Path:
        """Return one immutable stream transcript artifact path."""
        digest = self._stream_digest(stream_key)
        return self.root / "streams" / "artifacts" / digest / f"{sequence:04d}.txt"

    def start_stream(
        self,
        *,
        stream_key: str,
        role: StreamRole,
        provider: str,
        model: str,
        reviewer_config: Mapping[str, object],
        plan_revision: int,
        plan_fingerprint: str,
        round_index: int,
        reset: bool = False,
    ) -> PlanReviewStream:
        """Create or recover one panel stream.

        A changed role, provider, model, configuration, plan revision, or plan
        fingerprint starts a fresh session for the same stream key. A completed
        stream is recovered as recorded until an explicit reset. Each reset
        advances ``session_generation`` so the new provider identity cannot
        collide with the previous transcript. Review artifacts stay attached.
        """
        if role not in {"participant", "aggregate"}:
            raise ValueError("plan-review stream role is invalid")
        record_path = self.stream_record_path(stream_key)
        with file_lock(record_path.with_suffix(".lock"), require_exclusive=True):
            current = self.recover_stream(stream_key)
            if (
                current is not None
                and not reset
                and (
                    current.state != "recovery-required"
                    and current.role == role
                    and current.provider == provider
                    and current.model == model
                    and current.reviewer_config == dict(reviewer_config)
                    and current.plan_revision == plan_revision
                    and current.plan_fingerprint == plan_fingerprint
                )
            ):
                return current
            cycletime = self._now()
            generation = 1 if current is None else current.session_generation + 1
            config = dict(reviewer_config)
            config_digest = sha256(
                json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
            record = PlanReviewStream(
                schema_version=STREAM_SCHEMA_VERSION,
                stream_key=stream_key,
                role=role,
                provider=provider,
                model=model,
                reviewer_config=config,
                reviewer_config_fingerprint=config_digest,
                session_key=stream_session_key(stream_key, generation),
                session_generation=generation,
                session_id=None,
                session_binding=None,
                plan_revision=plan_revision,
                plan_fingerprint=plan_fingerprint,
                round_index=round_index,
                state="starting",
                # Retained artifacts keep their own round and revision
                # metadata. The transcript and digest checks read them; the
                # panel path uses the record fields.
                artifacts=() if current is None else current.artifacts,
                created_at=cycletime if current is None else current.created_at,
                updated_at=cycletime,
            )
            self._write_stream(record)
            return record

    def recover_stream(self, stream_key: str) -> PlanReviewStream | None:
        """Recover one panel stream, or None when no record exists."""
        path = self.stream_record_path(stream_key)
        try:
            path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        return self.load_stream(stream_key)

    def load_stream(self, stream_key: str) -> PlanReviewStream:
        """Load and validate one panel stream record."""
        try:
            raw = json.loads(self.stream_record_path(stream_key).read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise PlanReviewSessionLostError("review stream record is unreadable") from exc
        if not isinstance(raw, dict) or raw.get("schema_version") != STREAM_SCHEMA_VERSION:
            raise PlanReviewSessionLostError("review stream record schema is invalid")
        if raw.get("stream_key") != stream_key:
            raise PlanReviewSessionLostError("review stream identity does not match")
        try:
            artifacts = tuple(PlanReviewArtifact(**entry) for entry in raw.pop("artifacts"))
            # Records written before #3948 carry no generation and the bare
            # stream key. They are the first generation of that stream.
            raw.setdefault("session_generation", 1)
            record = PlanReviewStream(artifacts=artifacts, **raw)
        except (KeyError, TypeError, ValueError) as exc:
            raise PlanReviewSessionLostError("review stream record is invalid") from exc
        self._validate_stream(record)
        if tuple(a.sequence for a in artifacts) != tuple(range(len(artifacts))):
            raise PlanReviewSessionLostError("review stream artifact sequence is invalid")
        return record

    def _validate_stream(self, record: PlanReviewStream) -> None:  # noqa: C901
        """Reject malformed panel stream identity and artifact references."""
        required_text = (
            record.stream_key,
            record.provider,
            record.session_key,
            record.reviewer_config_fingerprint,
            record.plan_fingerprint,
            record.created_at,
            record.updated_at,
        )
        if not all(isinstance(value, str) and value for value in required_text):
            raise PlanReviewSessionLostError("review stream text fields are invalid")
        if record.role not in {"participant", "aggregate"}:
            raise PlanReviewSessionLostError("review stream role is invalid")
        if not isinstance(record.model, str):
            raise PlanReviewSessionLostError("review stream model is invalid")
        if record.state not in {"starting", "active", "completed", "recovery-required"}:
            raise PlanReviewSessionLostError("review stream state is invalid")
        if (
            isinstance(record.round_index, bool)
            or not isinstance(record.round_index, int)
            or record.round_index < 0
            or isinstance(record.plan_revision, bool)
            or not isinstance(record.plan_revision, int)
            or record.plan_revision < 1
        ):
            raise PlanReviewSessionLostError("review stream round or revision is invalid")
        if (
            isinstance(record.session_generation, bool)
            or not isinstance(record.session_generation, int)
            or record.session_generation < 1
        ):
            raise PlanReviewSessionLostError("review stream session generation is invalid")
        # The session key must belong to the recorded generation. A record
        # written before #3948 is generation one and keeps the bare stream key;
        # ``provider_session_key`` selects the generation identity for an
        # unbound record at job-build time.
        try:
            expected_session_key = stream_session_key(record.stream_key, record.session_generation)
        except ValueError as exc:
            raise PlanReviewSessionLostError("review stream session key is invalid") from exc
        allowed_session_keys = {expected_session_key}
        if record.session_generation == 1:
            allowed_session_keys.add(record.stream_key)
        if record.session_key not in allowed_session_keys:
            raise PlanReviewSessionLostError(
                "review stream session key does not match its generation"
            )
        if not isinstance(record.reviewer_config, dict):
            raise PlanReviewSessionLostError("review stream configuration is invalid")
        if record.session_id is not None and (
            not isinstance(record.session_id, str) or not record.session_id
        ):
            raise PlanReviewSessionLostError("review stream session id is invalid")
        if record.session_binding is not None:
            if not isinstance(record.session_binding, str):
                raise PlanReviewSessionLostError("review stream session binding is invalid")
            try:
                binding = AgentSessionBinding.from_json(record.session_binding)
            except PiSessionBindingError as exc:
                raise PlanReviewSessionLostError(
                    "review stream session binding is invalid"
                ) from exc
            if binding.session_id != record.session_id:
                raise PlanReviewSessionLostError("review stream session binding identity mismatch")
        for artifact in record.artifacts:
            if artifact.kind not in {"review", "amendment", "feedback-integration"}:
                raise PlanReviewSessionLostError("review stream artifact kind is invalid")
            expected = str(
                self.stream_artifact_path(record.stream_key, artifact.sequence).relative_to(
                    self.root
                )
            )
            if artifact.path != expected:
                raise PlanReviewSessionLostError("review stream artifact path is invalid")

    def bind_stream_session(
        self,
        stream_key: str,
        session_id: str,
        session_binding: AgentSessionBinding | None = None,
    ) -> PlanReviewStream:
        """Checkpoint one panel stream's provider identity."""
        if not session_id:
            raise ValueError("review stream session id must be non-empty")
        with file_lock(
            self.stream_record_path(stream_key).with_suffix(".lock"),
            require_exclusive=True,
        ):
            record = self.load_stream(stream_key)
            if record.session_id not in {None, session_id}:
                raise PlanReviewSessionLostError("provider returned a different stream session")
            binding_json = session_binding.to_json() if session_binding is not None else None
            if record.session_binding not in {None, binding_json}:
                raise PlanReviewSessionLostError("provider returned a different stream binding")
            return self._update_stream(
                record,
                # Persist the identity the provider session was created
                # under, so a later job does not derive a different key.
                session_key=record.provider_session_key,
                session_id=session_id,
                session_binding=binding_json or record.session_binding,
                state="active",
            )

    def append_stream_artifact(
        self,
        stream_key: str,
        *,
        kind: ArtifactKind,
        content: str,
        round_index: int,
        plan_revision: int,
        plan_fingerprint: str,
    ) -> PlanReviewStream:
        """Append one digest-checked artifact to one stream, idempotently."""
        record_path = self.stream_record_path(stream_key)
        with file_lock(record_path.with_suffix(".lock"), require_exclusive=True):
            record = self.load_stream(stream_key)
            digest = sha256(content.encode("utf-8")).hexdigest()
            if record.artifacts:
                latest = record.artifacts[-1]
                if (
                    latest.kind == kind
                    and latest.round_index == round_index
                    and latest.plan_revision == plan_revision
                    and latest.plan_fingerprint == plan_fingerprint
                    and latest.digest == digest
                ):
                    return record
            sequence = len(record.artifacts)
            path = self.stream_artifact_path(stream_key, sequence)
            write_secure(path, content)
            artifact = PlanReviewArtifact(
                sequence=sequence,
                kind=kind,
                round_index=round_index,
                plan_revision=plan_revision,
                plan_fingerprint=plan_fingerprint,
                path=str(path.relative_to(self.root)),
                digest=digest,
            )
            return self._update_stream(
                record,
                artifacts=(*record.artifacts, artifact),
                round_index=round_index,
                plan_revision=plan_revision,
                plan_fingerprint=plan_fingerprint,
            )

    def stream_transcript(self, stream_key: str) -> str:
        """Return the complete verified transcript for one panel stream."""
        record = self.load_stream(stream_key)
        sections: list[str] = []
        for artifact in record.artifacts:
            path = self.root / artifact.path
            try:
                content = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise PlanReviewSessionLostError("review stream artifact is missing") from exc
            if sha256(content.encode("utf-8")).hexdigest() != artifact.digest:
                raise PlanReviewSessionLostError("review stream artifact digest mismatch")
            sections.append(content)
        return "\n\n".join(sections)

    def mark_stream_recovery_required(self, stream_key: str) -> PlanReviewStream:
        """Make one panel stream's provider loss durable and non-resumable."""
        return self._update_stream(self.load_stream(stream_key), state="recovery-required")

    def complete_stream(self, stream_key: str) -> PlanReviewStream:
        """Mark one panel stream complete."""
        return self._update_stream(self.load_stream(stream_key), state="completed")

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()

    def _update_stream(self, record: PlanReviewStream, **changes: Any) -> PlanReviewStream:
        raw = asdict(record)
        raw.update(changes)
        raw["updated_at"] = self._now()
        artifacts = tuple(
            entry if isinstance(entry, PlanReviewArtifact) else PlanReviewArtifact(**entry)
            for entry in raw.pop("artifacts")
        )
        updated = PlanReviewStream(artifacts=artifacts, **raw)
        self._write_stream(updated)
        return updated

    def _write_stream(self, record: PlanReviewStream) -> None:
        write_secure(
            self.stream_record_path(record.stream_key),
            json.dumps(asdict(record), indent=2, sort_keys=True) + "\n",
        )

    def _update(self, record: PlanReviewSession, **changes: Any) -> PlanReviewSession:
        raw = asdict(record)
        raw.update(changes)
        raw["updated_at"] = datetime.now(UTC).isoformat()
        artifacts = tuple(
            entry if isinstance(entry, PlanReviewArtifact) else PlanReviewArtifact(**entry)
            for entry in raw.pop("artifacts")
        )
        updated = PlanReviewSession(artifacts=artifacts, **raw)
        self._write_record(updated)
        return updated

    def _write_record(self, record: PlanReviewSession) -> None:
        write_secure(
            self.record_path(record.cycle_id),
            json.dumps(asdict(record), indent=2, sort_keys=True) + "\n",
        )
