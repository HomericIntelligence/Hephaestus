"""Behavior tests for hephaestus.nats.stage_channel.

These tests pin the durable private stage-object channel contract against
in-memory fake JetStream boundaries: provisioning, idempotent writes,
whole-payload digest verification, bounded reads, and conflict handling.
No live broker is required; every fake records what it was asked to do.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

import pytest

from hephaestus.nats.consumer import ConsumerInfoView, ExplicitConsumerConfig
from hephaestus.nats.delivery_ledger import StoredLedger
from hephaestus.nats.failure_models import canonical_json, sha256_hex
from hephaestus.nats.failure_store import (
    EXPECTED_LAST_SUBJECT_SEQUENCE_HEADER,
    ExistingStream,
    PubAckView,
    SequenceConflictError,
)
from hephaestus.nats.stage_channel import (
    MAX_OBJECT_HEADER_BYTES,
    STAGE_STREAM,
    STREAM_SUBJECT_FILTER,
    StageChannel,
    StageChannelConflictError,
    StageChannelConsumerError,
    StageChannelDigestError,
    StageChannelEmptyError,
    StageChannelError,
    StageChannelForeignStreamError,
    StageChannelMissingError,
    StageChannelTimeoutError,
    StageChannelTooLargeError,
    StageChannelUndersizedError,
)

pytestmark = pytest.mark.precommit

_BODY = b"private stage body bytes"
_REF = "ab" * 16
_SHA = sha256_hex(_BODY)
_REQUEST = "req-3857"
_SUBJECT = f"hephaestus.nats.stage.{_REF}"
MAX_OBJECT_BYTES = 131_072


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    """Drive one async scenario to completion."""
    return asyncio.run(coro)


class FakeStageAdmin:
    """In-memory stage-stream admin seam (failure_store-style)."""

    def __init__(self) -> None:
        self.streams: dict[str, ExistingStream] = {}
        self.published: list[tuple[str, bytes, dict[str, str] | None]] = []
        # One record per subject: newest wins, mirroring max_msgs_per_subject=1.
        self.records: dict[str, StoredLedger] = {}
        self.conflict_next_publish = False
        self.fail_next_publish = False
        self.race_on_conflict: bytes | None = None
        self.history_delay_seconds = 0.0

    async def stream_info(self, name: str) -> ExistingStream | None:
        return self.streams.get(name)

    async def add_stream(self, topology: Any) -> None:
        self.streams[topology.name] = ExistingStream(
            subjects=frozenset(topology.subjects),
            retention=topology.retention,
            discard=topology.discard,
            storage=topology.storage,
            max_age_seconds=topology.max_age_seconds,
            max_bytes=topology.max_bytes,
            max_msgs_per_subject=topology.max_msgs_per_subject,
            max_msg_size=topology.max_msg_size,
            metadata={"hephaestus.role": topology.role},
        )

    async def publish(
        self, subject: str, payload: bytes, *, headers: dict[str, str] | None = None
    ) -> PubAckView:
        self.published.append((subject, payload, headers))
        if self.fail_next_publish:
            self.fail_next_publish = False
            raise ConnectionError("broker unavailable")
        if self.conflict_next_publish:
            self.conflict_next_publish = False
            if self.race_on_conflict is not None:
                # A racer wrote the record between the channel's pre-read and
                # its publish; model that state now.
                self.records[subject] = StoredLedger(sequence=1, payload=self.race_on_conflict)
            raise SequenceConflictError("concurrent writer won the race")
        expected: int | None = None
        if headers is not None:
            raw = headers.get(EXPECTED_LAST_SUBJECT_SEQUENCE_HEADER)
            if raw is not None:
                expected = int(raw)
        current = self.records.get(subject)
        sequence = 0 if current is None else current.sequence
        if expected is not None and expected != sequence:
            raise SequenceConflictError(f"stale expected sequence for {subject}")
        new_sequence = sequence + 1
        self.records[subject] = StoredLedger(sequence=new_sequence, payload=payload)
        return PubAckView(stream=STAGE_STREAM, sequence=new_sequence, duplicate=False)

    async def get_last_message(self, stream: str, subject: str) -> StoredLedger | None:
        if self.history_delay_seconds:
            await asyncio.sleep(self.history_delay_seconds)
        return self.records.get(subject)


class FakeConsumerAdmin:
    """In-memory consumer admin seam (consumer.py-style)."""

    def __init__(self) -> None:
        self.consumers: dict[str, ExplicitConsumerConfig] = {}
        self.added: list[ExplicitConsumerConfig] = []
        self.deleted: list[str] = []
        self.setup_delay_seconds = 0.0

    async def consumer_info(self, stream: str, durable: str) -> ConsumerInfoView | None:
        if self.setup_delay_seconds:
            await asyncio.sleep(self.setup_delay_seconds)
        config = self.consumers.get(durable)
        if config is None:
            return None
        return ConsumerInfoView(
            durable_name=config.durable_name,
            ack_policy=config.ack_policy,
            push_bound=False,
            ack_floor_seq=0,
            ack_wait=config.ack_wait,
            max_deliver=config.max_deliver,
            filter_subject=config.filter_subject,
            snapshot={},
        )

    async def add_consumer(self, stream: str, config: ExplicitConsumerConfig) -> None:
        self.added.append(config)
        self.consumers[config.durable_name] = config

    async def delete_consumer(self, stream: str, durable: str) -> None:
        self.deleted.append(durable)
        self.consumers.pop(durable, None)


class FakeMessage:
    """One delivered stage message (nats-py-shaped)."""

    def __init__(self, subject: str, data: bytes, subscription: FakeSubscription) -> None:
        self.subject = subject
        self.data = data
        self._subscription = subscription
        self.acked = False

    async def ack_sync(self) -> None:
        if self._subscription.ack_delay_seconds:
            await asyncio.sleep(self._subscription.ack_delay_seconds)
        self.acked = True
        self._subscription.mark_acked(self.subject)


class FakeSubscription:
    """One pull subscription (nats-py-shaped) over the shared record store.

    State is shared by registration in ``FakePull.pending_by_consumer`` so a
    fresh subscription models a restart: a message delivered to a previous
    subscription and never acked stays in-flight and is not re-delivered.
    """

    def __init__(
        self,
        subject: str,
        durable: str,
        records: dict[str, StoredLedger],
        pending: set[str],
        filter_subject: str,
        ack_delay_seconds: float,
    ) -> None:
        self.subject = subject
        self.durable = durable
        self.filter_subject = filter_subject
        self._records = records
        self._pending = pending
        self._delivered: set[str] = set()
        self.fetches = 0
        self.unsubscribed = False
        self.ack_delay_seconds = ack_delay_seconds
        self.message: FakeMessage | None = None
        self.delivered_subjects: list[str] = []

    async def fetch(self, count: int, timeout: float) -> list[FakeMessage]:
        self.fetches += 1
        assert count == 1
        for subject, record in self._records.items():
            if self.filter_subject != STREAM_SUBJECT_FILTER and subject != self.filter_subject:
                continue
            if subject in self._pending or subject in self._delivered:
                continue
            self._delivered.add(subject)
            self._pending.add(subject)
            self.delivered_subjects.append(subject)
            self.message = FakeMessage(subject, record.payload, self)
            return [self.message]
        raise TimeoutError("fetch timed out")

    def mark_acked(self, subject: str) -> None:
        self._pending.discard(subject)

    async def unsubscribe(self) -> None:
        self.unsubscribed = True


class FakePull:
    """Fake pull seam serving stage records to durable-per-caller consumers."""

    def __init__(self, records: dict[str, StoredLedger], consumers: FakeConsumerAdmin) -> None:
        self.records = records
        self.consumers = consumers
        self.subscriptions: list[FakeSubscription] = []
        self.ack_delay_seconds = 0.0
        # In-flight subjects per durable consumer, mirroring the broker's
        # consumer-scoped in-flight tracking across restarts.
        self.pending_by_consumer: dict[str, set[str]] = {}

    async def pull_subscribe(self, subject: str, durable: str) -> FakeSubscription:
        pending = self.pending_by_consumer.setdefault(durable, set())
        config = self.consumers.consumers[durable]
        sub = FakeSubscription(
            subject,
            durable,
            self.records,
            pending,
            config.filter_subject,
            self.ack_delay_seconds,
        )
        self.subscriptions.append(sub)
        return sub


class _Fixture:
    def __init__(self, **kwargs: Any) -> None:
        self.admin = FakeStageAdmin()
        self.consumers = FakeConsumerAdmin()
        # One record store shared by publish (write) and pull (read).
        self.pull = FakePull(self.admin.records, self.consumers)
        self.channel = StageChannel(self.admin, self.consumers, self.pull, **kwargs)


def _fixture(**kwargs: Any) -> _Fixture:
    return _Fixture(**kwargs)


# ---------------------------------------------------------------------------
# prepare()
# ---------------------------------------------------------------------------


def test_prepare_provisions_the_stage_stream_once() -> None:
    """Provisions the stage stream exactly once."""
    fixture = _fixture()
    _run(fixture.channel.prepare())
    assert fixture.admin.streams[STAGE_STREAM].subjects == frozenset({"hephaestus.nats.stage.>"})
    # The exact topology: managed role, file storage, one record per subject.
    existing = fixture.admin.streams[STAGE_STREAM]
    assert existing.retention == "limits"
    assert existing.discard == "old"
    assert existing.storage == "file"
    assert existing.max_msgs_per_subject == 1
    assert existing.max_msg_size == MAX_OBJECT_BYTES + MAX_OBJECT_HEADER_BYTES
    assert existing.metadata == {"hephaestus.role": "stage-channel"}
    streams_before = len(fixture.admin.streams)
    # A second prepare validates; it does not re-create.
    _run(fixture.channel.prepare())
    assert len(fixture.admin.streams) == streams_before


def test_prepare_fails_closed_in_read_only_mode() -> None:
    """Fails closed on a missing stream in read-only mode."""
    fixture = _fixture(auto_provision=False)
    with pytest.raises(StageChannelMissingError, match="read-only"):
        _run(fixture.channel.prepare())


def test_prepare_refuses_foreign_stream() -> None:
    """Refuses a foreign same-named stream."""
    fixture = _fixture()
    fixture.admin.streams[STAGE_STREAM] = ExistingStream(
        subjects=frozenset({"hephaestus.nats.stage.>"}),
        retention="limits",
        discard="old",
        storage="file",
        max_age_seconds=999_999,
        max_bytes=10**12,
        max_msgs_per_subject=1,
        max_msg_size=131_072,
        metadata={"hephaestus.role": "foreign"},
    )
    with pytest.raises(StageChannelForeignStreamError):
        _run(fixture.channel.prepare())


def test_prepare_refuses_undersized_stream() -> None:
    """Refuses an undersized managed stream."""
    fixture = _fixture()
    fixture.admin.streams[STAGE_STREAM] = ExistingStream(
        subjects=frozenset({"hephaestus.nats.stage.>"}),
        retention="limits",
        discard="old",
        storage="file",
        max_age_seconds=2_592_000,
        max_bytes=256 * 1_048_576,
        max_msgs_per_subject=1,
        max_msg_size=1024,  # undersized: below MAX_OBJECT_BYTES
        metadata={"hephaestus.role": "stage-channel"},
    )
    with pytest.raises(StageChannelUndersizedError, match="max_msg_size"):
        _run(fixture.channel.prepare())


def test_prepare_does_not_touch_legacy_streams() -> None:
    """Leaves legacy streams and other state untouched."""
    fixture = _fixture()
    legacy_subjects = frozenset({"hephaestus.nats.failure.>"})
    fixture.admin.streams["HEPHAESTUS_NATS_FAILURES"] = ExistingStream(
        subjects=legacy_subjects,
        retention="limits",
        discard="old",
        storage="file",
        max_age_seconds=2_592_000,
        max_bytes=1_073_741_824,
        max_msgs_per_subject=1,
        max_msg_size=1_414_488,
        metadata={"hephaestus.role": "failure-dead-letter"},
    )
    _run(fixture.channel.prepare())
    assert "HEPHAESTUS_NATS_FAILURES" in fixture.admin.streams
    assert fixture.admin.streams["HEPHAESTUS_NATS_FAILURES"].subjects == legacy_subjects
    assert fixture.admin.published == []


# ---------------------------------------------------------------------------
# write() validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reference",
    ["a" * 33, "A" * 32, "zz" * 16, "", "a" * 31, "a" * 32 + "0" * 64],
)
def test_write_rejects_invalid_reference_before_any_effect(reference: str) -> None:
    """Rejects invalid references before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError):
        _run(
            fixture.channel.write(reference=reference, body=_BODY, sha256=_SHA, request_id=_REQUEST)
        )
    assert fixture.admin.published == []
    assert fixture.consumers.consumers == {}


