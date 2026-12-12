"""Versioned, transport-neutral contracts for review-panel composition.

The built-in queue pipeline is the reference composition. An external
composition can use these values without importing coordinator state. The
contracts carry review data only. They do not publish reviews, apply labels,
or authorize a merge.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Final, Protocol, Self, cast

from hephaestus.agents.selection import AgentSpec

REVIEW_CONTRACT_SCHEMA_VERSION: Final[int] = 1
# Absolute bounds for the declared policy limits. Contract-level checks (panel
# progress and aggregation requests) use these constants because those value
# contracts carry no policy reference; replacing them with declared policy
# limits would require changing the frozen contract shape. The declared
# limits are enforced at the ReviewPanelPolicy boundary.
REVIEW_PANEL_MIN_REVIEWERS: Final[int] = 2
REVIEW_PANEL_MAX_REVIEWERS: Final[int] = 4

_PARTICIPANT_OUTPUT_MAX_CHARS: Final[int] = 200_000
_AGGREGATE_INPUT_MAX_CHARS: Final[int] = 1_000_000
_AGGREGATE_OUTPUT_MAX_CHARS: Final[int] = 60_000
_CONTEXT_MAX_CHARS: Final[int] = 200_000
_AGGREGATE_REASON_MAX_CHARS: Final[int] = 2_000
_MAX_CHANGE_FILES: Final[int] = 4_096
_MAX_PATH_CHARS: Final[int] = 4_096
_MAX_ATTEMPTS: Final[int] = 5
_MAX_RETRIES: Final[int] = 4
_MAX_ROUND_DEADLINE_SECONDS: Final[int] = 86_400
_STAGE_PAYLOAD_MAX_CHARS: Final[int] = 1_000_000

_TOKEN_RE: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]*\Z")
_STAGE_RE: Final[re.Pattern[str]] = re.compile(r"[a-z][a-z0-9_]*\Z")
_DIGEST_RE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{64}\Z")
_GIT_OBJECT_ID_RE: Final[re.Pattern[str]] = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_MODE_RE: Final[re.Pattern[str]] = re.compile(r"[0-7]{6}\Z")

_SOURCE_KINDS: Final[frozenset[str]] = frozenset({"plan", "pull_request"})
_REVIEW_STAGES: Final[frozenset[str]] = frozenset({"plan_review", "pr_review"})
_COMPLETION_STATES: Final[frozenset[str]] = frozenset({"completed", "failed"})
_PANEL_PHASES: Final[frozenset[str]] = frozenset(
    {"reviewing", "aggregating", "complete", "failed", "cancelled"}
)
_AGGREGATE_STATES: Final[frozenset[str]] = frozenset({"pending", "running", "complete", "failed"})
_TERMINAL_STATES: Final[frozenset[str]] = frozenset({"published", "failed", "cancelled"})
_COVERAGE_DECISIONS: Final[frozenset[str]] = frozenset(
    {"unchanged", "delta", "base_interaction", "full"}
)
_FILE_STATUSES: Final[frozenset[str]] = frozenset(
    {"added", "modified", "deleted", "renamed", "copied", "type_changed", "unknown"}
)
_STAGE_STATUSES: Final[frozenset[str]] = frozenset({"completed", "failed", "cancelled"})
_PLAN_VERDICTS: Final[frozenset[str]] = frozenset({"GO", "NOGO"})


class ReviewContractError(ValueError):
    """Report one invalid or unsupported review contract."""


@dataclass(frozen=True, slots=True, kw_only=True)
class _ReviewContract:
    """Hold the common schema version for one review contract."""

    schema_version: int = REVIEW_CONTRACT_SCHEMA_VERSION

    def __post_init__(self) -> None:
        """Reject a missing, malformed, or unsupported schema version."""
        if (
            type(self.schema_version) is not int
            or self.schema_version != REVIEW_CONTRACT_SCHEMA_VERSION
        ):
            raise ReviewContractError("The review contract version is unsupported.")

    def to_dict(self) -> dict[str, object]:
        """Return the contract as JSON-compatible data."""
        return {field.name: _json_value(getattr(self, field.name)) for field in fields(self)}


def _contract_fields(cls: type[_ReviewContract], payload: object) -> dict[str, object]:
    """Return exact contract fields after the version and field-set checks."""
    if not isinstance(payload, Mapping):
        raise ReviewContractError("The review contract payload is not a mapping.")
    raw = dict(payload)
    names = {field.name for field in fields(cls)}
    if set(raw) != names:
        raise ReviewContractError("The review contract fields do not match the schema.")
    data = cast(dict[str, object], raw)
    version = data["schema_version"]
    if type(version) is not int or version != REVIEW_CONTRACT_SCHEMA_VERSION:
        raise ReviewContractError("The review contract version is unsupported.")
    return data


def _json_value(value: object) -> object:
    """Return one JSON-compatible value or reject an unsupported value."""
    if isinstance(value, AgentSpec):
        _validate_agent_spec(value)
        return {
            "agent": value.agent,
            "model": value.model,
            "thinking": value.thinking,
        }
    if isinstance(value, _ReviewContract):
        return value.to_dict()
    if value is None or type(value) in {str, int, bool}:
        return value
    if type(value) is float:
        if not math.isfinite(value):
            raise ReviewContractError("The review contract number is not finite.")
        return value
    value = _thaw_value(value)
    if isinstance(value, list):
        return [_json_value(item) for item in value]
    if isinstance(value, Mapping):
        return _canonical_mapping(value)
    raise ReviewContractError("The review contract value is not JSON-compatible.")


def _thaw_value(value: object) -> object:
    """Return one value as plain JSON-compatible containers."""
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw_value(item) for item in value]
    return value


def _freeze_value(value: object) -> object:
    """Return one value in an immutable container."""
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze_value(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    return value


def _canonical_mapping(value: Mapping[str, object]) -> dict[str, object]:
    """Return bounded canonical JSON data with string keys."""
    _require_string_keys(value)
    try:
        encoded = json.dumps(
            dict(value),
            allow_nan=False,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        encoded.encode("utf-8")
    except (RecursionError, TypeError, UnicodeEncodeError, ValueError) as exc:
        raise ReviewContractError("The review contract mapping is not JSON-compatible.") from exc
    if len(encoded) > _STAGE_PAYLOAD_MAX_CHARS:
        raise ReviewContractError("The review contract mapping is too large.")
    decoded = json.loads(encoded)
    if not isinstance(decoded, dict):
        raise ReviewContractError("The review contract mapping is not an object.")
    return cast(dict[str, object], decoded)


def _validate_mapping_text(value: str) -> None:
    """Reject a string subclass or text that cannot encode as UTF-8."""
    if type(value) is not str:
        raise ReviewContractError("The review contract mapping value is not text.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ReviewContractError(
            "The review contract mapping value is not valid UTF-8 text."
        ) from exc


def _require_string_keys(
    value: object,
    *,
    depth: int = 0,
    active: set[int] | None = None,
) -> None:
    """Reject a non-string key, a cycle, or excessive nesting at any depth."""
    if depth > 64:
        raise ReviewContractError("The review contract mapping is too deep.")
    if active is None:
        active = set()
    if isinstance(value, str):
        _validate_mapping_text(value)
        return
    if isinstance(value, Mapping):
        marker = id(value)
        if marker in active:
            raise ReviewContractError("The review contract mapping has a cycle.")
        active.add(marker)
        try:
            for key, item in value.items():
                if type(key) is not str:
                    raise ReviewContractError("The review contract mapping key is not a string.")
                _require_string_keys(item, depth=depth + 1, active=active)
        finally:
            active.discard(marker)
        return
    if isinstance(value, (tuple, list)):
        marker = id(value)
        if marker in active:
            raise ReviewContractError("The review contract mapping has a cycle.")
        active.add(marker)
        try:
            for item in value:
                _require_string_keys(item, depth=depth + 1, active=active)
        finally:
            active.discard(marker)


def _bounded_text(
    value: object,
    *,
    field_name: str,
    max_chars: int,
    allow_empty: bool = False,
) -> str:
    """Return one bounded text value without a NUL character."""
    if type(value) is not str:
        raise ReviewContractError(f"The review contract field '{field_name}' is not text.")
    if not value and not allow_empty:
        raise ReviewContractError(f"The review contract field '{field_name}' is empty.")
    if len(value) > max_chars:
        raise ReviewContractError(f"The review contract field '{field_name}' is too long.")
    if "\x00" in value:
        raise ReviewContractError(f"The review contract field '{field_name}' has a NUL character.")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ReviewContractError(
            f"The review contract field '{field_name}' is not valid UTF-8 text."
        ) from exc
    return value


def _identifier(value: object, *, field_name: str, max_chars: int = 128) -> str:
    """Return one bounded stable identifier."""
    text = _bounded_text(value, field_name=field_name, max_chars=max_chars)
    if _TOKEN_RE.fullmatch(text) is None:
        raise ReviewContractError(f"The review contract field '{field_name}' is not an identifier.")
    return text


def _optional_identifier(value: object, *, field_name: str, max_chars: int = 128) -> str | None:
    """Return one optional bounded stable identifier."""
    if value is None:
        return None
    return _identifier(value, field_name=field_name, max_chars=max_chars)


def _sha256(value: object, *, field_name: str) -> str:
    """Return one lowercase SHA-256 digest."""
    if type(value) is not str or _DIGEST_RE.fullmatch(value) is None:
        raise ReviewContractError(f"The review contract field '{field_name}' is not a digest.")
    return value


def _git_object_id(value: object, *, field_name: str) -> str:
    """Return one full lowercase Git object ID."""
    if type(value) is not str or _GIT_OBJECT_ID_RE.fullmatch(value) is None:
        raise ReviewContractError(
            f"The review contract field '{field_name}' is not a Git object ID."
        )
    return value


def _bounded_int(value: object, *, field_name: str, minimum: int, maximum: int) -> int:
    """Return one integer inside an inclusive range."""
    if type(value) is not int or value < minimum or value > maximum:
        raise ReviewContractError(
            f"The review contract field '{field_name}' is outside its bounds."
        )
    return value


def _exact_bool(value: object, *, field_name: str) -> bool:
    """Return one exact boolean value."""
    if type(value) is not bool:
        raise ReviewContractError(f"The review contract field '{field_name}' is not a boolean.")
    return value


def _validate_agent_spec(value: AgentSpec) -> None:
    """Validate one agent selection without resolving provider defaults."""
    if not isinstance(value, AgentSpec):
        raise ReviewContractError("The review contract agent selection is invalid.")
    for field_name, item in (
        ("agent", value.agent),
        ("model", value.model),
        ("thinking", value.thinking),
    ):
        _bounded_text(
            item,
            field_name=f"agent {field_name}",
            max_chars=256,
            allow_empty=True,
        )


def _validate_configured_agent_spec(value: AgentSpec) -> None:
    """Require an agent-configured identity where a participant is expected."""
    _validate_agent_spec(value)
    if value.is_unset:
        raise ReviewContractError("The review contract agent selection is unset.")


def _agent_spec_from_dict(value: object) -> AgentSpec:
    """Decode one exact agent selection mapping."""
    if not isinstance(value, Mapping) or set(value) != {"agent", "model", "thinking"}:
        raise ReviewContractError("The review contract agent selection schema is invalid.")
    spec = AgentSpec(
        agent=cast(str, value["agent"]),
        model=cast(str, value["model"]),
        thinking=cast(str, value["thinking"]),
    )
    _validate_agent_spec(spec)
    return spec


def _repo_path(value: object, *, field_name: str) -> str:
    """Return one bounded POSIX repository path."""
    path = _bounded_text(value, field_name=field_name, max_chars=_MAX_PATH_CHARS)
    if path.startswith("/") or "\\" in path:
        raise ReviewContractError(f"The review contract field '{field_name}' is not relative.")
    if any(ord(character) < 32 or ord(character) == 127 for character in path):
        raise ReviewContractError(f"The review contract field '{field_name}' has a control.")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ReviewContractError(f"The review contract field '{field_name}' is not normalized.")
    return path


def _optional_path(value: object, *, field_name: str) -> str | None:
    """Return one optional repository path."""
    if value is None:
        return None
    return _repo_path(value, field_name=field_name)


def _optional_mode(value: object, *, field_name: str) -> str | None:
    """Return one optional Git file mode."""
    if value is None:
        return None
    if type(value) is not str or _MODE_RE.fullmatch(value) is None or value == "000000":
        raise ReviewContractError(f"The review contract field '{field_name}' is not a file mode.")
    return value


def _optional_git_object_id(value: object, *, field_name: str) -> str | None:
    """Return one optional full Git object ID."""
    if value is None:
        return None
    return _git_object_id(value, field_name=field_name)


@dataclass(frozen=True, slots=True)
class ReviewerSlot(_ReviewContract):
    """Bind one stable reviewer slot to one agent selection."""

    slot_key: str
    selection: AgentSpec

    def __post_init__(self) -> None:
        """Validate the slot identity and selection."""
        _ReviewContract.__post_init__(self)
        _identifier(self.slot_key, field_name="slot_key", max_chars=64)
        _validate_configured_agent_spec(self.selection)

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one reviewer slot from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            slot_key=cast(str, data["slot_key"]),
            selection=_agent_spec_from_dict(data["selection"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewPanelPolicy(_ReviewContract):
    """Configure one bounded independent-review panel and its aggregator."""

    reviewers: tuple[ReviewerSlot, ...]
    aggregator: AgentSpec
    min_reviewers: int = REVIEW_PANEL_MIN_REVIEWERS
    max_reviewers: int = REVIEW_PANEL_MAX_REVIEWERS
    participant_output_max_chars: int = _PARTICIPANT_OUTPUT_MAX_CHARS
    aggregate_input_max_chars: int = _AGGREGATE_INPUT_MAX_CHARS
    aggregate_output_max_chars: int = _AGGREGATE_OUTPUT_MAX_CHARS
    reviewer_retry_max: int = 1
    aggregator_retry_max: int = 1
    round_deadline_seconds: int = 3_600

    def __post_init__(self) -> None:
        """Validate the panel size, identities, bounds, and deadline."""
        _ReviewContract.__post_init__(self)
        if type(self.reviewers) is not tuple:
            raise ReviewContractError("The review panel reviewer list is invalid.")
        if any(not isinstance(slot, ReviewerSlot) for slot in self.reviewers):
            raise ReviewContractError("The review panel has an invalid reviewer slot.")
        minimum = _bounded_int(
            self.min_reviewers,
            field_name="min_reviewers",
            minimum=REVIEW_PANEL_MIN_REVIEWERS,
            maximum=REVIEW_PANEL_MAX_REVIEWERS,
        )
        maximum = _bounded_int(
            self.max_reviewers,
            field_name="max_reviewers",
            minimum=REVIEW_PANEL_MIN_REVIEWERS,
            maximum=REVIEW_PANEL_MAX_REVIEWERS,
        )
        if minimum > maximum or not minimum <= len(self.reviewers) <= maximum:
            raise ReviewContractError("The review panel reviewer count is outside its bounds.")
        slot_keys = [slot.slot_key for slot in self.reviewers]
        if len(slot_keys) != len(set(slot_keys)):
            raise ReviewContractError("The review panel slot keys are not unique.")
        _validate_configured_agent_spec(self.aggregator)
        _bounded_int(
            self.participant_output_max_chars,
            field_name="participant_output_max_chars",
            minimum=1,
            maximum=_PARTICIPANT_OUTPUT_MAX_CHARS,
        )
        _bounded_int(
            self.aggregate_input_max_chars,
            field_name="aggregate_input_max_chars",
            minimum=1,
            maximum=_AGGREGATE_INPUT_MAX_CHARS,
        )
        _bounded_int(
            self.aggregate_output_max_chars,
            field_name="aggregate_output_max_chars",
            minimum=1,
            maximum=_AGGREGATE_OUTPUT_MAX_CHARS,
        )
        _bounded_int(
            self.reviewer_retry_max,
            field_name="reviewer_retry_max",
            minimum=0,
            maximum=_MAX_RETRIES,
        )
        _bounded_int(
            self.aggregator_retry_max,
            field_name="aggregator_retry_max",
            minimum=0,
            maximum=_MAX_RETRIES,
        )
        _bounded_int(
            self.round_deadline_seconds,
            field_name="round_deadline_seconds",
            minimum=1,
            maximum=_MAX_ROUND_DEADLINE_SECONDS,
        )

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one panel policy from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        reviewers_data = data["reviewers"]
        if not isinstance(reviewers_data, list):
            raise ReviewContractError("The review panel reviewer list is invalid.")
        return cls(
            reviewers=tuple(ReviewerSlot.from_dict(item) for item in reviewers_data),
            aggregator=_agent_spec_from_dict(data["aggregator"]),
            min_reviewers=cast(int, data["min_reviewers"]),
            max_reviewers=cast(int, data["max_reviewers"]),
            participant_output_max_chars=cast(int, data["participant_output_max_chars"]),
            aggregate_input_max_chars=cast(int, data["aggregate_input_max_chars"]),
            aggregate_output_max_chars=cast(int, data["aggregate_output_max_chars"]),
            reviewer_retry_max=cast(int, data["reviewer_retry_max"]),
            aggregator_retry_max=cast(int, data["aggregator_retry_max"]),
            round_deadline_seconds=cast(int, data["round_deadline_seconds"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewSourceSnapshot(_ReviewContract):
    """Identify one captured plan revision or pull-request source snapshot."""

    source_kind: str
    snapshot_id: str
    content_digest: str
    plan_revision: int | None = None
    base_object_id: str | None = None
    head_object_id: str | None = None

    def __post_init__(self) -> None:
        """Validate one plan or pull-request snapshot identity."""
        _ReviewContract.__post_init__(self)
        _bounded_text(self.source_kind, field_name="source_kind", max_chars=32)
        if self.source_kind not in _SOURCE_KINDS:
            raise ReviewContractError("The review source kind is unsupported.")
        _identifier(self.snapshot_id, field_name="snapshot_id", max_chars=128)
        _sha256(self.content_digest, field_name="content_digest")
        if self.source_kind == "plan":
            _bounded_int(
                self.plan_revision,
                field_name="plan_revision",
                minimum=1,
                maximum=2_147_483_647,
            )
            if self.base_object_id is not None or self.head_object_id is not None:
                raise ReviewContractError("A plan snapshot cannot have Git object IDs.")
            return
        if self.plan_revision is not None:
            raise ReviewContractError("A pull-request snapshot cannot have a plan revision.")
        base = _git_object_id(self.base_object_id, field_name="base_object_id")
        head = _git_object_id(self.head_object_id, field_name="head_object_id")
        if len(base) != len(head):
            raise ReviewContractError("The pull-request snapshot object IDs do not match.")
        if base == head:
            raise ReviewContractError("The pull-request snapshot object IDs are equal.")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one review source snapshot from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            source_kind=cast(str, data["source_kind"]),
            snapshot_id=cast(str, data["snapshot_id"]),
            content_digest=cast(str, data["content_digest"]),
            plan_revision=cast(int | None, data["plan_revision"]),
            base_object_id=cast(str | None, data["base_object_id"]),
            head_object_id=cast(str | None, data["head_object_id"]),
        )


@dataclass(frozen=True, slots=True)
class ParticipantReviewRequest(_ReviewContract):
    """Request one independent participant review of one source snapshot."""

    round_id: str
    slot: ReviewerSlot
    source: ReviewSourceSnapshot
    session_id: str
    context: str

    def __post_init__(self) -> None:
        """Validate the round, slot, source, session, and bounded context."""
        _ReviewContract.__post_init__(self)
        _identifier(self.round_id, field_name="round_id")
        if not isinstance(self.slot, ReviewerSlot):
            raise ReviewContractError("The participant review slot is invalid.")
        if not isinstance(self.source, ReviewSourceSnapshot):
            raise ReviewContractError("The participant review source is invalid.")
        _identifier(self.session_id, field_name="session_id", max_chars=256)
        _bounded_text(
            self.context,
            field_name="context",
            max_chars=_CONTEXT_MAX_CHARS,
        )

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one participant review request from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            round_id=cast(str, data["round_id"]),
            slot=ReviewerSlot.from_dict(data["slot"]),
            source=ReviewSourceSnapshot.from_dict(data["source"]),
            session_id=cast(str, data["session_id"]),
            context=cast(str, data["context"]),
        )


@dataclass(frozen=True, slots=True)
class ParticipantReviewResult(_ReviewContract):
    """Record one participant review result as untrusted model output."""

    round_id: str
    slot_key: str
    session_id: str
    source_digest: str
    raw_text: str
    completion_state: str
    failure_class: str | None = None

    def __post_init__(self) -> None:
        """Validate the result identity and its completion state."""
        _ReviewContract.__post_init__(self)
        _identifier(self.round_id, field_name="round_id")
        _identifier(self.slot_key, field_name="slot_key", max_chars=64)
        _identifier(self.session_id, field_name="session_id", max_chars=256)
        _sha256(self.source_digest, field_name="source_digest")
        _bounded_text(
            self.raw_text,
            field_name="raw_text",
            max_chars=_PARTICIPANT_OUTPUT_MAX_CHARS,
            allow_empty=True,
        )
        _bounded_text(self.completion_state, field_name="completion_state", max_chars=32)
        if self.completion_state not in _COMPLETION_STATES:
            raise ReviewContractError("The participant review completion state is unsupported.")
        if self.completion_state == "completed":
            if not self.raw_text:
                raise ReviewContractError("A completed participant review is empty.")
            if self.failure_class is not None:
                raise ReviewContractError("A completed participant review has a failure class.")
            return
        if self.failure_class is None:
            raise ReviewContractError("A failed participant review has no failure class.")
        _identifier(self.failure_class, field_name="failure_class", max_chars=64)

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one participant review result from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            round_id=cast(str, data["round_id"]),
            slot_key=cast(str, data["slot_key"]),
            session_id=cast(str, data["session_id"]),
            source_digest=cast(str, data["source_digest"]),
            raw_text=cast(str, data["raw_text"]),
            completion_state=cast(str, data["completion_state"]),
            failure_class=cast(str | None, data["failure_class"]),
        )


@dataclass(frozen=True, slots=True)
class AggregationRequest(_ReviewContract):
    """Request one aggregate review from every completed participant result."""

    round_id: str
    source: ReviewSourceSnapshot
    participants: tuple[ParticipantReviewResult, ...]
    aggregator_session_id: str
    context: str

    def __post_init__(self) -> None:
        """Validate the participant set, source, and aggregate input bound."""
        _ReviewContract.__post_init__(self)
        _identifier(self.round_id, field_name="round_id")
        if not isinstance(self.source, ReviewSourceSnapshot):
            raise ReviewContractError("The aggregation review source is invalid.")
        if type(self.participants) is not tuple or not (
            REVIEW_PANEL_MIN_REVIEWERS <= len(self.participants) <= REVIEW_PANEL_MAX_REVIEWERS
        ):
            raise ReviewContractError("The aggregation participant count is outside its bounds.")
        if any(not isinstance(result, ParticipantReviewResult) for result in self.participants):
            raise ReviewContractError("The aggregation has an invalid participant result.")
        slot_keys = [result.slot_key for result in self.participants]
        if len(slot_keys) != len(set(slot_keys)):
            raise ReviewContractError("The aggregation participant slots are not unique.")
        _identifier(self.aggregator_session_id, field_name="aggregator_session_id", max_chars=256)
        session_ids = [result.session_id for result in self.participants]
        if len(session_ids) != len(set(session_ids)):
            raise ReviewContractError("The aggregation participant sessions are not unique.")
        if self.aggregator_session_id in session_ids:
            raise ReviewContractError("The aggregation session matches a participant session.")
        if any(result.completion_state != "completed" for result in self.participants):
            raise ReviewContractError("The aggregation includes an incomplete participant.")
        if any(
            result.round_id != self.round_id or result.source_digest != self.source.content_digest
            for result in self.participants
        ):
            raise ReviewContractError("The aggregation participant evidence does not match.")
        _bounded_text(self.context, field_name="context", max_chars=_CONTEXT_MAX_CHARS)
        input_chars = len(self.context) + sum(len(result.raw_text) for result in self.participants)
        if input_chars > _AGGREGATE_INPUT_MAX_CHARS:
            raise ReviewContractError("The aggregation input is too large.")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one aggregation request from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        participants_data = data["participants"]
        if not isinstance(participants_data, list):
            raise ReviewContractError("The aggregation participant list is invalid.")
        return cls(
            round_id=cast(str, data["round_id"]),
            source=ReviewSourceSnapshot.from_dict(data["source"]),
            participants=tuple(
                ParticipantReviewResult.from_dict(item) for item in participants_data
            ),
            aggregator_session_id=cast(str, data["aggregator_session_id"]),
            context=cast(str, data["context"]),
        )


@dataclass(frozen=True, slots=True)
class CanonicalReview(_ReviewContract):
    """Hold one host-published review result with no merge authority."""

    stage: str
    round_id: str
    source_digest: str
    aggregator_session_id: str
    body: str
    plan_verdict: str | None = None
    pr_verdict: str | None = None
    grade: str | None = None

    def __post_init__(self) -> None:
        """Validate the stage-specific canonical review fields."""
        _ReviewContract.__post_init__(self)
        _bounded_text(self.stage, field_name="stage", max_chars=32)
        if self.stage not in _REVIEW_STAGES:
            raise ReviewContractError("The canonical review stage is unsupported.")
        _identifier(self.round_id, field_name="round_id")
        _sha256(self.source_digest, field_name="source_digest")
        _identifier(
            self.aggregator_session_id,
            field_name="aggregator_session_id",
            max_chars=256,
        )
        _bounded_text(
            self.body,
            field_name="body",
            max_chars=_AGGREGATE_OUTPUT_MAX_CHARS,
        )
        if self.stage == "plan_review":
            if not isinstance(self.plan_verdict, str) or self.plan_verdict not in _PLAN_VERDICTS:
                raise ReviewContractError("The plan review verdict is unsupported.")
            if self.pr_verdict is not None or self.grade is not None:
                raise ReviewContractError("A plan review has a pull-request result field.")
            return
        if self.plan_verdict is not None:
            raise ReviewContractError("A pull-request review has a plan verdict.")
        if self.pr_verdict is not None:
            _bounded_text(self.pr_verdict, field_name="pr_verdict", max_chars=64)
        if self.grade is not None:
            _bounded_text(self.grade, field_name="grade", max_chars=32)

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one canonical review from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            stage=cast(str, data["stage"]),
            round_id=cast(str, data["round_id"]),
            source_digest=cast(str, data["source_digest"]),
            aggregator_session_id=cast(str, data["aggregator_session_id"]),
            body=cast(str, data["body"]),
            plan_verdict=cast(str | None, data["plan_verdict"]),
            pr_verdict=cast(str | None, data["pr_verdict"]),
            grade=cast(str | None, data["grade"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewSlotAttempt(_ReviewContract):
    """Record the attempt count for one reviewer slot."""

    slot_key: str
    attempt_count: int

    def __post_init__(self) -> None:
        """Validate the slot and attempt count."""
        _ReviewContract.__post_init__(self)
        _identifier(self.slot_key, field_name="slot_key", max_chars=64)
        _bounded_int(
            self.attempt_count,
            field_name="attempt_count",
            minimum=1,
            maximum=_MAX_ATTEMPTS,
        )

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one slot attempt from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            slot_key=cast(str, data["slot_key"]),
            attempt_count=cast(int, data["attempt_count"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewPanelProgress(_ReviewContract):
    """Record serializable panel progress for restart and recovery."""

    round_id: str
    phase: str
    next_slot_key: str | None
    completed_slot_keys: tuple[str, ...]
    slot_attempts: tuple[ReviewSlotAttempt, ...]
    aggregate_state: str
    deadline_epoch_seconds: int
    aggregator_attempt_count: int = 0
    terminal_state: str | None = None
    failure_class: str | None = None

    def __post_init__(self) -> None:
        """Validate panel progress without a live clock or coordinator state."""
        _ReviewContract.__post_init__(self)
        _identifier(self.round_id, field_name="round_id")
        _bounded_text(self.phase, field_name="phase", max_chars=32)
        if self.phase not in _PANEL_PHASES:
            raise ReviewContractError("The review panel phase is unsupported.")
        self._validate_slots()
        self._validate_state()
        self._validate_phase()

    def _validate_slots(self) -> None:
        """Validate the completed and attempted slot records."""
        _optional_identifier(self.next_slot_key, field_name="next_slot_key", max_chars=64)
        if type(self.completed_slot_keys) is not tuple or any(
            not isinstance(key, str) for key in self.completed_slot_keys
        ):
            raise ReviewContractError("The review panel completed slot list is invalid.")
        for key in self.completed_slot_keys:
            _identifier(key, field_name="completed_slot_key", max_chars=64)
        if len(self.completed_slot_keys) != len(set(self.completed_slot_keys)):
            raise ReviewContractError("The review panel completed slots are not unique.")
        if type(self.slot_attempts) is not tuple or any(
            not isinstance(attempt, ReviewSlotAttempt) for attempt in self.slot_attempts
        ):
            raise ReviewContractError("The review panel attempt list is invalid.")
        attempt_keys = [attempt.slot_key for attempt in self.slot_attempts]
        if len(attempt_keys) != len(set(attempt_keys)):
            raise ReviewContractError("The review panel attempt slots are not unique.")
        if not set(self.completed_slot_keys).issubset(attempt_keys):
            raise ReviewContractError("A completed review slot has no attempt record.")
        if len(self.completed_slot_keys) > REVIEW_PANEL_MAX_REVIEWERS:
            raise ReviewContractError("The review panel has too many completed slots.")
        if len(self.slot_attempts) > REVIEW_PANEL_MAX_REVIEWERS:
            raise ReviewContractError("The review panel has too many slot attempts.")

    def _validate_state(self) -> None:
        """Validate the aggregate, deadline, terminal, and failure fields."""
        _bounded_text(self.aggregate_state, field_name="aggregate_state", max_chars=32)
        if self.aggregate_state not in _AGGREGATE_STATES:
            raise ReviewContractError("The review panel aggregate state is unsupported.")
        _bounded_int(
            self.deadline_epoch_seconds,
            field_name="deadline_epoch_seconds",
            minimum=1,
            maximum=10_000_000_000,
        )
        _bounded_int(
            self.aggregator_attempt_count,
            field_name="aggregator_attempt_count",
            minimum=0,
            maximum=_MAX_ATTEMPTS,
        )
        if self.terminal_state is not None:
            _bounded_text(self.terminal_state, field_name="terminal_state", max_chars=32)
            if self.terminal_state not in _TERMINAL_STATES:
                raise ReviewContractError("The review panel terminal state is unsupported.")
        if self.failure_class is not None:
            _identifier(self.failure_class, field_name="failure_class", max_chars=64)
        if (
            self.aggregate_state == "pending"
            and self.aggregator_attempt_count != 0
            and self.phase != "cancelled"
        ):
            raise ReviewContractError("A pending aggregate has an aggregator attempt.")
        if self.aggregate_state != "pending" and self.aggregator_attempt_count < 1:
            raise ReviewContractError("A non-pending aggregate has no aggregator attempt.")
        if (
            self.aggregate_state in {"running", "complete", "failed"}
            and len(self.completed_slot_keys) < REVIEW_PANEL_MIN_REVIEWERS
        ):
            raise ReviewContractError("An aggregate is missing completed slots.")

    def _validate_phase(self) -> None:
        """Dispatch validation for one panel phase."""
        if self.phase == "reviewing":
            self._validate_reviewing()
        elif self.phase == "aggregating":
            self._validate_aggregating()
        elif self.phase == "complete":
            self._validate_complete()
        elif self.phase == "failed":
            self._validate_failed()
        else:
            self._validate_cancelled()

    def _validate_reviewing(self) -> None:
        """Validate a panel that still has reviewer work or is ready to aggregate."""
        if self.terminal_state is not None:
            raise ReviewContractError("A reviewing panel has a terminal state.")
        if self.aggregate_state != "pending":
            raise ReviewContractError("A reviewing panel has an invalid aggregate state.")
        if self.aggregator_attempt_count != 0:
            raise ReviewContractError("A reviewing panel has an aggregator attempt.")
        if self.next_slot_key is None:
            if len(self.completed_slot_keys) < REVIEW_PANEL_MIN_REVIEWERS:
                raise ReviewContractError("A ready reviewing panel is missing completed slots.")
            return
        if self.next_slot_key in self.completed_slot_keys:
            raise ReviewContractError("The next review slot is already complete.")

    def _validate_aggregating(self) -> None:
        """Validate a panel that is aggregating reviewer results."""
        if self.terminal_state is not None:
            raise ReviewContractError("An aggregating panel has a terminal state.")
        if self.aggregate_state != "running":
            raise ReviewContractError("An aggregating panel has an invalid aggregate state.")
        if len(self.completed_slot_keys) < REVIEW_PANEL_MIN_REVIEWERS:
            raise ReviewContractError("An aggregating panel is missing completed slots.")
        if self.aggregator_attempt_count < 1:
            raise ReviewContractError("An aggregating panel has no aggregator attempt.")
        if self.next_slot_key is not None:
            raise ReviewContractError("An aggregating panel has a next slot.")

    def _validate_complete(self) -> None:
        """Validate a complete panel and its publication state."""
        if self.terminal_state not in {None, "published"}:
            raise ReviewContractError("A complete panel has an invalid terminal state.")
        if self.aggregate_state != "complete":
            raise ReviewContractError("A complete panel has an invalid aggregate state.")
        if len(self.completed_slot_keys) < REVIEW_PANEL_MIN_REVIEWERS:
            raise ReviewContractError("A complete panel is missing completed slots.")
        if self.failure_class is not None:
            raise ReviewContractError("A complete panel has a failure class.")
        if self.aggregator_attempt_count < 1:
            raise ReviewContractError("A complete panel has no aggregator attempt.")
        if self.next_slot_key is not None:
            raise ReviewContractError("A complete panel has a next slot.")

    def _validate_failed(self) -> None:
        """Validate a failed panel."""
        if self.terminal_state != "failed":
            raise ReviewContractError("A failed panel has an invalid terminal state.")
        if self.aggregate_state not in {"pending", "failed"}:
            raise ReviewContractError("A failed panel has an invalid aggregate state.")
        if self.next_slot_key is not None:
            raise ReviewContractError("A failed panel has a next slot.")
        if self.failure_class is None:
            raise ReviewContractError("A failed panel has no failure class.")

    def _validate_cancelled(self) -> None:
        """Validate a cancelled panel."""
        if self.terminal_state != "cancelled":
            raise ReviewContractError("A cancelled panel has an invalid terminal state.")
        if self.aggregate_state not in {"pending", "failed"}:
            raise ReviewContractError("A cancelled panel has an invalid aggregate state.")
        if self.failure_class is not None:
            raise ReviewContractError("A cancelled panel has a failure class.")
        if self.next_slot_key is not None:
            raise ReviewContractError("A cancelled panel has a next slot.")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one panel progress record from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        completed_data = data["completed_slot_keys"]
        attempts_data = data["slot_attempts"]
        if not isinstance(completed_data, list) or not isinstance(attempts_data, list):
            raise ReviewContractError("The review panel progress lists are invalid.")
        return cls(
            round_id=cast(str, data["round_id"]),
            phase=cast(str, data["phase"]),
            next_slot_key=cast(str | None, data["next_slot_key"]),
            completed_slot_keys=tuple(cast(list[str], completed_data)),
            slot_attempts=tuple(ReviewSlotAttempt.from_dict(item) for item in attempts_data),
            aggregate_state=cast(str, data["aggregate_state"]),
            deadline_epoch_seconds=cast(int, data["deadline_epoch_seconds"]),
            aggregator_attempt_count=cast(int, data["aggregator_attempt_count"]),
            terminal_state=cast(str | None, data["terminal_state"]),
            failure_class=cast(str | None, data["failure_class"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewFileChange(_ReviewContract):
    """Describe one changed file in a review change set."""

    path: str
    status: str
    old_mode: str | None = None
    new_mode: str | None = None
    old_object_id: str | None = None
    new_object_id: str | None = None
    previous_path: str | None = None
    binary: bool = False
    submodule: bool = False

    def __post_init__(self) -> None:
        """Validate one file change and its rename or copy source."""
        _ReviewContract.__post_init__(self)
        _repo_path(self.path, field_name="path")
        _bounded_text(self.status, field_name="status", max_chars=32)
        if self.status not in _FILE_STATUSES:
            raise ReviewContractError("The review file status is unsupported.")
        _optional_mode(self.old_mode, field_name="old_mode")
        _optional_mode(self.new_mode, field_name="new_mode")
        _optional_git_object_id(self.old_object_id, field_name="old_object_id")
        _optional_git_object_id(self.new_object_id, field_name="new_object_id")
        if (
            self.old_object_id is not None
            and self.new_object_id is not None
            and len(self.old_object_id) != len(self.new_object_id)
        ):
            raise ReviewContractError("The review file object IDs have different lengths.")
        _optional_path(self.previous_path, field_name="previous_path")
        _exact_bool(self.binary, field_name="binary")
        _exact_bool(self.submodule, field_name="submodule")
        if self.status in {"renamed", "copied"}:
            if self.previous_path is None:
                raise ReviewContractError("A renamed or copied file has no previous path.")
            if self.old_object_id is None or self.new_object_id is None:
                raise ReviewContractError("A renamed or copied file has no paired object IDs.")
        elif self.previous_path is not None:
            raise ReviewContractError("A file change has an unexpected previous path.")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one file change from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            path=cast(str, data["path"]),
            status=cast(str, data["status"]),
            old_mode=cast(str | None, data["old_mode"]),
            new_mode=cast(str | None, data["new_mode"]),
            old_object_id=cast(str | None, data["old_object_id"]),
            new_object_id=cast(str | None, data["new_object_id"]),
            previous_path=cast(str | None, data["previous_path"]),
            binary=cast(bool, data["binary"]),
            submodule=cast(bool, data["submodule"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewChangeSet(_ReviewContract):
    """Describe a bounded pull-request change set for coverage decisions.

    Path uniqueness is byte-for-byte and case-sensitive. The contract keeps
    distinct POSIX paths distinct even when they differ only in case.
    """

    changes: tuple[ReviewFileChange, ...]
    patch_digest: str

    def __post_init__(self) -> None:
        """Validate the file list and patch digest."""
        _ReviewContract.__post_init__(self)
        if type(self.changes) is not tuple or len(self.changes) > _MAX_CHANGE_FILES:
            raise ReviewContractError("The review change set is too large.")
        if any(not isinstance(change, ReviewFileChange) for change in self.changes):
            raise ReviewContractError("The review change set has an invalid file change.")
        paths = [change.path for change in self.changes]
        if len(paths) != len(set(paths)):
            raise ReviewContractError("The review change set paths are not unique.")
        _sha256(self.patch_digest, field_name="patch_digest")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one change set from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        changes_data = data["changes"]
        if not isinstance(changes_data, list):
            raise ReviewContractError("The review change set file list is invalid.")
        return cls(
            changes=tuple(ReviewFileChange.from_dict(item) for item in changes_data),
            patch_digest=cast(str, data["patch_digest"]),
        )


@dataclass(frozen=True, slots=True)
class ReviewCoverageDecision(_ReviewContract):
    """Record review coverage without attestation or merge authority."""

    decision: str
    reason: str
    covered_content_digest: str

    def __post_init__(self) -> None:
        """Validate the coverage decision, reason, and content digest."""
        _ReviewContract.__post_init__(self)
        _bounded_text(self.decision, field_name="decision", max_chars=32)
        if self.decision not in _COVERAGE_DECISIONS:
            raise ReviewContractError("The review coverage decision is unsupported.")
        _bounded_text(
            self.reason,
            field_name="reason",
            max_chars=_AGGREGATE_REASON_MAX_CHARS,
        )
        _sha256(self.covered_content_digest, field_name="covered_content_digest")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one coverage decision from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            decision=cast(str, data["decision"]),
            reason=cast(str, data["reason"]),
            covered_content_digest=cast(str, data["covered_content_digest"]),
        )


def _bounded_path_tuple(
    value: object, *, field_name: str, max_items: int = _MAX_CHANGE_FILES
) -> tuple[str, ...]:
    """Return one bounded tuple of unique repository paths."""
    if type(value) is not tuple or len(value) > max_items:
        raise ReviewContractError(f"The review contract field '{field_name}' is invalid.")
    paths: list[str] = []
    for item in value:
        paths.append(_repo_path(item, field_name=field_name))
    if len(paths) != len(set(paths)):
        raise ReviewContractError(f"The review contract field '{field_name}' repeats a path.")
    return tuple(paths)


def _bounded_text_tuple(
    value: object, *, field_name: str, max_items: int = _MAX_CHANGE_FILES, max_chars: int = 256
) -> tuple[str, ...]:
    """Return one bounded tuple of unique identifiers."""
    if type(value) is not tuple or len(value) > max_items:
        raise ReviewContractError(f"The review contract field '{field_name}' is invalid.")
    items: list[str] = []
    for item in value:
        items.append(
            _bounded_text(item, field_name=field_name, max_chars=max_chars, allow_empty=True)
        )
    if len(items) != len(set(items)):
        raise ReviewContractError(f"The review contract field '{field_name}' repeats an item.")
    return tuple(items)


@dataclass(frozen=True, slots=True)
class ReviewCoverageSnapshot(_ReviewContract):
    """Capture one complete pull-request content snapshot for coverage.

    Object IDs identify source snapshots only. They are not review validity
    evidence. ``base_changed_paths`` is the base-side change set relative to
    the merge base. ``complete`` records whether every required capture read
    succeeded.
    """

    repository: str
    pr_number: int
    source: ReviewSourceSnapshot
    merge_base_object_id: str | None
    head_tree_object_id: str
    changes: ReviewChangeSet
    base_object_id: str | None
    base_changed_paths: tuple[str, ...]
    base_interaction_digest: str
    open_threads_digest: str
    complete: bool = True

    def __post_init__(self) -> None:
        """Validate one coverage snapshot."""
        _ReviewContract.__post_init__(self)
        _bounded_text(self.repository, field_name="repository", max_chars=256)
        _bounded_int(self.pr_number, field_name="pr_number", minimum=1, maximum=2_147_483_647)
        if not isinstance(self.source, ReviewSourceSnapshot):
            raise ReviewContractError("The coverage source snapshot is invalid.")
        if self.source.source_kind != "pull_request":
            raise ReviewContractError("The coverage snapshot is not for a pull request.")
        _optional_git_object_id(self.merge_base_object_id, field_name="merge_base_object_id")
        _git_object_id(self.head_tree_object_id, field_name="head_tree_object_id")
        if not isinstance(self.changes, ReviewChangeSet):
            raise ReviewContractError("The coverage change set is invalid.")
        _optional_git_object_id(self.base_object_id, field_name="base_object_id")
        _bounded_path_tuple(self.base_changed_paths, field_name="base_changed_paths")
        _sha256(self.base_interaction_digest, field_name="base_interaction_digest")
        _sha256(self.open_threads_digest, field_name="open_threads_digest")
        _exact_bool(self.complete, field_name="complete")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one coverage snapshot from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            repository=cast(str, data["repository"]),
            pr_number=cast(int, data["pr_number"]),
            source=ReviewSourceSnapshot.from_dict(data["source"]),
            merge_base_object_id=cast(str | None, data["merge_base_object_id"]),
            head_tree_object_id=cast(str, data["head_tree_object_id"]),
            changes=ReviewChangeSet.from_dict(data["changes"]),
            base_object_id=cast(str | None, data["base_object_id"]),
            base_changed_paths=_path_tuple_from_json(data["base_changed_paths"]),
            base_interaction_digest=cast(str, data["base_interaction_digest"]),
            open_threads_digest=cast(str, data["open_threads_digest"]),
            complete=cast(bool, data["complete"]),
        )


def _path_tuple_from_json(value: object) -> tuple[str, ...]:
    """Decode one JSON list of paths into a tuple."""
    if not isinstance(value, list):
        raise ReviewContractError("The review contract path list is invalid.")
    return tuple(cast(str, item) for item in value)


@dataclass(frozen=True, slots=True)
class ReviewCoverageRecord(_ReviewContract):
    """Store the content that one canonical review covered.

    The record holds coverage metadata and structured change records only. It
    holds no review body, prompt, patch text, or secret.
    """

    repository: str
    pr_number: int
    content_digest: str
    base_interaction_digest: str
    base_object_id: str | None
    head_tree_object_id: str
    changes: ReviewChangeSet
    covered_paths: tuple[str, ...]
    decision: str
    reason: str
    backend: str
    canonical_publication_id: str
    canonical_round_id: str
    canonical_source_digest: str
    open_finding_ids: tuple[str, ...]
    created_at: str
    updated_at: str

    def __post_init__(self) -> None:
        """Validate one coverage record."""
        _ReviewContract.__post_init__(self)
        _bounded_text(self.repository, field_name="repository", max_chars=256)
        _bounded_int(self.pr_number, field_name="pr_number", minimum=1, maximum=2_147_483_647)
        _sha256(self.content_digest, field_name="content_digest")
        _sha256(self.base_interaction_digest, field_name="base_interaction_digest")
        _optional_git_object_id(self.base_object_id, field_name="base_object_id")
        _git_object_id(self.head_tree_object_id, field_name="head_tree_object_id")
        if not isinstance(self.changes, ReviewChangeSet):
            raise ReviewContractError("The coverage record change set is invalid.")
        _bounded_path_tuple(self.covered_paths, field_name="covered_paths")
        _bounded_text(self.decision, field_name="decision", max_chars=32)
        if self.decision not in _COVERAGE_DECISIONS:
            raise ReviewContractError("The coverage record decision is unsupported.")
        _bounded_text(self.reason, field_name="reason", max_chars=_AGGREGATE_REASON_MAX_CHARS)
        _bounded_text(self.backend, field_name="backend", max_chars=64)
        _bounded_text(
            self.canonical_publication_id,
            field_name="canonical_publication_id",
            max_chars=256,
        )
        _identifier(self.canonical_round_id, field_name="canonical_round_id")
        _sha256(self.canonical_source_digest, field_name="canonical_source_digest")
        _bounded_text_tuple(self.open_finding_ids, field_name="open_finding_ids")
        _bounded_text(self.created_at, field_name="created_at", max_chars=64)
        _bounded_text(self.updated_at, field_name="updated_at", max_chars=64)

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one coverage record from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            repository=cast(str, data["repository"]),
            pr_number=cast(int, data["pr_number"]),
            content_digest=cast(str, data["content_digest"]),
            base_interaction_digest=cast(str, data["base_interaction_digest"]),
            base_object_id=cast(str | None, data["base_object_id"]),
            head_tree_object_id=cast(str, data["head_tree_object_id"]),
            changes=ReviewChangeSet.from_dict(data["changes"]),
            covered_paths=_path_tuple_from_json(data["covered_paths"]),
            decision=cast(str, data["decision"]),
            reason=cast(str, data["reason"]),
            backend=cast(str, data["backend"]),
            canonical_publication_id=cast(str, data["canonical_publication_id"]),
            canonical_round_id=cast(str, data["canonical_round_id"]),
            canonical_source_digest=cast(str, data["canonical_source_digest"]),
            open_finding_ids=_path_tuple_from_json(data["open_finding_ids"]),
            created_at=cast(str, data["created_at"]),
            updated_at=cast(str, data["updated_at"]),
        )


@dataclass(frozen=True, slots=True)
class CanonicalReviewReceipt(_ReviewContract):
    """Identify one readable canonical review publication."""

    backend: str
    publication_id: str
    round_id: str
    source_digest: str
    readable: bool = True

    def __post_init__(self) -> None:
        """Validate one canonical review receipt."""
        _ReviewContract.__post_init__(self)
        _bounded_text(self.backend, field_name="backend", max_chars=64)
        _bounded_text(self.publication_id, field_name="publication_id", max_chars=256)
        _identifier(self.round_id, field_name="round_id")
        _sha256(self.source_digest, field_name="source_digest")
        _exact_bool(self.readable, field_name="readable")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one canonical review receipt from exact JSON data."""
        data = _contract_fields(cls, payload)
        return cls(
            backend=cast(str, data["backend"]),
            publication_id=cast(str, data["publication_id"]),
            round_id=cast(str, data["round_id"]),
            source_digest=cast(str, data["source_digest"]),
            readable=cast(bool, data["readable"]),
        )


