"""Durable private stage-object channel over the ``HEPHAESTUS_NATS_STAGE`` stream.

This module is the private write/read side of one stage object: a bounded,
content-addressed prompt or result body. References travel on GitHub and
Keystone; bodies never do and never enter this module's logs.

Design rules:

- One subject per 32-lowercase-hex private object reference:
  ``hephaestus.nats.stage.<reference>``.
- One record per subject. The first write uses the
  ``Nats-Expected-Last-Subject-Sequence`` CAS header; a later record is
  never accepted.
- Every write carries a deterministic ``Nats-Msg-Id`` derived from the
  subject and the caller's request id, so broker deduplication makes a
  replay idempotent across restarts.
- Read-before-write, CAS-race recovery, and read fallback all use the
  stream's subject history (``get_last_message`` / stored sequence), so a
  committed record is never hidden by a consumer pending ack. A replayed
  request with the same reference and full digest returns the stored
  acknowledgement; a race won by different content fails.
- A duplicate write (same reference, same body, same digest) succeeds
  without a second publish.
- The writer validates the caller's digest against the body before any
  publication. The reader verifies the whole payload before it returns.
- Reads use one explicit-ack bounded pull consumer per caller and reference.
  Its exact-subject filter prevents a cold read from scanning earlier objects.
  The channel deletes that durable after each read; an interrupted read can
  reuse only the same bounded durable on replay. Stream history remains the
  recovery path when a consumer pending ack hides a committed record.

The module does not provision or mutate any legacy stream. It owns only the
``HEPHAESTUS_NATS_STAGE`` stream and its own consumer contract.

Body bytes are never logged.

Usage::

    channel = StageChannel(admin, consumer_admin, pull)
    await channel.prepare()
    ack = await channel.write(reference=ref, body=body, sha256=digest, request_id=req)
    body = await channel.read(reference=ref, sha256=digest, consumer="stage-reader")
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any, Protocol

from hephaestus.nats.consumer import ConsumerInfoView, ExplicitConsumerConfig, NatsConsumerAdmin
from hephaestus.nats.delivery_ledger import StoredLedger
from hephaestus.nats.failure_models import canonical_json, sha256_hex
from hephaestus.nats.failure_store import (
    EXPECTED_LAST_SUBJECT_SEQUENCE_HEADER,
    MANAGED_ROLE_KEY,
    RETENTION_SECONDS_30_DAYS,
    ExistingStream,
    PubAckView,
    SequenceConflictError,
    StreamTopology,
)

logger = logging.getLogger(__name__)

STAGE_STREAM = "HEPHAESTUS_NATS_STAGE"
"""Name of the managed stage-object stream."""

STAGE_SUBJECT_PREFIX = "hephaestus.nats.stage"
"""Subject prefix: one subject per object reference."""

STREAM_SUBJECT_FILTER = f"{STAGE_SUBJECT_PREFIX}.>"
"""Stream subject filter, retained to identify legacy stream-wide consumers."""

MAX_OBJECT_BYTES = 131_072
"""Bound for one private stage-object body (128 KiB), excluding headers."""

MAX_OBJECT_HEADER_BYTES = 4_096
"""Bounded header budget included in the JetStream message-size limit."""

_MAX_BYTES = 256 * 1_048_576
"""Capacity bound for the stream (256 MiB)."""

_MSG_ID_HEADER = "Nats-Msg-Id"
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_REFERENCE = re.compile(r"[a-f0-9]{32}")
_DIGEST = re.compile(r"[a-f0-9]{64}")


class StageChannelError(ValueError):
    """Base error for the stage-object channel."""


class StageChannelMissingError(StageChannelError):
    """The stage stream is absent and read-only mode cannot create it."""


class StageChannelForeignStreamError(StageChannelError):
    """A same-named stream is not managed by this module."""


class StageChannelUndersizedError(StageChannelError):
    """A managed stage stream is below the required topology."""


class StageChannelTooLargeError(StageChannelError):
    """A stage object exceeds the size bound."""


class StageChannelEmptyError(StageChannelError):
    """A stage object body is empty."""


class StageChannelDigestError(StageChannelError):
    """A digest does not match the stage body or the stored record."""


class StageChannelConflictError(StageChannelError):
    """Publication lost its expected-sequence race to a conflicting writer."""


class StageChannelConsumerError(StageChannelError):
    """The caller's durable consumer is incompatible; it fails closed."""


class StageChannelTimeoutError(StageChannelError):
    """No stage message arrived within the bounded fetch window."""