@pytest.mark.parametrize("digest", ["ab" * 31, "zz" * 32, "", "a" * 65])
def test_write_rejects_invalid_digest_before_any_effect(digest: str) -> None:
    """Rejects invalid digests before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError):
        _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=digest, request_id=_REQUEST))
    assert fixture.admin.published == []


@pytest.mark.parametrize("request_id", ["", "bad id!", "x" * 129, 123])
def test_write_rejects_invalid_request_id_before_any_effect(request_id: Any) -> None:
    """Rejects invalid request ids before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError):
        _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=request_id))
    assert fixture.admin.published == []


def test_write_rejects_non_bytes_body_before_any_effect() -> None:
    """Rejects a non-bytes body before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError, match="bytes"):
        _run(
            fixture.channel.write(
                reference=_REF,
                body="not bytes",  # type: ignore[arg-type]
                sha256=_SHA,
                request_id=_REQUEST,
            )
        )
    assert fixture.admin.published == []


def test_write_rejects_empty_body_before_any_effect() -> None:
    """Rejects an empty body before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelEmptyError):
        _run(
            fixture.channel.write(
                reference=_REF, body=b"", sha256=sha256_hex(b""), request_id=_REQUEST
            )
        )
    assert fixture.admin.published == []


def test_write_rejects_oversize_body_before_any_effect() -> None:
    """Rejects an oversize body before any effect."""
    fixture = _fixture()
    body = b"x" * (MAX_OBJECT_BYTES + 1)
    with pytest.raises(StageChannelTooLargeError):
        _run(
            fixture.channel.write(
                reference=_REF, body=body, sha256=sha256_hex(body), request_id=_REQUEST
            )
        )
    assert fixture.admin.published == []


