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
from hephaestus.nats.failure_models import sha256_hex
from hephaestus.nats.failure_store import (
    EXPECTED_LAST_SUBJECT_SEQUENCE_HEADER,
    ExistingStream,
    PubAckView,
    SequenceConflictError,
)
from hephaestus.nats.stage_channel import (
    STAGE_STREAM,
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
        return self.records.get(subject)


class FakeConsumerAdmin:
    """In-memory consumer admin seam (consumer.py-style)."""

    def __init__(self) -> None:
        self.consumers: dict[str, ExplicitConsumerConfig] = {}

    async def consumer_info(self, stream: str, durable: str) -> ConsumerInfoView | None:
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
        self.consumers[config.durable_name] = config


class FakeMessage:
    """One delivered stage message (nats-py-shaped)."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.acked = False

    async def ack_sync(self) -> None:
        self.acked = True


class FakeSubscription:
    """One pull subscription (nats-py-shaped)."""

    def __init__(self, subject: str, durable: str, payload: bytes | None) -> None:
        self.subject = subject
        self.durable = durable
        self.payload = payload
        self.fetches = 0
        self.unsubscribed = False
        self.message: FakeMessage | None = None

    async def fetch(self, count: int, timeout: float) -> list[FakeMessage]:
        self.fetches += 1
        if self.payload is None:
            raise TimeoutError("fetch timed out")
        assert count == 1
        self.message = FakeMessage(self.payload)
        return [self.message]

    async def unsubscribe(self) -> None:
        self.unsubscribed = True


class FakePull:
    """Fake pull seam serving one record per subject."""

    def __init__(self, records: dict[str, StoredLedger]) -> None:
        self.records = records
        self.subscriptions: list[FakeSubscription] = []

    async def pull_subscribe(self, subject: str, durable: str) -> FakeSubscription:
        record = self.records.get(subject)
        sub = FakeSubscription(subject, durable, None if record is None else record.payload)
        self.subscriptions.append(sub)
        return sub


class _Fixture:
    def __init__(self, **kwargs: Any) -> None:
        self.admin = FakeStageAdmin()
        self.consumers = FakeConsumerAdmin()
        # One record store shared by publish (write) and pull (read).
        self.pull = FakePull(self.admin.records)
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
    assert existing.max_msg_size == MAX_OBJECT_BYTES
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
    assert message_id is not None and len(message_id) == 64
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
    config = fixture.consumers.consumers["reader-1"]
    assert config.durable_name == "reader-1"
    assert config.filter_subject == _SUBJECT
    assert config.ack_policy == "explicit"
    assert config.replay_policy == "instant"
    assert config.deliver_policy == "all"
    assert config.ack_wait == 30.0
    assert config.max_deliver == 6
    sub = fixture.pull.subscriptions[0]
    assert sub.subject == _SUBJECT
    assert sub.durable == "reader-1"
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


def test_read_does_not_publish_or_read_the_admin_side() -> None:
    """Reads only through the pull seam and never the admin side."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.admin.published == []
    assert fixture.admin.records[_SUBJECT].payload == _BODY


def test_read_fails_closed_on_timeout_without_ack() -> None:
    """Fails closed on a fetch timeout without acking."""
    fixture = _fixture()
    with pytest.raises(StageChannelTimeoutError):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    sub = fixture.pull.subscriptions[0]
    assert sub.unsubscribed is True
    assert sub.message is None


def test_read_rejects_digest_mismatch_without_ack() -> None:
    """Rejects a payload whose digest does not match."""
    fixture = _fixture()
    tampered = b"tampered payload bytes"
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=tampered)
    with pytest.raises(StageChannelDigestError, match="digest"):
        _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    sub = fixture.pull.subscriptions[0]
    assert sub.message is not None and sub.message.acked is False


def test_read_reconnects_and_replays_for_a_second_consumer() -> None:
    """Reconnects and replays for a second caller."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    first = _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    second = _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-2"))
    assert first == _BODY
    assert second == _BODY
    assert len(fixture.pull.subscriptions) == 2
    assert fixture.pull.subscriptions[0].durable == "reader-1"
    assert fixture.pull.subscriptions[1].durable == "reader-2"
    assert set(fixture.consumers.consumers) == {"reader-1", "reader-2"}


def test_read_reuses_a_compatible_consumer_without_re_adding() -> None:
    """Reuses a compatible consumer without re-adding it."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert len(fixture.consumers.consumers) == 1
    config_before = fixture.consumers.consumers["reader-1"]
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.consumers.consumers["reader-1"] is config_before
    assert len(fixture.pull.subscriptions) == 2


def test_read_fails_closed_on_incompatible_consumer() -> None:
    """Fails closed on an incompatible consumer."""
    fixture = _fixture()
    fixture.consumers.consumers["reader-1"] = ExplicitConsumerConfig(
        durable_name="reader-1",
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


def test_read_updates_drifted_consumer_in_place() -> None:
    """Updates a drifted consumer in place."""
    fixture = _fixture()
    fixture.admin.records[_SUBJECT] = StoredLedger(sequence=1, payload=_BODY)
    fixture.consumers.consumers["reader-1"] = ExplicitConsumerConfig(
        durable_name="reader-1",
        filter_subject=_SUBJECT,
        ack_policy="explicit",
        ack_wait=10.0,  # drifted tunable
        max_deliver=6,
        replay_policy="instant",
        deliver_policy="all",
        opt_start_seq=None,
    )
    _run(fixture.channel.read(reference=_REF, sha256=_SHA, consumer="reader-1"))
    assert fixture.consumers.consumers["reader-1"].ack_wait == 30.0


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