def stage_stream_topology() -> StreamTopology:
    """Return the exact stage-stream topology (file-backed, 30-day retention)."""
    return StreamTopology(
        name=STAGE_STREAM,
        subjects=frozenset({f"{STAGE_SUBJECT_PREFIX}.>"}),
        retention="limits",
        discard="old",
        storage="file",
        max_age_seconds=RETENTION_SECONDS_30_DAYS,
        max_bytes=_MAX_BYTES,
        max_msgs_per_subject=1,
        max_msg_size=MAX_OBJECT_BYTES + MAX_OBJECT_HEADER_BYTES,
        role="stage-channel",
    )


def _validate_existing(topology: StreamTopology, existing: ExistingStream) -> None:
    """Validate one existing stage stream against its topology.

    Raises:
        StageChannelForeignStreamError: The stream is not managed.
        StageChannelUndersizedError: A limit or policy differs.

    """
    role = existing.metadata.get(MANAGED_ROLE_KEY)
    if role != topology.role:
        raise StageChannelForeignStreamError(
            f"stream {topology.name} exists without managed role {topology.role!r} "
            f"(found {role!r}); refusing to reuse a foreign stream"
        )
    if (
        existing.retention != topology.retention
        or existing.discard != topology.discard
        or existing.storage != topology.storage
    ):
        raise StageChannelUndersizedError(
            f"stream {topology.name} policy differs from the required "
            f"{topology.retention}/{topology.discard}/{topology.storage} topology"
        )
    undersized: list[str] = []
    if existing.max_age_seconds < topology.max_age_seconds:
        undersized.append(
            f"max_age_seconds {existing.max_age_seconds} < {topology.max_age_seconds}"
        )
    if existing.max_bytes < topology.max_bytes:
        undersized.append(f"max_bytes {existing.max_bytes} < {topology.max_bytes}")
    if existing.max_msg_size < topology.max_msg_size:
        undersized.append(f"max_msg_size {existing.max_msg_size} < {topology.max_msg_size}")
    if existing.max_msgs_per_subject != topology.max_msgs_per_subject:
        undersized.append(
            f"max_msgs_per_subject {existing.max_msgs_per_subject} "
            f"!= {topology.max_msgs_per_subject}"
        )
    if not topology.subjects <= existing.subjects:
        undersized.append(
            f"subjects {sorted(topology.subjects - existing.subjects)} are not configured"
        )
    if undersized:
        raise StageChannelUndersizedError(
            f"stream {topology.name} is undersized: {'; '.join(undersized)}"
        )


def _subject_for(reference: str) -> str:
    """Return the single subject for one validated object reference."""
    return f"{STAGE_SUBJECT_PREFIX}.{reference}"


def _message_id(subject: str, request_id: str) -> str:
    """Return the deterministic ``Nats-Msg-Id`` for one request.

    The id is stable across restarts, so broker deduplication suppresses a
    replay of the same request.
    """
    return sha256_hex(canonical_json(["hephaestus-stage-msg-v1", subject, request_id]))


def _validate_reference(reference: Any) -> str:
    if not isinstance(reference, str) or _REFERENCE.fullmatch(reference) is None:
        raise StageChannelError("stage object reference must be 32 lowercase hex characters")
    return reference


def _validate_digest(digest: Any) -> str:
    if not isinstance(digest, str) or _DIGEST.fullmatch(digest) is None:
        raise StageChannelError("stage object digest must be 64 lowercase hex characters")
    return digest