def test_write_accepts_exact_max_size_body() -> None:
    """Accepts a body at the exact size bound."""
    fixture = _fixture()
    body = b"x" * MAX_OBJECT_BYTES
    view = _run(
        fixture.channel.write(
            reference=_REF, body=body, sha256=sha256_hex(body), request_id=_REQUEST
        )
    )
    assert view.sequence == 1
    assert fixture.admin.records[_SUBJECT].payload == body


def test_write_rejects_caller_digest_mismatch_before_any_effect() -> None:
    """Rejects a caller digest that does not match the body."""
    fixture = _fixture()
    wrong_digest = "a" * 64
    with pytest.raises(StageChannelDigestError, match="digest"):
        _run(
            fixture.channel.write(
                reference=_REF, body=_BODY, sha256=wrong_digest, request_id=_REQUEST
            )
        )
    assert fixture.admin.published == []


# ---------------------------------------------------------------------------
# write() behavior
# ---------------------------------------------------------------------------


def test_write_publishes_once_with_cas_and_message_id() -> None:
    """Publishes once with the CAS header and a stable message id."""
    fixture = _fixture()
    view = _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    assert view.stream == STAGE_STREAM
    assert view.sequence == 1
    assert view.duplicate is False
    assert len(fixture.admin.published) == 1
    subject, payload, headers = fixture.admin.published[0]
    assert subject == _SUBJECT
    assert payload == _BODY
    assert headers is not None
    assert headers[EXPECTED_LAST_SUBJECT_SEQUENCE_HEADER] == "0"
    message_id = headers.get("Nats-Msg-Id")
    expected_message_id = sha256_hex(
        canonical_json(["hephaestus-stage-msg-v1", _SUBJECT, _REQUEST])
    )
    assert message_id == expected_message_id
    assert len(message_id) == 64
    assert all(c in "0123456789abcdef" for c in message_id)
    # Replaying the same request never publishes again; the broker-level
    # dedup header was asserted above, so do not re-derive it here.
    stable = _run(
        fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST)
    )
    assert stable.duplicate is True
    # A replay of the same request reuses the existing record.
    assert stable.sequence == view.sequence


