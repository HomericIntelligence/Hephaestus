"""Pure state transitions for one sequential independent-review panel.

The controller owns only scheduling state. It does not call an agent, read
GitHub, publish a review, or parse reviewer prose. The host supplies each job
to its executor and returns one bounded result.

The controller keeps each reviewer in a separate session slot. It starts the
aggregation session only after every reviewer completes. A failed reviewer
retries alone. A failed aggregator retries without a second reviewer pass.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final, Self, cast
from uuid import uuid4

from hephaestus.automation.review_contracts import (
    AggregationRequest,
    CanonicalReview,
    ParticipantReviewRequest,
    ParticipantReviewResult,
    ReviewContractError,
    ReviewerSlot,
    ReviewPanelPolicy,
    ReviewPanelProgress,
    ReviewSlotAttempt,
    ReviewSourceSnapshot,
)

REVIEW_PANEL_STATE_SCHEMA_VERSION: Final[int] = 2

_TERMINAL_PHASES: Final[frozenset[str]] = frozenset({"complete", "failed", "cancelled"})
_FAILURE_CLASS_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}\Z")
_SESSION_EPOCH_PATTERN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9._-]+\Z")
_STATE_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "schema_version",
        "round_id",
        "session_epoch",
        "policy",
        "source",
        "context",
        "progress",
        "participants",
        "canonical_review",
    }
)


class ReviewPanelError(ValueError):
    """Base error for an invalid review-panel transition or state."""


class ReviewPanelDeadlineError(ReviewPanelError):
    """The review panel has no remaining time for another job."""


@dataclass(frozen=True, slots=True)
class ReviewPanelJob:
    """Bind one panel request to its session key and absolute deadline."""

    request: ParticipantReviewRequest | AggregationRequest
    session_key: str
    deadline_epoch_seconds: int

    def __post_init__(self) -> None:
        """Validate the job request, session key, and deadline."""
        if not isinstance(self.request, (ParticipantReviewRequest, AggregationRequest)):
            raise ReviewPanelError("The review panel job request is invalid.")
        expected_session_key = (
            self.request.session_id
            if isinstance(self.request, ParticipantReviewRequest)
            else self.request.aggregator_session_id
        )
        if not isinstance(self.session_key, str) or self.session_key != expected_session_key:
            raise ReviewPanelError("The review panel job session key does not match its request.")
        if type(self.deadline_epoch_seconds) is not int or self.deadline_epoch_seconds < 1:
            raise ReviewPanelError("The review panel job deadline is invalid.")


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewPanel:
    """Hold one immutable, serializable sequential review round.

    Use :meth:`start` to create a round, :meth:`next_job` to get the next
    participant or aggregation request, and the accept methods to advance the
    state. Every transition returns a new value. A caller can store
    :meth:`to_dict` and restore it with :meth:`from_dict` or :meth:`resume`.
    """

    round_id: str
    session_epoch: str
    policy: ReviewPanelPolicy
    source: ReviewSourceSnapshot
    context: str
    progress: ReviewPanelProgress
    participants: tuple[ParticipantReviewResult, ...]
    canonical_review: CanonicalReview | None
    schema_version: int = REVIEW_PANEL_STATE_SCHEMA_VERSION

    @property
    def aggregator_attempt_count(self) -> int:
        """Return the persisted aggregation attempt count."""
        return self.progress.aggregator_attempt_count

    def __post_init__(self) -> None:
        """Validate all cross-field state invariants."""
        self._validate_identity()
        self._validate_participants()
        self._validate_phase()
        self._validate_canonical()

    def _validate_identity(self) -> None:
        """Validate the schema, value types, and source context."""
        if self.schema_version != REVIEW_PANEL_STATE_SCHEMA_VERSION:
            raise ReviewPanelError("The review panel state schema version is unsupported.")
        if not isinstance(self.policy, ReviewPanelPolicy):
            raise ReviewPanelError("The review panel policy is invalid.")
        if not isinstance(self.session_epoch, str) or not _SESSION_EPOCH_PATTERN.fullmatch(
            self.session_epoch
        ):
            raise ReviewPanelError("The review panel session epoch is invalid.")
        if not isinstance(self.source, ReviewSourceSnapshot):
            raise ReviewPanelError("The review panel source is invalid.")
        if not isinstance(self.progress, ReviewPanelProgress):
            raise ReviewPanelError("The review panel progress is invalid.")
        if type(self.participants) is not tuple or any(
            not isinstance(result, ParticipantReviewResult) for result in self.participants
        ):
            raise ReviewPanelError("The review panel participant results are invalid.")
        if self.canonical_review is not None and not isinstance(
            self.canonical_review, CanonicalReview
        ):
            raise ReviewPanelError("The review panel canonical review is invalid.")
        if self.progress.round_id != self.round_id:
            raise ReviewPanelError("The review panel progress round does not match.")
        try:
            for slot in self.policy.reviewers:
                ParticipantReviewRequest(
                    round_id=self.round_id,
                    slot=slot,
                    source=self.source,
                    session_id=self.reviewer_session_key(slot.slot_key),
                    context=self.context,
                )
        except ReviewContractError as exc:
            raise ReviewPanelError(str(exc)) from exc

    def _validate_participants(self) -> None:
        """Validate the participant set and its attempt records."""
        slot_keys = [slot.slot_key for slot in self.policy.reviewers]
        completed_keys = self.progress.completed_slot_keys
        if len(self.participants) != len(completed_keys):
            raise ReviewPanelError("The review panel participant count is inconsistent.")
        if tuple(result.slot_key for result in self.participants) != completed_keys:
            raise ReviewPanelError("The review panel participant order is inconsistent.")
        if len(set(completed_keys)) != len(completed_keys):
            raise ReviewPanelError("The review panel completed slots are not unique.")
        if any(key not in slot_keys for key in completed_keys):
            raise ReviewPanelError("A completed review slot is not in the panel policy.")
        if any(
            result.round_id != self.round_id
            or result.source_digest != self.source.content_digest
            or result.completion_state != "completed"
            for result in self.participants
        ):
            raise ReviewPanelError("A completed participant result does not match the round.")
        session_ids = [result.session_id for result in self.participants]
        if len(session_ids) != len(set(session_ids)):
            raise ReviewPanelError("The review panel participant sessions are not distinct.")
        if self.aggregator_session_key() in session_ids:
            raise ReviewPanelError("A participant session is the aggregator session.")
        for result in self.participants:
            if result.session_id != self.reviewer_session_key(result.slot_key):
                raise ReviewPanelError("A participant session does not match its slot.")
        self._validate_attempt_records(slot_keys=slot_keys, completed_keys=completed_keys)

    def _validate_attempt_records(
        self, *, slot_keys: list[str], completed_keys: tuple[str, ...]
    ) -> None:
        """Validate attempt records against policy and completion state."""
        attempt_keys = [attempt.slot_key for attempt in self.progress.slot_attempts]
        if any(key not in slot_keys for key in attempt_keys):
            raise ReviewPanelError("A review attempt slot is not in the panel policy.")
        if any(key not in attempt_keys for key in completed_keys):
            raise ReviewPanelError("A completed review slot has no attempt record.")
        max_review_attempts = self.policy.reviewer_retry_max + 1
        if any(
            attempt.attempt_count > max_review_attempts for attempt in self.progress.slot_attempts
        ):
            raise ReviewPanelError("A reviewer attempt count exceeds the policy bound.")

    def _validate_phase(self) -> None:
        """Dispatch the phase-specific progress checks."""
        phase = self.progress.phase
        if phase == "reviewing":
            self._validate_reviewing()
        elif phase == "aggregating":
            self._validate_aggregating()
        elif phase == "complete":
            self._validate_complete()
        elif phase == "failed":
            self._validate_failed()
        elif phase == "cancelled":
            self._validate_cancelled()
        else:
            raise ReviewPanelError("The review panel phase is unsupported.")

    def _validate_reviewing(self) -> None:
        """Validate one active reviewer phase."""
        slot_keys = [slot.slot_key for slot in self.policy.reviewers]
        completed_keys = self.progress.completed_slot_keys
        if self.progress.terminal_state is not None:
            raise ReviewPanelError("A reviewing panel has a terminal state.")
        if self.progress.aggregate_state != "pending":
            raise ReviewPanelError("A reviewing panel has an invalid aggregate state.")
        if self.progress.next_slot_key is None:
            raise ReviewPanelError("A reviewing panel has no next slot.")
        if self.progress.next_slot_key not in slot_keys:
            raise ReviewPanelError("The next review slot is not in the panel policy.")
        if self.progress.next_slot_key in completed_keys:
            raise ReviewPanelError("The next review slot is already complete.")
        if self.progress.next_slot_key not in {
            attempt.slot_key for attempt in self.progress.slot_attempts
        }:
            raise ReviewPanelError("The next review slot has no attempt record.")
        if self.aggregator_attempt_count != 0:
            raise ReviewPanelError("A reviewing panel has an aggregator attempt.")
        if self.canonical_review is not None:
            raise ReviewPanelError("A reviewing panel has a canonical review.")

    def _validate_aggregating(self) -> None:
        """Validate one active aggregation phase."""
        if self.progress.terminal_state is not None:
            raise ReviewPanelError("An aggregating panel has a terminal state.")
        if self.progress.aggregate_state != "running":
            raise ReviewPanelError("An aggregating panel has an invalid aggregate state.")
        if self.progress.next_slot_key is not None:
            raise ReviewPanelError("An aggregating panel has a next review slot.")
        if set(self.progress.completed_slot_keys) != {
            slot.slot_key for slot in self.policy.reviewers
        }:
            raise ReviewPanelError("An aggregating panel is missing a reviewer.")
        if self.aggregator_attempt_count < 1:
            raise ReviewPanelError("An aggregating panel has no aggregator attempt.")
        if self.canonical_review is not None:
            raise ReviewPanelError("An aggregating panel has a canonical review.")

    def _validate_complete(self) -> None:
        """Validate one completed review round."""
        if self.progress.terminal_state not in {None, "published"}:
            raise ReviewPanelError("A complete panel has an invalid terminal state.")
        if self.progress.aggregate_state != "complete":
            raise ReviewPanelError("A complete panel has an invalid aggregate state.")
        if self.progress.next_slot_key is not None:
            raise ReviewPanelError("A complete panel has a next review slot.")
        if set(self.progress.completed_slot_keys) != {
            slot.slot_key for slot in self.policy.reviewers
        }:
            raise ReviewPanelError("A complete panel is missing a reviewer.")
        if self.aggregator_attempt_count < 1:
            raise ReviewPanelError("A complete panel has no aggregator attempt.")
        if self.canonical_review is None:
            raise ReviewPanelError("A complete panel has no canonical review.")

    def _validate_failed(self) -> None:
        """Validate one failed terminal round."""
        if self.progress.terminal_state != "failed":
            raise ReviewPanelError("A failed panel has an invalid terminal state.")
        if self.progress.next_slot_key is not None:
            raise ReviewPanelError("A failed panel has a next review slot.")
        if self.progress.aggregate_state not in {"pending", "failed"}:
            raise ReviewPanelError("A failed panel has an invalid aggregate state.")
        if self.progress.failure_class is None:
            raise ReviewPanelError("A failed panel has no failure class.")
        if self.canonical_review is not None:
            raise ReviewPanelError("A failed panel has a canonical review.")

    def _validate_cancelled(self) -> None:
        """Validate one cancelled terminal round."""
        if self.progress.terminal_state != "cancelled":
            raise ReviewPanelError("A cancelled panel has an invalid terminal state.")
        if self.progress.next_slot_key is not None:
            raise ReviewPanelError("A cancelled panel has a next review slot.")
        if self.progress.aggregate_state not in {"pending", "failed"}:
            raise ReviewPanelError("A cancelled panel has an invalid aggregate state.")
        if self.canonical_review is not None:
            raise ReviewPanelError("A cancelled panel has a canonical review.")

    def _validate_canonical(self) -> None:
        """Validate the aggregate result and its attempt bound."""
        max_aggregator_attempts = self.policy.aggregator_retry_max + 1
        if not 0 <= self.aggregator_attempt_count <= max_aggregator_attempts:
            raise ReviewPanelError("The review panel aggregator attempt count is outside bounds.")
        if self.canonical_review is None:
            return
        expected_stage = "plan_review" if self.source.source_kind == "plan" else "pr_review"
        if self.canonical_review.stage != expected_stage:
            raise ReviewPanelError("The canonical review stage does not match the source.")
        if (
            self.canonical_review.round_id != self.round_id
            or self.canonical_review.source_digest != self.source.content_digest
            or self.canonical_review.aggregator_session_id != self.aggregator_session_key()
        ):
            raise ReviewPanelError("The canonical review does not match the round.")
        if len(self.canonical_review.body) > self.policy.aggregate_output_max_chars:
            raise ReviewPanelError("The canonical review is too large for the panel policy.")

    @classmethod
    def start(
        cls,
        *,
        round_id: str,
        policy: ReviewPanelPolicy,
        source: ReviewSourceSnapshot,
        context: str,
        now_epoch_seconds: int,
        session_epoch: str | None = None,
    ) -> Self:
        """Start one round at its first reviewer slot.

        A fresh round gets a new session epoch, so a cleared journal never
        reuses an earlier provider conversation. A caller can pass an explicit
        epoch for a deterministic test.
        """
        now = _require_epoch(now_epoch_seconds)
        first = policy.reviewers[0]
        try:
            progress = ReviewPanelProgress(
                round_id=round_id,
                phase="reviewing",
                next_slot_key=first.slot_key,
                completed_slot_keys=(),
                slot_attempts=(ReviewSlotAttempt(slot_key=first.slot_key, attempt_count=1),),
                aggregate_state="pending",
                deadline_epoch_seconds=now + policy.round_deadline_seconds,
            )
            if session_epoch is not None and (
                not isinstance(session_epoch, str)
                or not _SESSION_EPOCH_PATTERN.fullmatch(session_epoch)
            ):
                raise ReviewPanelError("The review panel session epoch is invalid.")
            return cls(
                round_id=round_id,
                session_epoch=session_epoch or uuid4().hex,
                policy=policy,
                source=source,
                context=context,
                progress=progress,
                participants=(),
                canonical_review=None,
            )
        except ReviewContractError as exc:
            raise ReviewPanelError(str(exc)) from exc

    def next_job(self, *, now_epoch_seconds: int) -> ReviewPanelJob | None:
        """Return the next reviewer or aggregation job, or None when terminal."""
        now = _require_epoch(now_epoch_seconds)
        if self.progress.phase in _TERMINAL_PHASES:
            return None
        if now >= self.progress.deadline_epoch_seconds:
            raise ReviewPanelDeadlineError("The review panel deadline has expired.")
        if self.progress.phase == "reviewing":
            slot_key = self.progress.next_slot_key
            if slot_key is None:
                raise ReviewPanelError("A reviewing panel has no next slot.")
            slot = self._slot(slot_key)
            session_key = self.reviewer_session_key(slot_key)
            participant_request = ParticipantReviewRequest(
                round_id=self.round_id,
                slot=slot,
                source=self.source,
                session_id=session_key,
                context=self.context,
            )
            return ReviewPanelJob(
                request=participant_request,
                session_key=session_key,
                deadline_epoch_seconds=self.progress.deadline_epoch_seconds,
            )
        if self.progress.phase == "aggregating":
            input_chars = len(self.context) + sum(
                len(result.raw_text) for result in self.participants
            )
            if input_chars > self.policy.aggregate_input_max_chars:
                raise ReviewPanelError("The aggregation input is too large for the panel policy.")
            aggregation_request = AggregationRequest(
                round_id=self.round_id,
                source=self.source,
                participants=self.participants,
                aggregator_session_id=self.aggregator_session_key(),
                context=self.context,
            )
            return ReviewPanelJob(
                request=aggregation_request,
                session_key=self.aggregator_session_key(),
                deadline_epoch_seconds=self.progress.deadline_epoch_seconds,
            )
        raise ReviewPanelError("The review panel has no job for its current phase.")

    def accept_participant(self, result: ParticipantReviewResult) -> ReviewPanel:
        """Accept one completed reviewer and advance to the next slot."""
        if self.progress.phase != "reviewing":
            raise ReviewPanelError("The review panel is not accepting participant results.")
        if not isinstance(result, ParticipantReviewResult):
            raise ReviewPanelError("The review panel participant result is invalid.")
        if result.slot_key != self.progress.next_slot_key:
            raise ReviewPanelError("The participant result is for a different review slot.")
        if result.round_id != self.round_id or result.source_digest != self.source.content_digest:
            raise ReviewPanelError("The participant result does not match the review round.")
        if result.completion_state != "completed":
            raise ReviewPanelError("The participant review did not complete.")
        if len(result.raw_text) > self.policy.participant_output_max_chars:
            raise ReviewPanelError("The participant review is too large for the panel policy.")
        if result.slot_key in self.progress.completed_slot_keys:
            raise ReviewPanelError("The participant review slot is already complete.")
        if result.session_id != self.reviewer_session_key(result.slot_key):
            raise ReviewPanelError("The participant result session does not match its slot.")

        participants = (*self.participants, result)
        completed_keys = (*self.progress.completed_slot_keys, result.slot_key)
        remaining = [slot for slot in self.policy.reviewers if slot.slot_key not in completed_keys]
        if remaining:
            next_slot_key = remaining[0].slot_key
            attempts = _with_attempt(self.progress.slot_attempts, next_slot_key, 1)
            progress = replace(
                self.progress,
                phase="reviewing",
                next_slot_key=next_slot_key,
                completed_slot_keys=completed_keys,
                slot_attempts=attempts,
                aggregate_state="pending",
                aggregator_attempt_count=0,
                terminal_state=None,
                failure_class=None,
            )
        else:
            progress = replace(
                self.progress,
                phase="aggregating",
                next_slot_key=None,
                completed_slot_keys=completed_keys,
                aggregate_state="running",
                aggregator_attempt_count=1,
                terminal_state=None,
                failure_class=None,
            )
        return replace(
            self,
            progress=progress,
            participants=participants,
            canonical_review=None,
        )

    def record_reviewer_failure(
        self,
        *,
        slot_key: str,
        failure_class: str,
        retryable: bool,
        now_epoch_seconds: int,
    ) -> ReviewPanel:
        """Record one reviewer failure and retry that slot when allowed."""
        if self.progress.phase != "reviewing":
            raise ReviewPanelError("The review panel is not reviewing.")
        if slot_key != self.progress.next_slot_key:
            raise ReviewPanelError("The failed review slot is not the current slot.")
        failure = _validated_failure_class(failure_class)
        can_retry = _validated_retryable(retryable)
        now = _require_epoch(now_epoch_seconds)
        if now >= self.progress.deadline_epoch_seconds:
            return self._fail("deadline_exceeded", aggregate_state="pending")
        attempt = self.attempt_count(slot_key)
        if can_retry and attempt <= self.policy.reviewer_retry_max:
            attempts = _with_attempt(self.progress.slot_attempts, slot_key, attempt + 1)
            progress = replace(
                self.progress,
                slot_attempts=attempts,
                failure_class=failure,
            )
            return replace(self, progress=progress)
        return self._fail(failure, aggregate_state="pending")

    def record_aggregator_failure(
        self,
        *,
        failure_class: str,
        retryable: bool,
        now_epoch_seconds: int,
    ) -> ReviewPanel:
        """Record one aggregation failure and retry it when allowed."""
        if self.progress.phase != "aggregating" or self.progress.aggregate_state != "running":
            raise ReviewPanelError("The review panel is not aggregating.")
        failure = _validated_failure_class(failure_class)
        can_retry = _validated_retryable(retryable)
        now = _require_epoch(now_epoch_seconds)
        if now >= self.progress.deadline_epoch_seconds:
            return self._fail("deadline_exceeded", aggregate_state="failed")
        if can_retry and self.progress.aggregator_attempt_count <= self.policy.aggregator_retry_max:
            progress = replace(
                self.progress,
                aggregate_state="running",
                failure_class=failure,
                aggregator_attempt_count=self.progress.aggregator_attempt_count + 1,
            )
            return replace(self, progress=progress)
        return self._fail(failure, aggregate_state="failed")

    def cancel(self) -> ReviewPanel:
        """Cancel this round without a canonical review."""
        if self.progress.phase in _TERMINAL_PHASES:
            raise ReviewPanelError("The review panel round is already terminal.")
        aggregate_state = "pending"
        progress = replace(
            self.progress,
            phase="cancelled",
            next_slot_key=None,
            aggregate_state=aggregate_state,
            terminal_state="cancelled",
            failure_class=None,
        )
        return replace(self, progress=progress, canonical_review=None)

    def accept_aggregate(self, review: CanonicalReview) -> ReviewPanel:
        """Accept the one completed aggregate and charge the round."""
        if self.progress.phase != "aggregating":
            raise ReviewPanelError("The review panel is not accepting an aggregate.")
        if not isinstance(review, CanonicalReview):
            raise ReviewPanelError("The canonical review is invalid.")
        if (
            review.round_id != self.round_id
            or review.source_digest != self.source.content_digest
            or review.aggregator_session_id != self.aggregator_session_key()
        ):
            raise ReviewPanelError("The canonical review does not match the review round.")
        expected_stage = "plan_review" if self.source.source_kind == "plan" else "pr_review"
        if review.stage != expected_stage:
            raise ReviewPanelError("The canonical review stage does not match the source.")
        if len(review.body) > self.policy.aggregate_output_max_chars:
            raise ReviewPanelError("The canonical review is too large for the panel policy.")
        progress = replace(
            self.progress,
            phase="complete",
            next_slot_key=None,
            aggregate_state="complete",
            terminal_state=None,
            failure_class=None,
        )
        return replace(self, progress=progress, canonical_review=review)

    @property
    def completed_round(self) -> CanonicalReview | None:
        """Return the canonical review only after a completed aggregate."""
        if self.progress.phase != "complete":
            return None
        return self.canonical_review

    def reviewer_session_key(self, slot_key: str) -> str:
        """Return the stable session key for one reviewer slot.

        The round ID comes from the pull request, head, and scope, so a fresh
        journal for the same review keeps the same round ID. The epoch is part
        of that segment, so a new journal starts a new conversation without
        changing the key shape.
        """
        slot = self._slot(slot_key)
        return f"review-panel:{self.round_id}.{self.session_epoch}:reviewer:{slot.slot_key}"

    def aggregator_session_key(self) -> str:
        """Return the stable session key for the aggregator."""
        return f"review-panel:{self.round_id}.{self.session_epoch}:aggregator"

    def attempt_count(self, slot_key: str) -> int:
        """Return the recorded attempt count for one reviewer slot."""
        self._slot(slot_key)
        for attempt in self.progress.slot_attempts:
            if attempt.slot_key == slot_key:
                return attempt.attempt_count
        raise ReviewPanelError("The review slot has no attempt record.")

    def to_dict(self) -> dict[str, object]:
        """Return one JSON-compatible state mapping."""
        return {
            "schema_version": self.schema_version,
            "round_id": self.round_id,
            "session_epoch": self.session_epoch,
            "policy": self.policy.to_dict(),
            "source": self.source.to_dict(),
            "context": self.context,
            "progress": self.progress.to_dict(),
            "participants": [result.to_dict() for result in self.participants],
            "canonical_review": (
                None if self.canonical_review is None else self.canonical_review.to_dict()
            ),
        }

    @classmethod
    def from_dict(cls, payload: object) -> Self:
        """Restore one state mapping with exact field and version checks."""
        state = _mapping(payload, "The review panel state is not a mapping.")
        if set(state) != _STATE_FIELDS:
            raise ReviewPanelError("The review panel state fields do not match the schema.")
        version = _integer(
            state["schema_version"],
            "The review panel state version is invalid.",
        )
        if version != REVIEW_PANEL_STATE_SCHEMA_VERSION:
            raise ReviewPanelError("The review panel state schema version is unsupported.")
        canonical_data = state["canonical_review"]
        try:
            return cls(
                round_id=_text(
                    state["round_id"],
                    "The review panel round ID is invalid.",
                ),
                session_epoch=_text(
                    state["session_epoch"],
                    "The review panel session epoch is invalid.",
                ),
                policy=ReviewPanelPolicy.from_dict(
                    _mapping(state["policy"], "The review panel policy is invalid.")
                ),
                source=ReviewSourceSnapshot.from_dict(
                    _mapping(state["source"], "The review panel source is invalid.")
                ),
                context=_text(
                    state["context"],
                    "The review panel context is invalid.",
                ),
                progress=ReviewPanelProgress.from_dict(
                    _mapping(state["progress"], "The review panel progress is invalid.")
                ),
                participants=tuple(
                    ParticipantReviewResult.from_dict(item)
                    for item in _sequence(
                        state["participants"],
                        "The review panel participant results are invalid.",
                    )
                ),
                canonical_review=(
                    None
                    if canonical_data is None
                    else CanonicalReview.from_dict(
                        _mapping(
                            canonical_data,
                            "The review panel canonical review is invalid.",
                        )
                    )
                ),
                schema_version=version,
            )
        except ReviewContractError as exc:
            raise ReviewPanelError(str(exc)) from exc

    @classmethod
    def resume(
        cls,
        payload: object,
        *,
        policy: ReviewPanelPolicy,
        source: ReviewSourceSnapshot,
    ) -> Self:
        """Restore a round and reject a changed roster, provider, model, or source."""
        panel = cls.from_dict(payload)
        if panel.policy != policy:
            raise ReviewPanelError("The review panel policy does not match the recorded round.")
        if panel.source != source:
            raise ReviewPanelError("The review source does not match the recorded round.")
        return panel

    def _slot(self, slot_key: str) -> ReviewerSlot:
        """Return one configured reviewer slot."""
        for slot in self.policy.reviewers:
            if slot.slot_key == slot_key:
                return slot
        raise ReviewPanelError("The review slot is not in the panel policy.")

    def _fail(self, failure_class: str, *, aggregate_state: str) -> ReviewPanel:
        """Return one terminal failed state without a canonical review."""
        progress = replace(
            self.progress,
            phase="failed",
            next_slot_key=None,
            aggregate_state=aggregate_state,
            terminal_state="failed",
            failure_class=failure_class,
        )
        return replace(self, progress=progress, canonical_review=None)


def _with_attempt(
    attempts: tuple[ReviewSlotAttempt, ...],
    slot_key: str,
    attempt_count: int,
) -> tuple[ReviewSlotAttempt, ...]:
    """Return the attempt tuple with one updated or added slot."""
    updated = []
    existing = None
    for attempt in attempts:
        if attempt.slot_key == slot_key:
            existing = attempt
            if attempt_count <= attempt.attempt_count:
                raise ReviewPanelError("The review slot attempt count did not advance.")
            updated.append(ReviewSlotAttempt(slot_key=slot_key, attempt_count=attempt_count))
        else:
            updated.append(attempt)
    if existing is None:
        updated.append(ReviewSlotAttempt(slot_key=slot_key, attempt_count=attempt_count))
    return tuple(updated)


def _mapping(value: object, message: str) -> Mapping[str, object]:
    """Return one mapping or raise a review-panel error."""
    if not isinstance(value, Mapping):
        raise ReviewPanelError(message)
    return cast(Mapping[str, object], value)


def _sequence(value: object, message: str) -> list[object]:
    """Return one list or raise a review-panel error."""
    if not isinstance(value, list):
        raise ReviewPanelError(message)
    return cast(list[object], value)


def _text(value: object, message: str) -> str:
    """Return one string or raise a review-panel error."""
    if not isinstance(value, str):
        raise ReviewPanelError(message)
    return value


def _integer(value: object, message: str) -> int:
    """Return one integer or raise a review-panel error."""
    if type(value) is not int:
        raise ReviewPanelError(message)
    return value


def _require_epoch(value: object, field_name: str = "now_epoch_seconds") -> int:
    """Return one non-negative integer epoch value."""
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ReviewPanelError(f"The {field_name} value is invalid.")
    return value


def _validated_failure_class(value: object) -> str:
    """Return one bounded failure identifier."""
    if not isinstance(value, str) or _FAILURE_CLASS_PATTERN.fullmatch(value) is None:
        raise ReviewPanelError("The review failure class is invalid.")
    return value


def _validated_retryable(value: object) -> bool:
    """Return one explicit retry decision."""
    if type(value) is not bool:
        raise ReviewPanelError("The review retry decision is invalid.")
    return value


__all__ = [
    "REVIEW_PANEL_STATE_SCHEMA_VERSION",
    "ReviewPanel",
    "ReviewPanelDeadlineError",
    "ReviewPanelError",
    "ReviewPanelJob",
]