@dataclass(frozen=True, slots=True)
class StageRequest(_ReviewContract):
    """Carry one transport-neutral stage request.

    The payload is stored deep-frozen so the frozen value cannot be mutated
    after construction. ``to_dict`` still returns plain JSON-compatible data.
    """

    request_id: str
    stage: str
    payload: Mapping[str, object]

    def __post_init__(self) -> None:
        """Validate and canonicalize the request envelope."""
        _ReviewContract.__post_init__(self)
        _identifier(self.request_id, field_name="request_id")
        _bounded_text(self.stage, field_name="stage", max_chars=64)
        if _STAGE_RE.fullmatch(self.stage) is None:
            raise ReviewContractError("The stage request name is invalid.")
        if not isinstance(self.payload, Mapping):
            raise ReviewContractError("The stage request payload is not a mapping.")
        object.__setattr__(self, "payload", _freeze_value(_canonical_mapping(self.payload)))

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one stage request from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            request_id=cast(str, data["request_id"]),
            stage=cast(str, data["stage"]),
            payload=cast(Mapping[str, object], data["payload"]),
        )


@dataclass(frozen=True, slots=True)
class StageResult(_ReviewContract):
    """Carry one transport-neutral stage result.

    The payload is stored deep-frozen so the frozen value cannot be mutated
    after construction. ``to_dict`` still returns plain JSON-compatible data.
    """

    request_id: str
    stage: str
    status: str
    payload: Mapping[str, object]
    failure_class: str | None = None

    def __post_init__(self) -> None:
        """Validate and canonicalize the result envelope."""
        _ReviewContract.__post_init__(self)
        _identifier(self.request_id, field_name="request_id")
        _bounded_text(self.stage, field_name="stage", max_chars=64)
        if _STAGE_RE.fullmatch(self.stage) is None:
            raise ReviewContractError("The stage result name is invalid.")
        _bounded_text(self.status, field_name="status", max_chars=32)
        if self.status not in _STAGE_STATUSES:
            raise ReviewContractError("The stage result status is unsupported.")
        if not isinstance(self.payload, Mapping):
            raise ReviewContractError("The stage result payload is not a mapping.")
        object.__setattr__(self, "payload", _freeze_value(_canonical_mapping(self.payload)))
        if self.status == "failed":
            if self.failure_class is None:
                raise ReviewContractError("A failed stage result has no failure class.")
            _identifier(self.failure_class, field_name="failure_class", max_chars=64)
        elif self.failure_class is not None:
            raise ReviewContractError("A successful stage result has a failure class.")

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Decode one stage result from exact JSON-compatible data."""
        data = _contract_fields(cls, payload)
        return cls(
            request_id=cast(str, data["request_id"]),
            stage=cast(str, data["stage"]),
            status=cast(str, data["status"]),
            payload=cast(Mapping[str, object], data["payload"]),
            failure_class=cast(str | None, data["failure_class"]),
        )


class ReviewAgentExecutor(Protocol):
    """Run one participant or aggregation agent request."""

    def run_participant(
        self,
        request: ParticipantReviewRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> ParticipantReviewResult:
        """Run one participant review."""
        ...

    def run_aggregation(
        self,
        request: AggregationRequest,
        *,
        deadline_epoch_seconds: int,
    ) -> str:
        """Run one aggregation review and return its raw text."""
        ...


class ReviewSourceCapture(Protocol):
    """Capture one stable review source without publishing it."""

    def capture_plan(self, *, plan_revision: int, snapshot_id: str) -> ReviewSourceSnapshot:
        """Capture one canonical plan revision."""
        ...

    def capture_pull_request(
        self,
        *,
        base_object_id: str,
        head_object_id: str,
        snapshot_id: str,
    ) -> ReviewSourceSnapshot:
        """Capture one pull-request source snapshot."""
        ...

    def capture_change_set(
        self,
        *,
        base_object_id: str,
        head_object_id: str,
    ) -> ReviewChangeSet:
        """Capture one pull-request change set."""
        ...


class ReviewGitHubReader(Protocol):
    """Read GitHub review state for the host."""

    def read_open_review_thread_ids(
        self,
        *,
        repository: str,
        pull_request_number: int,
    ) -> tuple[str, ...]:
        """Return the current open review thread identities."""
        ...


class ReviewPublisher(Protocol):
    """Publish one canonical review and change threads for the host."""

    def publish_canonical_review(self, review: CanonicalReview) -> str:
        """Publish one canonical review and return its publication identity."""
        ...

    def resolve_review_threads(self, thread_ids: tuple[str, ...]) -> None:
        """Resolve the selected review threads."""
        ...


class ReviewJournal(Protocol):
    """Store and recover serializable panel progress."""

    def load_panel_progress(self, round_id: str) -> ReviewPanelProgress | None:
        """Return one stored panel progress record."""
        ...

    def save_panel_progress(self, progress: ReviewPanelProgress) -> None:
        """Store one panel progress record."""
        ...

    def delete_panel_progress(self, round_id: str) -> None:
        """Delete one panel progress record."""
        ...

    def load_participant_results(self, round_id: str) -> tuple[ParticipantReviewResult, ...]:
        """Return the completed participant results for one round."""
        ...

    def save_participant_result(self, result: ParticipantReviewResult) -> None:
        """Store one participant result for round recovery."""
        ...

    def delete_participant_results(self, round_id: str) -> None:
        """Delete the participant results for one round."""
        ...


class ReviewClock(Protocol):
    """Provide the host clock for one panel round."""

    def now_epoch_seconds(self) -> int:
        """Return the current epoch time in seconds."""
        ...


class ReviewDeadline(Protocol):
    """Calculate the remaining time for one panel round."""

    def remaining_seconds(self, deadline_epoch_seconds: int) -> int:
        """Return the nonnegative remaining seconds."""
        ...


class ReviewCancellation(Protocol):
    """Report cancellation for one panel round."""

    def is_cancelled(self, round_id: str) -> bool:
        """Return True when the round must stop."""
        ...


__all__ = [
    "REVIEW_CONTRACT_SCHEMA_VERSION",
    "AggregationRequest",
    "CanonicalReview",
    "ParticipantReviewRequest",
    "ParticipantReviewResult",
    "ReviewAgentExecutor",
    "ReviewCancellation",
    "ReviewChangeSet",
    "ReviewClock",
    "ReviewContractError",
    "ReviewCoverageDecision",
    "ReviewDeadline",
    "ReviewFileChange",
    "ReviewGitHubReader",
    "ReviewJournal",
    "ReviewPanelPolicy",
    "ReviewPanelProgress",
    "ReviewPublisher",
    "ReviewSlotAttempt",
    "ReviewSourceCapture",
    "ReviewSourceSnapshot",
    "ReviewerSlot",
    "StageRequest",
    "StageResult",
]