def test_duplicate_write_is_idempotent_without_a_second_publish() -> None:
    """Skips the second publish for a duplicate write."""
    fixture = _fixture()
    first = _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id="req-a"))
    second = _run(
        fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id="req-b")
    )
    assert first.sequence == 1
    assert second.duplicate is True
    assert second.sequence == 1
    assert len(fixture.admin.published) == 1, "duplicate write must not re-publish"


def test_write_rejects_conflicting_existing_record_before_publish() -> None:
    """Rejects a conflicting existing record before publishing."""
    fixture = _fixture()
    foreign = b"a different body"
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=foreign)
    with pytest.raises(StageChannelDigestError, match="different digest"):
        _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    assert fixture.admin.published == []


def test_write_recovers_from_cas_conflict_when_record_matches() -> None:
    """Recovers from the CAS race when the record matches."""
    fixture = _fixture()
    fixture.admin.conflict_next_publish = True
    fixture.admin.race_on_conflict = _BODY
    view = _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    assert view.duplicate is True
    # The returned acknowledgement is the stored record's identity, not a
    # freshly assigned sequence from the racing publish.
    assert view.stream == STAGE_STREAM
    assert view.sequence == fixture.admin.records[_SUBJECT].sequence
    assert fixture.admin.published[0][0] == _SUBJECT
    assert fixture.admin.records[_SUBJECT].payload == _BODY