def _validate_identifier(value: Any, kind: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise StageChannelError(f"{kind} must be a bounded opaque identifier")
    return value


def _reference_consumer(consumer: str, reference: str) -> str:
    """Return one bounded durable identity for one caller and object reference."""
    suffix = f"-{reference}"
    if consumer.endswith(suffix):
        return consumer
    durable = f"{consumer}{suffix}"
    if len(durable) <= 128:
        return durable
    # Long caller identities need a collision-resistant bounded alias. The
    # ordinary worker and controller identities retain their readable names.
    identity = sha256_hex(canonical_json(["hephaestus-stage-consumer-v1", consumer, reference]))
    return f"stage-{identity[:64]}"


def _validate_body(body: Any) -> bytes:
    if not isinstance(body, bytes):
        raise StageChannelError("stage object body must be bytes")
    if len(body) == 0:
        raise StageChannelEmptyError("stage object body must not be empty")
    if len(body) > MAX_OBJECT_BYTES:
        raise StageChannelTooLargeError(
            f"stage object body exceeds the {MAX_OBJECT_BYTES} byte bound"
        )
    return body


class StageAdmin(Protocol):
    """Minimal async admin seam for the stage stream."""

    async def stream_info(self, name: str) -> ExistingStream | None:
        """Return the live stream view, or ``None`` when absent."""
        pass  # pragma: no cover - protocol declaration

    async def add_stream(self, topology: StreamTopology) -> None:
        """Create one stream from an exact topology."""
        pass  # pragma: no cover - protocol declaration

    async def publish(
        self,
        subject: str,
        payload: bytes,
        *,
        headers: dict[str, str] | None = None,
    ) -> PubAckView:
        """Publish one message, translating sequence conflicts."""
        pass  # pragma: no cover - protocol declaration

    async def get_last_message(self, stream: str, subject: str) -> StoredLedger | None:
        """Fetch the last message for one subject, or ``None``."""
        pass  # pragma: no cover - protocol declaration


class StageConsumerAdmin(Protocol):
    """Minimal async seam over consumer management."""

    async def consumer_info(self, stream: str, durable: str) -> ConsumerInfoView | None:
        """Return the live consumer view, or ``None`` when absent."""
        pass  # pragma: no cover - protocol declaration

    async def add_consumer(self, stream: str, config: ExplicitConsumerConfig) -> None:
        """Create or update one consumer from an explicit configuration."""
        pass  # pragma: no cover - protocol declaration

    async def delete_consumer(self, stream: str, durable: str) -> None:
        """Delete one per-reference durable after its bounded read."""
        pass  # pragma: no cover - protocol declaration


class StagePullSubscriber(Protocol):
    """Minimal async seam over bounded pull subscriptions."""

    async def pull_subscribe(self, subject: str, durable: str) -> Any:
        """Return one subscription that fetches the retained message."""
        pass  # pragma: no cover - protocol declaration


class StageChannel:
    """Write and read one bounded private stage object per reference.

    The channel never logs a body. Callers own the asyncio event loop;
    the channel never connects or holds a connection.
    """

    def __init__(
        self,
        admin: StageAdmin,
        consumer_admin: StageConsumerAdmin,
        pull: StagePullSubscriber,
        *,
        stream: str = STAGE_STREAM,
        auto_provision: bool = True,
        ack_wait_seconds: float = 30.0,
        max_deliver: int = 6,
        fetch_timeout_seconds: float = 0.5,
        read_timeout_seconds: float = 5.0,
        write_timeout_seconds: float = 5.0,
    ) -> None:
        """Bind the channel to injected seams and bounded defaults."""
        if not 0 < fetch_timeout_seconds <= 60:
            raise ValueError("fetch_timeout_seconds must be within (0, 60]")
        if not 0 < read_timeout_seconds <= 300:
            raise ValueError("read_timeout_seconds must be within (0, 300]")
        if not 0 < write_timeout_seconds <= 300:
            raise ValueError("write_timeout_seconds must be within (0, 300]")
        if not 0 < ack_wait_seconds <= 3600:
            raise ValueError("ack_wait_seconds must be within (0, 3600]")
        if not 1 <= max_deliver <= 1000:
            raise ValueError("max_deliver must be within [1, 1000]")
        self._admin = admin
        self._consumer_admin = consumer_admin
        self._pull = pull
        self._stream = stream
        self._auto_provision = auto_provision
        self._ack_wait_seconds = ack_wait_seconds
        self._max_deliver = max_deliver
        self._fetch_timeout_seconds = fetch_timeout_seconds
        self._read_timeout_seconds = read_timeout_seconds
        self._write_timeout_seconds = write_timeout_seconds

    @classmethod
    def from_js(cls, js: Any, **kwargs: Any) -> StageChannel:
        """Build the channel over a nats-py JetStream context."""
        stream = kwargs.pop("stream", STAGE_STREAM)
        return cls(
            NatsStageAdmin(js),
            NatsConsumerAdmin(js),
            NatsStagePullSubscriber(js, stream=stream),
            stream=stream,
            **kwargs,
        )

    async def prepare(self) -> None:
        """Provision the stage stream, or fail closed on a foreign one."""
        topology = stage_stream_topology()
        existing = await self._admin.stream_info(topology.name)
        if existing is None:
            if not self._auto_provision:
                raise StageChannelMissingError(
                    f"stream {topology.name} is absent and the stage channel is "
                    "in read-only mode (auto_provision=False)"
                )
            logger.info("provisioning stage-object stream %s", topology.name)
            await self._admin.add_stream(topology)
            return
        _validate_existing(topology, existing)

    async def write(
        self,
        *,
        reference: str,
        body: bytes,
        sha256: str,
        request_id: str,
        timeout: float | None = None,
    ) -> PubAckView:
        """Publish one bounded object for one reference; return the ack.

        The whole publish, including its read-before-write and conflict
        recovery, runs under one deadline. Callers may supply the command
        deadline; the channel's own bound applies when they do not.

        Raises:
            StageChannelError: The reference, digest, request, or body is invalid.
            StageChannelEmptyError: The body is empty.
            StageChannelTooLargeError: The body exceeds the size bound.
            StageChannelDigestError: The caller's digest does not match the body,
                or the existing record carries a different digest.
            StageChannelConflictError: The publication raced a conflicting writer.
            StageChannelTimeoutError: The publish deadline expired.

        """
        reference = _validate_reference(reference)
        sha256 = _validate_digest(sha256)
        request_id = _validate_identifier(request_id, "request id")
        body = _validate_body(body)
        if sha256_hex(body) != sha256:
            raise StageChannelDigestError("the caller-supplied digest does not match the body")
        budget = self._write_timeout_seconds if timeout is None else timeout
        if isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget <= 0:
            raise ValueError("write timeout must be a positive number")
        subject = _subject_for(reference)
        try:
            async with asyncio.timeout(budget):
                return await self._write_within_deadline(subject, body, sha256, request_id)
        except TimeoutError as exc:
            raise StageChannelTimeoutError("stage write deadline expired") from exc

    async def _write_within_deadline(
        self, subject: str, body: bytes, sha256: str, request_id: str
    ) -> PubAckView:
        """Read, publish, and recover one write inside the caller's deadline."""
        existing = await self._admin.get_last_message(self._stream, subject)
        if existing is not None:
            if sha256_hex(existing.payload) == sha256:
                return PubAckView(self._stream, existing.sequence, duplicate=True)
            raise StageChannelDigestError(
                "the existing record for this reference carries a different digest"
            )
        headers = {
            _MSG_ID_HEADER: _message_id(subject, request_id),
            EXPECTED_LAST_SUBJECT_SEQUENCE_HEADER: "0",
        }
        try:
            return await self._admin.publish(subject, body, headers=headers)
        except SequenceConflictError as exc:
            recovered = await self._admin.get_last_message(self._stream, subject)
            if recovered is not None and sha256_hex(recovered.payload) == sha256:
                return PubAckView(self._stream, recovered.sequence, duplicate=True)
            raise StageChannelConflictError(
                "publication lost its expected-sequence race to a conflicting writer"
            ) from exc

    async def read(
        self,
        *,
        reference: str,
        sha256: str | None,
        consumer: str,
    ) -> bytes:
        """Read and authenticate one object through the caller's consumer.

        A full digest authenticates prompt objects. When it is ``None``, the
        whole-body digest must start with the 32-hex object reference. Result
        objects use that reference binding because their closed result schema
        has no separate body-digest field.

        The explicit-ack consumer has an exact-reference filter and is deleted
        after the read. A consumer pending ack must never hide a committed
        record: after the bounded consumer fetch is exhausted, the committed
        record is read from the stream's subject history and authenticated
        before it is returned. One total deadline covers consumer setup, pull
        subscription, fetch, acknowledgement, history fallback, and cleanup.

        Raises:
            StageChannelError: The reference, digest, or consumer id is invalid.
            StageChannelDigestError: The payload does not match the digest.
            StageChannelConsumerError: The durable consumer is incompatible.
            StageChannelTimeoutError: No message arrived within the total bound.

        """
        reference = _validate_reference(reference)
        if sha256 is not None:
            sha256 = _validate_digest(sha256)
        consumer = _validate_identifier(consumer, "consumer id")
        durable = _reference_consumer(consumer, reference)
        subject = _subject_for(reference)
        config = ExplicitConsumerConfig(
            durable_name=durable,
            filter_subject=subject,
            ack_policy="explicit",
            ack_wait=self._ack_wait_seconds,
            max_deliver=self._max_deliver,
            replay_policy="instant",
            deliver_policy="all",
            opt_start_seq=None,
        )
        deadline = time.monotonic() + self._read_timeout_seconds
        try:
            async with asyncio.timeout(self._read_timeout_seconds):
                return await self._read_within_deadline(
                    config, subject, reference, sha256, deadline
                )
        except TimeoutError as exc:
            raise StageChannelTimeoutError(
                "stage read exceeded the total bounded fetch window"
            ) from exc

    async def _read_within_deadline(
        self,
        config: ExplicitConsumerConfig,
        subject: str,
        reference: str,
        sha256: str | None,
        deadline: float,
    ) -> bytes:
        """Run every read operation under the caller's one total deadline."""
        subscription: Any = None
        consumer_owned = False
        try:
            await self._ensure_consumer(config)
            consumer_owned = True
            subscription = await self._pull.pull_subscribe(subject, config.durable_name)
            body = await self._consume_matching(subscription, subject, reference, sha256)
            if body is not None:
                return body
            return await self._read_from_stream(subject, reference, sha256)
        finally:
            if consumer_owned:
                await self._release_consumer(config.durable_name, subscription, deadline)

    async def _release_consumer(self, durable: str, subscription: Any, deadline: float) -> None:
        """Unsubscribe and delete one bounded durable before the read deadline."""
        if time.monotonic() >= deadline:
            raise TimeoutError("stage read deadline expired before consumer cleanup")
        if subscription is not None:
            try:
                await subscription.unsubscribe()
            except Exception as exc:
                logger.warning("stage pull unsubscribe failed for %s: %s", durable, exc)
        try:
            await self._consumer_admin.delete_consumer(self._stream, durable)
        except Exception as exc:
            # A crashed read can leave only this exact-reference durable. Its
            # deterministic identity is reused and deleted on the next replay.
            logger.warning("stage consumer cleanup failed for %s: %s", durable, exc)

    async def _consume_matching(
        self,
        subscription: Any,
        subject: str,
        reference: str,
        sha256: str | None,
    ) -> bytes | None:
        """Fetch the target object through the consumer, or return ``None``.

        The fetch loop is bounded by the channel's fetch timeout. A message
        for another reference is verified against the stream record and
        acknowledged only when the verification holds; anything that cannot
        be verified is left pending for the consumer.

        Args:
            subscription: One pull subscription bound to the caller's durable.
            subject: The exact subject for the target reference.
            reference: The target 32-hex object reference.
            sha256: The full expected digest, or ``None`` for prefix auth.

        Returns:
            The verified body, or ``None`` when the consumer path is exhausted.

        """
        deadline = time.monotonic() + self._fetch_timeout_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            try:
                messages = await subscription.fetch(1, timeout=remaining)
            except TimeoutError:
                return None
            if not messages:
                return None
            message = messages[0]
            data = getattr(message, "data", None)
            if not isinstance(data, (bytes, bytearray)):
                raise StageChannelError("stage message payload is not bytes")
            message_subject = getattr(message, "subject", None)
            if message_subject != subject:
                await self._ack_foreign(message, message_subject, bytes(data))
                continue
            body = bytes(data)
            actual_digest = sha256_hex(body)
            if sha256 is None:
                if not actual_digest.startswith(reference):
                    raise StageChannelDigestError(
                        "stage payload does not match its object reference"
                    )
            elif actual_digest != sha256:
                raise StageChannelDigestError("stage payload does not match the reference digest")
            await message.ack_sync()
            return body

    async def _ack_foreign(self, message: Any, message_subject: Any, data: bytes) -> None:
        """Acknowledge an out-of-scope stage message after verification."""
        if not isinstance(message_subject, str) or not message_subject.startswith(
            f"{STAGE_SUBJECT_PREFIX}."
        ):
            return
        try:
            stored = await self._admin.get_last_message(self._stream, message_subject)
        except Exception as exc:
            logger.debug("stage stream read failed for foreign subject: %s", exc)
            return
        if stored is None or sha256_hex(stored.payload) != sha256_hex(data):
            return
        try:
            await message.ack_sync()
        except Exception as exc:
            logger.debug("stage foreign ack failed: %s", exc)

    async def _read_from_stream(
        self,
        subject: str,
        reference: str,
        sha256: str | None,
    ) -> bytes:
        """Read the committed record for one reference straight from history.

        The committed record is the stream-scoped source of truth; a pending
        consumer ack can never hide it.

        Raises:
            StageChannelTimeoutError: No committed record exists.
            StageChannelDigestError: The record fails authentication.

        """
        stored = await self._admin.get_last_message(self._stream, subject)
        if stored is None:
            raise StageChannelTimeoutError(
                "no stage message arrived within the bounded fetch window"
            )
        body = bytes(stored.payload)
        actual_digest = sha256_hex(body)
        if sha256 is None:
            if not actual_digest.startswith(reference):
                raise StageChannelDigestError("stage payload does not match its object reference")
        elif actual_digest != sha256:
            raise StageChannelDigestError("stage payload does not match the reference digest")
        return body

    async def _ensure_consumer(self, config: ExplicitConsumerConfig) -> None:
        """Create or update the explicit consumer without migrating."""
        info = await self._consumer_admin.consumer_info(self._stream, config.durable_name)
        if info is None:
            await self._consumer_admin.add_consumer(self._stream, config)
            return
        if info.ack_policy != "explicit":
            raise StageChannelConsumerError(
                f"consumer {config.durable_name!r} is not an explicit pull consumer "
                "on a stage subject; refusing to reuse it"
            )
        if (
            info.filter_subject != config.filter_subject
            or info.ack_wait != config.ack_wait
            or info.max_deliver != config.max_deliver
        ):
            await self._consumer_admin.add_consumer(self._stream, config)


class NatsStageAdmin:
    """Production stage-stream admin seam over a nats-py JetStream context.

    nats-py imports stay inside the methods so this module imports cleanly
    without the optional ``nats`` extra installed.
    """

    def __init__(self, js: Any) -> None:
        """Bind the seam to one nats-py JetStream context."""
        self._js = js

    async def stream_info(self, name: str) -> ExistingStream | None:
        """Return the live stream view, or ``None`` when absent."""
        from nats.js.errors import APIError

        try:
            info = await self._js.stream_info(name)
        except APIError as exc:
            if getattr(exc, "code", None) == 404:
                return None
            raise
        config = info.config
        return ExistingStream(
            subjects=frozenset(config.subjects or []),
            retention=getattr(config.retention, "value", str(config.retention)),
            discard=getattr(config.discard, "value", str(config.discard)),
            storage=getattr(config.storage, "value", str(config.storage)),
            max_age_seconds=int(config.max_age or 0),
            max_bytes=int(config.max_bytes or 0),
            max_msgs_per_subject=int(config.max_msgs_per_subject or -1),
            max_msg_size=int(config.max_msg_size or 0),
            metadata=dict(config.metadata or {}),
        )

    async def add_stream(self, topology: StreamTopology) -> None:
        """Create one stream from an exact topology."""
        from nats.js.api import DiscardPolicy, RetentionPolicy, StorageType, StreamConfig

        config = StreamConfig(
            name=topology.name,
            subjects=sorted(topology.subjects),
            retention=RetentionPolicy.LIMITS,
            discard=DiscardPolicy.OLD,
            storage=StorageType.FILE,
            max_age=topology.max_age_seconds,
            max_bytes=topology.max_bytes,
            max_msgs_per_subject=topology.max_msgs_per_subject,
            max_msg_size=topology.max_msg_size,
            metadata={MANAGED_ROLE_KEY: topology.role},
        )
        await self._js.add_stream(config=config)

    async def publish(
        self,
        subject: str,
        payload: bytes,
        *,
        headers: dict[str, str] | None = None,
    ) -> PubAckView:
        """Publish one message, translating sequence conflicts.

        Raises:
            SequenceConflictError: The expected subject sequence is stale.

        """
        from nats.js.errors import APIError

        try:
            ack = await self._js.publish(subject, payload, headers=headers)
        except APIError as exc:
            if getattr(exc, "err_code", None) == 10071:
                raise SequenceConflictError(str(exc)) from exc
            raise
        return PubAckView(stream=ack.stream, sequence=ack.seq, duplicate=bool(ack.duplicate))

    async def get_last_message(self, stream: str, subject: str) -> StoredLedger | None:
        """Fetch the last message for one subject, or ``None``."""
        from nats.js.errors import APIError

        try:
            msg = await self._js.get_last_msg(stream, subject)
        except APIError as exc:
            if getattr(exc, "code", None) == 404 or getattr(exc, "err_code", None) in {
                10037,
                10059,
            }:
                return None
            raise
        return StoredLedger(sequence=msg.seq, payload=msg.data)


class NatsStagePullSubscriber:
    """Production pull-subscription seam over a nats-py JetStream context."""

    def __init__(self, js: Any, *, stream: str) -> None:
        """Bind the seam to one nats-py JetStream context."""
        self._js = js
        self._stream = stream

    async def pull_subscribe(self, subject: str, durable: str) -> Any:
        """Bind one explicit durable pull subscription."""
        return await self._js.pull_subscribe(subject, durable=durable, stream=self._stream)