def test_write_fails_on_cas_conflict_with_different_content() -> None:
    """Fails when the CAS race is won by a different body."""
    fixture = _fixture()
    fixture.admin.conflict_next_publish = True
    fixture.admin.race_on_conflict = b"winner wrote a different body"
    with pytest.raises(StageChannelConflictError):
        _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    assert len(fixture.admin.published) == 1


def test_write_propagates_a_broker_failure() -> None:
    """Propagates a broker failure."""
    fixture = _fixture()
    fixture.admin.fail_next_publish = True
    with pytest.raises(ConnectionError):
        _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))


def test_write_is_bounded_by_its_deadline() -> None:
    """A stalled publish fails with the bounded write timeout."""
    fixture = _fixture(write_timeout_seconds=0.01)
    fixture.admin.history_delay_seconds = 0.2
    with pytest.raises(StageChannelTimeoutError):
        _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    assert fixture.admin.published == []


# ---------------------------------------------------------------------------
# read() validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "reference",
    ["a" * 33, "A" * 32, "zz" * 16, ""],
)
def test_read_rejects_invalid_reference_before_any_effect(reference: str) -> None:
    """Rejects invalid references before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError):
        _run(fixture.channel.read(reference=reference, sha256=_SHA, consumer="reader"))
    assert fixture.consumers.consumers == {}
    assert fixture.pull.subscriptions == []


@pytest.mark.parametrize("digest", ["zz" * 32, "", "a" * 65])
def test_read_rejects_invalid_digest_before_any_effect(digest: str) -> None:
    """Rejects invalid digests before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError):
        _run(fixture.channel.read(reference=_REF, sha256=digest, consumer="reader"))
    assert fixture.consumers.consumers == {}
    assert fixture.pull.subscriptions == []


@pytest.mark.parametrize("consumer", ["", "bad consumer!", "x" * 129, 42])
def test_read_rejects_invalid_consumer_before_any_effect(consumer: Any) -> None:
    """Rejects invalid consumer ids before any effect."""
    fixture = _fixture()
    with pytest.raises(StageChannelError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer=consumer))
    assert fixture.consumers.consumers == {}
    assert fixture.pull.subscriptions == []


# ---------------------------------------------------------------------------
# read() behavior
# ---------------------------------------------------------------------------


def test_read_verifies_whole_payload_and_acks() -> None:
    """Verifies the whole payload, acks, and unsubscribes."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    body = _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert body == _BODY
    durable = f"reader-1-{_REF}"
    config = fixture.consumers.added[0]
    assert config.durable_name == durable
    assert config.filter_subject == _SUBJECT
    assert config.ack_policy == "explicit"
    assert config.replay_policy == "instant"
    assert config.deliver_policy == "all"
    assert config.ack_wait == 30.0
    assert config.max_deliver == 6
    assert fixture.consumers.deleted == [durable]
    assert fixture.consumers.consumers == {}
    sub = fixture.pull.subscriptions[0]
    assert sub.subject == _SUBJECT
    assert sub.durable == durable
    assert sub.message is not None and sub.message.acked is True
    assert sub.unsubscribed is True


def test_read_can_verify_the_body_against_its_reference() -> None:
    """A result reference authenticates a body when no full digest exists."""
    fixture = _fixture()
    reference = _SHA[:32]
    subject = f"hephaestus.nats.stage.{reference}"
    fixture.admin.records[subject] = StoredLedger(sequence=1, payload=_BODY)
    body = _run(fixture.channel.read(reference=reference, sha256=None, consumer="reader-1"))
    assert body == _BODY
    sub = fixture.pull.subscriptions[0]
    assert sub.message is not None and sub.message.acked is True


def test_read_rejects_a_reference_mismatch_without_ack() -> None:
    """Reference-only reads fail closed when the body belongs elsewhere."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=b"tampered")
    with pytest.raises(StageChannelDigestError, match="reference"):
        _run(fixture.channel.read(reference=_REF, sha256=None, consumer="reader-1"))
    sub = fixture.pull.subscriptions[0]
    assert sub.message is not None and sub.message.acked is False


def test_read_never_publishes_or_mutates_the_stream() -> None:
    """Reads through the pull seam and never publish or mutate the stream."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.admin.published == []
    assert fixture.admin.records[_SUBJECT].payload == _BODY


def test_write_never_touches_the_consumer() -> None:
    """Writes read stream history and never consult the durable consumer."""
    fixture = _fixture()
    _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    assert fixture.consumers.consumers == {}
    assert fixture.pull.subscriptions == []


def test_read_uses_stored_subject_history_when_consumer_is_pending() -> None:
    """A committed record survives a consumer pending ack."""
    body = b"committed stage body"
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=body)
    # Simulate a previous read that delivered the message and crashed before
    # acking it: the subject is in-flight for this durable, so the consumer
    # path cannot deliver it.
    fixture.pull.pending_by_consumer[f"reader-1-{_REF}"] = {_SUBJECT}
    body_read = _run(
        fixture.channel.read(reference=_REF, sha256=sha256_hex(body), consumer="reader-1")
    )
    assert body_read == body
    sub = fixture.pull.subscriptions[0]
    assert sub.message is None, "no message may be delivered for the pending subject"


def test_read_returns_committed_record_after_restart() -> None:
    """A restarted channel reads committed records through the same seams."""
    body = b"restart durable record body"
    fixture = _fixture()
    _run(
        fixture.channel.write(
            reference=_REF, body=body, sha256=sha256_hex(body), request_id=_REQUEST
        )
    )
    # A fresh channel over the same JetStream state models a process restart:
    # durable consumers persist, but the channel object does not.
    restarted = StageChannel(fixture.admin, fixture.consumers, fixture.pull)
    body_read = _run(restarted.read(reference=_REF, sha256=sha256_hex(body), consumer="reader-1"))
    assert body_read == body
    # A second writer across the restart does not re-publish.
    view = _run(
        restarted.write(reference=_REF, body=body, sha256=sha256_hex(body), request_id=_REQUEST)
    )
    assert view.duplicate is True
    assert view.sequence == 1
    assert len(fixture.admin.published) == 1


def test_one_caller_uses_distinct_bounded_consumers_for_distinct_references() -> None:
    """One caller identity cannot turn separate object reads into a cold scan."""
    result_body = b"result object body"
    result_ref = sha256_hex(result_body)[:32]
    result_subject = f"hephaestus.nats.stage.{result_ref}"
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    fixture.admin.records[result_subject] = StoredLedger(sequence=1, payload=result_body)
    prompt = _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="stage-control"))
    result = _run(fixture.channel.read(reference=result_ref, sha256=None, consumer="stage-control"))
    assert prompt == _BODY
    assert result == result_body
    assert [config.durable_name for config in fixture.consumers.added] == [
        f"stage-control-{_REF}",
        f"stage-control-{result_ref}",
    ]
    assert [config.filter_subject for config in fixture.consumers.added] == [
        _SUBJECT,
        result_subject,
    ]
    assert fixture.consumers.consumers == {}


def test_read_fails_closed_on_timeout_without_ack() -> None:
    """Fails closed on a fetch timeout without acking."""
    fixture = _fixture()
    with pytest.raises(StageChannelTimeoutError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    sub = fixture.pull.subscriptions[0]
    assert sub.unsubscribed is True
    assert sub.message is None
    assert fixture.consumers.consumers == {}
    assert fixture.consumers.deleted == [f"reader-1-{_REF}"]


def test_read_rejects_digest_mismatch_without_ack() -> None:
    """Rejects a payload whose digest does not match."""
    fixture = _fixture()
    tampered = b"tampered payload bytes"
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=tampered)
    with pytest.raises(StageChannelDigestError, match="digest"):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    sub = fixture.pull.subscriptions[0]
    assert sub.message is not None and sub.message.acked is False
    assert fixture.consumers.consumers == {}
    assert fixture.consumers.deleted == [f"reader-1-{_REF}"]


def test_read_reconnects_and_replays_for_a_second_consumer() -> None:
    """Reconnects and replays for a second caller."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    first = _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    second = _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-2"))
    assert first == _BODY
    assert second == _BODY
    assert len(fixture.pull.subscriptions) == 2
    assert fixture.pull.subscriptions[0].durable == f"reader-1-{_REF}"
    assert fixture.pull.subscriptions[1].durable == f"reader-2-{_REF}"
    assert fixture.consumers.consumers == {}


def test_read_reuses_a_crashed_compatible_consumer_without_re_adding() -> None:
    """A replay reuses a durable left by interruption, then deletes it."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    durable = f"reader-1-{_REF}"
    fixture.consumers.consumers[durable] = ExplicitConsumerConfig(
        durable_name=durable,
        filter_subject=_SUBJECT,
        ack_policy="explicit",
        ack_wait=30.0,
        max_deliver=6,
        replay_policy="instant",
        deliver_policy="all",
        opt_start_seq=None,
    )
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.consumers.added == []
    assert fixture.consumers.deleted == [durable]
    assert len(fixture.pull.subscriptions) == 1


def test_read_fails_closed_on_incompatible_consumer() -> None:
    """Fails closed without deleting an incompatible consumer."""
    fixture = _fixture()
    durable = f"reader-1-{_REF}"
    fixture.consumers.consumers[durable] = ExplicitConsumerConfig(
        durable_name=durable,
        filter_subject=_SUBJECT,
        ack_policy="none",
        ack_wait=30.0,
        max_deliver=6,
        replay_policy="instant",
        deliver_policy="all",
        opt_start_seq=None,
    )
    with pytest.raises(StageChannelConsumerError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.pull.subscriptions == []
    assert durable in fixture.consumers.consumers


def test_read_updates_drifted_consumer_in_place() -> None:
    """Updates drifted tunables before the bounded consumer is deleted."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    durable = f"reader-1-{_REF}"
    fixture.consumers.consumers[durable] = ExplicitConsumerConfig(
        durable_name=durable,
        filter_subject=_SUBJECT,
        ack_policy="explicit",
        ack_wait=10.0,  # drifted tunable
        max_deliver=6,
        replay_policy="instant",
        deliver_policy="all",
        opt_start_seq=None,
    )
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.consumers.added[-1].ack_wait == 30.0
    assert fixture.consumers.deleted == [durable]


def test_read_migrates_a_legacy_stream_wide_filter_in_place() -> None:
    """A legacy stream-wide durable becomes an exact-reference consumer."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    durable = f"reader-1-{_REF}"
    fixture.consumers.consumers[durable] = ExplicitConsumerConfig(
        durable_name=durable,
        filter_subject=STREAM_SUBJECT_FILTER,
        ack_policy="explicit",
        ack_wait=30.0,
        max_deliver=6,
        replay_policy="instant",
        deliver_policy="all",
        opt_start_seq=None,
    )
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.consumers.added[-1].filter_subject == _SUBJECT
    assert fixture.consumers.deleted == [durable]


def test_read_scopes_and_deletes_one_consumer_per_reference() -> None:
    """A read leaves no durable and never installs a stream-wide cold reader."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    assert _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1")) == _BODY
    durable = f"reader-1-{_REF}"
    assert fixture.consumers.added[0].durable_name == durable
    assert fixture.consumers.added[0].filter_subject == _SUBJECT
    assert fixture.consumers.deleted == [durable]
    assert fixture.consumers.consumers == {}


def test_long_caller_identity_still_produces_a_bounded_reference_consumer() -> None:
    """A maximum-length caller identity cannot create an overlong durable."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    consumer = "x" * 128
    assert _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer=consumer)) == _BODY
    durable = fixture.consumers.added[0].durable_name
    assert durable.startswith("stage-")
    assert len(durable) <= 128
    assert fixture.consumers.added[0].filter_subject == _SUBJECT
    assert fixture.consumers.deleted == [durable]


def test_read_does_not_scan_an_earlier_reference() -> None:
    """A cold target read cannot consume or acknowledge earlier references."""
    other_body = b"earlier reference body"
    other_ref = sha256_hex(other_body)[:32]
    other_subject = f"hephaestus.nats.stage.{other_ref}"
    fixture = _fixture()
    fixture.admin.records[other_subject] = StoredLedger(sequence=1, payload=other_body)
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=2, payload=_BODY)
    assert _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader")) == _BODY
    subscription = fixture.pull.subscriptions[0]
    assert subscription.delivered_subjects == [_SUBJECT]
    assert other_subject not in fixture.pull.pending_by_consumer[subscription.durable]


def test_reconnect_recreates_a_bounded_reference_consumer() -> None:
    """Durable replay survives reconnect without accumulating consumer state."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    for _ in range(2):
        assert _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader")) == _BODY
    assert len(fixture.consumers.added) == 2
    assert all(config.filter_subject == _SUBJECT for config in fixture.consumers.added)
    assert fixture.consumers.consumers == {}


def test_read_deadline_covers_consumer_setup() -> None:
    """Consumer discovery cannot extend the caller's total read deadline."""
    fixture = _fixture(fetch_timeout_seconds=0.01, read_timeout_seconds=0.1)
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    fixture.consumers.setup_delay_seconds = 0.2
    with pytest.raises(StageChannelTimeoutError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader"))


def test_read_deadline_covers_digest_checked_acknowledgement() -> None:
    """Acknowledgement cannot extend the caller's total read deadline."""
    fixture = _fixture(fetch_timeout_seconds=0.01, read_timeout_seconds=0.1)
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    fixture.pull.ack_delay_seconds = 0.2
    with pytest.raises(StageChannelTimeoutError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader"))


def test_read_deadline_covers_history_fallback() -> None:
    """The history fallback shares the deadline consumed by the fetch."""
    fixture = _fixture(fetch_timeout_seconds=0.01, read_timeout_seconds=0.1)
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    fixture.admin.history_delay_seconds = 0.2
    fixture.pull.pending_by_consumer[f"reader-1-{_REF}"] = {_SUBJECT}
    with pytest.raises(StageChannelTimeoutError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))


# ---------------------------------------------------------------------------
# No body logging
# ---------------------------------------------------------------------------


def test_channel_never_logs_bodies(caplog: pytest.LogCaptureFixture) -> None:
    """Never logs body bytes."""
    fixture = _fixture()
    body = b"private stage body bytes that must never appear in a log line"
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=body)
    import logging

    with caplog.at_level(logging.INFO):
        _run(
            fixture.channel.write(
                reference=_REF, body=body, sha256=sha256_hex(body), request_id=_REQUEST
            )
        )
        _run(fixture.channel.read(reference=_REF, sha256=sha256_hex(body), consumer="reader-1"))
    assert body.decode() not in caplog.text


# ---------------------------------------------------------------------------
# Payload contents never enter legacy streams or subjects
# ---------------------------------------------------------------------------


def test_legacy_streams_remain_untouched_across_write_and_read() -> None:
    """Leaves legacy streams untouched across a full write/read."""
    fixture = _fixture()
    _run(fixture.channel.prepare())
    _run(fixture.channel.write(reference=_REF, body=_BODY, sha256=_SHA, request_id=_REQUEST))
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    for subject, _payload, _headers in fixture.admin.published:
        assert subject.startswith("hephaestus.nats.stage.")
    assert set(fixture.admin.streams) == {STAGE_STREAM}
